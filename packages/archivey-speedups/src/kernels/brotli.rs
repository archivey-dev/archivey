//! Brotli (RFC 7932), over the `brotli-decompressor` crate, a port of Google's decoder.
//!
//! The crate says where a stream ends, which the `brotli` Python package does not, so
//! the input after the end is in `unused_data`, with no second decode to find it.
//!
//! - A call decodes until its input is used up or it has `max_length` bytes; the input it
//!   did not reach is kept for the next call.
//! - An error is raised once all the output before it is handed out, and again by every
//!   later call. The crate, like `brotli`, drops the output still in its window then;
//!   this decoder takes it, up to the length the damaged meta-block declares. So what a
//!   damaged stream gives does not depend on `max_length`. It can depend on where the
//!   input was split: the crate does not always store its last bytes before it fails.
//! - Large-window streams, which are not in the RFC, are refused, as `brotli` does.
//!
//! Allocation: the crate's window (16 MiB at most, grown as the output needs it) and
//! code tables, the input not yet decoded, and the output a call returns. After an error,
//! also a copy of what the window still holds, until it is handed out. A window or table
//! that cannot be allocated is an error, not an abort.

use brotli_decompressor::{
    Allocator, BrotliDecoderErrorCode as Code, BrotliDecoderTakeOutput, BrotliDecompressStream,
    BrotliResult, BrotliState, SliceWrapper, SliceWrapperMut,
};

use crate::kernels::error::{DecodeError, Result};

/// The least and the most room made for output at a time.
const MIN_ROOM: usize = 1 << 12;
const MAX_ROOM: usize = 1 << 20;

/// The most input handed to the crate in one call: it counts input in `u32`.
const MAX_INPUT: usize = 1 << 30;

/// The heap, with a failed allocation as an empty slice, which the crate reports.
#[derive(Clone, Copy, Default)]
struct Heap;

#[derive(Default)]
struct Cells<T>(Vec<T>);

impl<T> SliceWrapper<T> for Cells<T> {
    fn slice(&self) -> &[T] {
        &self.0
    }
}

impl<T> SliceWrapperMut<T> for Cells<T> {
    fn slice_mut(&mut self) -> &mut [T] {
        &mut self.0
    }
}

impl<T: Clone + Default> Allocator<T> for Heap {
    type AllocatedMemory = Cells<T>;

    fn alloc_cell(&mut self, len: usize) -> Cells<T> {
        let mut cells = Vec::new();
        if cells.try_reserve_exact(len).is_ok() {
            cells.resize(len, T::default());
        }
        Cells(cells)
    }

    fn free_cell(&mut self, _data: Cells<T>) {}
}

type State = BrotliState<Heap, Heap, Heap>;

pub struct BrotliDecoder {
    state: Box<State>,
    /// Input given and not decoded yet, from `pos`. After the end, the unused input.
    pending: Vec<u8>,
    pos: usize,
    /// The last call stopped because it had `max_length` bytes: there may be more output
    /// with no more input.
    full: bool,
    eof: bool,
    failed: Option<DecodeError>,
    /// After an error, the output before it that is not handed out yet.
    rest: Vec<u8>,
}

impl Default for BrotliDecoder {
    fn default() -> Self {
        Self::new()
    }
}

impl BrotliDecoder {
    pub fn new() -> Self {
        BrotliDecoder {
            state: Box::new(BrotliState::new_strict(Heap, Heap, Heap)),
            pending: Vec::new(),
            pos: 0,
            full: false,
            eof: false,
            failed: None,
            rest: Vec::new(),
        }
    }

    /// Why the crate stopped.
    fn error(&self) -> DecodeError {
        let code = self.state.error_code;
        match code {
            Code::BROTLI_DECODER_ERROR_ALLOC_CONTEXT_MODES
            | Code::BROTLI_DECODER_ERROR_ALLOC_TREE_GROUPS
            | Code::BROTLI_DECODER_ERROR_ALLOC_CONTEXT_MAP
            | Code::BROTLI_DECODER_ERROR_ALLOC_RING_BUFFER_1
            | Code::BROTLI_DECODER_ERROR_ALLOC_RING_BUFFER_2
            | Code::BROTLI_DECODER_ERROR_ALLOC_BLOCK_TYPE_TREES => {
                DecodeError::Memory("cannot allocate the Brotli decoder's memory".into())
            }
            _ => DecodeError::Corrupt("the Brotli stream is damaged".into()),
        }
    }

