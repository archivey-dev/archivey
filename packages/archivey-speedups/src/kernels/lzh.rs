//! LHA's static-Huffman LZ77 methods (`-lh4-` to `-lh7-`, `-lhx-`, `-lk7-`) and ARJ's
//! methods 1 to 3: a port of archivey's `LzhDecoder`
//! (`internal/streams/codecs/lzh_decoder.py`), which follows lhasa's
//! `lh_new_decoder.c`. Same checks, same messages, and the same push rules, so the
//! two decode the same bytes from the same calls:
//!
//! - before the input ends, a block header starts only with `HEADER_BITS` bits of
//!   input at hand, and a command only with `COMMAND_BITS`, so neither runs out inside
//!   one;
//! - after it ends, the stream reads as zero bytes, and a command or block that starts
//!   past the real input, or a decode call that ends past it, raises `Truncated`;
//! - decoding stops at the member's size; a call decodes until `want` bytes wait, and
//!   the last command may decode a little further.
//!
//! Allocation: the window (2^window_bits bytes, at most 1 MiB for `-lhx-`) and the
//! output a call asks for; input is kept until the bit reader passes it.

use crate::kernels::error::{corrupt, DecodeError, Result};
use crate::kernels::huffman::{build_table, Tree, MAX_CODE};

/// Bits at hand before a command starts (the longest reads 68).
pub const COMMAND_BITS: u64 = 72;
/// Bits at hand before a block header starts: a header reads at most 14 010.
pub const HEADER_BITS: u64 = 2048 * 8;

const TEMP_COUNT_BITS: u32 = 5;
const TEMP_MAX: usize = (1 << TEMP_COUNT_BITS) - 1;
const COMMAND_COUNT_BITS: u32 = 9;
const THRESHOLD: usize = 3;
const NO_SYMBOL: i32 = 0xFFFF;

#[derive(Clone, Copy)]
struct Method {
    window_bits: u32,
    offset_bits: u32,
    codes: usize,
    lhark: bool,
}

fn method(name: &str) -> Option<Method> {
    let m = |window_bits, offset_bits, codes, lhark| Method {
        window_bits,
        offset_bits,
        codes,
        lhark,
    };
    Some(match name {
        "-lh4-" | "-lh5-" => m(14, 4, 510, false),
        "-lh6-" => m(16, 5, 510, false),
        "-lh7-" => m(17, 5, 510, false),
        "-lhx-" => m(20, 5, 510, false),
        "-lk7-" => m(16, 6, 289, true),
        "arj" => m(15, 5, 510, false),
        _ => return None,
    })
}

fn single(symbol: u32) -> Tree {
    Tree {
        table: vec![(symbol as i32) << 5],
        root: 0,
    }
}

fn empty() -> Tree {
    single(NO_SYMBOL as u32)
}

#[derive(Clone)]
pub struct LzhDecoder {
    name: String,
    params: Method,
    ring: usize,
    /// Output bytes not yet decoded.
    left: u64,
    /// The window as it stands before the first byte, then output not yet handed over
    /// from `start`.
    out: Vec<u8>,
    start: usize,
    /// Input not yet in the bit buffer, from `cursor` on.
    input: Vec<u8>,
    cursor: usize,
    bits: u64,
    nbits: u32,
    /// Bits moved into the bit buffer (zero padding included), and bits given.
    loaded: u64,
    given: u64,
    ended: bool,
    block_left: u32,
    commands: Tree,
    offsets: Tree,
}

impl LzhDecoder {
    /// A decoder for `size` bytes of method `name`; `None` for a name no method has.
    pub fn new(name: &str, size: u64) -> Option<Self> {
        let params = method(name)?;
        let ring = 1usize << params.window_bits;
        Some(LzhDecoder {
            name: name.to_string(),
            params,
            ring,
            left: size,
            out: vec![b' '; ring],
            start: ring,
            input: Vec::new(),
            cursor: 0,
            bits: 0,
            nbits: 0,
            loaded: 0,
            given: 0,
            ended: false,
            block_left: 0,
            commands: empty(),
            offsets: empty(),
        })
    }

    pub fn give(&mut self, data: &[u8]) {
        if self.cursor > 0 && self.cursor == self.input.len() {
            self.input.clear();
            self.cursor = 0;
        } else if self.cursor >= 1 << 16 {
            self.input.drain(..self.cursor);
            self.cursor = 0;
        }
        self.input.extend_from_slice(data);
        self.given += 8 * data.len() as u64;
    }

    pub fn end_input(&mut self) {
        self.ended = true;
    }

    pub fn ended(&self) -> bool {
        self.ended
    }

    fn held(&self) -> usize {
        self.out.len() - self.start
    }

    pub fn eof(&self) -> bool {
        self.left == 0 && self.held() == 0
    }

