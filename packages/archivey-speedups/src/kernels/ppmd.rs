//! PPMd: 7z's PPMd7 (variant H) and ZIP method 98's PPMd8 (variant I), over the
//! `ppmd-rust` crate, a port of 7-Zip's decoders.
//!
//! The crate reads its input through `Read`, and an input that ends inside a symbol
//! leaves its model half updated. So this decoder is given input and starts a symbol only
//! with [`LOOKAHEAD`] bytes at hand, more than any symbol reads, or once `end_input` said
//! that no more comes.
//!
//! - PPMd7 has no end mark: the stream ends at its declared size, which is required.
//!   PPMd8 ends at its end mark, which must follow the declared size when there is one.
//! - `eof` is set there, and `unused_data` is the input after it. 7-Zip refuses a stream
//!   that goes on past its declared size: its range coder's code is not zero (PPMd7), or
//!   a symbol comes where the end mark must be (PPMd8). `unused_data` then starts with the
//!   four bytes the range coder holds, so it is never empty for such a stream. PPMd7's
//!   code can be zero a few very likely symbols early; 7-Zip misses that cut too.
//! - An error after some output is raised once that output is handed out, and again by
//!   every later call.
//!
//! Allocation: the model, `mem_size` bytes (the caller checks it against its limit), the
//! input not yet decoded, and the output a call returns.

use std::io::{Error as IoError, ErrorKind, Read};

use ppmd_rust::{Error as PpmdError, Ppmd7Decoder, Ppmd8Decoder, RestoreMethod};

use crate::kernels::error::{DecodeError, Result};

/// Input at hand before a symbol starts. A symbol escapes at most once per order (64 for
/// PPMd7, 16 for PPMd8) and each step reads at most 2 bytes (PPMd7) or 4 (PPMd8).
const LOOKAHEAD: usize = 160;

/// The bytes the range coder's code register holds: read, and not yet used up.
const CODE_BYTES: usize = 4;

/// The five bytes 7-Zip's PPMd7 encoder writes for a stream with no symbols.
const EMPTY_PPMD7: usize = 5;

/// Consumed input is dropped once there is this much of it.
const COMPACT_AT: usize = 1 << 16;

/// The input, given in pieces and read a byte at a time by the range decoder.
#[derive(Default)]
struct Feed {
    data: Vec<u8>,
    pos: usize,
    /// A read asked for more than there was.
    past: bool,
}

impl Feed {
    fn left(&self) -> usize {
        self.data.len() - self.pos
    }

    fn push(&mut self, data: &[u8]) {
        if self.pos >= COMPACT_AT {
            // The last bytes stay: `unused_data` may start with them.
            self.data.drain(..self.pos - CODE_BYTES);
            self.pos = CODE_BYTES;
        }
        self.data.extend_from_slice(data);
    }
}

impl Read for Feed {
    fn read(&mut self, buf: &mut [u8]) -> std::io::Result<usize> {
        let n = buf.len().min(self.left());
        buf[..n].copy_from_slice(&self.data[self.pos..self.pos + n]);
        self.pos += n;
        Ok(n)
    }

    /// The range decoder's one read, of one byte.
    #[inline(always)]
    fn read_exact(&mut self, buf: &mut [u8]) -> std::io::Result<()> {
        for byte in buf {
            let Some(&next) = self.data.get(self.pos) else {
                self.past = true;
                return Err(IoError::from(ErrorKind::UnexpectedEof));
            };
            *byte = next;
            self.pos += 1;
        }
        Ok(())
    }
}

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Variant {
    /// 7z's, with 7-Zip's range coder.
    Ppmd7,
    /// ZIP method 98's.
    Ppmd8(RestoreMethod),
}

enum Engine {
    /// The decoder is made once its range coder's first bytes are here.
    Waiting(Feed),
    Ppmd7(Box<Ppmd7Decoder<Feed>>),
    Ppmd8(Box<Ppmd8Decoder<Feed>>),
}

/// What one symbol was.
enum Symbol {
    Byte(u8),
    EndMark,
    /// The input ended inside it.
    Cut,
    Bad,
}

impl Engine {
    fn feed(&self) -> &Feed {
        match self {
            Engine::Waiting(feed) => feed,
            Engine::Ppmd7(d) => d.get_ref(),
            Engine::Ppmd8(d) => d.get_ref(),
        }
    }

