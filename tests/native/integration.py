"""Exercise the release binary and actual FFmpeg formats against a local HTTP mock."""

import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from email import policy
from email.parser import BytesParser
from http.client import HTTPConnection, HTTPResponse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import fcntl
import io
import json
import os
from pathlib import Path
import shutil
import socket
import struct
import subprocess
import sys
import textwrap
import tempfile
import threading
import time
import unittest
import wave


TRANSCRIPT = "synthetic transcription"
SILLY_TAVERN = "/api/extra/transcribe"
OPENAI = "/v1/audio/transcriptions"
BOUNDARY = "synthetic-audio-boundary"


def audio(path, duration, *options):
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
         "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
         "-t", str(duration), "-ac", "2", *options, str(path)],
        check=True, timeout=20,
    )
    return path.read_bytes()


def request(address, path, body=None, content_type=None):
    connection = HTTPConnection(*address, timeout=15)
    headers = {} if content_type is None else {"Content-Type": content_type}
    try:
        connection.request("GET" if body is None else "POST", path, body, headers)
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


def json_audio(data, prompt="synthetic prompt"):
    return json.dumps({
        "audio_data": base64.b64encode(data).decode("ascii"),
        "prompt": prompt,
    }).encode()


def multipart_audio(data, **fields):
    parts = [
        f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
        for name, value in fields.items()
    ]
    # The adapter must identify the container from its bytes. Filename and MIME
    # are deliberately uninformative, including for an actual WAV input.
    parts.extend([
        f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="file"; filename="blob"\r\n'
        'Content-Type: application/octet-stream\r\n\r\n'.encode(),
        data, f"\r\n--{BOUNDARY}--\r\n".encode(),
    ])
    return b"".join(parts), f"multipart/form-data; boundary={BOUNDARY}"


class MockUpstream(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.calls = []
        self.mode = "success"
        self.entered = threading.Event()
        self.release = threading.Event()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args):
        pass

    def do_GET(self):
        self.server.calls.append((self.path, None))
        self.send_error(500)

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        mime_headers = f"Content-Type: {self.headers['Content-Type']}\r\nMIME-Version: 1.0\r\n\r\n"
        message = BytesParser(policy=policy.default).parsebytes(mime_headers.encode() + body)
        self.server.calls.append((self.path, message))
        mode = self.server.mode
        self.server.entered.set()
        if mode == "block":
            self.server.release.wait(timeout=10)
        if mode == "timeout":
            time.sleep(2)

        status, content = 200, json.dumps({"text": TRANSCRIPT, "extra": True}).encode()
        if mode == "redirect":
            status, content = 307, b""
        elif mode in ("oversized", "oversized_chunked", "oversized_close_delimited"):
            # Valid JSON that would succeed if the response limit were absent.
            content = json.dumps({"text": TRANSCRIPT, "padding": "x" * 4096}).encode()
        elif mode == "invalid":
            content = b"not json"
        elif mode == "failure":
            status, content = 500, b"synthetic private error"
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            if mode == "oversized_chunked":
                self.send_header("Transfer-Encoding", "chunked")
            elif mode == "oversized_close_delimited":
                self.send_header("Connection", "close")
                self.close_connection = True
            else:
                self.send_header("Content-Length", str(len(content)))
            if mode == "redirect":
                self.send_header("Location", "/redirect-target")
            self.end_headers()
            if mode == "oversized_chunked":
                for offset in range(0, len(content), 256):
                    chunk = content[offset:offset + 256]
                    self.wfile.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
                    self.wfile.flush()
                self.wfile.write(b"0\r\n\r\n")
            else:
                self.wfile.write(content)
        except (BrokenPipeError, ConnectionResetError):
            pass


