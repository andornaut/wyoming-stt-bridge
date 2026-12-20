use std::{
    io::{self, Write},
    time::Instant,
};

use axum::{
    extract::Request,
    http::{Method, StatusCode},
};
use serde::Serialize;

use super::{OPENAI_PATH, SILLYTAVERN_PATH, SPEECH_PATH};

pub(super) struct Diagnostic {
    event: &'static str,
    route: &'static str,
    started: Instant,
    status: Option<StatusCode>,
}

impl Diagnostic {
    pub(super) fn for_request(request: &Request) -> Option<Self> {
        if request.method() != Method::POST {
            return None;
        }
        let (event, route) = match request.uri().path() {
            SILLYTAVERN_PATH => ("transcription", "sillytavern"),
            OPENAI_PATH => ("transcription", "openai"),
            SPEECH_PATH => ("synthesis", "openai_speech"),
            _ => return None,
        };
        Some(Self {
            event,
            route,
            started: Instant::now(),
            status: None,
        })
    }

    pub(super) fn complete(mut self, status: StatusCode) {
        self.status = Some(status);
    }
}

#[derive(Serialize)]
struct AudioEvent {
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
        let event = AudioEvent {
            event: self.event,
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
