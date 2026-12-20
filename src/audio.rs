use std::{process::Stdio, time::Duration};

use axum::http::StatusCode;
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    process::Command,
    time::timeout,
};

use crate::error::{Error, Result};

const SAMPLE_RATE: u32 = 16_000;
const CHANNELS: u16 = 1;
const BITS_PER_SAMPLE: u16 = 16;
const BLOCK_ALIGN: u16 = CHANNELS * BITS_PER_SAMPLE / 8;
pub(crate) const PCM_BYTES_PER_SECOND: usize = SAMPLE_RATE as usize * BLOCK_ALIGN as usize;

pub(crate) async fn normalize(
    audio: &[u8],
    max_pcm_bytes: usize,
    deadline: Duration,
) -> Result<Vec<u8>> {
    timeout(deadline, decode(audio, max_pcm_bytes))
        .await
        .map_err(|_| Error::timeout("Audio processing timed out"))?
}

async fn decode(audio: &[u8], max_pcm_bytes: usize) -> Result<Vec<u8>> {
    if audio.is_empty() {
        return Err(Error::invalid_audio());
    }

    // The protocol and demuxer allowlists prevent input from referring to other files or URLs.
    let mut child = Command::new("ffmpeg")
        .args([
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-xerror",
            "-protocol_whitelist",
            "pipe",
            "-format_whitelist",
            "wav,ogg,matroska,webm,mov,mp4,m4a,3gp,3g2,mj2",
            "-threads",
            "1",
            "-i",
            "pipe:0",
            "-map",
            "0:a:0",
            "-vn",
            "-sn",
            "-dn",
            "-ar",
            "16000",
            "-ac",
            "1",
            "-c:a",
            "pcm_s16le",
            "-f",
            "s16le",
            "pipe:1",
        ])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .kill_on_drop(true)
        .spawn()
        .map_err(|_| Error::internal())?;

    let mut stdin = child.stdin.take().ok_or_else(Error::internal)?;
    let stdout = child.stdout.take().ok_or_else(Error::internal)?;
    let write_audio = async move {
        // Some formats stop reading before EOF. Exit status and the decoded audio determine validity.
        let _ = stdin.write_all(audio).await;
        drop(stdin);
        Ok(())
    };
    let read_pcm = async move {
        let mut pcm = Vec::new();
        stdout
            .take(max_pcm_bytes as u64 + 1)
            .read_to_end(&mut pcm)
            .await
            .map_err(|_| Error::internal())?;
        if pcm.len() > max_pcm_bytes {
            return Err(Error::new(
                StatusCode::PAYLOAD_TOO_LARGE,
                "Audio duration limit exceeded",
            ));
        }
        Ok(pcm)
    };

    let pcm = match tokio::try_join!(write_audio, read_pcm) {
        Ok(((), pcm)) => pcm,
        Err(error) => {
            let _ = child.kill().await;
            return Err(error);
        }
    };
    let status = child.wait().await.map_err(|_| Error::internal())?;
    if !status.success() || pcm.is_empty() || pcm.len() % usize::from(BLOCK_ALIGN) != 0 {
        return Err(Error::invalid_audio());
    }
    wave(pcm)
}

fn wave(pcm: Vec<u8>) -> Result<Vec<u8>> {
    let length = u32::try_from(pcm.len()).map_err(|_| Error::internal())?;
    let riff_length = length.checked_add(36).ok_or_else(Error::internal)?;
    let mut wav = Vec::with_capacity(44 + pcm.len());
    wav.extend_from_slice(b"RIFF");
    wav.extend_from_slice(&riff_length.to_le_bytes());
    wav.extend_from_slice(b"WAVEfmt ");
    wav.extend_from_slice(&16_u32.to_le_bytes());
    wav.extend_from_slice(&1_u16.to_le_bytes());
    wav.extend_from_slice(&CHANNELS.to_le_bytes());
    wav.extend_from_slice(&SAMPLE_RATE.to_le_bytes());
    wav.extend_from_slice(&(SAMPLE_RATE * u32::from(BLOCK_ALIGN)).to_le_bytes());
    wav.extend_from_slice(&BLOCK_ALIGN.to_le_bytes());
    wav.extend_from_slice(&BITS_PER_SAMPLE.to_le_bytes());
    wav.extend_from_slice(b"data");
    wav.extend_from_slice(&length.to_le_bytes());
    wav.extend(pcm);
    Ok(wav)
}