@contextmanager
def bridge(binary, upstream, *, overrides=None, diagnostics=None):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        address = sock.getsockname()
    environment = {
        **os.environ,
        "LISTEN_ADDR": f"{address[0]}:{address[1]}",
        "UPSTREAM_URL": f"http://127.0.0.1:{upstream.server_port}{OPENAI}",
        "MAX_BODY_BYTES": "262144",
        "MAX_AUDIO_SECONDS": "1",
        "MAX_CONCURRENT_REQUESTS": "1",
        "REQUEST_TIMEOUT_SECONDS": "12",
        "FFMPEG_TIMEOUT_SECONDS": "8",
        "UPSTREAM_TIMEOUT_SECONDS": "1",
        "MAX_UPSTREAM_RESPONSE_BYTES": "1024",
        **(overrides or {}),
    }
    with (diagnostics.open("wb") if diagnostics is not None else nullcontext()) as stderr, \
            subprocess.Popen([binary], env=environment, stderr=stderr) as process:
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    raise RuntimeError(f"Bridge exited: {process.returncode}")
                try:
                    if request(address, "/health")[0] == 200:
                        break
                except OSError:
                    pass
                time.sleep(0.05)
            else:
                raise RuntimeError("Bridge did not become healthy")
            yield address
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


@contextmanager
def raw_upload(address, route, payload, content_type=None, *, partial=False):
    # Hyper sends 100 Continue when the request handler polls the body. The
    # interim response confirms the request owns a permit before we stall it.
    with socket.create_connection(address, timeout=15) as connection:
        headers = [f"POST {route} HTTP/1.1", f"Host: {address[0]}:{address[1]}",
                   "Expect: 100-continue", f"Content-Length: {len(payload)}"]
        if content_type is not None:
            headers.append(f"Content-Type: {content_type}")
        connection.sendall(("\r\n".join(headers) + "\r\n\r\n").encode())
        with connection.makefile("rb") as response:
            status = response.readline()
            if not status.startswith(b"HTTP/1.1 100 "):
                raise AssertionError(f"Expected 100 Continue, got {status!r}")
            while (line := response.readline()) != b"\r\n":
                if not line:
                    raise AssertionError("Incomplete 100 Continue response")
        connection.sendall(payload[:1] if partial else payload)
        yield connection


def read_response(connection):
    with HTTPResponse(connection) as response:
        response.begin()
        return response.status, response.read()


def abort_connection(connection):
    # A reset identifies a disconnected peer even after the entire request
    # body was sent. An orderly write shutdown alone is a valid HTTP half-close.
    connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    connection.close()


def wait_until(predicate, description, seconds=8):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(0.025)
    raise AssertionError(f"Timed out waiting for {description}")


@contextmanager
def stall_first_decoder():
    # A shim waits in the actual decoder subprocess, without spawning a
    # grandchild. Subsequent requests execute the real FFmpeg binary.
    with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
        path = Path(directory)
        marker = path / "pid"
        shim = path / "ffmpeg"
        shim.write_text(f"#!{sys.executable}\n" + textwrap.dedent("""\
            import fcntl
            import json
            import os
            from pathlib import Path
            import sys
            import time

            marker = Path(os.environ["TEST_DECODER_PID"])
            if marker.exists():
                executable = os.environ["TEST_REAL_FFMPEG"]
                os.execv(executable, [executable, *sys.argv[1:]])
            pending = marker.with_suffix(".tmp")
            pending.write_text(json.dumps({
                "pid": os.getpid(),
                "input_position": os.lseek(0, 0, os.SEEK_CUR),
                "input_seals": fcntl.fcntl(0, fcntl.F_GET_SEALS),
            }))
            pending.replace(marker)
            time.sleep(60)
            """))
        shim.chmod(0o700)
        yield {
            "PATH": f"{path}{os.pathsep}{os.environ['PATH']}",
            "TEST_DECODER_PID": str(marker),
            "TEST_REAL_FFMPEG": shutil.which("ffmpeg"),
        }, marker


def decoder_pid(marker):
    decoder = wait_until(lambda: json.loads(marker.read_text()) if marker.exists() else None,
                         "FFmpeg child with seekable, sealed input to start")
    if decoder["input_position"] != 0:
        raise AssertionError("Decoder input is not positioned at the start")
    expected_seals = fcntl.F_SEAL_WRITE | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_SEAL
    if decoder["input_seals"] & expected_seals != expected_seals:
        raise AssertionError("Decoder input is not fully sealed")
    return decoder["pid"]


