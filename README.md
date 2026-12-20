# Wyoming STT Bridge

A speech-to-text HTTP adapter for SillyTavern and LibreChat, written in
Rust with Axum. It converts recordings to finite 16 kHz mono, signed 16-bit PCM
WAV and forwards them to [Wyoming OpenAI Gateway](https://github.com/Archmonger/Wyoming-OpenAI-Gateway).

## Installation

Release images use version tags and `latest` in GitHub Container Registry.

```sh
docker pull ghcr.io/andornaut/wyoming-stt-bridge:latest
```

Versioned images are published only after tests pass. Use a version tag such as
`v0.1.0` for a specific release. `latest` tracks the most recent verified
release. Pin the image by digest for controlled deployment.

## Building

Build the nonroot container image. The Dockerfiles pin their base image manifests
by digest.

```sh
docker build -t wyoming-stt-bridge:local .
```

## Usage

The container includes FFmpeg and listens on port 8080 by default. Attach it to
the gateway's private network and set `UPSTREAM_URL` if the gateway differs from
the default. The image includes `curl` and a native health check of
`http://127.0.0.1:8080/health`. Override the check if you change the listen port.

### API

| Method and path | Request | Response |
| --- | --- | --- |
| `POST /api/extra/transcribe` | JSON with base64 `audio_data` and optional `prompt` | `{"text":"..."}` |
| `POST /v1/audio/transcriptions` | Multipart `file`, `model=auto`, `response_format=json`, optional `language` | `{"text":"..."}` |
| `GET /health` | None | HTTP 200 while the bridge is running |

The JSON endpoint accepts requests regardless of the Content-Type header, as
required by SillyTavern's speech recognition extension. Supported audio formats
are WAV, WebM/Opus, Ogg/Opus and MP4/AAC (fragmented, fast-start or metadata at the
end). The bridge forwards supplied prompts. Wyoming OpenAI Gateway v0.2.1
provides no prompt-based transcription.

## Configuration

Set environment variables when starting the server. The defaults suit a private
container network with Wyoming OpenAI Gateway v0.2.1.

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

## Details and limitations

The request concurrency limit covers uploads, decoding and upstream requests.
Oversized requests and audio exceeding the duration limit return HTTP 413.
Cancellation stops decoding and reaps the child process. Deadlines bound
processing when a disconnect has yet to be observed.

FFmpeg receives a sealed anonymous memory-backed input descriptor on Linux and
writes PCM to an output pipe. The additional input copy is bounded by
`MAX_BODY_BYTES` per active transcription. The bridge disables upstream redirects
and restricts FFmpeg to its inherited input descriptor and output pipe. Keep the
bridge on a private network.

### Diagnostics

Each transcription request produces a JSON event on standard error with its fixed
route identifier, HTTP status, duration in milliseconds and outcome. If the
request future is cancelled, the status is `null`. Diagnostics exclude audio,
transcripts, prompts, language values, filenames, request headers and upstream
response bodies.

## Developing

Run the isolated stock checks with Docker.

```sh
make check
```

The integration suite uses synthetic recordings and a mock gateway to verify the
HTTP contract and normalized WAV contents.

## License

[MIT](LICENSE)
