"""Synthetic audio, mock HTTP transport and subprocess helpers for integration tests."""

import base64
import fcntl
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
from contextlib import contextmanager, nullcontext
from email import policy
from email.parser import BytesParser
from http.client import HTTPConnection, HTTPResponse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

TRANSCRIPT = "synthetic transcription"
SILLY_TAVERN = "/api/extra/transcribe"
OPENAI = "/v1/audio/transcriptions"
SPEECH = "/v1/audio/speech"
_BOUNDARY = "synthetic-audio-boundary"


def _audio(path, duration, *options):
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000",
            "-t",
            str(duration),
            "-ac",
            "2",
            *options,
            str(path),
        ],
        check=True,
        timeout=20,
    )
    return path.read_bytes()


def audio_fixtures():
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory)
        formats = {
            "WAV": _audio(path / "audio.wav", 0.15, "-c:a", "pcm_s16le"),
            "WebM/Opus": _audio(path / "audio.webm", 0.15, "-c:a", "libopus"),
            "Ogg/Opus": _audio(path / "audio.ogg", 0.15, "-c:a", "libopus"),
            "MP4/AAC": _audio(path / "audio.mp4", 0.15, "-c:a", "aac", "-movflags", "+faststart"),
            "Fragmented MP4/AAC": _audio(
                path / "fragmented.mp4", 0.15, "-c:a", "aac", "-movflags", "+empty_moov+frag_keyframe"
            ),
        }
        long_audio = _audio(path / "long.ogg", 2, "-c:a", "libopus")
        # Late MP4 metadata requires backward seeks once the file exceeds
        # FFmpeg's input buffer. The bridge must support seekable input.
        tail_moov_audio = _audio(path / "tail.mp4", 8, "-c:a", "aac")
        return formats, long_audio, tail_moov_audio


def request(address, path, body=None, content_type=None):
    status, _, response_body = request_with_content_type(address, path, body, content_type)
    return status, response_body


def request_with_content_type(address, path, body=None, content_type=None):
    connection = HTTPConnection(*address, timeout=15)
    headers = {} if content_type is None else {"Content-Type": content_type}
    try:
        connection.request("GET" if body is None else "POST", path, body, headers)
        response = connection.getresponse()
        return response.status, response.getheader("Content-Type"), response.read()
    finally:
        connection.close()


def json_audio(data, prompt="synthetic prompt"):
    return json.dumps(
        {
            "audio_data": base64.b64encode(data).decode("ascii"),
            "prompt": prompt,
        }
    ).encode()


def json_speech(text, model, voice, **options):
    return json.dumps({"input": text, "model": model, "voice": voice, **options}).encode()


def mp3_samples(data):
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,codec_name", "-of", "json", "pipe:0"],
        input=data,
        capture_output=True,
        check=True,
        timeout=20,
    )
    if json.loads(probe.stdout)["streams"] != [{"codec_name": "mp3", "codec_type": "audio"}]:
        raise AssertionError("Speech response is not MP3 audio")
    decoded = subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-xerror",
            "-f",
            "mp3",
            "-i",
            "pipe:0",
            "-ar",
            "16000",
            "-ac",
            "1",
            "-f",
            "s16le",
            "pipe:1",
        ],
        input=data,
        capture_output=True,
        check=True,
        timeout=20,
    )
    return decoded.stdout


def multipart_audio(data, **fields):
    parts = [
        f'--{_BOUNDARY}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
        for name, value in fields.items()
    ]
    # The adapter must identify the container from its bytes. Filename and MIME
    # are deliberately uninformative, including for an actual WAV input.
    parts.extend(
        [
            f'--{_BOUNDARY}\r\nContent-Disposition: form-data; name="file"; filename="blob"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n".encode(),
            data,
            f"\r\n--{_BOUNDARY}--\r\n".encode(),
        ]
    )
    return b"".join(parts), f"multipart/form-data; boundary={_BOUNDARY}"


class MockUpstream(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address=("127.0.0.1", 0), *, speech_audio=b""):
        super().__init__(address, _Handler)
        self.speech_audio = speech_audio
        self.calls = []
        self.mode = "success"
        self.entered = threading.Event()
        self.release = threading.Event()


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args):
        pass

    def do_GET(self):
        self.server.calls.append((self.path, None))
        self.send_error(500)

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        speech = self.headers.get_content_type() == "application/json"
        if speech:
            message = json.loads(body)
        else:
            mime_headers = f"Content-Type: {self.headers['Content-Type']}\r\nMIME-Version: 1.0\r\n\r\n"
            message = BytesParser(policy=policy.default).parsebytes(mime_headers.encode() + body)
        self.server.calls.append((self.path, message))
        mode = self.server.mode
        self.server.entered.set()
        if mode == "block":
            self.server.release.wait(timeout=10)
        if mode == "timeout":
            time.sleep(2)

        if speech:
            status, content, content_type = 200, self.server.speech_audio, "audio/wav"
        else:
            status, content, content_type = (
                200,
                json.dumps({"text": TRANSCRIPT, "extra": True}).encode(),
                "application/json",
            )
        if mode == "redirect":
            status, content = 307, b""
        elif mode in ("oversized", "oversized_chunked", "oversized_close_delimited") and not speech:
            # Valid JSON that would succeed if the response limit were absent.
            content = json.dumps({"text": TRANSCRIPT, "padding": "x" * 4096}).encode()
        elif mode == "invalid":
            content = b"synthetic malformed speech WAV" if speech else b"not json"
        elif mode == "empty":
            content = b""
        elif mode == "failure":
            status, content = 500, b"synthetic private error"
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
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
                    chunk = content[offset : offset + 256]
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
    with (
        diagnostics.open("wb") if diagnostics is not None else nullcontext() as stderr,
        subprocess.Popen([binary], env=environment, stderr=stderr) as process,
    ):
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
        headers = [
            f"POST {route} HTTP/1.1",
            f"Host: {address[0]}:{address[1]}",
            "Expect: 100-continue",
            f"Content-Length: {len(payload)}",
        ]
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
        shim.write_text(
            f"#!{sys.executable}\n"
            + textwrap.dedent("""\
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
            """)
        )
        shim.chmod(0o700)
        yield (
            {
                "PATH": f"{path}{os.pathsep}{os.environ['PATH']}",
                "TEST_DECODER_PID": str(marker),
                "TEST_REAL_FFMPEG": shutil.which("ffmpeg"),
            },
            marker,
        )


def decoder_pid(marker):
    decoder = wait_until(
        lambda: json.loads(marker.read_text()) if marker.exists() else None,
        "FFmpeg child with seekable, sealed input to start",
    )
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