    fn feed_mut(&mut self) -> &mut Feed {
        match self {
            Engine::Waiting(feed) => feed,
            Engine::Ppmd7(d) => d.get_mut(),
            Engine::Ppmd8(d) => d.get_mut(),
        }
    }

    /// Decode one symbol. The crate loses the count of the bytes before an error, so it is
    /// asked for one at a time.
    #[inline(always)]
    fn symbol(&mut self) -> Symbol {
        let mut byte = [0u8];
        let read = match self {
            Engine::Waiting(_) => unreachable!("a symbol before the decoder was made"),
            Engine::Ppmd7(d) => d.read(&mut byte),
            Engine::Ppmd8(d) => d.read(&mut byte),
        };
        match read {
            Ok(1) => Symbol::Byte(byte[0]),
            Ok(_) if self.feed().past => Symbol::Cut,
            Ok(_) => Symbol::EndMark,
            Err(_) => Symbol::Bad,
        }
    }
}

pub struct PpmdDecoder {
    engine: Engine,
    variant: Variant,
    order: u32,
    mem_size: u32,
    size: Option<u64>,
    produced: u64,
    /// `end_input` was called.
    ended: bool,
    /// Set at the end of the stream: how many bytes before the feed's position the unused
    /// input starts.
    held_at_end: Option<usize>,
    failed: Option<DecodeError>,
}

fn cut() -> DecodeError {
    DecodeError::Truncated("the PPMd stream is cut short".into())
}

impl PpmdDecoder {
    pub fn new(variant: Variant, order: u32, mem_size: u32, size: Option<u64>) -> Result<Self> {
        let (orders, mems) = match variant {
            Variant::Ppmd7 => (
                ppmd_rust::PPMD7_MIN_ORDER..=ppmd_rust::PPMD7_MAX_ORDER,
                ppmd_rust::PPMD7_MIN_MEM_SIZE..=ppmd_rust::PPMD7_MAX_MEM_SIZE,
            ),
            Variant::Ppmd8(_) => (
                ppmd_rust::PPMD8_MIN_ORDER..=ppmd_rust::PPMD8_MAX_ORDER,
                ppmd_rust::PPMD8_MIN_MEM_SIZE..=ppmd_rust::PPMD8_MAX_MEM_SIZE,
            ),
        };
        if !orders.contains(&order) {
            return Err(DecodeError::Value(format!("PPMd order {order}")));
        }
        if !mems.contains(&mem_size) {
            return Err(DecodeError::Value(format!("PPMd memory size {mem_size}")));
        }
        if variant == Variant::Ppmd7 && size.is_none() {
            return Err(DecodeError::Value(
                "PPMd7 has no end mark: it needs the stream's size".into(),
            ));
        }
        Ok(PpmdDecoder {
            engine: Engine::Waiting(Feed::default()),
            variant,
            order,
            mem_size,
            size,
            produced: 0,
            ended: false,
            held_at_end: None,
            failed: None,
        })
    }

    /// Whether the next symbol can start: the input at hand surely holds it, or no more
    /// comes.
    #[inline(always)]
    fn ready(&self) -> bool {
        self.ended || self.engine.feed().left() >= LOOKAHEAD
    }

    /// Make the decoder, which reads the range coder's first bytes.
    fn start(&mut self) -> Result<()> {
        let Engine::Waiting(feed) = &mut self.engine else {
            return Ok(());
        };
        let head = match self.variant {
            Variant::Ppmd7 => 5,
            Variant::Ppmd8(_) => 4,
        };
        if feed.left() < head {
            return Err(cut());
        }
        let feed = std::mem::take(feed);
        let made = match self.variant {
            Variant::Ppmd7 => Ppmd7Decoder::new(feed, self.order, self.mem_size)
                .map(|d| Engine::Ppmd7(Box::new(d))),
            Variant::Ppmd8(restore) => Ppmd8Decoder::new(feed, self.order, self.mem_size, restore)
                .map(|d| Engine::Ppmd8(Box::new(d))),
        };
        self.engine = made.map_err(|err| match err {
            PpmdError::MemoryAllocation => DecodeError::Memory(format!(
                "cannot allocate the {} bytes this PPMd stream declares for its model",
                self.mem_size
            )),
            _ => DecodeError::Corrupt("the PPMd stream has a bad start".into()),
        })?;
        Ok(())
    }

