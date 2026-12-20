use std::{
    error::Error as _,
    io::{self, Write},
    sync::Arc,
    time::Instant,
};

use axum::{
    Json, Router,
    body::{Body, Bytes, to_bytes},
    extract::{
        DefaultBodyLimit, Multipart, Request, State, multipart::MultipartRejection,
        rejection::BytesRejection,
    },
    http::{Method, StatusCode, header::CONTENT_LENGTH},
    middleware::{self, Next},
    response::{IntoResponse, Response},
    routing::{get, post},
};
use base64::{Engine as _, engine::general_purpose::STANDARD};
use http_body_util::LengthLimitError;
use serde::{Deserialize, Serialize};
use tokio::{sync::Semaphore, time::timeout};

use crate::{
    audio,
    config::Config,
    error::{Error, Result},
    upstream::{Transcript, Upstream},
};

const SILLYTAVERN_PATH: &str = "/api/extra/transcribe";
const OPENAI_PATH: &str = "/v1/audio/transcriptions";

struct App {
    config: Config,
    upstream: Upstream,
    permits: Semaphore,
}

pub(crate) fn router(config: Config) -> anyhow::Result<Router> {
    let upstream = Upstream::new(&config)?;
    let permits = Semaphore::new(config.max_concurrent_requests);
    let max_body_bytes = config.max_body_bytes;
    let state = Arc::new(App {
        config,
        upstream,
        permits,
    });
    let transcription_routes = Router::new()
        .route(SILLYTAVERN_PATH, post(sillytavern))
        .route(OPENAI_PATH, post(openai))
        .layer(DefaultBodyLimit::max(max_body_bytes))
        .layer(middleware::from_fn_with_state(state.clone(), bound_request));

    Ok(Router::new()
        .route("/health", get(|| async { StatusCode::OK }))
        .merge(transcription_routes)
        .with_state(state))
}

async fn bound_request(State(app): State<Arc<App>>, request: Request, next: Next) -> Response {
    let mut diagnostic = Diagnostic::for_request(&request);
    let response = process_request(&app, request, next).await.into_response();
    if let Some(diagnostic) = &mut diagnostic {
        diagnostic.status = Some(response.status());
    }
    response
}

async fn process_request(app: &App, request: Request, next: Next) -> Result<Response> {
    // Acquire before extracting the body to limit uploads, FFmpeg processes, and upstream calls together.
    let _permit = app.permits.try_acquire().map_err(|_| {
        Error::new(
            StatusCode::SERVICE_UNAVAILABLE,
            "Transcription capacity reached",
        )
    })?;
    if request
        .headers()
        .get(CONTENT_LENGTH)
        .and_then(|value| value.to_str().ok())
        .and_then(|value| value.parse::<u64>().ok())
        .is_some_and(|length| length > app.config.max_body_bytes as u64)
    {
        return Err(Error::body_too_large());
    }

    // Consume the full body within the limit, including any multipart epilogue.
    timeout(app.config.request_timeout, async {
        let (parts, body) = request.into_parts();
        let body = to_bytes(body, app.config.max_body_bytes)
            .await
            .map_err(|error| {
                if error
                    .source()
                    .is_some_and(<dyn std::error::Error>::is::<LengthLimitError>)
                {
                    Error::body_too_large()
                } else {
                    Error::bad_request("Invalid request body")
                }
            })?;
        Ok(next.run(Request::from_parts(parts, Body::from(body))).await)
    })
    .await
    .map_err(|_| Error::timeout("Request timed out"))?
}

struct Diagnostic {
    route: &'static str,
    started: Instant,
    status: Option<StatusCode>,
}

impl Diagnostic {
    fn for_request(request: &Request) -> Option<Self> {
        if request.method() != Method::POST {
            return None;
        }
        let route = match request.uri().path() {
            SILLYTAVERN_PATH => "sillytavern",
            OPENAI_PATH => "openai",
            _ => return None,
        };
        Some(Self {
            route,
            started: Instant::now(),
            status: None,
        })
    }
}

#[derive(Serialize)]
struct TranscriptionEvent {
    event: &'static str,
    route: &'static str,
    status: Option<u16>,
    duration_ms: u128,
    outcome: &'static str,
}

