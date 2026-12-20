use crate::error::{Error, Result};

pub(super) const SAMPLE_RATE: u32 = 16_000;
pub(super) const CHANNELS: u16 = 1;
const BITS_PER_SAMPLE: u16 = 16;
const BLOCK_ALIGN: u16 = CHANNELS * BITS_PER_SAMPLE / 8;
pub(crate) const PCM_BYTES_PER_SECOND: usize = SAMPLE_RATE as usize * BLOCK_ALIGN as usize;
const FOURCC_BYTES: usize = 4;
const CHUNK_HEADER_BYTES: usize = FOURCC_BYTES + size_of::<u32>();
const PCM_FORMAT_BYTES: u32 = 16;
const WAV_HEADER_BYTES: usize = 3 * CHUNK_HEADER_BYTES + FOURCC_BYTES + PCM_FORMAT_BYTES as usize;
pub(crate) const MAX_PCM_BYTES: usize = u32::MAX as usize - (WAV_HEADER_BYTES - CHUNK_HEADER_BYTES);

pub(super) fn header() -> Vec<u8> {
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

pub(super) fn finish(mut wav: Vec<u8>) -> Result<Vec<u8>> {
    let pcm_bytes = wav.len() - WAV_HEADER_BYTES;
    if pcm_bytes == 0 || !pcm_bytes.is_multiple_of(usize::from(BLOCK_ALIGN)) {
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
