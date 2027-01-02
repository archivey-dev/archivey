//! LHA's and ARJ's methods: the static-Huffman LZ77 methods (`-lh4-` to `-lh7-`,
//! `-lhx-`, `-lk7-`) and ARJ's methods 1 to 3, a port of archivey's `LzhDecoder`
//! (`lzh_decoder.py` in `archivey_legacy_formats`), which follows lhasa's
//! `lh_new_decoder.c`; and the older methods, LHarc's `-lh1-`, LArc's `-lzs-` and
//! `-lz5-` (`lharc_decoder.py`, after lhasa) and ARJ's method 4 (`"arj4"`,
//! `arj_fast_decoder.py`, after UNARJ). Zoo's LZW (`"zoo_lzw"`, `zoo_lzw_decoder.py`)
//! is here too, with rules of its own: see the Zoo LZW section below. Same checks, same
//! messages, and the same push rules, so the two decode the same bytes from the same
//! calls:
//!
//! - before the input ends, a block header starts only with `HEADER_BITS` bits of
//!   input at hand, and a command only with as many as the method's longest reads
//!   (`COMMAND_BITS` for the static-Huffman methods), so neither runs out inside
//!   one;
//! - after it ends, the stream reads as zero bytes, and a command or block that starts
//!   past the real input, or a decode call that ends past it, raises `Truncated`;
//! - decoding stops at the member's size; a call decodes until `want` bytes wait, and
//!   the last command may decode a little further.
//!
//! Allocation: the window (2^window_bits bytes, at most 1 MiB for `-lhx-`; 4 KiB for
//! `-lh1-`, `-lzs-` and `-lz5-` rings, 26 KiB of history for ARJ method 4) and the
//! output a call asks for; input is kept until the bit reader passes it.

use crate::kernels::error::{corrupt, DecodeError, Result};
use crate::kernels::huffman::{build_table, Tree, MAX_CODE};

/// Bits at hand before a command starts (the longest reads 68).
pub const COMMAND_BITS: u64 = 72;
/// Bits at hand before a block header starts: a header reads at most 14 010.
pub const HEADER_BITS: u64 = 2048 * 8;
/// Bits at hand before an `-lh1-` command: a tree of 314 leaves is at most 313 deep
/// (the 0x8000 count cap keeps the real tree near 22, but 313 needs no proof), then
/// the distance reads at most 8 + 6.
const LH1_COMMAND_BITS: u64 = 336;
/// `-lzs-`: a copy reads 1 + 15 bits.
const LZS_COMMAND_BITS: u64 = 16;
/// `-lz5-`: a flag byte, then a copy's two bytes.
const LZ5_COMMAND_BITS: u64 = 24;
/// ARJ method 4: the longest command reads 7 + 7 + 4 + 13.
const ARJ4_COMMAND_BITS: u64 = 32;
const ARJ4_DICTIONARY: usize = 26624;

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

/// Whether `name` is a method this module decodes.
pub fn is_method(name: &str) -> bool {
    method(name).is_some() || matches!(name, "-lh1-" | "-lzs-" | "-lz5-" | "arj4" | "zoo_lzw")
}

// ── -lh1-'s adaptive Huffman tree (LZHUF) ───────────────────────────────────────────

const LH1_CODES: usize = 314;
const LH1_NODES: usize = 2 * LH1_CODES - 1; // 627
const LH1_ROOT: usize = LH1_NODES - 1;
const LH1_REORDER: u32 = 0x8000;
const LH1_WINDOW: usize = 4096;

/// The high part of a distance: the next 8 bits name it, and its length (3 to 8 bits),
/// as in LZHUF's `d_code` and `d_len` tables.
struct Lh1High {
    high: [u8; 256],
    bits: [u8; 64],
}

const LH1_HIGH: Lh1High = {
    let mut t = Lh1High {
        high: [0; 256],
        bits: [0; 64],
    };
    let counts = [1usize, 3, 8, 12, 24, 16];
    let mut code = 0;
    let mut high = 0;
    let mut n = 0;
    while n < counts.len() {
        let bits = n + 3;
        let span = 1usize << (8 - bits);
        let mut i = 0;
        while i < counts[n] {
            let mut k = 0;
            while k < span {
                t.high[code + k] = high as u8;
                k += 1;
            }
            t.bits[high] = bits as u8;
            code += span;
            high += 1;
            i += 1;
        }
        n += 1;
    }
    t
};

