# Wyoming STT Bridge

[![Test](https://github.com/andornaut/wyoming-stt-bridge/actions/workflows/test.yml/badge.svg?branch=main&event=push)](https://github.com/andornaut/wyoming-stt-bridge/actions/workflows/test.yml)
[![Release](https://github.com/andornaut/wyoming-stt-bridge/actions/workflows/release.yml/badge.svg)](https://github.com/andornaut/wyoming-stt-bridge/actions/workflows/release.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

An HTTP speech adapter for SillyTavern and LibreChat, written in Rust with Axum.

It converts recordings to finite 16 kHz mono, signed 16-bit PCM WAV for
transcription by [Wyoming OpenAI Gateway](https://github.com/Archmonger/Wyoming-OpenAI-Gateway).
For LibreChat speech synthesis, it converts gateway WAV audio to MP3.

## Installation

Release images use version tags and `latest` in
[GitHub Container Registry](https://github.com/andornaut/wyoming-stt-bridge/pkgs/container/wyoming-stt-bridge),
for `linux/amd64` only.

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

Attach the container to the gateway's private network, and set `UPSTREAM_URL` if
the gateway differs from the default:

```sh
docker run --rm \
  --name wyoming-stt-bridge \
  --network GATEWAY_NETWORK \
  --env UPSTREAM_URL=http://wyoming-openai-gateway:8555/v1/audio/transcriptions \
  ghcr.io/andornaut/wyoming-stt-bridge:latest
```

The container includes FFmpeg and listens on port 8080 by default. The image
includes `curl` and a native health check of `http://127.0.0.1:8080/health`.
Override the check if you change the listen port.

### API

| Method and path                 | Request                                                                                  | Response                             |
| ------------------------------- | ---------------------------------------------------------------------------------------- | ------------------------------------ |
| `POST /api/extra/transcribe`    | JSON with base64 `audio_data` and optional `prompt`                                      | `{"text":"..."}`                     |
| `POST /v1/audio/transcriptions` | Multipart `file`, optional `model=auto`, `response_format=json`, `language` and `prompt` | `{"text":"..."}`                     |
| `POST /v1/audio/speech`         | JSON `input`, `model`, `voice`, optional `response_format=mp3`                           | MP3 (`audio/mpeg`)                   |
| `GET /health`                   | None                                                                                     | HTTP 200 while the bridge is running |

The JSON endpoint accepts requests regardless of the Content-Type header, as
required by SillyTavern's KoboldCpp speech recognition. Supported audio formats
are WAV, WebM/Opus, Ogg/Opus and MP4/AAC (fragmented, fast-start or metadata at the
end). The bridge forwards supplied prompts, but Wyoming OpenAI Gateway v0.2.1
ignores them.

For speech synthesis, use a voice ID from the gateway's `/v1/voices` endpoint.
The bridge forwards the input, model and voice, requests WAV and returns MP3.

Failed audio requests return `{"error":"..."}`. The outcome is the value logged
in [diagnostics](#diagnostics).

| Status | Outcome          | Cause                                                                                            |
| ------ | ---------------- | ------------------------------------------------------------------------------------------------ |
| 400    | `bad_request`    | Malformed request or unsupported field value                                                     |
| 413    | `limit_exceeded` | Request, speech input or transcription audio duration over its limit                             |
| 422    | `invalid_audio`  | Audio that FFmpeg cannot decode                                                                  |
| 500    | `internal_error` | Internal audio processing failure                                                                |
| 502    | `upstream_error` | Gateway failure, gateway response or MP3 over its limit, or gateway audio that cannot be encoded |
| 503    | `overload`       | `MAX_CONCURRENT_REQUESTS` reached                                                                |
| 504    | `timeout`        | Request, conversion or gateway deadline exceeded                                                 |

## Configuration

Set environment variables when starting the server. The defaults suit a private
container network with Wyoming OpenAI Gateway v0.2.1.

| Environment variable          | Default                                                      | Purpose                                           |
| ----------------------------- | ------------------------------------------------------------ | ------------------------------------------------- |
| `LISTEN_ADDR`                 | `0.0.0.0:8080`                                               | HTTP listen address                               |
| `UPSTREAM_URL`                | `http://wyoming-openai-gateway:8555/v1/audio/transcriptions` | Full gateway transcription URL                    |
| `UPSTREAM_SPEECH_URL`         | Sibling `speech` path of `UPSTREAM_URL`                      | Optional gateway speech URL override              |
| `MAX_BODY_BYTES`              | `33554432`                                                   | Maximum incoming request size (32 MiB)            |
| `MAX_AUDIO_SECONDS`           | `300`                                                        | Maximum decoded transcription audio duration      |
| `MAX_SPEECH_INPUT_BYTES`      | `81920`                                                      | Maximum UTF-8 speech input size                   |
| `MAX_SPEECH_AUDIO_BYTES`      | `33554432`                                                   | Maximum gateway WAV and encoded MP3 size (32 MiB) |
| `MAX_CONCURRENT_REQUESTS`     | `4`                                                          | Maximum active audio requests                     |
| `REQUEST_TIMEOUT_SECONDS`     | `120`                                                        | Total audio request deadline                      |
| `FFMPEG_TIMEOUT_SECONDS`      | `30`                                                         | Audio conversion deadline                         |
| `UPSTREAM_TIMEOUT_SECONDS`    | `60`                                                         | Gateway request deadline                          |
| `MAX_UPSTREAM_RESPONSE_BYTES` | `1048576`                                                    | Maximum transcription response size (1 MiB)       |

The bridge exits at startup if a value is invalid. Limits and deadlines must be
positive integers. Gateway URLs must use `http` or `https`, without credentials
or a fragment.

## Details and limitations

The request concurrency limit covers transcription, synthesis and audio
conversion. Requests over the limit are rejected, not queued. Cancellation stops
conversion and reaps the child process. Deadlines bound processing when a
disconnect has yet to be observed.

FFmpeg receives a sealed anonymous memory-backed input descriptor on Linux and
writes audio to an output pipe. The additional input copy is bounded by
`MAX_BODY_BYTES` for transcription or `MAX_SPEECH_AUDIO_BYTES` for synthesis.
The bridge disables upstream redirects and restricts FFmpeg to its inherited
input descriptor and output pipe.

Keep the bridge on a private network. It provides no authentication or TLS.

### Diagnostics

Each audio request produces a `transcription` or `synthesis` JSON event on
standard error with its fixed route identifier, HTTP status, duration in
milliseconds and outcome:

<!-- prettier-ignore -->
```json
{"event":"transcription","route":"sillytavern","status":200,"duration_ms":850,"outcome":"success"}
```

The route is `sillytavern`, `openai` or `openai_speech`. If the request is
cancelled, the status is `null` and the outcome is `cancelled`. Diagnostics
exclude audio, transcripts, input text, prompts, language and voice values,
filenames, request headers and upstream response bodies.

## Developing

See [Cargo.toml](Cargo.toml) for dependencies and the minimum Rust version.

### Running the tests

`make check` requires Docker. It runs formatting (rustfmt, Ruff and Prettier), lint, dependency and Markdown
checks, tests and a release build in an isolated container:

```sh
make check
```

The integration suite uses synthetic recordings and a mock gateway to verify the
HTTP contracts, normalized WAV contents and MP3 speech output.

| Environment variable    | Default                                      | Purpose                 |
| ----------------------- | -------------------------------------------- | ----------------------- |
| `RUST_IMAGE`            | Image pinned in `tests/container/Dockerfile` | Rust base image         |
| `CHECK_MEMORY`          | `4g`                                         | Container memory limit  |
| `CHECK_SCRATCH_SIZE`    | `4g`                                         | Scratch filesystem size |
| `CHECK_TIMEOUT_SECONDS` | `900`                                        | Check deadline          |

### Releasing

Set `version` in [Cargo.toml](Cargo.toml) and update `Cargo.lock`, then push a
matching `v`-prefixed tag for a commit on `main`. The
[release workflow](.github/workflows/release.yml) fails if the tag does not match.
It tests and publishes the image, then creates the GitHub release.

```sh
git tag -a v1.0.0 -m "Release v1.0.0"
git push origin v1.0.0
```
