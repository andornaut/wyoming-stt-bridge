"""Exercise the release binary and actual FFmpeg formats against a local HTTP mock."""

import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from email import policy
from email.parser import BytesParser
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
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
        elif mode == "oversized":
            content = b" " * 4096
        elif mode == "invalid":
            content = b"not json"
        elif mode == "failure":
            status, content = 500, b"synthetic private error"
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(content)))
            if mode == "redirect":
                self.send_header("Location", "/redirect-target")
            self.end_headers()
            self.wfile.write(content)
        except (BrokenPipeError, ConnectionResetError):
            pass


@contextmanager
def bridge(binary, upstream):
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
    }
    with subprocess.Popen([binary], env=environment) as process:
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
            # Late MP4 metadata requires backward seeks after consuming over
            # FFmpeg's input buffer, which are unavailable with pipe-only input.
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

    def assert_forwarded(self, **metadata):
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
            self.assertGreater(frames, 1500)
            self.assertLess(frames, 5000)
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

    def test_rejected_requests_never_reach_gateway(self):
        body, content_type = multipart_audio(self.formats["WAV"], model="invalid", response_format="json")
        multipart, multipart_type = multipart_audio(self.formats["WAV"], model="auto", response_format="json")
        padding = b"x" * 262145
        cases = [
            (SILLY_TAVERN, b"not json", None, 400),
            (SILLY_TAVERN, b'{"audio_data":"!invalid!"}', None, 400),
            (SILLY_TAVERN, json_audio(b"not audio"), None, 422),
            (SILLY_TAVERN, json_audio(self.long_audio), None, 413),
            (SILLY_TAVERN, json_audio(self.tail_moov_audio), None, 422),
            (SILLY_TAVERN, b"x" * 262145, None, 413),
            (OPENAI, body, content_type, 400),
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
        for mode in ("failure", "redirect", "invalid", "oversized", "timeout"):
            with self.subTest(mode=mode):
                self.upstream.calls.clear()
                self.upstream.mode = mode
                status, payload = request(self.address, SILLY_TAVERN, json_audio(self.formats["WAV"]))
                self.assertEqual(status, 504 if mode == "timeout" else 502)
                self.assertNotIn(b"synthetic private error", payload)
                self.assertEqual([path for path, _ in self.upstream.calls], [OPENAI])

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


if __name__ == "__main__":
    BINARY = str(Path(sys.argv.pop(1)).resolve())
    unittest.main(verbosity=2)
