//! Raw Snappy blocks: a port of archivey's `decode_raw_python` and `raw_length`
//! (`archivey_compressors/snappy_framed.py`), with the same checks in the same
//! order. The framing (`.sz`) stays in Python.

use crate::kernels::error::{corrupt, DecodeError, Result};

const MAX_VARINT: usize = 5;
/// Room past the end of the output, and zeros past the end of the input, for the
/// fixed-size moves below: they read and write up to this many bytes for a shorter
/// element.
const SLACK: usize = 64;
/// The bytes of one move. A copy from closer than this repeats bytes that the move
/// itself writes, so it goes another way.
const PIECE: usize = 16;

const PAST_SIZE: &str = "raw block decodes past its declared length";

/// What an element's tag byte says. Eight bytes, so that one load reads an entry.
#[derive(Clone, Copy)]
#[repr(C, align(8))]
struct Tag {
    /// The bytes the element decodes to, at most 64.
    len: u8,
    /// The bytes of the element in the input: tag, offset and literal data.
    width: u8,
    /// Bits 8 to 10 of the offset, in the tag of a one-byte offset. A literal has no
    /// offset: `PIECE` here sends it the common way, and 0 sends a literal whose length
    /// is in the bytes after the tag the other way.
    high: u16,
    /// The bits of the next four bytes that belong to the offset.
    mask: u32,
}

static TAGS: [Tag; 256] = {
    let mut t = [Tag {
        len: 0,
        width: 0,
        high: 0,
        mask: 0,
    }; 256];
    let mut tag = 0;
    while tag < 256 {
        let long = (tag >> 2) as u8 + 1;
        let (len, width, high, mask) = match tag & 3 {
            0 if long <= 60 => (long, long + 1, PIECE as u16, 0),
            0 => (0, 0, 0, 0),
            1 => (
                ((tag >> 2) & 7) as u8 + 4,
                2,
                ((tag >> 5) << 8) as u16,
                0xFF,
            ),
            2 => (long, 3, 0, 0xFFFF),
            _ => (long, 5, 0, u32::MAX),
        };
        t[tag] = Tag {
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
/// most 64, and that `at + n + SLACK` is inside `data`.
#[inline(always)]
fn copy_near(data: &mut [u8], at: usize, offset: usize, n: usize) {
    let from = at - offset;
    if offset >= 8 {
        let mut done = 0;
        while done < n {
            copy_piece::<8>(data, from + done, at + done);
            done += 8;
        }
        return;
    }
    // Eight bytes of the repeated pattern, written a whole number of repeats apart.
    let mut repeats = [0u8; 8];
    for (i, b) in repeats.iter_mut().enumerate() {
        *b = data[from + i % offset];
    }
    let step = 8 - 8 % offset;
    let mut done = 0;
    while done < n {
        data[at + done..at + done + 8].copy_from_slice(&repeats);
        done += step;
    }
}

/// Decode one raw block, which must decode to exactly the size it declares, at most
/// `limit`.
///
/// Which kind of element comes next is close to random, so a branch on it is often
/// mispredicted, and that would cost more than the element. The input is therefore
/// copied into the output's buffer, after the output: a short literal and a copy are
/// then the same move inside one buffer, from a place that is computed without a branch.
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
    // Where the input starts in the buffer.
    let input = most.saturating_add(SLACK);
    let total = input.saturating_add(end).saturating_add(SLACK);
    let mut data: Vec<u8> = Vec::new();
    if data.try_reserve_exact(total).is_err() {
        return Err(DecodeError::Memory(format!(
            "cannot allocate {total} bytes for a raw Snappy block"
        )));
    }
    data.resize(input, 0);
    data.extend_from_slice(block);
    data.resize(total, 0);
    let mut at = 0usize;
    while pos < end {
        let here = input + pos;
        let tag = data[here];
        let Tag {
            len,
            width,
            high,
            mask,
        } = TAGS[usize::from(tag)];
        let (n, width) = (usize::from(len), usize::from(width));
        let mut le = [0u8; 4];
        le.copy_from_slice(&data[here + 1..here + 5]);
        let offset = (u32::from(high) | u32::from_le_bytes(le) & mask) as usize;
        let literal = tag & 3 == 0;
        if offset >= PIECE && at >= offset.max(PIECE) && width <= end - pos && n <= size - at {
            let from = if literal { here + 1 } else { at - offset };
            copy_piece::<PIECE>(&mut data, from, at);
            copy_piece::<PIECE>(&mut data, from + 16, at + 16);
            if n > 32 {
                copy_piece::<PIECE>(&mut data, from + 32, at + 32);
                copy_piece::<PIECE>(&mut data, from + 48, at + 48);
            }
            at += n;
            pos += width;
            continue;
        }
        // The rest: the start of the output, copies from close by, long literals, and
        // every error.
        if literal {
            pos += 1;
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
            data[at..at + n].copy_from_slice(&block[pos..pos + n]);
            at += n;
            pos += n;
            continue;
        }
        if width > end - pos {
            return corrupt("raw block ends inside a copy");
        }
        if offset == 0 || offset > at {
            return corrupt(format!(
                "copy offset {offset} is outside the {at} bytes decoded so far"
            ));
        }
        if n > size - at {
            return corrupt(PAST_SIZE);
        }
        copy_near(&mut data, at, offset, n);
        at += n;
        pos += width;
    }
    if at != size {
        return corrupt(format!(
            "raw block decodes to {at} bytes, not the {size} it declares"
        ));
    }
    data.truncate(size);
    Ok(data)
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
