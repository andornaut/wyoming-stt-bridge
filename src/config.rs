use std::{env, fmt::Display, net::SocketAddr, str::FromStr, time::Duration};

use anyhow::{Context, Result, ensure};
use reqwest::Url;
use tokio::sync::Semaphore;

use crate::audio::{MAX_PCM_BYTES, PCM_BYTES_PER_SECOND};

pub(crate) struct Config {
    pub(crate) listen_addr: SocketAddr,
    pub(crate) upstream_url: Url,
    pub(crate) upstream_speech_url: Url,
    pub(crate) max_body_bytes: usize,
    pub(crate) max_pcm_bytes: usize,
    pub(crate) max_concurrent_requests: usize,
    pub(crate) request_timeout: Duration,
    pub(crate) ffmpeg_timeout: Duration,
    pub(crate) upstream_timeout: Duration,
    pub(crate) max_upstream_response_bytes: usize,
    pub(crate) max_speech_input_bytes: usize,
    pub(crate) max_speech_audio_bytes: usize,
}

impl Config {
    pub(crate) fn load() -> Result<Self> {
        let upstream_url: Url = setting(
            "UPSTREAM_URL",
            "http://wyoming-openai-gateway:8555/v1/audio/transcriptions",
        )?;
        validate_upstream_url("UPSTREAM_URL", &upstream_url)?;
        let default_speech_url = upstream_url
            .join("speech")
            .context("Invalid UPSTREAM_SPEECH_URL")?;
        let upstream_speech_url: Url = setting("UPSTREAM_SPEECH_URL", default_speech_url)?;
        validate_upstream_url("UPSTREAM_SPEECH_URL", &upstream_speech_url)?;

        let max_audio_seconds = positive("MAX_AUDIO_SECONDS", 300)?;
        let max_pcm_bytes = max_audio_seconds
            .checked_mul(PCM_BYTES_PER_SECOND)
            .filter(|bytes| *bytes <= MAX_PCM_BYTES)
            .context("MAX_AUDIO_SECONDS exceeds the WAV format limit")?;
        let max_concurrent_requests = positive("MAX_CONCURRENT_REQUESTS", 4)?;
        ensure!(
            max_concurrent_requests <= Semaphore::MAX_PERMITS,
            "MAX_CONCURRENT_REQUESTS exceeds the semaphore limit"
        );

        Ok(Self {
            listen_addr: setting("LISTEN_ADDR", "0.0.0.0:8080")?,
            upstream_url,
            upstream_speech_url,
            max_body_bytes: positive("MAX_BODY_BYTES", 32 * 1024 * 1024)?,
            max_pcm_bytes,
            max_concurrent_requests,
            request_timeout: seconds("REQUEST_TIMEOUT_SECONDS", 120)?,
            ffmpeg_timeout: seconds("FFMPEG_TIMEOUT_SECONDS", 30)?,
            upstream_timeout: seconds("UPSTREAM_TIMEOUT_SECONDS", 60)?,
            max_upstream_response_bytes: positive("MAX_UPSTREAM_RESPONSE_BYTES", 1024 * 1024)?,
            max_speech_input_bytes: positive("MAX_SPEECH_INPUT_BYTES", 81920)?,
            max_speech_audio_bytes: positive("MAX_SPEECH_AUDIO_BYTES", 32 * 1024 * 1024)?,
        })
    }
}

fn validate_upstream_url(name: &str, url: &Url) -> Result<()> {
    ensure!(
        matches!(url.scheme(), "http" | "https")
            && url.host().is_some()
            && url.username().is_empty()
            && url.password().is_none()
            && url.fragment().is_none(),
        "Invalid {name}"
    );
    Ok(())
}

fn setting<T: FromStr>(name: &str, default: impl Display) -> Result<T> {
    let value = match env::var(name) {
        Ok(value) => value,
        Err(env::VarError::NotPresent) => default.to_string(),
        Err(_) => anyhow::bail!("Invalid {name}"),
    };
    value.parse().map_err(|_| anyhow::anyhow!("Invalid {name}"))
}

fn positive(name: &str, default: usize) -> Result<usize> {
    let value = setting(name, default)?;
    ensure!(value > 0, "{name} must be positive");
    Ok(value)
}

fn seconds(name: &str, default: u64) -> Result<Duration> {
    let value = setting(name, default)?;
    ensure!(value > 0, "{name} must be positive");
    Ok(Duration::from_secs(value))
}