#[derive(Clone)]
struct Lh1Tree {
    freq: [u32; LH1_NODES + 1],
    son: [u32; LH1_NODES],
    parent: [u32; LH1_NODES + LH1_CODES],
}

impl Lh1Tree {
    fn new() -> Self {
        let (n, t) = (LH1_CODES, LH1_NODES);
        let mut tree = Lh1Tree {
            freq: [0; LH1_NODES + 1],
            son: [0; LH1_NODES],
            parent: [0; LH1_NODES + LH1_CODES],
        };
        for i in 0..n {
            tree.freq[i] = 1;
            tree.son[i] = (i + t) as u32;
            tree.parent[i + t] = i as u32;
        }
        let mut i = 0;
        for j in n..t {
            tree.freq[j] = tree.freq[i] + tree.freq[i + 1];
            tree.son[j] = i as u32;
            tree.parent[i] = j as u32;
            tree.parent[i + 1] = j as u32;
            i += 2;
        }
        tree.freq[t] = 0xFFFF; // a sentinel past the last node
        tree
    }

    /// Halve the counts and rebuild the tree, as LZHUF's `reconst`.
    fn rebuild(&mut self) {
        let (n, t) = (LH1_CODES, LH1_NODES);
        let (freq, son, parent) = (&mut self.freq, &mut self.son, &mut self.parent);
        let mut j = 0;
        for i in 0..t {
            if son[i] as usize >= t {
                freq[j] = freq[i].div_ceil(2);
                son[j] = son[i];
                j += 1;
            }
        }
        let mut i = 0;
        for j in n..t {
            let f = freq[i] + freq[i + 1];
            // The counts stay sorted, so the walk stops at or above node 0.
            let mut k = j - 1;
            while k > 0 && f < freq[k] {
                k -= 1;
            }
            if f >= freq[k] {
                k += 1;
            }
            freq.copy_within(k..j, k + 1);
            freq[k] = f;
            son.copy_within(k..j, k + 1);
            son[k] = i as u32;
            i += 2;
        }
        for (i, &k) in son.iter().enumerate() {
            let k = k as usize;
            parent[k] = i as u32;
            if k < t {
                parent[k + 1] = i as u32;
            }
        }
    }

    fn update(&mut self, symbol: usize) {
        if self.freq[LH1_ROOT] == LH1_REORDER {
            self.rebuild();
        }
        let t = LH1_NODES as u32;
        let (freq, son, parent) = (&mut self.freq, &mut self.son, &mut self.parent);
        let mut c = parent[symbol + LH1_NODES] as usize;
        loop {
            freq[c] += 1;
            let k = freq[c];
            let mut swap = c + 1;
            if k > freq[swap] {
                // Move the node past every node of a lower count.
                while k > freq[swap + 1] {
                    swap += 1;
                }
                freq[c] = freq[swap];
                freq[swap] = k;
                let i = son[c];
                parent[i as usize] = swap as u32;
                if i < t {
                    parent[i as usize + 1] = swap as u32;
                }
                let j = son[swap];
                son[swap] = i;
                parent[j as usize] = c as u32;
                if j < t {
                    parent[j as usize + 1] = c as u32;
                }
                son[c] = j;
                c = swap;
            }
            c = parent[c] as usize;
            if c == 0 {
                break;
            }
        }
    }
}

// ── -lzs- and -lz5- rings ────────────────────────────────────────────────────────────

#[derive(Clone)]
struct Ring {
    bytes: Vec<u8>,
    at: usize,
    /// `-lz5-`'s flag byte and how many of its bits are left.
    flags: u32,
    flag_bits: u32,
}

/// `-lz5-`'s starting ring, as LArc fills it.
fn lz5_ring() -> Vec<u8> {
    let mut ring = Vec::with_capacity(4096);
    for i in 0..=255u8 {
        ring.extend(std::iter::repeat_n(i, 13));
    }
    ring.extend(0..=255u8);
    ring.extend((0..=255u8).rev());
    ring.extend(std::iter::repeat_n(0u8, 128));
    ring.extend(std::iter::repeat_n(b' ', 110));
    ring.extend(std::iter::repeat_n(0u8, 18));
    ring
}