    fn available(&self) -> u64 {
        // Before the end of the input the bit reader never passes it.
        self.given.saturating_sub(self.consumed())
    }

    fn consumed(&self) -> u64 {
        self.loaded - u64::from(self.nbits)
    }

    pub fn needs_input(&self) -> bool {
        if self.ended || self.left == 0 || self.held() != 0 {
            return false;
        }
        let need = if self.block_left == 0 {
            HEADER_BITS
        } else {
            COMMAND_BITS
        };
        self.available() < need
    }

    /// Decode until `want` bytes wait, then hand over at most `want`.
    pub fn output(&mut self, want: usize) -> Result<Vec<u8>> {
        if self.held() < want && self.left > 0 {
            self.decode(want)?;
        }
        let n = want.min(self.held());
        let data = self.out[self.start..self.start + n].to_vec();
        self.start += n;
        // Drop handed-over output beyond the window.
        if self.start > self.ring + (1 << 18) {
            let cut = self.start - self.ring;
            self.out.drain(..cut);
            self.start -= cut;
        }
        Ok(data)
    }

    fn truncated_error(&self) -> DecodeError {
        DecodeError::Truncated(format!(
            "the {} stream ends before the member's data",
            self.name
        ))
    }

    fn check_overread(&self) -> Result<()> {
        if self.consumed() > self.given {
            return Err(self.truncated_error());
        }
        Ok(())
    }

    // ── Bits ─────────────────────────────────────────────────────────────────────────

    /// At least `need` (at most 56) bits in the buffer: the input's, then zero bytes.
    #[inline]
    fn refill(&mut self, need: u32) {
        while self.nbits < need {
            let byte = if self.cursor < self.input.len() {
                let b = self.input[self.cursor];
                self.cursor += 1;
                b
            } else {
                // Only past the end of the input: before it, a header or command
                // starts only with enough input at hand.
                debug_assert!(self.ended);
                0
            };
            self.bits = (self.bits << 8) | u64::from(byte);
            self.nbits += 8;
            self.loaded += 8;
        }
    }

    #[inline]
    fn read(&mut self, n: u32) -> u32 {
        if n == 0 {
            return 0;
        }
        if n > 32 {
            let high = self.read(n - 16);
            return (high << 16) | self.read(16);
        }
        self.refill(n);
        self.nbits -= n;
        ((self.bits >> self.nbits) & ((1u64 << n) - 1)) as u32
    }

    /// The next symbol of `tree`, consumed.
    #[inline]
    fn decode_symbol(&mut self, tree: &Tree) -> u32 {
        if tree.root == 0 {
            return (tree.table[0] >> 5) as u32;
        }
        self.refill(MAX_CODE);
        let root = tree.root;
        let mut nbits = self.nbits;
        let mut entry = tree.table[((self.bits >> (nbits - root)) & ((1 << root) - 1)) as usize];
        if entry < 0 {
            nbits -= root;
            entry = !entry;
            let sub = (entry & 31) as u32;
            entry = tree.table[(entry >> 5) as usize
                + ((self.bits >> (nbits - sub)) & ((1 << sub) - 1)) as usize];
        }
        self.nbits = nbits - (entry & 31) as u32;
        (entry >> 5) as u32
    }

    fn symbol(&mut self, tree: &Tree, limit: u32, what: &str) -> Result<u32> {
        let symbol = self.decode_symbol(tree);
        if symbol >= limit {
            return corrupt(format!("{} {what} table has no such code", self.name));
        }
        Ok(symbol)
    }

    fn length(&mut self) -> Result<u8> {
        let mut n = self.read(3);
        if n == 7 {
            while self.read(1) == 1 {
                n += 1;
                if n > MAX_CODE {
                    return corrupt(format!("{} code length is over {MAX_CODE} bits", self.name));
                }
            }
        }
        Ok(n as u8)
    }

    fn table(&self, lengths: &[u8], count: usize, what: &str) -> Result<Tree> {
        Ok(
            build_table::<std::convert::Infallible>(lengths, count, &self.name, what, true)?
                .unwrap_or_else(empty),
        )
    }

    // ── Block headers ────────────────────────────────────────────────────────────────

