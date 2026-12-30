//! SPEC-W120 §3.1 audio contract: s16le PCM (mono/stereo, 8–48 kHz) or
//! RIFF/WAVE 16-bit PCM → mono f32 in [-1, 1] at tinyasr's 16 kHz.
//! The resampler is linear-interpolation dev-grade, the same posture the
//! Python pipeline documents (SPEC §6 accepted residual).

#[derive(Debug, Clone, PartialEq)]
pub enum AudioError {
    BadWav(String),
    BadRate(u32),
    BadChannels(u16),
    TooLong { seconds: f32, cap_seconds: f32 },
    Empty,
}

pub const TARGET_RATE: u32 = 16_000;

pub fn decode(
    bytes: &[u8],
    format: &str,
    sample_rate: u32,
    channels: u16,
    cap_seconds: f32,
) -> Result<Vec<f32>, AudioError> {
    let (pcm, rate, ch) = match format {
        "wav" => parse_wav(bytes)?,
        "pcm_s16le" => {
            if !(8_000..=48_000).contains(&sample_rate) {
                return Err(AudioError::BadRate(sample_rate));
            }
            if channels == 0 || channels > 2 {
                return Err(AudioError::BadChannels(channels));
            }
            (bytes.to_vec(), sample_rate, channels)
        }
        other => return Err(AudioError::BadWav(format!("unknown format {other:?}"))),
    };
    if pcm.is_empty() {
        return Err(AudioError::Empty);
    }
    if pcm.len() % 2 != 0 {
        return Err(AudioError::BadWav("odd s16le byte count".into()));
    }
    let samples: Vec<i16> = pcm
        .chunks_exact(2)
        .map(|c| i16::from_le_bytes([c[0], c[1]]))
        .collect();
    let seconds = samples.len() as f32 / (rate as f32 * ch as f32);
    if seconds > cap_seconds {
        return Err(AudioError::TooLong {
            seconds,
            cap_seconds,
        });
    }
    // s16le → f32, downmix by channel mean.
    let mut mono: Vec<f32> = Vec::with_capacity(samples.len() / ch as usize);
    for frame in samples.chunks_exact(ch as usize) {
        let sum: f32 = frame.iter().map(|&s| s as f32).sum();
        mono.push(sum / (ch as f32 * 32768.0));
    }
    Ok(resample_linear(&mono, rate, TARGET_RATE))
}

/// Minimal RIFF/WAVE parser: PCM (tag 1), 16-bit, mono/stereo. Anything
/// else is rejected with the reason — never silently mis-decoded.
fn parse_wav(b: &[u8]) -> Result<(Vec<u8>, u32, u16), AudioError> {
    if b.len() < 44 || &b[0..4] != b"RIFF" || &b[8..12] != b"WAVE" {
        return Err(AudioError::BadWav("not RIFF/WAVE".into()));
    }
    let mut off = 12usize;
    let mut fmt: Option<(u16, u16, u32)> = None; // (tag, channels, rate)
    let mut data: Option<(usize, usize)> = None; // (offset, len)
    while off + 8 <= b.len() {
        let id = &b[off..off + 4];
        let size = u32::from_le_bytes([b[off + 4], b[off + 5], b[off + 6], b[off + 7]]) as usize;
        let body = off + 8;
        if body + size > b.len() {
            return Err(AudioError::BadWav("truncated chunk".into()));
        }
        match id {
            b"fmt " => {
                if size < 16 {
                    return Err(AudioError::BadWav("short fmt chunk".into()));
                }
                let tag = u16::from_le_bytes([b[body], b[body + 1]]);
                let ch = u16::from_le_bytes([b[body + 2], b[body + 3]]);
                let rate = u32::from_le_bytes([b[body + 4], b[body + 5], b[body + 6], b[body + 7]]);
                let bits = u16::from_le_bytes([b[body + 14], b[body + 15]]);
                if tag != 1 {
                    return Err(AudioError::BadWav(format!("non-PCM tag {tag}")));
                }
                if bits != 16 {
                    return Err(AudioError::BadWav(format!("unsupported {bits}-bit depth")));
                }
                fmt = Some((tag, ch, rate));
            }
            b"data" => data = Some((body, size)),
            _ => {}
        }
        off = body + size + (size & 1); // chunks are word-aligned
    }
    let (_, ch, rate) = fmt.ok_or_else(|| AudioError::BadWav("no fmt chunk".into()))?;
    let (off, len) = data.ok_or_else(|| AudioError::BadWav("no data chunk".into()))?;
    Ok((b[off..off + len].to_vec(), rate, ch))
}