// ── Zoo's LZW ───────────────────────────────────────────────────────────────────────
//
// Codes are read least significant bit first and grow from 9 to 13 bits. Codes 0 to
// 255 are bytes, 256 clears the table and goes back to 9 bits, 257 ends the member, and
// the table's entries start at 258. It differs from the other methods in three ways:
//
// - the end code ends the stream, not the member's size: the size is only a limit;
// - a code starts only with all its bits at hand, before and after the input ends, so
//   no zero bytes are read past it;
// - damage raises once the output decoded before it is handed over.

const ZOO_CLEAR: u32 = 256;
const ZOO_END: u32 = 257;
const ZOO_FIRST_ENTRY: usize = 258;
const ZOO_MIN_BITS: u32 = 9;
const ZOO_MAX_BITS: u32 = 13;
const ZOO_MAX_CODES: usize = 1 << ZOO_MAX_BITS;

#[derive(Clone)]
struct ZooLzw {
    /// The end code was read.
    ended: bool,
    width: u32,
    next: usize,
    /// The code before, or `None` after a clear.
    previous: Option<usize>,
    /// An entry is its prefix's code and one byte; `length` counts its bytes.
    prefix: Vec<u16>,
    suffix: Vec<u8>,
    length: Vec<u16>,
    /// The damage met after output that is not handed over yet.
    damage: Option<DecodeError>,
}

impl ZooLzw {
    fn new() -> Self {
        let mut length = vec![0; ZOO_MAX_CODES];
        length[..256].fill(1);
        ZooLzw {
            ended: false,
            width: ZOO_MIN_BITS,
            next: ZOO_FIRST_ENTRY,
            previous: None,
            prefix: vec![0; ZOO_MAX_CODES],
            suffix: vec![0; ZOO_MAX_CODES],
            length,
            damage: None,
        }
    }

    /// Append the bytes of `code` (not the clear or the end code) to `out`, at most
    /// `left`, and make the entry it completes.
    fn expand(&mut self, code: usize, out: &mut Vec<u8>, left: u64) -> Result<()> {
        let length = match self.previous {
            None if code > 0xFF => {
                return corrupt(format!(
                    "the Zoo LZW data has code {code} where a byte must be"
                ));
            }
            None => 1,
            Some(_) if code > self.next => {
                return corrupt(format!(
                    "the Zoo LZW data has code {code}, and the table ends at {}",
                    self.next - 1
                ));
            }
            // The entry this code is about to make: the one before it, then that one's
            // first byte.
            Some(previous) if code == self.next => usize::from(self.length[previous]) + 1,
            Some(_) => usize::from(self.length[code]),
        };
        if length as u64 > left {
            return corrupt("the Zoo LZW data decodes to more than the member's size");
        }
        let start = out.len();
        out.resize(start + length, 0);
        let bytes = &mut out[start..];
        let (mut at, mut end) = (code, length);
        if code == self.next {
            end -= 1;
            at = self.previous.unwrap_or(0);
        }
        // An entry is as long as its chain of prefixes, so the walk fills `bytes`.
        for byte in bytes[1..end].iter_mut().rev() {
            *byte = self.suffix[at];
            at = usize::from(self.prefix[at]);
        }
        let first = at as u8;
        bytes[0] = first;
        bytes[end..].fill(first);
        if let Some(previous) = self.previous {
            if self.next < ZOO_MAX_CODES {
                self.prefix[self.next] = previous as u16;
                self.suffix[self.next] = first;
                self.length[self.next] = self.length[previous] + 1;
                self.next += 1;
                if self.next == 1 << self.width && self.width < ZOO_MAX_BITS {
                    self.width += 1;
                }
            }
        }
        self.previous = Some(code);
        Ok(())
    }
}

