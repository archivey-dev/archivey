//! Raw Snappy blocks: a port of archivey's `decode_raw_python` and `raw_length`
//! (`internal/streams/codecs/snappy_framed.py`), with the same checks in the same
//! order. The framing (`.sz`) stays in Python.

use crate::kernels::error::{corrupt, DecodeError, Result};

const MAX_VARINT: usize = 5;
/// Room past the declared size for the fixed-size copies below, which write up to
/// this many bytes for a shorter element.
const SLACK: usize = 16;

const PAST_SIZE: &str = "raw block decodes past its declared length";

/// What a copy's tag byte says.
#[derive(Clone, Copy)]
struct CopyTag {
    /// The bytes to copy, at most 64.
    len: u8,
    /// The bytes of the offset after the tag.
    width: u8,
    /// Bits 8 to 10 of the offset, in the tag of a one-byte offset.
    high: u32,
    /// The bits of the next four bytes that belong to the offset.
    mask: u32,
}

/// By tag byte. A literal's entries (kind 0) are not used.
static COPIES: [CopyTag; 256] = {
    let mut t = [CopyTag {
        len: 0,
        width: 0,
        high: 0,
        mask: 0,
    }; 256];
    let mut tag = 0;
    while tag < 256 {
        let long = (tag >> 2) as u8 + 1;
        let (len, width, high, mask) = match tag & 3 {
            0 => (0, 0, 0, 0),
            1 => (
                ((tag >> 2) & 7) as u8 + 4,
                1,
                ((tag >> 5) << 8) as u32,
                0xFF,
            ),
            2 => (long, 2, 0, 0xFFFF),
            _ => (long, 4, 0, u32::MAX),
        };
        t[tag] = CopyTag {
            len,
            width,
            high,
            mask,
        };
        tag += 1;
    }
    t
};

/// The decoded length the block declares, and where its first element starts.
fn declared(block: &[u8]) -> Result<(u64, usize)> {
    let mut value = 0u64;
    for (i, &b) in block.iter().take(MAX_VARINT).enumerate() {
        value |= u64::from(b & 0x7F) << (7 * i);
        if b & 0x80 == 0 {
            return Ok((value, i + 1));
        }
    }
    corrupt("raw block has no valid decoded-length varint")
}

/// `N` bytes of `data` at `at`, or `None` where it ends sooner.
#[inline(always)]
fn bytes_at<const N: usize>(data: &[u8], at: usize) -> Option<[u8; N]> {
    data.get(at..)?.first_chunk::<N>().copied()
}

/// Copy `N` bytes inside `data` from `from` to `to`; the two may overlap.
#[inline(always)]
fn copy_piece<const N: usize>(data: &mut [u8], from: usize, to: usize) {
    // A range outside `data` panics, so a wrong bound here can't give wrong output.
    let mut piece = [0u8; N];
    piece.copy_from_slice(&data[from..from + N]);
    data[to..to + N].copy_from_slice(&piece);
}

/// Copy the `n` bytes that start `offset` before `at` to `at`, repeating them when
/// `offset` is less than `n`. The caller checked `1 <= offset <= at`, that `n` is at
/// most 64, and that `at + n + SLACK` is inside `out`.
#[inline(always)]
fn copy_back(out: &mut [u8], at: usize, offset: usize, n: usize) {
    let from = at - offset;
    if offset >= 16 {
        copy_piece::<16>(out, from, at);
        let mut done = 16;
        while done < n {
            copy_piece::<16>(out, from + done, at + done);
            done += 16;
        }
    } else if offset >= 8 {
        let mut done = 0;
        while done < n {
            copy_piece::<8>(out, from + done, at + done);
            done += 8;
        }
    } else {
        // Repeat the last `offset` bytes, each step doubling what there is to copy.
        let mut done = 0;
        while done < n {
            let k = (offset + done).min(n - done);
            out.copy_within(from..from + k, at + done);
            done += k;
        }
    }
}

