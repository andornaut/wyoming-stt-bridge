"""Exercise the release binary and actual FFmpeg formats against a local HTTP mock."""

import base64
from concurrent.futures import ThreadPoolExecutor
import io
import json
from pathlib import Path
import struct
import sys
import tempfile
import threading
import unittest
import wave

from support import (
    OPENAI,
    SILLY_TAVERN,
    TRANSCRIPT,
    MockUpstream,
    abort_connection,
    audio_fixtures,
    bridge,
    child_reaped,
    decoder_pid,
    json_audio,
    multipart_audio,
    raw_upload,
    read_response,
    request,
    stall_first_decoder,
    wait_until,
)


class Integration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.formats, cls.long_audio, cls.tail_moov_audio = audio_fixtures()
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
