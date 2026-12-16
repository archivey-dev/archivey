//! Apple Data Compression (ADC), as old UDIF disk images store a run: a line-by-line
//! port of archivey's `internal/streams/codecs/adc_decoder.py`. Every check and every
//! error message matches the Python one, so the two are interchangeable.
//!
//! ADC is a byte-oriented LZ77 with a 64 KiB window and no framing. Each command's
//! first byte says what it is: `1LLLLLLL` a literal run of `L + 1` bytes;
//! `01LLLLLL DDDDDDDD DDDDDDDD` a match of `L + 4` bytes `D + 1` back;
//! `00LLLLDD DDDDDDDD` a match of `L + 3` bytes `D + 1` back. A run is a stream of its
//! own, and the input must be used up exactly.
//!
//! Allocation: the output never grows past the caller's limit; each command's length
//! is checked against it before the command is copied.

use crate::kernels::error::{corrupt, truncated, Result};

/// Decode one ADC run to at most `max_length` bytes.
pub fn adc_decompress(src: &[u8], max_length: usize) -> Result<Vec<u8>> {
    let n = src.len();
    // A run decodes to at most 67/3 times its size (a 3-byte long match writes 67
    // bytes); reserve no more than the limit allows, and no more than 64 MiB up front.
    let mut out: Vec<u8> = Vec::with_capacity(max_length.min(n.saturating_mul(23)).min(1 << 26));
    let overrun = || format!("ADC data decodes to more than {max_length} bytes");
    let mut i = 0;
    while i < n {
        let b = src[i];
        if b & 0x80 != 0 {
            let count = usize::from(b & 0x7F) + 1;
            if i + 1 + count > n {
                return truncated("ADC data ends inside a literal run");
            }
            if out.len() + count > max_length {
                return corrupt(overrun());
            }
            out.extend_from_slice(&src[i + 1..i + 1 + count]);
            i += 1 + count;
            continue;
        }
        let (length, dist) = if b & 0x40 != 0 {
            if i + 3 > n {
                return truncated("ADC data ends inside a match");
            }
            let length = usize::from(b & 0x3F) + 4;
            let dist = ((usize::from(src[i + 1]) << 8) | usize::from(src[i + 2])) + 1;
            i += 3;
            (length, dist)
        } else {
            if i + 2 > n {
                return truncated("ADC data ends inside a match");
            }
            let length = usize::from((b >> 2) & 0xF) + 3;
            let dist = ((usize::from(b & 3) << 8) | usize::from(src[i + 1])) + 1;
            i += 2;
            (length, dist)
        };
        let size = out.len();
        if dist > size {
            return corrupt("ADC match reaches before the start of the run");
        }
        if size + length > max_length {
            return corrupt(overrun());
        }
        let start = size - dist;
        if dist >= length {
            out.extend_from_within(start..start + length);
        } else {
            // An overlapping match repeats the bytes at its source.
            for k in 0..length {
                let byte = out[start + k];
                out.push(byte);
            }
        }
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::kernels::error::DecodeError;

    #[test]
    fn literal_then_overlapping_match() {
        let run = [0x80, b'a', 0x00, 0x00];
        assert_eq!(adc_decompress(&run, 4).unwrap(), b"aaaa");
    }

    #[test]
    fn long_match() {
        // "ab", then a 4-byte match 2 back.
        let run = [0x81, b'a', b'b', 0x40, 0x00, 0x01];
        assert_eq!(adc_decompress(&run, 6).unwrap(), b"ababab");
    }

    #[test]
    fn errors() {
        assert!(matches!(
            adc_decompress(&[0x81, b'a'], 10),
            Err(DecodeError::Truncated(_))
        ));
        assert!(matches!(
            adc_decompress(&[0x00, 0x00], 10),
            Err(DecodeError::Corrupt(_))
        ));
        assert!(matches!(
            adc_decompress(&[0x80, b'a', 0x00, 0x00], 3),
            Err(DecodeError::Corrupt(_))
        ));
    }
}
