mod wav;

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

pub(crate) use wav::{MAX_PCM_BYTES, PCM_BYTES_PER_SECOND};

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

    let sample_rate = wav::SAMPLE_RATE.to_string();
    let channels = wav::CHANNELS.to_string();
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
            &sample_rate,
            "-ac",
            &channels,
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
    let mut wav = wav::header();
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
    if !status.success() {
        return Err(Error::invalid_audio());
    }
    wav::finish(wav)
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
