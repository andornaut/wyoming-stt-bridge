use std::{
    fs::File,
    io::{Seek, Write},
    process::Stdio,
    time::{Duration, Instant},
};

use axum::http::StatusCode;
use rustix::fs::{MemfdFlags, SealFlags, fcntl_add_seals, memfd_create};
use tokio::{
    io::AsyncReadExt,
    process::{Child, Command},
    runtime::Handle,
    time::timeout,
};

use crate::error::{Error, Result};

const SAMPLE_RATE: u32 = 16_000;
const CHANNELS: u16 = 1;
const BITS_PER_SAMPLE: u16 = 16;
const BLOCK_ALIGN: u16 = CHANNELS * BITS_PER_SAMPLE / 8;
pub(crate) const PCM_BYTES_PER_SECOND: usize = SAMPLE_RATE as usize * BLOCK_ALIGN as usize;
const FOURCC_BYTES: usize = 4;
const CHUNK_HEADER_BYTES: usize = FOURCC_BYTES + size_of::<u32>();
const PCM_FORMAT_BYTES: u32 = 16;
const WAV_HEADER_BYTES: usize = 3 * CHUNK_HEADER_BYTES + FOURCC_BYTES + PCM_FORMAT_BYTES as usize;
pub(crate) const MAX_PCM_BYTES: usize = u32::MAX as usize - (WAV_HEADER_BYTES - CHUNK_HEADER_BYTES);
const REAP_GRACE: Duration = Duration::from_secs(1);

pub(crate) async fn normalize(
    max_pcm_bytes: usize,
    deadline: Duration,
    audio: &[u8],
) -> Result<Vec<u8>> {
    if audio.is_empty() {
        return Err(Error::invalid_audio());
    }
    let started = Instant::now();
    let input = sealed_input(audio)?;
    if started.elapsed() >= deadline {
        return Err(Error::timeout("Audio processing timed out"));
    }

    // Only the anonymous input descriptor and output pipe are available to FFmpeg.
    let child = Command::new("ffmpeg")
        .args([
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-xerror",
            "-protocol_whitelist",
            "fd,pipe",
            "-format_whitelist",
            "wav,ogg,matroska,webm,mov,mp4,m4a,3gp,3g2,mj2",
            "-threads",
            "1",
            "-i",
            "fd:",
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
        .stdin(Stdio::from(input))
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .kill_on_drop(true)
        .spawn()
        .map_err(|_| Error::internal())?;

    let mut decoder = DecoderChild(Some(child));
    let child = decoder.0.as_mut().ok_or_else(Error::internal)?;
    let result = timeout(
        deadline.saturating_sub(started.elapsed()),
        read_wav(child, max_pcm_bytes),
    )
    .await
    .map_err(|_| Error::timeout("Audio processing timed out"))
    .flatten();
    if result.is_err() {
        kill_and_reap(child).await;
    }
    result
}

fn sealed_input(audio: &[u8]) -> Result<File> {
    // MP4 can require seeking. The request body limit bounds this anonymous memory-backed copy.
    let descriptor = memfd_create(
        "wyoming-stt-input",
        MemfdFlags::CLOEXEC | MemfdFlags::ALLOW_SEALING,
    )
    .map_err(|_| Error::internal())?;
    let mut file = File::from(descriptor);
    file.write_all(audio).map_err(|_| Error::internal())?;
    file.rewind().map_err(|_| Error::internal())?;
    fcntl_add_seals(
        &file,
        SealFlags::WRITE | SealFlags::GROW | SealFlags::SHRINK | SealFlags::SEAL,
    )
    .map_err(|_| Error::internal())?;
    Ok(file)
}

async fn read_wav(child: &mut Child, max_pcm_bytes: usize) -> Result<Vec<u8>> {
    let stdout = child.stdout.take().ok_or_else(Error::internal)?;
    let mut wav = wav_header();
    let pcm_bytes = stdout
        .take(max_pcm_bytes as u64 + 1)
        .read_to_end(&mut wav)
        .await
        .map_err(|_| Error::internal())?;
    if pcm_bytes > max_pcm_bytes {
        return Err(Error::new(
            StatusCode::PAYLOAD_TOO_LARGE,
            "Audio duration limit exceeded",
        ));
    }
    let status = child.wait().await.map_err(|_| Error::internal())?;
    if !status.success() || pcm_bytes == 0 || !pcm_bytes.is_multiple_of(usize::from(BLOCK_ALIGN)) {
        return Err(Error::invalid_audio());
    }
    let riff_length =
        u32::try_from(wav.len() - CHUNK_HEADER_BYTES).map_err(|_| Error::internal())?;
    let data_length = u32::try_from(pcm_bytes).map_err(|_| Error::internal())?;
    wav[FOURCC_BYTES..CHUNK_HEADER_BYTES].copy_from_slice(&riff_length.to_le_bytes());
    wav[WAV_HEADER_BYTES - size_of::<u32>()..WAV_HEADER_BYTES]
        .copy_from_slice(&data_length.to_le_bytes());
    Ok(wav)
}

async fn kill_and_reap(child: &mut Child) {
    let _ = timeout(REAP_GRACE, child.kill()).await;
}

struct DecoderChild(Option<Child>);

impl Drop for DecoderChild {
    fn drop(&mut self) {
        let Some(mut child) = self.0.take() else {
            return;
        };
        if child.try_wait().is_ok_and(|status| status.is_some()) {
            return;
        }
        // Cancelled requests send SIGKILL before releasing their permit. Keep ownership
        // during the bounded wait so the child is reaped without another process launch.
        let _ = child.start_kill();
        if let Ok(runtime) = Handle::try_current() {
            drop(runtime.spawn(async move {
                let _ = timeout(REAP_GRACE, child.wait()).await;
            }));
        }
    }
}

fn wav_header() -> Vec<u8> {
    let mut wav = Vec::with_capacity(WAV_HEADER_BYTES);
    // RIFF and data lengths remain zero until the finite PCM payload is complete.
    wav.extend_from_slice(b"RIFF");
    wav.extend_from_slice(&0_u32.to_le_bytes());
    wav.extend_from_slice(b"WAVEfmt ");
    wav.extend_from_slice(&PCM_FORMAT_BYTES.to_le_bytes());
    wav.extend_from_slice(&1_u16.to_le_bytes());
    wav.extend_from_slice(&CHANNELS.to_le_bytes());
    wav.extend_from_slice(&SAMPLE_RATE.to_le_bytes());
    wav.extend_from_slice(&(SAMPLE_RATE * u32::from(BLOCK_ALIGN)).to_le_bytes());
    wav.extend_from_slice(&BLOCK_ALIGN.to_le_bytes());
    wav.extend_from_slice(&BITS_PER_SAMPLE.to_le_bytes());
    wav.extend_from_slice(b"data");
    wav.extend_from_slice(&0_u32.to_le_bytes());
    wav
}