    fn start_block(&mut self) -> Result<()> {
        self.block_left = self.read(16);
        let n = self.read(TEMP_COUNT_BITS) as usize;
        let temp = if n == 0 {
            single(self.read(TEMP_COUNT_BITS))
        } else {
            let n = n.min(TEMP_MAX);
            let mut lengths = [0u8; TEMP_MAX + 3];
            let mut i = 0;
            while i < n {
                lengths[i] = self.length()?;
                if i == 2 {
                    i += self.read(2) as usize;
                }
                i += 1;
            }
            self.table(&lengths, n, "code length")?
        };
        let codes = self.params.codes;
        let n = self.read(COMMAND_COUNT_BITS) as usize;
        if n == 0 {
            self.commands = single(self.read(COMMAND_COUNT_BITS));
        } else {
            let n = n.min(codes);
            let mut lengths = vec![0u8; codes];
            let mut i = 0;
            while i < n {
                let code = self.symbol(&temp, TEMP_MAX as u32, "code length")?;
                if code > MAX_CODE + 2 {
                    return corrupt(format!("{} code length is over {MAX_CODE} bits", self.name));
                }
                match code {
                    0 => i += 1,
                    1 => i += self.read(4) as usize + 3,
                    2 => i += self.read(9) as usize + 20,
                    _ => {
                        lengths[i] = (code - 2) as u8;
                        i += 1;
                    }
                }
            }
            self.commands = self.table(&lengths, n, "command")?;
        }
        let offset_bits = self.params.offset_bits;
        let n = self.read(offset_bits) as usize;
        if n == 0 {
            self.offsets = single(self.read(offset_bits));
        } else {
            let n = n.min((1 << offset_bits) - 1);
            let mut lengths = Vec::with_capacity(n);
            for _ in 0..n {
                lengths.push(self.length()?);
            }
            self.offsets = self.table(&lengths, n, "offset")?;
        }
        Ok(())
    }

    // ── Commands ─────────────────────────────────────────────────────────────────────

    /// Decode until `want` bytes wait from `start`, the member ends, or the input
    /// given before its end may not reach through the next block header or command.
    fn decode(&mut self, want: usize) -> Result<()> {
        let target = self.start.saturating_add(want);
        let codes = self.params.codes as u32;
        let lhark = self.params.lhark;
        let limit = 1u32 << self.params.offset_bits;
        'blocks: while self.out.len() < target && self.left > 0 {
            if self.block_left == 0 {
                if !self.ended && self.available() < HEADER_BITS {
                    break;
                }
                self.start_block()?;
                self.check_overread()?;
                continue;
            }
            let before = self.out.len();
            let member_end =
                before.saturating_add(usize::try_from(self.left).unwrap_or(usize::MAX));
            let stop = target.min(member_end);
            let commands = std::mem::replace(&mut self.commands, empty());
            let offsets = std::mem::replace(&mut self.offsets, empty());
            let result = self.commands_until(stop, &commands, &offsets, codes, lhark, limit);
            self.commands = commands;
            self.offsets = offsets;
            let produced = (self.out.len() - before) as u64;
            if produced > self.left {
                // The last command ran past the member's end: cut what it wrote there.
                self.out.truncate(member_end);
                self.left = 0;
            } else {
                self.left -= produced;
            }
            if !result? {
                break 'blocks;
            }
        }
        // Refuse output that needed the zero bytes past the input.
        self.check_overread()
    }

    /// Run the block's commands until `stop` bytes of output; `Ok(false)` when the
    /// input given may not reach through the next one.
    fn commands_until(
        &mut self,
        stop: usize,
        c: &Tree,
        p: &Tree,
        codes: u32,
        lhark: bool,
        limit: u32,
    ) -> Result<bool> {
        let ring = self.ring;
        while self.block_left > 0 && self.out.len() < stop {
            if self.ended {
                if self.consumed() > self.given {
                    return Err(self.truncated_error());
                }
            } else if self.available() < COMMAND_BITS {
                return Ok(false);
            }
            self.block_left -= 1;
            let code = self.decode_symbol(c);
            if code < 256 {
                self.out.push(code as u8);
                continue;
            }
            if code >= codes {
                return corrupt(format!("{} command table has no such code", self.name));
            }
            let count = if !lhark || code < 264 {
                (code - 256) as usize + THRESHOLD
            } else if code < 288 {
                let low = (code - 260) >> 2;
                (((4 + (code & 3)) << low) + self.read(low)) as usize + THRESHOLD
            } else {
                514
            };
            let symbol = self.decode_symbol(p);
            if symbol >= limit {
                return corrupt(format!("{} offset table has no such code", self.name));
            }
            let distance: u64 = if symbol <= 1 || (lhark && symbol < 4) {
                u64::from(symbol) + 1
            } else {
                let (low, high) = if lhark {
                    let low = (symbol - 2) >> 1;
                    (low, u64::from(2 + (symbol & 1)) << low)
                } else {
                    let low = symbol - 1;
                    (low, 1u64 << low)
                };
                high + u64::from(self.read(low)) + 1
            };
            if distance > ring as u64 {
                return corrupt(format!(
                    "{} match reaches {distance} bytes back; the window holds {ring}",
                    self.name
                ));
            }
            let distance = distance as usize;
            let from = self.out.len() - distance;
            if count <= distance {
                self.out.extend_from_within(from..from + count);
            } else {
                // An overlapping match repeats the bytes at its source.
                for k in 0..count {
                    let byte = self.out[from + k];
                    self.out.push(byte);
                }
            }
        }
        Ok(true)
    }
}
