"""Check the shipped image against a mock gateway on an isolated network."""

import io
import json
import struct
import threading
import wave

from support import OPENAI, TRANSCRIPT, MockUpstream, audio_fixtures, multipart_audio, request, wait_until


def healthy():
    try:
        return request(("bridge", 8080), "/health")[0] == 200
    except OSError:
        return False


def main():
    _, _, tail_moov = audio_fixtures()
    with MockUpstream(("0.0.0.0", 8765)) as upstream:
        thread = threading.Thread(target=upstream.serve_forever, daemon=True)
        thread.start()
        try:
            wait_until(healthy, "production image HTTP health", seconds=15)
            body, content_type = multipart_audio(tail_moov, model="auto", language="fr")
            status, response = request(("bridge", 8080), OPENAI, body, content_type)
            assert status == 200 and json.loads(response) == {"text": TRANSCRIPT}
            assert len(upstream.calls) == 1
            path, message = upstream.calls[0]
            assert path == OPENAI and message.is_multipart()
            parts = {part.get_param("name", header="Content-Disposition"): part for part in message.iter_parts()}
            assert parts["language"].get_payload(decode=True) == b"fr"
            assert parts["model"].get_payload(decode=True) == b"auto"
            assert parts["response_format"].get_payload(decode=True) == b"json"
            data = parts["file"].get_payload(decode=True)
            assert struct.unpack_from("<I", data, 4)[0] == len(data) - 8
            assert struct.unpack_from("<I", data, 40)[0] == len(data) - 44
            with wave.open(io.BytesIO(data)) as stream:
                assert stream.getparams()[:3] == (1, 2, 16000)
                assert 127500 < stream.getnframes() < 129000
        finally:
            upstream.shutdown()
            thread.join()
    print("Production image passed HTTP health and seekable MP4 transcription")


if __name__ == "__main__":
    main()