    /// End the stream, with the range coder's last `held` bytes unused too.
    fn finish(&mut self, held: usize) {
        self.held_at_end = Some(held);
    }

    /// The declared size is reached: see whether the stream ends there. It stays open when
    /// that takes input that is not here yet.
    fn check_end(&mut self) -> Result<()> {
        if self.variant == Variant::Ppmd7 && self.size == Some(0) {
            // No symbol, so no decoder is made: nothing, or an empty stream.
            let feed = self.engine.feed_mut();
            let given = &feed.data[feed.pos..];
            let zeros = given.len() <= EMPTY_PPMD7 && given.iter().all(|&b| b == 0);
            if zeros && !self.ended {
                return Ok(());
            }
            if zeros && given.len() == EMPTY_PPMD7 {
                feed.pos += EMPTY_PPMD7;
            }
            self.finish(0);
            return Ok(());
        }
        if let Engine::Ppmd7(d) = &self.engine {
            let held = if d.is_finished_ok() { 0 } else { CODE_BYTES };
            self.finish(held);
            return Ok(());
        }
        if !self.ready() {
            return Ok(());
        }
        const NO_END: &str = "PPMd8 stream has no end mark after its declared size";
        let symbol = match self.start() {
            Ok(()) => self.engine.symbol(),
            Err(DecodeError::Truncated(_)) => Symbol::Cut,
            Err(err) => return Err(err),
        };
        match symbol {
            Symbol::EndMark => self.finish(0),
            Symbol::Byte(_) => self.finish(CODE_BYTES),
            Symbol::Cut | Symbol::Bad => return Err(DecodeError::Corrupt(NO_END.into())),
        }
        Ok(())
    }

    fn run(&mut self, out: &mut Vec<u8>, max_length: i64) -> Result<()> {
        let mut room = u64::try_from(max_length).unwrap_or(u64::MAX);
        if let Some(size) = self.size {
            room = room.min(size - self.produced);
        }
        while room > 0 && self.ready() {
            if matches!(self.engine, Engine::Waiting(_)) {
                self.start()?;
            }
            match self.engine.symbol() {
                Symbol::Byte(byte) => out.push(byte),
                Symbol::EndMark if self.size.is_none() => {
                    self.finish(0);
                    return Ok(());
                }
                // An end mark before the declared size: the data ends early.
                Symbol::EndMark => return Err(cut()),
                Symbol::Cut => {
                    assert!(self.ended, "a PPMd symbol read past its look-ahead");
                    return Err(cut());
                }
                Symbol::Bad => {
                    return Err(DecodeError::Corrupt("the PPMd stream is damaged".into()))
                }
            }
            self.produced += 1;
            room -= 1;
        }
        if self.size == Some(self.produced) {
            self.check_end()?;
        }
        Ok(())
    }

    pub fn decompress(&mut self, data: &[u8], max_length: i64) -> Result<Vec<u8>> {
        if let Some(err) = &self.failed {
            return Err(err.clone());
        }
        self.engine.feed_mut().push(data);
        let mut out = Vec::new();
        if self.eof() {
            return Ok(out);
        }
        if let Err(err) = self.run(&mut out, max_length) {
            self.failed = Some(err.clone());
            if out.is_empty() {
                return Err(err);
            }
        }
        Ok(out)
    }

    /// No more input comes: the symbols the look-ahead held back can be decoded.
    pub fn end_input(&mut self) {
        self.ended = true;
    }

    pub fn eof(&self) -> bool {
        self.held_at_end.is_some()
    }

    pub fn unused_data(&self) -> &[u8] {
        match self.held_at_end {
            Some(held) => {
                let feed = self.engine.feed();
                &feed.data[feed.pos - held..]
            }
            None => &[],
        }
    }

