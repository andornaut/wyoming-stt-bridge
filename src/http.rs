mod diagnostics;
mod request;

use std::{error::Error as _, sync::Arc};

use axum::{
    Json, Router,
    body::{Body, Bytes, to_bytes},
    extract::{
        DefaultBodyLimit, Multipart, Request, State, multipart::MultipartRejection,
        rejection::BytesRejection,
    },
    http::{
        StatusCode,
        header::{CONTENT_LENGTH, CONTENT_TYPE},
    },
    middleware::{self, Next},
    response::{IntoResponse, Response},
    routing::{get, post},
};
use http_body_util::LengthLimitError;
use tokio::{sync::Semaphore, time::timeout};

use crate::{
    audio,
    config::Config,
    error::{Error, Result},
    upstream::{Transcript, Upstream},
};

use self::{diagnostics::Diagnostic, request::TranscriptionRequest};

const SILLYTAVERN_PATH: &str = "/api/extra/transcribe";
const OPENAI_PATH: &str = "/v1/audio/transcriptions";
const SPEECH_PATH: &str = "/v1/audio/speech";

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
    let audio_routes = Router::new()
        .route(SILLYTAVERN_PATH, post(sillytavern))
        .route(OPENAI_PATH, post(openai))
        .route(SPEECH_PATH, post(speech))
        .layer(DefaultBodyLimit::max(max_body_bytes))
        .layer(middleware::from_fn_with_state(state.clone(), bound_request));

    Ok(Router::new()
        .route("/health", get(|| async { StatusCode::OK }))
        .merge(audio_routes)
        .with_state(state))
}

async fn bound_request(State(app): State<Arc<App>>, request: Request, next: Next) -> Response {
    let diagnostic = Diagnostic::for_request(&request);
    let response = process_request(&app, request, next).await.into_response();
    if let Some(diagnostic) = diagnostic {
        diagnostic.complete(response.status());
    }
    response
}

async fn process_request(app: &App, request: Request, next: Next) -> Result<Response> {
    // Acquire before extracting the body to limit uploads, FFmpeg processes, and upstream calls together.
    let is_speech = request.uri().path() == SPEECH_PATH;
    let _permit = app.permits.try_acquire().map_err(|_| {
        Error::new(
            StatusCode::SERVICE_UNAVAILABLE,
            if is_speech {
                "Speech capacity reached"
            } else {
                "Transcription capacity reached"
            },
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

async fn sillytavern(
    State(app): State<Arc<App>>,
    body: std::result::Result<Bytes, BytesRejection>,
) -> Result<Json<Transcript>> {
    let request = request::parse_sillytavern(body)?;
    transcribe(&app, request).await
}

async fn openai(
    State(app): State<Arc<App>>,
    multipart: std::result::Result<Multipart, MultipartRejection>,
) -> Result<Json<Transcript>> {
    let request = request::parse_openai(multipart).await?;
    transcribe(&app, request).await
}

async fn transcribe(app: &App, request: TranscriptionRequest) -> Result<Json<Transcript>> {
    let TranscriptionRequest {
        audio,
        language,
        prompt,
    } = request;
    let wav = audio::normalize(app.config.max_pcm_bytes, app.config.ffmpeg_timeout, &audio).await?;
    drop(audio);
    let transcript = app.upstream.transcribe(language, prompt, wav).await?;
    Ok(Json(transcript))
}

async fn speech(
    State(app): State<Arc<App>>,
    body: std::result::Result<Bytes, BytesRejection>,
) -> Result<Response> {
    let speech = request::parse_speech(app.config.max_speech_input_bytes, body)?;
    let wav = app
        .upstream
        .synthesize(&speech.model, &speech.voice, &speech.input)
        .await?;
    drop(speech);
    let mp3 = audio::encode_mp3(
        app.config.max_speech_audio_bytes,
        app.config.ffmpeg_timeout,
        &wav,
    )
    .await?;
    Ok(([(CONTENT_TYPE, "audio/mpeg")], mp3).into_response())
}