/// Linear-interpolation resample. Identity when rates match.
pub fn resample_linear(input: &[f32], from: u32, to: u32) -> Vec<f32> {
    if from == to || input.is_empty() {
        return input.to_vec();
    }
    let ratio = to as f64 / from as f64;
    let out_len = ((input.len() as f64) * ratio).floor() as usize;
    let mut out = Vec::with_capacity(out_len);
    for i in 0..out_len {
        let pos = i as f64 / ratio;
        let i0 = pos.floor() as usize;
        let frac = (pos - i0 as f64) as f32;
        let a = input[i0.min(input.len() - 1)];
        let b = input[(i0 + 1).min(input.len() - 1)];
        out.push(a + frac * (b - a));
    }
    out
}

/// Build a 16-bit PCM WAV in memory (tests + symmetry with the parser).
#[cfg(test)]
pub fn encode_wav(samples: &[i16], rate: u32, channels: u16) -> Vec<u8> {
    let data_len = (samples.len() * 2) as u32;
    let mut b = Vec::with_capacity(44 + data_len as usize);
    b.extend_from_slice(b"RIFF");
    b.extend_from_slice(&(36 + data_len).to_le_bytes());
    b.extend_from_slice(b"WAVE");
    b.extend_from_slice(b"fmt ");
    b.extend_from_slice(&16u32.to_le_bytes());
    b.extend_from_slice(&1u16.to_le_bytes());
    b.extend_from_slice(&channels.to_le_bytes());
    b.extend_from_slice(&rate.to_le_bytes());
    b.extend_from_slice(&(rate * channels as u32 * 2).to_le_bytes());
    b.extend_from_slice(&(channels * 2).to_le_bytes());
    b.extend_from_slice(&16u16.to_le_bytes());
    b.extend_from_slice(b"data");
    b.extend_from_slice(&data_len.to_le_bytes());
    for s in samples {
        b.extend_from_slice(&s.to_le_bytes());
    }
    b
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn wav_roundtrip_and_downmix() {
        let samples: Vec<i16> = (0..100).map(|i| (i * 100) as i16 - 5000).collect();
        let wav = encode_wav(&samples, 16_000, 1);
        let out = decode(&wav, "wav", 0, 0, 60.0).unwrap();
        assert_eq!(out.len(), 100);
        assert!((out[0] - (-5000.0 / 32768.0)).abs() < 1e-6);
    }

    #[test]
    fn pcm_stereo_downmix() {
        // L=32767 R=-32768 → mean ≈ 0
        let mut b = Vec::new();
        b.extend_from_slice(&32767i16.to_le_bytes());
        b.extend_from_slice(&(-32768i16).to_le_bytes());
        let out = decode(&b, "pcm_s16le", 16_000, 2, 60.0).unwrap();
        assert_eq!(out.len(), 1);
        assert!(out[0].abs() < 1e-4);
    }

    #[test]
    fn resample_8k_to_16k_doubles() {
        let input: Vec<f32> = (0..80).map(|i| i as f32 / 80.0).collect();
        let out = resample_linear(&input, 8_000, 16_000);
        assert_eq!(out.len(), 160);
        assert!((out[0] - input[0]).abs() < 1e-6);
        assert!((out[2] - input[1]).abs() < 1e-5);
    }

    #[test]
    fn rejects_junk_and_caps_length() {
        assert!(matches!(
            decode(b"nope", "wav", 0, 0, 60.0),
            Err(AudioError::BadWav(_))
        ));
        let big = vec![0u8; 2 * 16_000 * 61]; // 61 s of 16 kHz mono
        assert!(matches!(
            decode(&big, "pcm_s16le", 16_000, 1, 60.0),
            Err(AudioError::TooLong { .. })
        ));
        assert!(matches!(
            decode(&[0u8; 4], "pcm_s16le", 44_100, 3, 60.0),
            Err(AudioError::BadChannels(3))
        ));
    }
}
