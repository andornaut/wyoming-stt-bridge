use reqwest::{
    Client, RequestBuilder, Url,
    header::CONTENT_TYPE,
    multipart::{Form, Part},
    redirect::Policy,
};
use serde::{Deserialize, Serialize};

use crate::{
    config::Config,
    error::{Error, Result},
};

#[derive(Deserialize, Serialize)]
pub(crate) struct Transcript {
    text: String,
}

pub(crate) struct Upstream {
    client: Client,
    url: Url,
    speech_url: Url,
    max_response_bytes: usize,
    max_speech_audio_bytes: usize,
}

impl Upstream {
    pub(crate) fn new(config: &Config) -> anyhow::Result<Self> {
        let client = Client::builder()
            .redirect(Policy::none())
            .no_proxy()
            .timeout(config.upstream_timeout)
            .build()?;
        Ok(Self {
            client,
            url: config.upstream_url.clone(),
            speech_url: config.upstream_speech_url.clone(),
            max_response_bytes: config.max_upstream_response_bytes,
            max_speech_audio_bytes: config.max_speech_audio_bytes,
        })
    }

    pub(crate) async fn transcribe(
        &self,
        language: Option<String>,
        prompt: Option<String>,
        wav: Vec<u8>,
    ) -> Result<Transcript> {
        let file = Part::bytes(wav)
            .file_name("audio.wav")
            .mime_str("audio/wav")
            .map_err(|_| Error::internal())?;
        let mut form = Form::new()
            .part("file", file)
            .text("model", "auto")
            .text("response_format", "json");
        if let Some(language) = language.filter(|value| !value.is_empty()) {
            form = form.text("language", language);
        }
        if let Some(prompt) = prompt.filter(|value| !value.is_empty()) {
            form = form.text("prompt", prompt);
        }

        let request = self.client.post(self.url.clone()).multipart(form);
        let body =
            bounded_response(Operation::Transcription, self.max_response_bytes, request).await?;
        serde_json::from_slice(&body).map_err(|_| Error::upstream())
    }

    pub(crate) async fn synthesize(
        &self,
        model: &str,
        voice: &str,
        input: &str,
    ) -> Result<Vec<u8>> {
        #[derive(Serialize)]
        struct SpeechPayload<'a> {
            input: &'a str,
            model: &'a str,
            voice: &'a str,
            response_format: &'static str,
            stream: bool,
        }
        let body = serde_json::to_vec(&SpeechPayload {
            input,
            model,
            voice,
            response_format: "wav",
            stream: false,
        })
        .map_err(|_| Error::internal())?;
        let request = self
            .client
            .post(self.speech_url.clone())
            .header(CONTENT_TYPE, "application/json")
            .body(body);
        bounded_response(Operation::Speech, self.max_speech_audio_bytes, request).await
    }
}

#[derive(Clone, Copy)]
enum Operation {
    Transcription,
    Speech,
}

impl Operation {
    fn failure(self) -> Error {
        match self {
            Self::Transcription => Error::upstream(),
            Self::Speech => Error::speech_upstream(),
        }
    }

    fn request_error(self, error: &reqwest::Error) -> Error {
        if error.is_timeout() {
            Error::timeout(match self {
                Self::Transcription => "Transcription upstream timed out",
                Self::Speech => "Speech upstream timed out",
            })
        } else {
            self.failure()
        }
    }
}

async fn bounded_response(
    operation: Operation,
    max_bytes: usize,
    request: RequestBuilder,
) -> Result<Vec<u8>> {
    let mut response = request
        .send()
        .await
        .map_err(|error| operation.request_error(&error))?;
    if !response.status().is_success()
        || response
            .content_length()
            .is_some_and(|length| length > max_bytes as u64)
    {
        return Err(operation.failure());
    }
    let mut body = Vec::new();
    while let Some(chunk) = response
        .chunk()
        .await
        .map_err(|error| operation.request_error(&error))?
    {
        if chunk.len() > max_bytes - body.len() {
            return Err(operation.failure());
        }
        body.extend_from_slice(&chunk);
    }
    Ok(body)
}
