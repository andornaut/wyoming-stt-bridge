# Wyoming STT Bridge

An HTTP speech adapter for SillyTavern and LibreChat, written in Rust with Axum.
It converts recordings to finite 16 kHz mono, signed 16-bit PCM WAV for
transcription by [Wyoming OpenAI Gateway](https://github.com/Archmonger/Wyoming-OpenAI-Gateway).
For LibreChat speech synthesis, it converts gateway WAV audio to MP3.

## Installation

Release images use version tags and `latest` in GitHub Container Registry.

```sh
docker pull ghcr.io/andornaut/wyoming-stt-bridge:latest
```

Versioned images are published only after tests pass. Use a version tag such as
`v0.2.0` for a specific release. `latest` tracks the most recent verified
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
| `POST /v1/audio/speech` | JSON `input`, `model`, `voice`, optional `response_format=mp3` | MP3 (`audio/mpeg`) |
| `GET /health` | None | HTTP 200 while the bridge is running |

The JSON endpoint accepts requests regardless of the Content-Type header, as
required by SillyTavern's speech recognition extension. Supported audio formats
are WAV, WebM/Opus, Ogg/Opus and MP4/AAC (fragmented, fast-start or metadata at the
end). The bridge forwards supplied prompts. Wyoming OpenAI Gateway v0.2.1
provides no prompt-based transcription.

For speech synthesis, use a voice ID from the gateway's `/v1/voices` endpoint.
The bridge forwards the input, model and voice, requests WAV and returns MP3.

## Configuration

Set environment variables when starting the server. The defaults suit a private
container network with Wyoming OpenAI Gateway v0.2.1.

| Environment variable | Default | Purpose |
| --- | --- | --- |
| `LISTEN_ADDR` | `0.0.0.0:8080` | HTTP listen address |
| `UPSTREAM_URL` | `http://wyoming-openai-gateway:8555/v1/audio/transcriptions` | Full gateway transcription URL |
| `UPSTREAM_SPEECH_URL` | Sibling `speech` path of `UPSTREAM_URL` | Optional gateway speech URL override |
| `MAX_BODY_BYTES` | `33554432` | Maximum incoming request size (32 MiB) |
| `MAX_AUDIO_SECONDS` | `300` | Maximum decoded transcription audio duration |
| `MAX_SPEECH_INPUT_BYTES` | `81920` | Maximum UTF-8 speech input size |
| `MAX_SPEECH_AUDIO_BYTES` | `33554432` | Maximum gateway WAV and encoded MP3 size (32 MiB) |
| `MAX_CONCURRENT_REQUESTS` | `4` | Maximum active audio requests |
| `REQUEST_TIMEOUT_SECONDS` | `120` | Total audio request deadline |
| `FFMPEG_TIMEOUT_SECONDS` | `30` | Audio conversion deadline |
| `UPSTREAM_TIMEOUT_SECONDS` | `60` | Gateway request deadline |
| `MAX_UPSTREAM_RESPONSE_BYTES` | `1048576` | Maximum transcription response size (1 MiB) |

## Details and limitations

The request concurrency limit covers transcription, synthesis and audio
conversion. Oversized requests and transcription audio exceeding the duration
limit return HTTP 413. Cancellation stops conversion and reaps the child
process. Deadlines bound processing when a disconnect has yet to be observed.

FFmpeg receives a sealed anonymous memory-backed input descriptor on Linux and
writes audio to an output pipe. The additional input copy is bounded by
`MAX_BODY_BYTES` for transcription or `MAX_SPEECH_AUDIO_BYTES` for synthesis.
The bridge disables upstream redirects and restricts FFmpeg to its inherited
input descriptor and output pipe. Keep the
bridge on a private network.

### Diagnostics

Each audio request produces a `transcription` or `synthesis` JSON event on
standard error with its fixed route identifier, HTTP status, duration in
milliseconds and outcome. If the request future is cancelled, the status is
`null`. Diagnostics exclude audio, transcripts, input text, prompts, language and
voice values, filenames, request headers and upstream response bodies.

## Developing

Run the isolated stock checks with Docker.

```sh
make check
```

The integration suite uses synthetic recordings and a mock gateway to verify the
HTTP contracts, normalized WAV contents and MP3 speech output.

## License

[MIT](LICENSE)