    pub fn needs_input(&self) -> bool {
        !self.eof() && self.failed.is_none() && !self.ready()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use ppmd_rust::{Ppmd7Encoder, Ppmd8Encoder};
    use std::io::Write;

    /// Text whose contexts escape often, with a run that costs almost no input.
    fn sample() -> Vec<u8> {
        let mut data = Vec::new();
        let mut x = 1u32;
        for i in 0..20_000u32 {
            x = x.wrapping_mul(1_103_515_245).wrapping_add(12_345);
            data.push(match i % 7 {
                0 => (x >> 16) as u8,
                1..=3 => b'a' + (x >> 24) as u8 % 5,
                _ => b'e',
            });
        }
        data.resize(data.len() + 50_000, b'z');
        data
    }

    fn packed(variant: Variant, order: u32, data: &[u8]) -> Vec<u8> {
        let mut out = Vec::new();
        match variant {
            Variant::Ppmd7 => {
                let mut e = Ppmd7Encoder::new(&mut out, order, 1 << 16).unwrap();
                e.write_all(data).unwrap();
                e.finish(false).unwrap();
            }
            Variant::Ppmd8(restore) => {
                let mut e = Ppmd8Encoder::new(&mut out, order, 1 << 16, restore).unwrap();
                e.write_all(data).unwrap();
                e.finish(true).unwrap();
            }
        }
        out
    }

    const VARIANTS: [(Variant, u32); 5] = [
        (Variant::Ppmd7, 2),
        (Variant::Ppmd7, 64),
        (Variant::Ppmd8(RestoreMethod::Restart), 2),
        (Variant::Ppmd8(RestoreMethod::Restart), 16),
        (Variant::Ppmd8(RestoreMethod::CutOff), 16),
    ];

    fn read_all(d: &mut PpmdDecoder, data: &[u8], piece: usize, max: i64) -> Result<Vec<u8>> {
        let mut out = Vec::new();
        for chunk in data.chunks(piece) {
            out.extend(d.decompress(chunk, max)?);
            while !d.needs_input() && !d.eof() {
                out.extend(d.decompress(b"", max)?);
            }
        }
        d.end_input();
        while !d.eof() {
            out.extend(d.decompress(b"", max)?);
        }
        Ok(out)
    }

    #[test]
    fn any_split_of_the_input_and_the_output_reads_the_same() {
        let data = sample();
        for (variant, order) in VARIANTS {
            let stream = packed(variant, order, &data);
            for (piece, max) in [(1, -1), (7, 100), (4096, 1), (1 << 20, -1)] {
                let size = Some(data.len() as u64);
                let mut d = PpmdDecoder::new(variant, order, 1 << 16, size).unwrap();
                assert_eq!(read_all(&mut d, &stream, piece, max).unwrap(), data);
                assert_eq!(d.unused_data(), b"");
            }
        }
    }

    #[test]
    fn input_after_the_end_is_unused_data() {
        let data = sample();
        for (variant, order) in VARIANTS {
            let mut stream = packed(variant, order, &data);
            stream.extend_from_slice(b"after");
            let sizes = match variant {
                Variant::Ppmd7 => vec![Some(data.len() as u64)],
                Variant::Ppmd8(_) => vec![Some(data.len() as u64), None],
            };
            for size in sizes {
                let mut d = PpmdDecoder::new(variant, order, 1 << 16, size).unwrap();
                assert_eq!(read_all(&mut d, &stream, 1000, -1).unwrap(), data);
                assert_eq!(d.unused_data(), b"after");
            }
        }
    }

    #[test]
    fn a_size_short_of_the_data_leaves_unused_data() {
        let data = sample();
        for (variant, order) in VARIANTS {
            let stream = packed(variant, order, &data);
            // Inside the last run the code can be zero already, as in 7-Zip's own check.
            for cut in [50_001, 60_000, data.len() - 1] {
                let size = data.len() - cut;
                let mut d = PpmdDecoder::new(variant, order, 1 << 16, Some(size as u64)).unwrap();
                assert_eq!(read_all(&mut d, &stream, 1000, -1).unwrap(), data[..size]);
                assert!(!d.unused_data().is_empty(), "{variant:?} {order} {cut}");
            }
        }
    }

    #[test]
    fn a_cut_stream_gives_its_bytes_and_then_the_error() {
        let data = sample();
        for (variant, order) in VARIANTS {
            let stream = packed(variant, order, &data);
            let size = Some(data.len() as u64);
            let mut d = PpmdDecoder::new(variant, order, 1 << 16, size).unwrap();
            let mut out = d.decompress(&stream[..stream.len() / 2], -1).unwrap();
            d.end_input();
            out.extend(d.decompress(b"", -1).unwrap());
            assert!(out.len() > 1000 && data.starts_with(&out));
            for _ in 0..2 {
                assert!(!d.needs_input());
                assert!(matches!(
                    d.decompress(b"", -1),
                    Err(DecodeError::Truncated(_))
                ));
            }
        }
    }
}