    /// Decode `input` into `out`, and return how much of it was used.
    fn run(&mut self, input: &[u8], out: &mut Vec<u8>, limit: usize) -> Result<usize> {
        let mut used = 0;
        self.full = true;
        while out.len() < limit {
            let start = out.len();
            let room = start.clamp(MIN_ROOM, MAX_ROOM).min(limit - start);
            if out.try_reserve(room).is_err() {
                return Err(DecodeError::Memory(
                    "cannot allocate the Brotli decoder's output".into(),
                ));
            }
            out.resize(start + room, 0);
            let piece = &input[used..input.len().min(used + MAX_INPUT)];
            let (mut left, mut offset) = (piece.len(), 0);
            let (mut free, mut written, mut total) = (room, 0, 0);
            let result = BrotliDecompressStream(
                &mut left,
                &mut offset,
                piece,
                &mut free,
                &mut written,
                &mut out[start..],
                &mut total,
                &mut self.state,
            );
            out.truncate(start + written);
            used += offset;
            match result {
                BrotliResult::ResultSuccess => {
                    self.eof = true;
                    self.full = false;
                    break;
                }
                BrotliResult::ResultFailure => return Err(self.error()),
                BrotliResult::NeedsMoreOutput => {}
                // With room left, all the output of the input so far is out.
                BrotliResult::NeedsMoreInput if free > 0 && used == input.len() => {
                    self.full = false;
                    break;
                }
                BrotliResult::NeedsMoreInput => {}
            }
        }
        Ok(used)
    }

    /// Take what the window still holds after an error, at most 16 MiB, into `rest`.
    fn take_rest(&mut self) {
        // The crate gives it only when no error is set and the meta-block is not overrun:
        // a negative length is by how much the last command passed the end the meta-block
        // declares. Those bytes are the damage, not data, so they are cut off. When it
        // stops part-way through that command, good bytes go with them, at most all that
        // the window holds. Both fields are the crate's internals, so Cargo.toml pins its
        // version; check this when it changes.
        let over = self.state.meta_block_remaining_len.min(0).unsigned_abs() as usize;
        self.state.error_code = Code::BROTLI_DECODER_NO_ERROR;
        self.state.meta_block_remaining_len = 0;
        loop {
            let mut any = 0;
            let piece = BrotliDecoderTakeOutput(&mut self.state, &mut any);
            if piece.is_empty() || self.rest.try_reserve(piece.len()).is_err() {
                break;
            }
            self.rest.extend_from_slice(piece);
        }
        self.rest.truncate(self.rest.len().saturating_sub(over));
    }

    pub fn decompress(&mut self, data: &[u8], max_length: i64) -> Result<Vec<u8>> {
        let limit = usize::try_from(max_length).unwrap_or(usize::MAX);
        let mut out = Vec::new();
        if self.eof {
            self.pending.extend_from_slice(data);
            return Ok(out);
        }
        if self.failed.is_none() {
            let ran = if self.pending.is_empty() {
                let ran = self.run(data, &mut out, limit);
                if let Ok(used) = ran {
                    self.pending.extend_from_slice(&data[used..]);
                }
                ran
            } else {
                self.pending.extend_from_slice(data);
                let input = std::mem::take(&mut self.pending);
                let ran = self.run(&input[self.pos..], &mut out, limit);
                self.pending = input;
                self.pos += ran.as_ref().map_or(0, |used| *used);
                // Drop what is used once it is half of the buffer, so each byte moves
                // about once however small the calls are.
                if self.eof || self.pos * 2 >= self.pending.len() {
                    self.pending.drain(..self.pos);
                    self.pos = 0;
                }
                ran
            };
            let Err(err) = ran else {
                return Ok(out);
            };
            self.failed = Some(err);
            self.take_rest();
        }
        if self.failed.is_some() {
            let size = self.rest.len().min(limit - out.len());
            out.extend(self.rest.drain(..size));
        }
        match &self.failed {
            // A call that asks for nothing must not raise over output still to give.
            Some(err) if out.is_empty() && self.rest.is_empty() => Err(err.clone()),
            _ => Ok(out),
        }
    }

    pub fn eof(&self) -> bool {
        self.eof
    }

    pub fn unused_data(&self) -> &[u8] {
        if self.eof {
            &self.pending
        } else {
            &[]
        }
    }