impl Drop for Diagnostic {
    fn drop(&mut self) {
        // A dropped request future has no response status. Log it as cancelled.
        let outcome = match self.status {
            Some(status) if status.is_success() => "success",
            Some(StatusCode::BAD_REQUEST) => "bad_request",
            Some(StatusCode::PAYLOAD_TOO_LARGE) => "limit_exceeded",
            Some(StatusCode::UNPROCESSABLE_ENTITY) => "invalid_audio",
            Some(StatusCode::SERVICE_UNAVAILABLE) => "overload",
            Some(StatusCode::GATEWAY_TIMEOUT) => "timeout",
            Some(StatusCode::BAD_GATEWAY) => "upstream_error",
            Some(StatusCode::INTERNAL_SERVER_ERROR) => "internal_error",
            Some(_) => "http_error",
            None => "cancelled",
        };
        let event = TranscriptionEvent {
            event: "transcription",
            route: self.route,
            status: self.status.as_ref().map(StatusCode::as_u16),
            duration_ms: self.started.elapsed().as_millis(),
            outcome,
        };
        let mut stderr = io::stderr().lock();
        if serde_json::to_writer(&mut stderr, &event).is_ok() {
            let _ = stderr.write_all(b"\n");
        }
    }
}

#[derive(Deserialize)]
struct SillyTavernRequest {
    audio_data: String,
    prompt: Option<String>,
}

async fn sillytavern(
    State(app): State<Arc<App>>,
    body: std::result::Result<Bytes, BytesRejection>,
) -> Result<Json<Transcript>> {
    // This client can send a JSON document without application/json.
    let body = body.map_err(|error| body_error(error.status()))?;
    let request: SillyTavernRequest = serde_json::from_slice(&body)
        .map_err(|_| Error::bad_request("Invalid transcription JSON"))?;
    let audio = STANDARD
        .decode(request.audio_data)
        .map_err(|_| Error::bad_request("Invalid base64 audio data"))?;
    transcribe(&app, &audio, None, request.prompt).await
}

#[derive(Default)]
struct OpenAiRequest {
    audio: Option<Bytes>,
    language: Option<String>,
    model: Option<String>,
    response_format: Option<String>,
    prompt: Option<String>,
}

async fn openai(
    State(app): State<Arc<App>>,
    multipart: std::result::Result<Multipart, MultipartRejection>,
) -> Result<Json<Transcript>> {
    let mut multipart = multipart.map_err(|error| body_error(error.status()))?;
    let mut request = OpenAiRequest::default();
    while let Some(field) = multipart
        .next_field()
        .await
        .map_err(|error| body_error(error.status()))?
    {
        let target = match field.name() {
            Some("file") => {
                if request.audio.is_some() {
                    return Err(Error::bad_request("Duplicate transcription field"));
                }
                request.audio = Some(
                    field
                        .bytes()
                        .await
                        .map_err(|error| body_error(error.status()))?,
                );
                continue;
            }
            Some("model") => &mut request.model,
            Some("language") => &mut request.language,
            Some("response_format") => &mut request.response_format,
            Some("prompt") => &mut request.prompt,
            _ => continue,
        };
        if target.is_some() {
            return Err(Error::bad_request("Duplicate transcription field"));
        }
        *target = Some(
            field
                .text()
                .await
                .map_err(|error| body_error(error.status()))?,
        );
    }
    if request
        .model
        .as_deref()
        .is_some_and(|model| model != "auto")
    {
        return Err(Error::bad_request("Model must be auto"));
    }
    if request
        .response_format
        .as_deref()
        .is_some_and(|format| format != "json")
    {
        return Err(Error::bad_request("Response format must be json"));
    }
    let audio = request
        .audio
        .ok_or_else(|| Error::bad_request("Missing audio file"))?;
    transcribe(&app, &audio, request.language, request.prompt).await
}

fn body_error(status: StatusCode) -> Error {
    if status == StatusCode::PAYLOAD_TOO_LARGE {
        Error::body_too_large()
    } else {
        Error::bad_request("Invalid request body")
    }
}

async fn transcribe(
    app: &App,
    audio: &[u8],
    language: Option<String>,
    prompt: Option<String>,
) -> Result<Json<Transcript>> {
    let wav = audio::normalize(audio, app.config.max_pcm_bytes, app.config.ffmpeg_timeout).await?;
    let transcript = app.upstream.transcribe(wav, language, prompt).await?;
    Ok(Json(transcript))
}
