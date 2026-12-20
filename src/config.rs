use std::{env, fmt::Display, net::SocketAddr, str::FromStr, time::Duration};

use anyhow::{Context, Result, ensure};
use reqwest::Url;
use tokio::sync::Semaphore;

use crate::audio::PCM_BYTES_PER_SECOND;

pub(crate) struct Config {
    pub(crate) listen_addr: SocketAddr,
    pub(crate) upstream_url: Url,
    pub(crate) max_body_bytes: usize,
    pub(crate) max_pcm_bytes: usize,
    pub(crate) max_concurrent_requests: usize,
    pub(crate) request_timeout: Duration,
    pub(crate) ffmpeg_timeout: Duration,
    pub(crate) upstream_timeout: Duration,
    pub(crate) max_upstream_response_bytes: usize,
}

impl Config {
    pub(crate) fn load() -> Result<Self> {
        let upstream_url: Url = setting(
            "UPSTREAM_URL",
            "http://wyoming-openai-gateway:8555/v1/audio/transcriptions",
        )?;
        ensure!(
            matches!(upstream_url.scheme(), "http" | "https")
                && upstream_url.host().is_some()
                && upstream_url.username().is_empty()
                && upstream_url.password().is_none()
                && upstream_url.fragment().is_none(),
            "Invalid UPSTREAM_URL"
        );

        let max_audio_seconds = positive("MAX_AUDIO_SECONDS", 300)?;
        let max_pcm_bytes = max_audio_seconds
            .checked_mul(PCM_BYTES_PER_SECOND)
            .filter(|bytes| u32::try_from(*bytes).is_ok_and(|length| length <= u32::MAX - 36))
            .context("MAX_AUDIO_SECONDS exceeds the WAV format limit")?;
        let max_concurrent_requests = positive("MAX_CONCURRENT_REQUESTS", 4)?;
        ensure!(
            max_concurrent_requests <= Semaphore::MAX_PERMITS,
            "MAX_CONCURRENT_REQUESTS exceeds the semaphore limit"
        );

        Ok(Self {
            listen_addr: setting("LISTEN_ADDR", "0.0.0.0:8080")?,
            upstream_url,
            max_body_bytes: positive("MAX_BODY_BYTES", 32 * 1024 * 1024)?,
            max_pcm_bytes,
            max_concurrent_requests,
            request_timeout: seconds("REQUEST_TIMEOUT_SECONDS", 120)?,
            ffmpeg_timeout: seconds("FFMPEG_TIMEOUT_SECONDS", 30)?,
            upstream_timeout: seconds("UPSTREAM_TIMEOUT_SECONDS", 60)?,
            max_upstream_response_bytes: positive("MAX_UPSTREAM_RESPONSE_BYTES", 1024 * 1024)?,
        })
    }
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
