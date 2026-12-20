use axum::{
    body::Bytes,
    extract::{Multipart, multipart::MultipartRejection, rejection::BytesRejection},
    http::StatusCode,
};
use base64::{Engine as _, engine::general_purpose::STANDARD};
use serde::Deserialize;

use crate::error::{Error, Result};

pub(super) struct TranscriptionRequest {
    pub(super) audio: Bytes,
    pub(super) language: Option<String>,
    pub(super) prompt: Option<String>,
}

#[derive(Deserialize)]
struct SillyTavernRequest {
    audio_data: String,
    prompt: Option<String>,
}

pub(super) fn parse_sillytavern(
    body: std::result::Result<Bytes, BytesRejection>,
) -> Result<TranscriptionRequest> {
    // This client can send a JSON document without application/json.
    let body = body.map_err(|error| body_error(error.status()))?;
    let request: SillyTavernRequest = serde_json::from_slice(&body)
        .map_err(|_| Error::bad_request("Invalid transcription JSON"))?;
    drop(body);
    let audio = STANDARD
        .decode(request.audio_data)
        .map_err(|_| Error::bad_request("Invalid base64 audio data"))?;
    Ok(TranscriptionRequest {
        audio: Bytes::from(audio),
        language: None,
        prompt: request.prompt,
    })
}

#[derive(Default)]
struct OpenAiRequest {
    audio: Option<Bytes>,
    language: Option<String>,
    model: Option<String>,
    response_format: Option<String>,
    prompt: Option<String>,
}

pub(super) async fn parse_openai(
    multipart: std::result::Result<Multipart, MultipartRejection>,
) -> Result<TranscriptionRequest> {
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
    Ok(TranscriptionRequest {
        audio,
        language: request.language,
        prompt: request.prompt,
    })
}

#[derive(Deserialize)]
pub(super) struct SpeechRequest {
    pub(super) input: String,
    pub(super) model: String,
    pub(super) voice: String,
    response_format: Option<String>,
}

pub(super) fn parse_speech(
    max_input_bytes: usize,
    body: std::result::Result<Bytes, BytesRejection>,
) -> Result<SpeechRequest> {
    let body = body.map_err(|error| body_error(error.status()))?;
    let request: SpeechRequest =
        serde_json::from_slice(&body).map_err(|_| Error::bad_request("Invalid speech JSON"))?;
    if request.input.len() > max_input_bytes {
        return Err(Error::new(
            StatusCode::PAYLOAD_TOO_LARGE,
            "Speech input too large",
        ));
    }
    if request.input.trim().is_empty()
        || request.model.trim().is_empty()
        || request.voice.trim().is_empty()
    {
        return Err(Error::bad_request(
            "Input, model and voice must be nonempty",
        ));
    }
    if request
        .response_format
        .as_deref()
        .is_some_and(|format| format != "mp3")
    {
        return Err(Error::bad_request("Response format must be mp3"));
    }
    Ok(request)
}

fn body_error(status: StatusCode) -> Error {
    if status == StatusCode::PAYLOAD_TOO_LARGE {
        Error::body_too_large()
    } else {
        Error::bad_request("Invalid request body")
    }
}
