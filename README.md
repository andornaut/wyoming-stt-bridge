# Wyoming STT Bridge

A private speech-to-text HTTP adapter for SillyTavern and LibreChat, written in
Rust with Axum. It converts recorded audio to 16 kHz mono, signed 16-bit PCM WAV
and sends it to [Wyoming OpenAI Gateway](https://github.com/Archmonger/Wyoming-OpenAI-Gateway).

## API

| Method and path | Request | Response |
| --- | --- | --- |
| `POST /api/extra/transcribe` | JSON with base64 `audio_data` and optional `prompt` | `{"text":"..."}` |
| `POST /v1/audio/transcriptions` | Multipart `file`, `model=auto`, `response_format=json`, optional `language` | `{"text":"..."}` |
| `GET /health` | None | HTTP 200 while the bridge is running |

The JSON endpoint accepts requests regardless of the Content-Type header, as
required by SillyTavern's speech recognition extension. The audio file can be
WAV, WebM/Opus, Ogg/Opus or MP4/AAC, including fragmented, fast-start and
files with metadata at the end. The adapter supplies the bounded upload to
FFmpeg through a sealed anonymous memory-backed input descriptor on Linux and
forwards a finite PCM WAV file to the gateway. The additional input copy is
bounded by `MAX_BODY_BYTES` for each active transcription. The prompt is forwarded when present, but gateway v0.2.1
does not expose prompt-based transcription.

## Configuration

Set environment variables when starting the server. Defaults are suitable for a
private container network with Wyoming OpenAI Gateway v0.2.1.

| Environment variable | Default | Purpose |
| --- | --- | --- |
| `LISTEN_ADDR` | `0.0.0.0:8080` | HTTP listen address |
| `UPSTREAM_URL` | `http://wyoming-openai-gateway:8555/v1/audio/transcriptions` | Full gateway transcription URL |
| `MAX_BODY_BYTES` | `33554432` | Maximum incoming request size (32 MiB) |
| `MAX_AUDIO_SECONDS` | `300` | Maximum decoded audio duration |
| `MAX_CONCURRENT_REQUESTS` | `4` | Maximum active transcription requests |
| `REQUEST_TIMEOUT_SECONDS` | `120` | Total transcription request deadline |
| `FFMPEG_TIMEOUT_SECONDS` | `30` | Audio normalization deadline |
| `UPSTREAM_TIMEOUT_SECONDS` | `60` | Gateway request deadline |
| `MAX_UPSTREAM_RESPONSE_BYTES` | `1048576` | Maximum gateway response size (1 MiB) |

Oversized requests and audio that exceeds the duration limit are rejected.
The bridge disables upstream redirects and restricts FFmpeg to its inherited
input descriptor and output pipe. Uploads, decoding and upstream requests share
the request concurrency limit. Cancellation stops decoding and reaps the child
process. Deadlines bound processing when a disconnect has yet to be observed.
Keep the bridge on a private network.

## Diagnostics

Each transcription request produces a JSON event on standard error containing
its fixed route identifier, HTTP status, duration in milliseconds and outcome.
If the request future is cancelled, the status is `null`. Audio, transcripts, prompts,
language values, filenames, request headers and upstream response bodies are
excluded from diagnostics.

## Build and test

Build the nonroot container image from the checkout. The Dockerfiles pin their
base image manifests by digest:

```sh
docker build -t wyoming-stt-bridge:local .
```

The container runs the adapter on port 8080 with FFmpeg installed. Attach it to
the gateway's private network and set `UPSTREAM_URL` if the gateway differs from
the default. The image includes `curl` and a native health check of
`http://127.0.0.1:8080/health`. Override that check if you change the listen port.

Run the isolated stock checks with Docker:

```sh
make check
```

The integration suite uses synthetic recordings in the supported formats and a
mock gateway to verify the HTTP contract and the normalized WAV contents.
