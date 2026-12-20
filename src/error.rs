use axum::{
    Json,
    http::StatusCode,
    response::{IntoResponse, Response},
};
use serde::Serialize;

pub(crate) type Result<T> = std::result::Result<T, Error>;

pub(crate) struct Error {
    status: StatusCode,
    message: &'static str,
}

impl Error {
    pub(crate) const fn new(status: StatusCode, message: &'static str) -> Self {
        Self { status, message }
    }

    pub(crate) const fn bad_request(message: &'static str) -> Self {
        Self::new(StatusCode::BAD_REQUEST, message)
    }

    pub(crate) const fn body_too_large() -> Self {
        Self::new(StatusCode::PAYLOAD_TOO_LARGE, "Request body too large")
    }

    pub(crate) const fn invalid_audio() -> Self {
        Self::new(StatusCode::UNPROCESSABLE_ENTITY, "Cannot decode audio")
    }

    pub(crate) const fn timeout(message: &'static str) -> Self {
        Self::new(StatusCode::GATEWAY_TIMEOUT, message)
    }

    pub(crate) const fn upstream() -> Self {
        Self::new(StatusCode::BAD_GATEWAY, "Transcription upstream failed")
    }

    pub(crate) const fn speech_upstream() -> Self {
        Self::new(StatusCode::BAD_GATEWAY, "Speech upstream failed")
    }

    pub(crate) const fn internal() -> Self {
        Self::new(StatusCode::INTERNAL_SERVER_ERROR, "Audio processing failed")
    }
}

#[derive(Serialize)]
struct ErrorBody {
    error: &'static str,
}

impl IntoResponse for Error {
    fn into_response(self) -> Response {
        (
            self.status,
            Json(ErrorBody {
                error: self.message,
            }),
        )
            .into_response()
    }
}
