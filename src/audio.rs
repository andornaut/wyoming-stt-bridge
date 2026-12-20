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
    convert(Output::Wav, max_pcm_bytes, deadline, audio).await
}

pub(crate) async fn encode_mp3(
    max_output_bytes: usize,
    deadline: Duration,
    wav: &[u8],
) -> Result<Vec<u8>> {
    convert(Output::Mp3, max_output_bytes, deadline, wav).await
}

#[derive(Clone, Copy)]
enum Output {
    Wav,
    Mp3,
}

impl Output {
    const fn invalid_audio(self) -> Error {
        match self {
            Self::Wav => Error::invalid_audio(),
            Self::Mp3 => Error::new(StatusCode::BAD_GATEWAY, "Cannot encode speech audio"),
        }
    }

    const fn limit_exceeded(self) -> Error {
        match self {
            Self::Wav => Error::new(
                StatusCode::PAYLOAD_TOO_LARGE,
                "Audio duration limit exceeded",
            ),
            Self::Mp3 => Error::new(
                StatusCode::BAD_GATEWAY,
                "Speech audio exceeds the output limit",
            ),
        }
    }
}

async fn convert(
    output: Output,
    max_output_bytes: usize,
    deadline: Duration,
    audio: &[u8],
) -> Result<Vec<u8>> {
    if audio.is_empty() {
        return Err(output.invalid_audio());
    }
    let started = Instant::now();
    let input = sealed_input(audio)?;
    if started.elapsed() >= deadline {
        return Err(Error::timeout("Audio processing timed out"));
    }

    let child = ffmpeg(output)
        .stdin(Stdio::from(input))
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .kill_on_drop(true)
        .spawn()
        .map_err(|_| Error::internal())?;

    let mut process = FfmpegChild(Some(child));
    let child = process.0.as_mut().ok_or_else(Error::internal)?;
    let result = timeout(
        deadline.saturating_sub(started.elapsed()),
        read_output(child, output, max_output_bytes),
    )
    .await
    .map_err(|_| Error::timeout("Audio processing timed out"))
    .flatten();
    if result.is_err() {
        kill_and_reap(child).await;
    }
    result
}

fn ffmpeg(output: Output) -> Command {
    // Only the anonymous input descriptor and output pipe are available to FFmpeg.
    let mut command = Command::new("ffmpeg");
    command.args([
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-xerror",
        "-protocol_whitelist",
        "fd,pipe",
    ]);
    match output {
        Output::Wav => command.args([
            "-format_whitelist",
            "wav,ogg,matroska,webm,mov,mp4,m4a,3gp,3g2,mj2",
        ]),
        Output::Mp3 => command.args([
            "-abort_on",
            "empty_output",
            "-format_whitelist",
            "wav",
            "-f",
            "wav",
        ]),
    };
    command.args([
        "-threads", "1", "-i", "fd:", "-map", "0:a:0", "-vn", "-sn", "-dn",
    ]);
    match output {
        Output::Wav => command.args([
            "-ar",
            &wav::SAMPLE_RATE.to_string(),
            "-ac",
            &wav::CHANNELS.to_string(),
            "-c:a",
            "pcm_s16le",
            "-f",
            "s16le",
        ]),
        Output::Mp3 => command.args(["-map_metadata", "-1", "-c:a", "libmp3lame", "-f", "mp3"]),
    };
    command.arg("pipe:1");
    command
}

fn sealed_input(audio: &[u8]) -> Result<File> {
    // MP4 can require seeking. Request and upstream response limits bound this memory-backed copy.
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

async fn read_output(
    child: &mut Child,
    output: Output,
    max_output_bytes: usize,
) -> Result<Vec<u8>> {
    let stdout = child.stdout.take().ok_or_else(Error::internal)?;
    let mut bytes = match output {
        Output::Wav => wav::header(),
        Output::Mp3 => Vec::new(),
    };
    let output_bytes = stdout
        .take((max_output_bytes as u64).saturating_add(1))
        .read_to_end(&mut bytes)
        .await
        .map_err(|_| Error::internal())?;
    if output_bytes > max_output_bytes {
        return Err(output.limit_exceeded());
    }
    let status = child.wait().await.map_err(|_| Error::internal())?;
    if !status.success() || output_bytes == 0 {
        return Err(output.invalid_audio());
    }
    match output {
        Output::Wav => wav::finish(bytes),
        Output::Mp3 => Ok(bytes),
    }
}

async fn kill_and_reap(child: &mut Child) {
    let _ = timeout(REAP_GRACE, child.kill()).await;
}

struct FfmpegChild(Option<Child>);

impl Drop for FfmpegChild {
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