/// Decode one raw block, which must decode to exactly the size it declares, at most
/// `limit`.
pub fn snappy_decompress(block: &[u8], limit: usize) -> Result<Vec<u8>> {
    let (size, mut pos) = declared(block)?;
    let size = match usize::try_from(size) {
        Ok(size) if size <= limit => size,
        _ => {
            return corrupt(format!(
                "raw block declares {size} decoded bytes, more than {limit}"
            ))
        }
    };
    let end = block.len();
    // Three input bytes give at most 64 of output, so a block that declares more than
    // this is damaged: it runs out of input or of room, and no more is allocated.
    let most = end.saturating_mul(22).min(size);
    let mut out: Vec<u8> = Vec::new();
    if out.try_reserve_exact(most.saturating_add(SLACK)).is_err() {
        return Err(DecodeError::Memory(format!(
            "cannot allocate {most} bytes for a raw Snappy block"
        )));
    }
    out.resize(most + SLACK, 0);
    let mut at = 0usize;
    while pos < end {
        let tag = block[pos];
        pos += 1;
        if tag & 3 == 0 {
            let mut n = usize::from(tag >> 2);
            if n >= 60 {
                let width = n - 59;
                if width > end - pos {
                    return corrupt("raw block ends inside a literal length");
                }
                let mut le = [0u8; 4];
                le[..width].copy_from_slice(&block[pos..pos + width]);
                n = u32::from_le_bytes(le) as usize;
                pos += width;
            }
            // `n` is the length minus one here, so a length of 2^32 does not wrap where
            // `usize` has 32 bits.
            if n >= end - pos {
                return corrupt("raw block ends inside a literal");
            }
            n += 1;
            if n > size - at {
                return corrupt(PAST_SIZE);
            }
            match bytes_at::<16>(block, pos) {
                Some(piece) if n <= 16 => out[at..at + 16].copy_from_slice(&piece),
                _ => out[at..at + n].copy_from_slice(&block[pos..pos + n]),
            }
            at += n;
            pos += n;
            continue;
        }
        // The three kinds of copy share one path: a branch on the kind would be
        // mispredicted often, and this is the hot loop.
        let copy = &COPIES[usize::from(tag)];
        let width = usize::from(copy.width);
        let le = match bytes_at::<4>(block, pos) {
            Some(le) => le,
            None if width > end - pos => return corrupt("raw block ends inside a copy"),
            None => {
                let mut le = [0u8; 4];
                le[..end - pos].copy_from_slice(&block[pos..]);
                le
            }
        };
        pos += width;
        let offset = (copy.high | u32::from_le_bytes(le) & copy.mask) as usize;
        let n = usize::from(copy.len);
        if offset == 0 || offset > at {
            return corrupt(format!(
                "copy offset {offset} is outside the {at} bytes decoded so far"
            ));
        }
        if n > size - at {
            return corrupt(PAST_SIZE);
        }
        copy_back(&mut out, at, offset, n);
        at += n;
    }
    if at != size {
        return corrupt(format!(
            "raw block decodes to {at} bytes, not the {size} it declares"
        ));
    }
    out.truncate(size);
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::snappy_decompress;

    fn varint(mut n: usize) -> Vec<u8> {
        let mut out = Vec::new();
        while n >= 0x80 {
            out.push(n as u8 | 0x80);
            n >>= 7;
        }
        out.push(n as u8);
        out
    }

    #[test]
    fn copies_at_every_offset_and_length() {
        // Every pair, at the end of the output and before a last literal, against a
        // copy made one byte at a time.
        let seed: Vec<u8> = (0..70).collect();
        for offset in 1..=70usize {
            for n in 1..=64usize {
                for tail in [0usize, 1, 40] {
                    let mut block = varint(70 + n + tail);
                    block.extend([60 << 2, 69]);
                    block.extend(&seed);
                    block.push((n as u8 - 1) << 2 | 2);
                    block.extend((offset as u16).to_le_bytes());
                    let mut want = seed.clone();
                    for _ in 0..n {
                        want.push(want[want.len() - offset]);
                    }
                    if tail > 0 {
                        block.push((tail as u8 - 1) << 2);
                        block.extend(vec![0xEE; tail]);
                        want.extend(vec![0xEE; tail]);
                    }
                    assert_eq!(snappy_decompress(&block, want.len()).unwrap(), want);
                }
            }
        }
    }

    #[test]
    fn the_densest_block_fits_its_allocation() {
        // One literal, then 64-byte copies of 3 bytes each: the most a block expands.
        for copies in [1usize, 2, 5, 1000] {
            let mut block = varint(1 + 64 * copies);
            block.extend([0, b'a']);
            for _ in 0..copies {
                block.extend([63 << 2 | 2, 1, 0]);
            }
            let want = vec![b'a'; 1 + 64 * copies];
            assert_eq!(snappy_decompress(&block, 1 << 20).unwrap(), want);
        }
    }

    #[test]
    fn a_large_declared_size_allocates_little() {
        let block = [0xFF, 0xFF, 0xFF, 0xFF, 0x0F, 0, b'a'];
        assert!(snappy_decompress(&block, usize::MAX).is_err());
    }
}