#[derive(Clone)]
enum Family {
    /// The static-Huffman methods, with `params`, `block_left`, `commands` and
    /// `offsets`.
    Static,
    Lh1(Box<Lh1Tree>),
    Lzs(Ring),
    Lz5(Ring),
    Arj4,
    ZooLzw(Box<ZooLzw>),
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
    family: Family,
    params: Method,
    ring: usize,
    /// Output kept behind the output handed over.
    history: usize,
    /// Output bytes not yet decoded.
    left: u64,
    /// The last command went past the member's size.
    overran: bool,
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
        // The older methods have no tables: their `params` go unused.
        let unused = Method {
            window_bits: 0,
            offset_bits: 0,
            codes: 0,
            lhark: false,
        };
        let ring = |bytes, at| Ring {
            bytes,
            at,
            flags: 0,
            flag_bits: 0,
        };
        let (family, params, label, history, prefill) = match name {
            "-lh1-" => (
                Family::Lh1(Box::new(Lh1Tree::new())),
                unused,
                name,
                LH1_WINDOW,
                LH1_WINDOW,
            ),
            "-lzs-" => (
                Family::Lzs(ring(vec![b' '; 2048], 2048 - 17)),
                unused,
                name,
                0,
                0,
            ),
            "-lz5-" => (Family::Lz5(ring(lz5_ring(), 4096 - 18)), unused, name, 0, 0),
            "arj4" => (Family::Arj4, unused, "ARJ method 4", ARJ4_DICTIONARY, 0),
            "zoo_lzw" => (
                Family::ZooLzw(Box::new(ZooLzw::new())),
                unused,
                "Zoo LZW",
                0,
                0,
            ),
            _ => {
                let params = method(name)?;
                let window = 1usize << params.window_bits;
                (Family::Static, params, name, window, window)
            }
        };
        Some(LzhDecoder {
            name: label.to_string(),
            family,
            params,
            ring: 1usize << params.window_bits,
            history,
            left: size,
            overran: false,
            out: vec![b' '; prefill],
            start: prefill,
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

    /// Every byte of the member is decoded.
    fn done(&self) -> bool {
        match &self.family {
            Family::ZooLzw(lzw) => lzw.ended,
            _ => self.left == 0,
        }
    }

    pub fn eof(&self) -> bool {
        self.done() && self.held() == 0
    }

    /// At `eof`, whether the last command ended with the member and nothing but zero
    /// bits is left of the input given. A static-Huffman block that goes on past the
    /// member's size is leftover input too, even when its commands take no bits.
    pub fn ends_clean(&self) -> bool {
        // `-lh4-` to `arj4` keep bits that were read above the unread ones.
        let rest = self.bits & ((1u64 << self.nbits) - 1);
        self.eof()
            && !self.overran
            && self.block_left == 0
            && rest == 0
            && self.input[self.cursor..].iter().all(|&byte| byte == 0)
    }

    fn available(&self) -> u64 {
        // Before the end of the input the bit reader never passes it.
        self.given.saturating_sub(self.consumed())
    }

    fn consumed(&self) -> u64 {
        self.loaded - u64::from(self.nbits)
    }

    pub fn needs_input(&self) -> bool {
        if self.ended || self.done() || self.held() != 0 {
            return false;
        }
        // Damage that waits needs no input: the next call raises it.
        if matches!(&self.family, Family::ZooLzw(lzw) if lzw.damage.is_some()) {
            return false;
        }
        self.available() < self.need()
    }

    /// Bits of input the next step starts only with, before the input ends.
    fn need(&self) -> u64 {
        match &self.family {
            Family::Static if self.block_left == 0 => HEADER_BITS,
            Family::Static => COMMAND_BITS,
            Family::Lh1(_) => LH1_COMMAND_BITS,
            Family::Lzs(_) => LZS_COMMAND_BITS,
            Family::Lz5(_) => LZ5_COMMAND_BITS,
            Family::Arj4 => ARJ4_COMMAND_BITS,
            Family::ZooLzw(lzw) => u64::from(lzw.width),
        }
    }

    /// Decode until `want` bytes wait, then hand over at most `want`.
    pub fn output(&mut self, want: usize) -> Result<Vec<u8>> {
        if self.held() < want && !self.done() {
            self.decode(want)?;
        }
        let n = want.min(self.held());
        let data = self.out[self.start..self.start + n].to_vec();
        self.start += n;
        // Drop handed-over output beyond the history.
        if self.start > self.history + (1 << 18) {
            let cut = self.start - self.history;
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
        match self.family {
            Family::Static => {}
            Family::ZooLzw(_) => return self.decode_zoo_lzw(want),
            _ => return self.decode_older(want),
        }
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
                self.overran = true;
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
    // ── The older methods ────────────────────────────────────────────────────────────

    /// Decode an older method's commands until `want` bytes wait from `start`, the
    /// member ends, or the input given before its end may not reach through the next
    /// command.
    fn decode_older(&mut self, want: usize) -> Result<()> {
        let target = self.start.saturating_add(want);
        let before = self.out.len();
        let member_end = before.saturating_add(usize::try_from(self.left).unwrap_or(usize::MAX));
        let stop = target.min(member_end);
        let mut family = std::mem::replace(&mut self.family, Family::Arj4);
        let result = match &mut family {
            Family::Lh1(tree) => self.lh1_until(stop, tree),
            Family::Lzs(ring) => self.lzs_until(stop, ring),
            Family::Lz5(ring) => self.lz5_until(stop, ring),
            Family::Arj4 => self.arj4_until(stop),
            Family::Static | Family::ZooLzw(_) => unreachable!("decode() has these"),
        };
        self.family = family;
        result?;
        let produced = (self.out.len() - before) as u64;
        if produced > self.left {
            // The last command ran past the member's end: cut what it wrote there.
            self.out.truncate(member_end);
            self.left = 0;
            self.overran = true;
        } else {
            self.left -= produced;
        }
        // Refuse output that needed the zero bytes past the input.
        self.check_overread()
    }

    /// Whether a command of at most `need` bits may start: `Ok(false)` before the end
    /// of the input when the input given may not reach through it, `Truncated` after
    /// it when the command starts past the input.
    #[inline]
    fn command_ready(&self, need: u64) -> Result<bool> {
        if self.ended {
            if self.consumed() > self.given {
                return Err(self.truncated_error());
            }
        } else if self.available() < need {
            return Ok(false);
        }
        Ok(true)
    }

    #[inline]
    fn bit(&mut self) -> u32 {
        self.refill(1);
        self.nbits -= 1;
        ((self.bits >> self.nbits) & 1) as u32
    }

    /// A match of `count` bytes `distance` back in the output (at most its length).
    #[inline]
    fn copy_match(&mut self, distance: usize, count: usize) {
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

    fn lh1_until(&mut self, stop: usize, tree: &mut Lh1Tree) -> Result<()> {
        let t = LH1_NODES as u32;
        while self.out.len() < stop {
            if !self.command_ready(LH1_COMMAND_BITS)? {
                break;
            }
            let mut c = tree.son[LH1_ROOT];
            while c < t {
                c = tree.son[(c + self.bit()) as usize];
            }
            let c = (c - t) as usize;
            tree.update(c);
            if c < 256 {
                self.out.push(c as u8);
                continue;
            }
            self.refill(14);
            let high = LH1_HIGH.high[((self.bits >> (self.nbits - 8)) & 0xFF) as usize];
            self.nbits -= u32::from(LH1_HIGH.bits[high as usize]) + 6;
            let low = ((self.bits >> self.nbits) & 0x3F) as usize;
            let distance = ((high as usize) << 6 | low) + 1;
            self.copy_match(distance, c - 253);
        }
        Ok(())
    }

    fn lzs_until(&mut self, stop: usize, ring: &mut Ring) -> Result<()> {
        const MASK: usize = 2048 - 1;
        while self.out.len() < stop {
            if !self.command_ready(LZS_COMMAND_BITS)? {
                break;
            }
            if self.read(1) == 1 {
                let byte = self.read(8) as u8;
                self.out.push(byte);
                ring.bytes[ring.at] = byte;
                ring.at = (ring.at + 1) & MASK;
                continue;
            }
            let command = self.read(15) as usize;
            let pos = command >> 4;
            for k in 0..(command & 15) + 2 {
                let byte = ring.bytes[(pos + k) & MASK];
                self.out.push(byte);
                ring.bytes[ring.at] = byte;
                ring.at = (ring.at + 1) & MASK;
            }
        }
        Ok(())
    }

    fn lz5_until(&mut self, stop: usize, ring: &mut Ring) -> Result<()> {
        const MASK: usize = 4096 - 1;
        while self.out.len() < stop {
            if !self.command_ready(LZ5_COMMAND_BITS)? {
                break;
            }
            if ring.flag_bits == 0 {
                ring.flags = self.read(8);
                ring.flag_bits = 8;
            }
            let flag = ring.flags & 1;
            ring.flags >>= 1;
            ring.flag_bits -= 1;
            if flag == 1 {
                let byte = self.read(8) as u8;
                self.out.push(byte);
                ring.bytes[ring.at] = byte;
                ring.at = (ring.at + 1) & MASK;
                continue;
            }
            let low = self.read(8) as usize;
            let high = self.read(8) as usize;
            let pos = (high & 0xF0) << 4 | low;
            for k in 0..(high & 15) + 3 {
                let byte = ring.bytes[(pos + k) & MASK];
                self.out.push(byte);
                ring.bytes[ring.at] = byte;
                ring.at = (ring.at + 1) & MASK;
            }
        }
        Ok(())
    }

    /// An ARJ method 4 length or distance code: unary width bits from `first` to
    /// `last`, then the value's bits.
    fn arj4_code(&mut self, first: u32, last: u32) -> u32 {
        let mut plus = 0;
        let mut width = first;
        while width < last {
            if self.read(1) == 0 {
                break;
            }
            plus += 1 << width;
            width += 1;
        }
        self.read(width) + plus
    }

    fn arj4_until(&mut self, stop: usize) -> Result<()> {
        while self.out.len() < stop {
            if !self.command_ready(ARJ4_COMMAND_BITS)? {
                break;
            }
            let length = self.arj4_code(0, 7);
            if length == 0 {
                let byte = self.read(8) as u8;
                self.out.push(byte);
                continue;
            }
            let count = (length - 1) as usize + THRESHOLD;
            let distance = self.arj4_code(9, 13) as usize + 1;
            if distance > self.out.len() {
                return corrupt(format!(
                    "ARJ method 4 match reaches {distance} bytes back, before the start of \
                     the output ({} bytes)",
                    self.out.len()
                ));
            }
            self.copy_match(distance, count);
        }
        Ok(())
    }
    // ── Zoo's LZW ────────────────────────────────────────────────────────────────────

    fn decode_zoo_lzw(&mut self, want: usize) -> Result<()> {
        let target = self.start.saturating_add(want);
        let mut family = std::mem::replace(&mut self.family, Family::Arj4);
        if let Family::ZooLzw(lzw) = &mut family {
            if lzw.damage.is_none() {
                lzw.damage = self.zoo_lzw_until(target, lzw).err();
            }
            if let (Some(damage), 0) = (&lzw.damage, self.held()) {
                let damage = damage.clone();
                self.family = family;
                return Err(damage);
            }
        }
        self.family = family;
        Ok(())
    }

    fn zoo_lzw_until(&mut self, stop: usize, lzw: &mut ZooLzw) -> Result<()> {
        while self.out.len() < stop {
            if self.nbits < lzw.width {
                while self.nbits < 56 && self.cursor < self.input.len() {
                    self.bits |= u64::from(self.input[self.cursor]) << self.nbits;
                    self.cursor += 1;
                    self.nbits += 8;
                    self.loaded += 8;
                }
                if self.nbits < lzw.width {
                    if self.ended {
                        return Err(DecodeError::Truncated(
                            "the Zoo LZW data ends before its end code".into(),
                        ));
                    }
                    break;
                }
            }
            let code = (self.bits & ((1u64 << lzw.width) - 1)) as u32;
            self.bits >>= lzw.width;
            self.nbits -= lzw.width;
            if code == ZOO_END {
                lzw.ended = true;
                break;
            }
            if code == ZOO_CLEAR {
                lzw.width = ZOO_MIN_BITS;
                lzw.next = ZOO_FIRST_ENTRY;
                lzw.previous = None;
                continue;
            }
            let before = self.out.len();
            lzw.expand(code as usize, &mut self.out, self.left)?;
            self.left -= (self.out.len() - before) as u64;
        }
        Ok(())
    }
}