def child_reaped(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


class Integration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            cls.formats = {
                "WAV": audio(path / "audio.wav", 0.15, "-c:a", "pcm_s16le"),
                "WebM/Opus": audio(path / "audio.webm", 0.15, "-c:a", "libopus"),
                "Ogg/Opus": audio(path / "audio.ogg", 0.15, "-c:a", "libopus"),
                "MP4/AAC": audio(path / "audio.mp4", 0.15, "-c:a", "aac", "-movflags", "+faststart"),
                "Fragmented MP4/AAC": audio(path / "fragmented.mp4", 0.15, "-c:a", "aac",
                                            "-movflags", "+empty_moov+frag_keyframe"),
            }
            cls.long_audio = audio(path / "long.ogg", 2, "-c:a", "libopus")
            # Late MP4 metadata requires backward seeks once the file exceeds
            # FFmpeg's input buffer. The bridge must support seekable input.
            cls.tail_moov_audio = audio(path / "tail.mp4", 8, "-c:a", "aac")
        cls.upstream = MockUpstream()
        cls.addClassCleanup(cls.upstream.server_close)
        thread = threading.Thread(target=cls.upstream.serve_forever, daemon=True)
        thread.start()
        cls.addClassCleanup(thread.join)
        cls.addClassCleanup(cls.upstream.shutdown)
        cls.address = cls.enterClassContext(bridge(BINARY, cls.upstream))

    def setUp(self):
        self.upstream.mode = "success"
        self.upstream.calls.clear()
        self.upstream.entered.clear()
        self.upstream.release.clear()

    def assert_transcript(self, response):
        status, body = response
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body), {"text": TRANSCRIPT})

    def assert_forwarded(self, *, frame_range=(1500, 5000), **metadata):
        self.assertEqual(len(self.upstream.calls), 1)
        path, message = self.upstream.calls.pop()
        self.assertEqual(path, OPENAI)
        self.assertTrue(message.is_multipart())
        parts = {part.get_param("name", header="Content-Disposition"): part for part in message.iter_parts()}
        expected = {"model": "auto", "response_format": "json", **metadata}
        self.assertEqual(set(parts), set(expected) | {"file"})
        for name, value in expected.items():
            self.assertEqual(parts[name].get_payload(decode=True).decode(), value)

        file = parts["file"]
        self.assertEqual(file.get_content_type(), "audio/wav")
        self.assertEqual(file.get_filename(), "audio.wav")
        data = file.get_payload(decode=True)
        self.assertEqual(data[:4], b"RIFF")
        self.assertEqual(data[8:12], b"WAVE")
        self.assertEqual(struct.unpack_from("<I", data, 4)[0], len(data) - 8)
        # The bridge writes a finite PCM WAV rather than an indefinite stream header.
        with wave.open(io.BytesIO(data)) as stream:
            self.assertEqual(stream.getparams()[:3], (1, 2, 16000))
            frames = stream.getnframes()
            self.assertGreater(frames, frame_range[0])
            self.assertLess(frames, frame_range[1])
            samples = stream.readframes(frames)
            self.assertEqual(len(samples), frames * 2)
            self.assertNotEqual(samples, b"\0" * len(samples))
        self.assertEqual(data[36:40], b"data")
        self.assertEqual(struct.unpack_from("<I", data, 40)[0], len(data) - 44)

    def test_sillytavern_real_formats_with_missing_and_plain_content_type(self):
        for name, data in self.formats.items():
            for content_type in (None, "text/plain"):
                with self.subTest(format=name, content_type=content_type):
                    self.assert_transcript(request(self.address, SILLY_TAVERN, json_audio(data), content_type))
                    self.assert_forwarded(prompt="synthetic prompt")

    def test_librechat_real_formats_and_language(self):
        for name, data in self.formats.items():
            with self.subTest(format=name):
                body, content_type = multipart_audio(data, model="auto", response_format="json", language="fr")
                self.assert_transcript(request(self.address, OPENAI, body, content_type))
                self.assert_forwarded(language="fr")

    def test_seek_required_mp4_through_both_routes(self):
        with bridge(BINARY, self.upstream, overrides={"MAX_AUDIO_SECONDS": "10"}) as address:
            payload = json_audio(self.tail_moov_audio)
            self.assert_transcript(request(address, SILLY_TAVERN, payload))
            self.assert_forwarded(frame_range=(127500, 129000), prompt="synthetic prompt")
            body, content_type = multipart_audio(self.tail_moov_audio, model="auto", language="fr")
            self.assert_transcript(request(address, OPENAI, body, content_type))
            self.assert_forwarded(frame_range=(127500, 129000), language="fr")

    def test_reject_audio_that_references_external_resources(self):
        # The concat demuxer can refer to a local file or URL. It must never be
        # allowed, even when the referenced file contains valid audio.
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "valid.wav"
            path.write_bytes(self.formats["WAV"])
            for target in (str(path), f"http://127.0.0.1:{self.upstream.server_port}/unexpected"):
                with self.subTest(target=target):
                    playlist = f"ffconcat version 1.0\nfile '{target}'\n".encode()
                    status, _ = request(self.address, SILLY_TAVERN, json_audio(playlist))
                    self.assertEqual(status, 422)
                    self.assertEqual(self.upstream.calls, [])

    def test_rejected_requests_never_reach_gateway(self):
        body, content_type = multipart_audio(self.formats["WAV"], model="invalid", response_format="json")
        multipart, multipart_type = multipart_audio(self.formats["WAV"], model="auto", response_format="json")
        padding = b"x" * 262145
        tail_multipart, tail_type = multipart_audio(self.tail_moov_audio, model="auto")
        cases = [
            (SILLY_TAVERN, b"not json", None, 400),
            (SILLY_TAVERN, b'{"audio_data":"!invalid!"}', None, 400),
            (SILLY_TAVERN, json_audio(b"not audio"), None, 422),
            (SILLY_TAVERN, json_audio(self.long_audio), None, 413),
            (SILLY_TAVERN, json_audio(self.tail_moov_audio), None, 413),
            (SILLY_TAVERN, b"x" * 262145, None, 413),
            (OPENAI, body, content_type, 400),
            (OPENAI, tail_multipart, tail_type, 413),
            (OPENAI, multipart + padding, multipart_type, 413),
            (OPENAI, iter((multipart, padding)), multipart_type, 413),
            (OPENAI, b"not multipart", "multipart/form-data", 400),
        ]
        for route, payload, mime, expected in cases:
            with self.subTest(route=route, expected=expected):
                status, _ = request(self.address, route, payload, mime)
                self.assertEqual(status, expected)
                self.assertEqual(self.upstream.calls, [])

    def test_gateway_failure_redirect_invalid_json_and_oversized_response(self):
        for mode in ("failure", "redirect", "invalid", "oversized", "oversized_chunked",
                     "oversized_close_delimited", "timeout"):
            with self.subTest(mode=mode):
                self.upstream.calls.clear()
                self.upstream.mode = mode
                status, payload = request(self.address, SILLY_TAVERN, json_audio(self.formats["WAV"]))
                self.assertEqual(status, 504 if mode == "timeout" else 502)
                self.assertNotIn(b"synthetic private error", payload)
                self.assertEqual([path for path, _ in self.upstream.calls], [OPENAI])
                self.upstream.mode = "success"
                self.upstream.calls.clear()
                self.assert_transcript(request(self.address, SILLY_TAVERN, json_audio(self.formats["WAV"])))
                self.assertEqual(len(self.upstream.calls), 1)

    def test_concurrent_request_rejected_while_health_remains_available(self):
        self.upstream.mode = "block"
        payload = json_audio(self.formats["WAV"])
        with ThreadPoolExecutor() as executor:
            first = executor.submit(request, self.address, SILLY_TAVERN, payload)
            try:
                self.assertTrue(self.upstream.entered.wait(timeout=5))
                self.assertEqual(request(self.address, "/health")[0], 200)
                self.assertEqual(request(self.address, SILLY_TAVERN, payload)[0], 503)
            finally:
                self.upstream.release.set()
            self.assert_transcript(first.result())
        self.assertEqual(len(self.upstream.calls), 1)


    def assert_permit_recovers(self, address, payload):
        def probe():
            response = request(address, SILLY_TAVERN, payload)
            if response[0] == 503:
                return None
            self.assert_transcript(response)
            return True

        wait_until(probe, "a freed transcription permit")

    def test_slow_body_timeout_releases_permit(self):
        payload = json_audio(self.formats["WAV"])
        multipart, content_type = multipart_audio(self.formats["WAV"], model="auto")
        with bridge(BINARY, self.upstream, overrides={"REQUEST_TIMEOUT_SECONDS": "2"}) as address:
            for route, data, mime in ((SILLY_TAVERN, payload, None), (OPENAI, multipart, content_type)):
                with self.subTest(route=route):
                    self.upstream.calls.clear()
                    with raw_upload(address, route, data, mime, partial=True) as connection:
                        self.assertEqual(read_response(connection)[0], 504)
                    self.assertEqual(self.upstream.calls, [])
                    self.assert_transcript(request(address, SILLY_TAVERN, payload))
                    self.assertEqual(len(self.upstream.calls), 1)

    def test_cancelled_upload_releases_permit(self):
        payload = json_audio(self.formats["WAV"])
        # The recovery deadline is shorter than the configured request deadline,
        # so resetting the socket cannot pass by merely waiting out the timer.
        with bridge(BINARY, self.upstream, overrides={"REQUEST_TIMEOUT_SECONDS": "30"}) as address:
            with raw_upload(address, SILLY_TAVERN, payload, partial=True) as connection:
                self.assertEqual(request(address, SILLY_TAVERN, payload)[0], 503)
                abort_connection(connection)
            self.assert_permit_recovers(address, payload)
            self.assertEqual(len(self.upstream.calls), 1)

    def test_decoder_and_request_timeouts_reap_child_and_release_permit(self):
        payload = json_audio(self.formats["WAV"])
        for ffmpeg_timeout, request_timeout in ((3, 20), (20, 3)):
            with self.subTest(ffmpeg_timeout=ffmpeg_timeout, request_timeout=request_timeout):
                self.upstream.calls.clear()
                with stall_first_decoder() as (environment, marker):
                    overrides = {**environment, "REQUEST_TIMEOUT_SECONDS": str(request_timeout),
                                 "FFMPEG_TIMEOUT_SECONDS": str(ffmpeg_timeout)}
                    with bridge(BINARY, self.upstream, overrides=overrides) as address:
                        with ThreadPoolExecutor() as executor:
                            pending = executor.submit(request, address, SILLY_TAVERN, payload)
                            pid = decoder_pid(marker)
                            self.assertEqual(pending.result()[0], 504)
                        wait_until(lambda: child_reaped(pid), "timed-out FFmpeg child to be reaped")
                        self.assertEqual(self.upstream.calls, [])
                        self.assert_transcript(request(address, SILLY_TAVERN, payload))
                        self.assertEqual(len(self.upstream.calls), 1)

    def test_cancelled_normalization_reaps_child_and_releases_permit(self):
        payload = json_audio(self.formats["WAV"])
        with stall_first_decoder() as (environment, marker):
            # Both deadlines exceed the wait for reaping, so the test can only
            # pass through prompt cancellation and cleanup. No subsequent child
            # is spawned until the cancelled process is known to be reaped.
            overrides = {**environment, "REQUEST_TIMEOUT_SECONDS": "30", "FFMPEG_TIMEOUT_SECONDS": "30"}
            diagnostics = marker.with_name("diagnostics.jsonl")
            with bridge(BINARY, self.upstream, overrides=overrides, diagnostics=diagnostics) as address:
                with raw_upload(address, SILLY_TAVERN, payload) as connection:
                    pid = decoder_pid(marker)
                    self.assertEqual(request(address, SILLY_TAVERN, payload)[0], 503)
                    abort_connection(connection)
                wait_until(lambda: child_reaped(pid), "cancelled request FFmpeg child to be reaped")
                self.assert_permit_recovers(address, payload)
                self.assertEqual(len(self.upstream.calls), 1)
            events = [json.loads(line) for line in diagnostics.read_text().splitlines()]
            cancelled = [event for event in events if event["outcome"] == "cancelled"]
            self.assertEqual(len(cancelled), 1)
            self.assertEqual(cancelled[0]["route"], "sillytavern")
            self.assertIsNone(cancelled[0]["status"])

    def test_structured_diagnostics_exclude_request_and_response_content(self):
        payload = json_audio(self.formats["WAV"], prompt="synthetic private prompt")
        body, content_type = multipart_audio(self.formats["WAV"], language="fr-private")
        with tempfile.TemporaryDirectory() as directory:
            diagnostics = Path(directory) / "diagnostics.jsonl"
            with bridge(BINARY, self.upstream, diagnostics=diagnostics) as address:
                self.assertEqual(request(address, "/health")[0], 200)
                self.assert_transcript(request(address, SILLY_TAVERN, payload))
                self.assert_transcript(request(address, OPENAI, body, content_type))
                self.assertEqual(request(address, SILLY_TAVERN, b"synthetic private invalid JSON")[0], 400)
                self.assertEqual(request(address, SILLY_TAVERN, json_audio(b"not audio"))[0], 422)
                self.assertEqual(request(address, SILLY_TAVERN, json_audio(self.long_audio))[0], 413)
                self.upstream.mode = "failure"
                self.assertEqual(request(address, SILLY_TAVERN, payload)[0], 502)
                self.upstream.mode = "timeout"
                self.assertEqual(request(address, SILLY_TAVERN, payload)[0], 504)
                self.upstream.mode = "success"
                with raw_upload(address, SILLY_TAVERN, payload, partial=True) as connection:
                    self.assertEqual(request(address, SILLY_TAVERN, payload)[0], 503)
                    abort_connection(connection)
                self.assert_permit_recovers(address, payload)
            contents = diagnostics.read_text()
        for secret in ("synthetic private prompt", "fr-private", TRANSCRIPT, "synthetic private error",
                       "synthetic private invalid JSON", base64.b64encode(self.formats["WAV"]).decode()):
            self.assertNotIn(secret, contents)
        events = [json.loads(line) for line in contents.splitlines()]
        observed = []
        for event in events:
            self.assertEqual(set(event), {"event", "route", "status", "duration_ms", "outcome"})
            self.assertEqual(event["event"], "transcription")
            self.assertIs(type(event["duration_ms"]), int)
            self.assertGreaterEqual(event["duration_ms"], 0)
            observed.append((event["route"], event["status"], event["outcome"]))
        required = [
            ("sillytavern", 200, "success"), ("openai", 200, "success"),
            ("sillytavern", 400, "bad_request"), ("sillytavern", 422, "invalid_audio"),
            ("sillytavern", 413, "limit_exceeded"), ("sillytavern", 502, "upstream_error"),
            ("sillytavern", 504, "timeout"), ("sillytavern", 503, "overload"),
            ("sillytavern", 200, "success"),
        ]
        for expected in required:
            self.assertIn(expected, observed)
            observed.remove(expected)
        # Hyper can report a body read error or drop the request future after
        # reset. Both outcomes are legitimate. Any permit recovery retries also
        # produce overload events, one per completed request.
        cancelled = [("sillytavern", 400, "bad_request"), ("sillytavern", None, "cancelled")]
        self.assertEqual(sum(event in cancelled for event in observed), 1)
        self.assertTrue(all(event in cancelled or event == ("sillytavern", 503, "overload")
                            for event in observed), observed)


if __name__ == "__main__":
    BINARY = str(Path(sys.argv.pop(1)).resolve())
    unittest.main(verbosity=2)