    pub fn needs_input(&self) -> bool {
        !self.eof && self.failed.is_none() && !self.full && self.pending.is_empty()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// 5,000 times "abcdefghij", then "end", made by brotli 1.2 at quality 11.
    const PACKED: &[u8] = &[
        0x1b, 0x52, 0xc3, 0xf8, 0x45, 0x07, 0x87, 0x40, 0xbc, 0xd7, 0x83, 0x4a, 0x93, 0x03, 0x43,
        0x81, 0x00, 0xec, 0x02, 0x80, 0x72, 0xaa, 0x67, 0x4f, 0xde,
    ];

    fn plain() -> Vec<u8> {
        let mut data = b"abcdefghij".repeat(5_000);
        data.extend_from_slice(b"end");
        data
    }

    /// Decode with `piece` bytes of input and `max` bytes of output a call.
    fn decode(input: &[u8], piece: usize, max: i64) -> (BrotliDecoder, Vec<u8>, Result<()>) {
        let mut d = BrotliDecoder::new();
        let mut out = Vec::new();
        let mut rest = input;
        while !d.eof() {
            let mut next: &[u8] = &[];
            if d.needs_input() {
                if rest.is_empty() {
                    break;
                }
                (next, rest) = rest.split_at(piece.min(rest.len()));
            }
            match d.decompress(next, max) {
                Ok(got) => {
                    assert!(max < 0 || got.len() as i64 <= max);
                    out.extend(got);
                }
                Err(err) => return (d, out, Err(err)),
            }
        }
        if d.eof() {
            assert!(d.decompress(rest, -1).unwrap().is_empty());
        }
        (d, out, Ok(()))
    }

    #[test]
    fn decodes_and_finds_the_end_in_any_pieces() {
        for tail in [&b""[..], b"\0\0", b"after the end"] {
            let input = [PACKED, tail].concat();
            for (piece, max) in [(1, 1), (1, -1), (3, 7), (1 << 16, 100), (1 << 16, -1)] {
                let (d, out, end) = decode(&input, piece, max);
                assert!(end.is_ok() && d.eof(), "{piece} {max}");
                assert!(out == plain(), "{piece} {max}");
                assert_eq!(d.unused_data(), tail, "{piece} {max}");
            }
        }
    }

    #[test]
    fn a_cut_stream_asks_for_more() {
        for cut in 0..PACKED.len() {
            let (d, out, end) = decode(&PACKED[..cut], 1 << 16, -1);
            assert!(end.is_ok() && !d.eof() && d.needs_input(), "{cut}");
            assert!(plain().starts_with(&out), "{cut}");
        }
    }

    #[test]
    fn output_before_an_error_comes_first_and_the_error_stays() {
        // "hi" flushed by brotli 1.2, then bytes that start no block.
        let input = [0x8b, 0x00, 0x80, 0x68, 0x69, 0xff, 0xff, 0xff, 0xff];
        let (mut d, out, end) = decode(&input, 1 << 16, -1);
        assert_eq!(out, b"hi");
        assert!(matches!(end, Err(DecodeError::Corrupt(_))));
        assert!(d.decompress(b"", -1).is_err());
        assert!(!d.needs_input() && !d.eof());
    }

    #[test]
    fn a_damaged_block_gives_no_more_than_it_declares() {
        // One last meta-block of 50 bytes, with a bit flipped in its commands: a copy
        // runs past the 50.
        let input = [
            0xa1, 0x88, 0x01, 0xc0, 0x3f, 0x0d, 0x10, 0x20, 0x30, 0xa0, 0x14, 0x01, 0x29, 0x46,
            0xc8, 0xc9, 0xcd, 0xc6, 0x94, 0xf0, 0x24, 0x07, 0xcd, 0x5c, 0x54, 0x25, 0x41,
        ];
        for piece in [1, 7, 1 << 16] {
            for max in [-1, 1, 13] {
                let (_, out, end) = decode(&input, piece, max);
                assert!(end.is_err() && out.len() <= 50, "{piece} {max}");
                assert!(piece < 1 << 16 || out.len() == 50, "{piece} {max}");
            }
        }
    }

    #[test]
    fn a_large_window_stream_is_refused() {
        let (_, _, end) = decode(&[0x11, 0x1e, 0x03], 1 << 16, -1);
        assert!(matches!(end, Err(DecodeError::Corrupt(_))));
    }
}
