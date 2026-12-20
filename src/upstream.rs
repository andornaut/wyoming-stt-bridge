use reqwest::{
    Client, Url,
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
    max_response_bytes: usize,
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
            max_response_bytes: config.max_upstream_response_bytes,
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

        let mut response = self
            .client
            .post(self.url.clone())
            .multipart(form)
            .send()
            .await
            .map_err(|error| request_error(&error))?;
        if !response.status().is_success()
            || response
                .content_length()
                .is_some_and(|length| length > self.max_response_bytes as u64)
        {
            return Err(Error::upstream());
        }
        let mut body = Vec::new();
        while let Some(chunk) = response
            .chunk()
            .await
            .map_err(|error| request_error(&error))?
        {
            if chunk.len() > self.max_response_bytes - body.len() {
                return Err(Error::upstream());
            }
            body.extend_from_slice(&chunk);
        }
        serde_json::from_slice(&body).map_err(|_| Error::upstream())
    }
}

fn request_error(error: &reqwest::Error) -> Error {
    if error.is_timeout() {
        Error::timeout("Transcription upstream timed out")
    } else {
        Error::upstream()
    }
}
