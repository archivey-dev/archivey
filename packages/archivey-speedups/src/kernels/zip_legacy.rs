//! The DOS-era ZIP methods: Shrink (1), Reduce (2 to 5), Implode (6) and PKWARE DCL
//! Implode (10). A port of `archivey_legacy_formats/zip_methods_decoder.py`, with the same checks,
//! the same messages and the same calls:
//!
//! - `decompress` decodes as far as the input given goes and stops at the first
//!   symbol it cannot finish. The Python decoder is a generator that waits inside
//!   that symbol; this one goes back to the symbol's start and decodes it again from
//!   there with the next input. Both read the input a byte at a time as the bits are
//!   needed (DCL Implode's code lookup reads ahead up to 13 bits), so both stop with
//!   the same bytes read, and give the same `unused_data`.
//! - `max_length` stops decoding after the first symbol that fills it.
//! - A corrupt symbol after some output is raised once that output is handed out, and
//!   again by every later call.
//! - `end_input` marks the end of the input and raises `Truncated` when the stream
//!   cannot end there.
//!
//! Allocation: the output a call holds, the window (at most 8 KiB, 4 times over
//! before a trim), and Shrink's table of 8 192 slots.

use std::cmp::Reverse;
use std::collections::BinaryHeap;
use std::sync::OnceLock;

use crate::kernels::error::{DecodeError, Result};

/// Why a symbol stopped.
enum Halt {
    /// The input given ends inside it: go back to its start and wait for more.
    Stall,
    /// The input ended (`end_input`) inside it.
    Ended,
    Corrupt(String),
}

type Step<T> = std::result::Result<T, Halt>;

fn bad<T>(message: impl Into<String>) -> Step<T> {
    Err(Halt::Corrupt(message.into()))
}

/// What one symbol did.
enum Unit {
    /// Read input, gave no output.
    Quiet,
    /// Gave output.
    Emitted,
    /// The stream ended.
    Finished,
}

/// The input, read least significant bit first, a byte at a time as bits are needed.
struct Input {
    data: Vec<u8>,
    /// Bytes of `data` moved into the bit buffer.
    loaded: usize,
    bits: u64,
    nbits: u32,
    ended: bool,
}

#[derive(Clone, Copy)]
struct Mark {
    bits: u64,
    nbits: u32,
    loaded: usize,
}

impl Input {
    fn mark(&self) -> Mark {
        Mark {
            bits: self.bits,
            nbits: self.nbits,
            loaded: self.loaded,
        }
    }

    fn back_to(&mut self, mark: Mark) {
        self.bits = mark.bits;
        self.nbits = mark.nbits;
        self.loaded = mark.loaded;
    }

    #[inline]
    fn load(&mut self) -> bool {
        if self.loaded < self.data.len() {
            self.bits |= u64::from(self.data[self.loaded]) << self.nbits;
            self.loaded += 1;
            self.nbits += 8;
            true
        } else {
            false
        }
    }

    /// `n` bits buffered, or why not.
    #[inline]
    fn need(&mut self, n: u32) -> Step<()> {
        while self.nbits < n {
            if !self.load() {
                return Err(if self.ended { Halt::Ended } else { Halt::Stall });
            }
        }
        Ok(())
    }

    #[inline]
    fn take(&mut self, n: u32) -> u32 {
        let value = (self.bits & ((1u64 << n) - 1)) as u32;
        self.bits >>= n;
        self.nbits -= n;
        value
    }

    #[inline]
    fn read(&mut self, n: u32) -> Step<u32> {
        self.need(n)?;
        Ok(self.take(n))
    }
}

/// Output decoded but not yet handed out, and the total decoded.
struct Output {
    pending: Vec<u8>,
    start: usize,
    produced: u64,
}

impl Output {
    fn held(&self) -> usize {
        self.pending.len() - self.start
    }

    fn emit(&mut self, data: &[u8]) {
        self.pending.extend_from_slice(data);
        self.produced += data.len() as u64;
    }

    fn hand_out(&mut self, max_length: i64) -> Vec<u8> {
        let held = self.held();
        let n = if max_length < 0 || max_length as u64 >= held as u64 {
            held
        } else {
            max_length as usize
        };
        let data = self.pending[self.start..self.start + n].to_vec();
        self.start += n;
        if self.start == self.pending.len() {
            self.pending.clear();
            self.start = 0;
        } else if self.start >= 1 << 16 {
            self.pending.drain(..self.start);
            self.start = 0;
        }
        data
    }
}

/// Append a match, reading zeros before the first output byte (Implode and Reduce).
fn copy_match(history: &mut Vec<u8>, distance: usize, mut count: usize) {
    if distance > history.len() {
        let zeros = count.min(distance - history.len());
        history.resize(history.len() + zeros, 0);
        count -= zeros;
        if count == 0 {
            return;
        }
    }
    let from = history.len() - distance;
    if count <= distance {
        history.extend_from_within(from..from + count);
    } else {
        for k in 0..count {
            let byte = history[from + k];
            history.push(byte);
        }
    }
}

// ── Shrink (method 1) ───────────────────────────────────────────────────────────────

const SHRINK_MAX_WIDTH: u32 = 13;
const SHRINK_TABLE: usize = 1 << SHRINK_MAX_WIDTH;
const SHRINK_CONTROL: u32 = 256;
const SHRINK_FIRST_FREE: usize = 257;

/// LZW whose code 256 is followed by a control code (1 widen, 2 partial clear). Each
/// code's string is walked from its slot's parents: the Python decoder keeps the
/// strings, which give the same bytes (a slot with children is never freed).
struct Shrink {
    parent: Vec<i32>,
    suffix: Vec<u8>,
    used: Vec<bool>,
    /// Freed slots, lowest first; then the slots never used, from `fresh`.
    freed: BinaryHeap<Reverse<u16>>,
    fresh: usize,
    /// Pointers to each slot from other slots, and the used slots above 256 none
    /// points to (`in_leaves`; `leaves` may hold a slot twice or after it left).
    children: Vec<u32>,
    leaves: Vec<u16>,
    in_leaves: Vec<bool>,
    width: u32,
    prev: i32,
    prev_str: Vec<u8>,
    scratch: Vec<u8>,
    control: bool,
}

impl Shrink {
    fn new() -> Self {
        let mut used = vec![false; SHRINK_TABLE];
        used[..SHRINK_FIRST_FREE].fill(true);
        Shrink {
            parent: vec![-1; SHRINK_TABLE],
            suffix: vec![0; SHRINK_TABLE],
            used,
            freed: BinaryHeap::new(),
            fresh: SHRINK_FIRST_FREE,
            children: vec![0; SHRINK_TABLE],
            leaves: Vec::new(),
            in_leaves: vec![false; SHRINK_TABLE],
            width: 9,
            prev: -1,
            prev_str: Vec::new(),
            scratch: Vec::new(),
            control: false,
        }
    }

    fn add_leaf(&mut self, slot: usize) {
        if !self.in_leaves[slot] {
            self.in_leaves[slot] = true;
            self.leaves.push(slot as u16);
        }
    }

    fn partial_clear(&mut self) {
        let gone = std::mem::take(&mut self.leaves);
        for slot in gone {
            let slot = slot as usize;
            if !self.in_leaves[slot] {
                continue; // left the set, or met already
            }
            self.in_leaves[slot] = false;
            self.used[slot] = false;
            self.freed.push(Reverse(slot as u16));
            let up = self.parent[slot];
            if up > 255 {
                let up = up as usize;
                self.children[up] -= 1;
                // A parent the clear left a leaf goes at the next one.
                if self.children[up] == 0 && self.used[up] {
                    self.add_leaf(up);
                }
            }
        }
    }

    fn unit(
        &mut self,
        inp: &mut Input,
        out: &mut Output,
        size: Option<u64>,
        truncation: &mut Option<&'static str>,
    ) -> Step<Unit> {
        if size.is_some_and(|size| out.produced >= size) {
            return Ok(Unit::Finished);
        }
        while inp.nbits < self.width {
            if inp.load() {
                continue;
            }
            if !inp.ended {
                return Err(Halt::Stall);
            }
            if self.control {
                *truncation = Some("the input ends inside a control code");
                return Err(Halt::Ended);
            }
            if size.is_some() {
                return Err(Halt::Ended);
            }
            if inp.nbits >= 8 {
                // A whole byte after the last code cannot be padding.
                *truncation = Some("the input ends inside a code");
            }
            return Ok(Unit::Finished);
        }
        let code = inp.take(self.width);

        if self.control {
            self.control = false;
            match code {
                1 => {
                    if self.width == SHRINK_MAX_WIDTH {
                        return bad("Shrink stream widens its codes past 13 bits");
                    }
                    self.width += 1;
                }
                2 => self.partial_clear(),
                _ => return bad(format!("Shrink stream has an unknown control code {code}")),
            }
            return Ok(Unit::Quiet);
        }
        if code == SHRINK_CONTROL {
            if self.prev < 0 {
                return bad("Shrink stream starts with a control code");
            }
            self.control = true;
            return Ok(Unit::Quiet);
        }

        let code = code as usize;
        let mut new: Option<usize> = None;
        if self.prev >= 0 {
            let slot = if let Some(Reverse(slot)) = self.freed.pop() {
                slot as usize
            } else if self.fresh < SHRINK_TABLE {
                self.fresh += 1;
                self.fresh - 1
            } else {
                return bad("Shrink stream's code table is full and was not cleared");
            };
            // Its last byte is the first of this code's string: for a code that
            // names the entry itself (KwKwK), the first of the previous string.
            let prev = self.prev as usize;
            self.used[slot] = true;
            self.parent[slot] = self.prev;
            self.suffix[slot] = self.prev_str[0];
            if prev > 255 {
                self.children[prev] += 1;
                self.in_leaves[prev] = false;
            }
            if self.children[slot] == 0 {
                self.add_leaf(slot);
            }
            new = Some(slot);
        } else if code > 255 {
            return bad("Shrink stream starts with an undefined code");
        }
        if !self.used[code] {
            return bad(format!("Shrink stream names the free code {code}"));
        }

        // The string goes into the previous string's buffer, which it then replaces.
        let mut entry = std::mem::take(&mut self.scratch);
        entry.clear();
        let mut walk = code;
        while walk > 255 {
            if !self.used[walk] || entry.len() >= SHRINK_TABLE {
                return bad("Shrink stream's code table links to a free code or loops");
            }
            entry.push(self.suffix[walk]);
            walk = self.parent[walk] as usize;
        }
        entry.push(walk as u8);
        entry.reverse();

        if let Some(slot) = new {
            self.suffix[slot] = entry[0];
        }
        self.prev = code as i32;
        out.emit(&entry);
        self.scratch = std::mem::replace(&mut self.prev_str, entry);
        Ok(Unit::Emitted)
    }
}

// ── Implode (method 6) ──────────────────────────────────────────────────────────────

/// A Shannon-Fano tree: for each code length, its codes (sorted) and their values.
struct SfTree {
    by_length: [Vec<(u16, u16)>; 17],
}

fn read_tree(inp: &mut Input, values: usize) -> Step<SfTree> {
    let count = inp.read(8)? + 1;
    let mut lengths: Vec<u32> = Vec::new();
    for _ in 0..count {
        let byte = inp.read(8)?;
        let run = (byte >> 4) + 1;
        lengths.extend(std::iter::repeat_n((byte & 0x0F) + 1, run as usize));
    }
    if lengths.len() != values {
        return bad(format!(
            "Implode tree has {} code lengths, expected {values}",
            lengths.len()
        ));
    }
    let mut order: Vec<usize> = (0..values).collect();
    order.sort_by_key(|&v| lengths[v]); // stable, as Python's sorted
    let mut tree = SfTree {
        by_length: Default::default(),
    };
    let mut code: u64 = 0;
    let mut step: u64 = 0;
    let mut last = 0;
    for &value in order.iter().rev() {
        code += step;
        let length = lengths[value];
        if length != last {
            last = length;
            step = 1 << (16 - length);
        }
        if code >= 1 << 16 {
            return bad("Implode tree's code lengths over-subscribe the codes");
        }
        tree.by_length[length as usize].push(((code >> (16 - length)) as u16, value as u16));
    }
    for codes in &mut tree.by_length {
        codes.sort_unstable();
    }
    Ok(tree)
}

fn read_symbol(inp: &mut Input, tree: &SfTree) -> Step<u32> {
    let mut acc: u16 = 0;
    for codes in &tree.by_length[1..] {
        acc = (acc << 1) | inp.read(1)? as u16;
        if let Ok(i) = codes.binary_search_by_key(&acc, |&(code, _)| code) {
            return Ok(u32::from(codes[i].1));
        }
    }
    bad("Implode stream has a code its tree does not define")
}

/// At the declared size: take the input left if it is one more zero literal, which a
/// ZIP writer of 1991 coded after a member's last byte, and stall while it may be.
fn skip_extra_zero(inp: &mut Input, literals: Option<&SfTree>) -> Step<()> {
    let end = inp.mark();
    if inp.ended && inp.loaded == inp.data.len() {
        return Ok(());
    }
    let zero = (|| {
        if inp.read(1)? == 0 {
            return Ok(false);
        }
        let byte = match literals {
            None => inp.read(8)?,
            Some(tree) => read_symbol(inp, tree)?,
        };
        Ok(byte == 0)
    })();
    let whole = inp.loaded == inp.data.len() && inp.loaded > end.loaded;
    match zero {
        Ok(true) if whole && inp.ended => Ok(()),
        // The caller goes back to the member's end and asks again with more input.
        Ok(true) if whole => Err(Halt::Stall),
        Err(Halt::Stall) => Err(Halt::Stall),
        _ => {
            inp.back_to(end);
            Ok(())
        }
    }
}

struct Implode {
    large_window: bool,
    literal_tree: bool,
    /// The shortest match, which a stored length counts from.
    min_match: u32,
    /// Refuse a last match past the size, and leave an extra zero literal after the end
    /// in `unused`.
    exact: bool,
    trees: Option<(Option<SfTree>, SfTree, SfTree)>,
    history: Vec<u8>,
}

impl Implode {
    fn unit(&mut self, inp: &mut Input, out: &mut Output, size: u64) -> Step<Unit> {
        let Some((literals, lengths, distances)) = &self.trees else {
            let literals = if self.literal_tree {
                Some(read_tree(inp, 256)?)
            } else {
                None
            };
            let lengths = read_tree(inp, 64)?;
            let distances = read_tree(inp, 64)?;
            self.trees = Some((literals, lengths, distances));
            return Ok(Unit::Quiet);
        };
        if out.produced >= size {
            if !self.exact {
                skip_extra_zero(inp, literals.as_ref())?;
            }
            return Ok(Unit::Finished);
        }
        let low_bits = if self.large_window { 7 } else { 6 };
        let min_match = self.min_match;
        let window = 1usize << (low_bits + 6);
        if inp.read(1)? == 1 {
            let byte = match literals {
                None => inp.read(8)?,
                Some(tree) => read_symbol(inp, tree)?,
            };
            self.history.push(byte as u8);
            out.emit(&[byte as u8]);
        } else {
            let low = inp.read(low_bits)?;
            let high = read_symbol(inp, distances)?;
            let distance = ((high << low_bits) | low) as usize + 1;
            let mut length = read_symbol(inp, lengths)?;
            if length == 63 {
                length += inp.read(8)?;
            }
            let length = u64::from(length + min_match);
            if self.exact && length > size - out.produced {
                return bad("Implode match runs past the size");
            }
            let length = length.min(size - out.produced) as usize;
            copy_match(&mut self.history, distance, length);
            out.emit(&self.history[self.history.len() - length..]);
        }
        if self.history.len() > 4 * window {
            self.history.drain(..self.history.len() - window);
        }
        Ok(Unit::Emitted)
    }
}

// ── Reduce (methods 2 to 5) ─────────────────────────────────────────────────────────

const REDUCE_INDEX_BITS: [u8; 33] = [
    8, 1, 1, 2, 2, 3, 3, 3, 3, 4, 4, 4, 4, 4, 4, 4, 4, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5,
    5,
];
const REDUCE_MAX_FOLLOWERS: u32 = 32;
const REDUCE_ESCAPE: u8 = 0x90;

struct Reduce {
    factor: u32,
    followers: Option<Vec<Vec<u8>>>,
    history: Vec<u8>,
    last: u8,
    state: u8,
    escaped: u32,
    length: u32,
}

impl Reduce {
    fn unit(&mut self, inp: &mut Input, out: &mut Output, size: u64) -> Step<Unit> {
        let Some(followers) = &self.followers else {
            let mut followers = vec![Vec::new(); 256];
            for byte in (0..256).rev() {
                let count = inp.read(6)?;
                if count > REDUCE_MAX_FOLLOWERS {
                    return bad(format!(
                        "Reduce follower set of byte {byte} has {count} entries, over 32"
                    ));
                }
                let mut members = Vec::with_capacity(count as usize);
                for _ in 0..count {
                    members.push(inp.read(8)? as u8);
                }
                followers[byte] = members;
            }
            self.followers = Some(followers);
            return Ok(Unit::Quiet);
        };
        if out.produced >= size {
            return Ok(Unit::Finished);
        }
        let length_bits = 8 - self.factor;
        let length_mask = (1u32 << length_bits) - 1;
        let window = (256usize << self.factor) + 256;
        let chosen = &followers[self.last as usize];
        let byte = if chosen.is_empty() || inp.read(1)? == 1 {
            inp.read(8)? as u8
        } else {
            let index = inp.read(u32::from(REDUCE_INDEX_BITS[chosen.len()]))? as usize;
            if index >= chosen.len() {
                return bad(format!(
                    "Reduce index {index} is past the {} followers of byte {}",
                    chosen.len(),
                    self.last
                ));
            }
            chosen[index]
        };
        self.last = byte;

        match self.state {
            0 => {
                if byte == REDUCE_ESCAPE {
                    self.state = 1;
                    return Ok(Unit::Quiet);
                }
                self.history.push(byte);
                out.emit(&[byte]);
            }
            1 => {
                if byte == 0 {
                    self.history.push(REDUCE_ESCAPE);
                    out.emit(&[REDUCE_ESCAPE]);
                    self.state = 0;
                } else {
                    self.escaped = u32::from(byte);
                    self.length = u32::from(byte) & length_mask;
                    self.state = if self.length == length_mask { 2 } else { 3 };
                    return Ok(Unit::Quiet);
                }
            }
            2 => {
                self.length += u32::from(byte);
                self.state = 3;
                return Ok(Unit::Quiet);
            }
            _ => {
                self.state = 0;
                let distance =
                    (((self.escaped >> length_bits) << 8) + u32::from(byte) + 1) as usize;
                let count = (u64::from(self.length) + 3).min(size - out.produced) as usize;
                copy_match(&mut self.history, distance, count);
                out.emit(&self.history[self.history.len() - count..]);
            }
        }
        if self.history.len() > 4 * window {
            self.history.drain(..self.history.len() - window);
        }
        Ok(Unit::Emitted)
    }
}

// ── DCL Implode (method 10) ─────────────────────────────────────────────────────────

const DCL_PEEK: u32 = 13;
const DCL_LENGTH_BASE: [u32; 16] = [3, 2, 4, 5, 6, 7, 8, 9, 10, 12, 16, 24, 40, 72, 136, 264];
const DCL_LENGTH_EXTRA: [u32; 16] = [0, 0, 0, 0, 0, 0, 0, 0, 1, 2, 3, 4, 5, 6, 7, 8];
const DCL_END: u32 = 519;

/// Code lengths from blast.c's run-length form: per byte, count less one (high
/// nibble) and length (low nibble).
fn dcl_lengths(packed: &[u8]) -> Vec<u32> {
    let mut lengths = Vec::new();
    for &byte in packed {
        lengths.extend(std::iter::repeat_n(
            u32::from(byte & 0x0F),
            (byte >> 4) as usize + 1,
        ));
    }
    lengths
}

/// A lookup over the next 13 input bits (LSB first): each entry the (symbol, code
/// length) whose code those bits start with. Each code bit is stored inverted, its
/// highest bit first.
fn dcl_table(lengths: &[u32]) -> Vec<(u16, u8)> {
    let mut table = vec![(0u16, 0u8); 1 << DCL_PEEK];
    let mut code: u32 = 0;
    let longest = lengths.iter().copied().max().unwrap_or(0);
    for length in 1..=longest {
        for (symbol, &symbol_length) in lengths.iter().enumerate() {
            if symbol_length != length {
                continue;
            }
            let inverted = code ^ ((1 << length) - 1);
            let mut first_bits = 0u32;
            for i in 0..length {
                first_bits |= ((inverted >> (length - 1 - i)) & 1) << i;
            }
            for rest in 0..(1u32 << (DCL_PEEK - length)) {
                table[(first_bits | (rest << length)) as usize] = (symbol as u16, length as u8);
            }
            code += 1;
        }
        code <<= 1;
    }
    table
}

struct DclTables {
    literals: Vec<(u16, u8)>,
    lengths: Vec<(u16, u8)>,
    distances: Vec<(u16, u8)>,
}

/// The format's fixed codes (from zlib's `contrib/blast/blast.c`, by Mark Adler, under
/// the zlib license).
fn dcl_tables() -> &'static DclTables {
    static TABLES: OnceLock<DclTables> = OnceLock::new();
    TABLES.get_or_init(|| {
        const LITERALS: [u8; 98] = [
            0x0b, 0x7c, 0x08, 0x07, 0x1c, 0x07, 0xbc, 0x0d, 0x4c, 0x04, 0x0a, 0x08, 0x0c, 0x0a,
            0x0c, 0x0a, 0x08, 0x17, 0x08, 0x09, 0x07, 0x06, 0x07, 0x08, 0x07, 0x06, 0x37, 0x08,
            0x17, 0x18, 0x0c, 0x0b, 0x07, 0x09, 0x0b, 0x0c, 0x06, 0x07, 0x16, 0x05, 0x07, 0x18,
            0x06, 0x0b, 0x09, 0x06, 0x07, 0x16, 0x07, 0x0b, 0x26, 0x07, 0x09, 0x08, 0x19, 0x0b,
            0x08, 0x0b, 0x09, 0x0c, 0x08, 0x0c, 0x05, 0x26, 0x05, 0x26, 0x05, 0x0b, 0x07, 0x05,
            0x06, 0x15, 0x06, 0x0a, 0x35, 0x08, 0x07, 0x18, 0x0a, 0x1b, 0x2c, 0xfd, 0xfd, 0xfd,
            0xfc, 0xfc, 0xfc, 0x0d, 0x0c, 0x2d, 0x0c, 0x2d, 0x0c, 0x3d, 0x0c, 0x2d, 0x2c, 0xad,
        ];
        DclTables {
            literals: dcl_table(&dcl_lengths(&LITERALS)),
            lengths: dcl_table(&dcl_lengths(&[2, 35, 36, 53, 38, 23])),
            distances: dcl_table(&dcl_lengths(&[2, 20, 53, 230, 247, 151, 248])),
        }
    })
}

/// One code of `table`. The bits not yet read look like zeros to the lookup, so its
/// answer stands once the code it finds fits in the bits that are there.
fn read_dcl_symbol(inp: &mut Input, table: &[(u16, u8)]) -> Step<u32> {
    while inp.nbits < DCL_PEEK && inp.load() {}
    let (symbol, length) = table[(inp.bits & ((1 << DCL_PEEK) - 1)) as usize];
    let length = u32::from(length);
    if length > inp.nbits {
        return Err(if inp.ended { Halt::Ended } else { Halt::Stall });
    }
    inp.take(length);
    Ok(u32::from(symbol))
}

struct Dcl {
    /// Literal mode and window bits, once the header is read.
    header: Option<(bool, u32)>,
    history: Vec<u8>,
    trimmed: u64,
}

impl Dcl {
    fn unit(&mut self, inp: &mut Input, out: &mut Output) -> Step<Unit> {
        let Some((coded, window_bits)) = self.header else {
            let coded = inp.read(8)?;
            if coded > 1 {
                return bad(format!(
                    "DCL Implode header has literal mode {coded}, not 0 or 1"
                ));
            }
            let window_bits = inp.read(8)?;
            if !(4..=6).contains(&window_bits) {
                return bad(format!(
                    "DCL Implode header has window size {window_bits}, not 4 to 6"
                ));
            }
            self.header = Some((coded == 1, window_bits));
            return Ok(Unit::Quiet);
        };
        let tables = dcl_tables();
        let window = 64usize << window_bits;
        if inp.read(1)? == 1 {
            let symbol = read_dcl_symbol(inp, &tables.lengths)? as usize;
            let extra = DCL_LENGTH_EXTRA[symbol];
            let mut length = DCL_LENGTH_BASE[symbol];
            if extra > 0 {
                length += inp.read(extra)?;
            }
            if length == DCL_END {
                return Ok(Unit::Finished);
            }
            let low_bits = if length == 2 { 2 } else { window_bits };
            let high = read_dcl_symbol(inp, &tables.distances)?;
            let low = inp.read(low_bits)?;
            let distance = u64::from((high << low_bits) + low + 1);
            let end = self.trimmed + self.history.len() as u64;
            if distance > end {
                return bad(format!(
                    "DCL Implode copy reaches {distance} bytes back, before the start of \
                     the output ({end} bytes)"
                ));
            }
            let length = length as usize;
            copy_match(&mut self.history, distance as usize, length);
            out.emit(&self.history[self.history.len() - length..]);
        } else {
            let byte = if coded {
                read_dcl_symbol(inp, &tables.literals)?
            } else {
                inp.read(8)?
            } as u8;
            self.history.push(byte);
            out.emit(&[byte]);
        }
        if self.history.len() > 4 * window {
            let cut = self.history.len() - window;
            self.trimmed += cut as u64;
            self.history.drain(..cut);
        }
        Ok(Unit::Emitted)
    }
}

// ── The decompressor ────────────────────────────────────────────────────────────────

/// Implode flag: the shortest match of PKZIP 1.01 and 1.02. In a bit ZIP leaves unused.
const EARLY: u32 = 0x8000;
/// Implode flag: refuse a last match past the size, and leave an extra zero literal
/// after the end in `unused`.
const EXACT: u32 = 0x4000;

enum Method {
    Shrink(Box<Shrink>),
    Implode(Box<Implode>),
    Reduce(Box<Reduce>),
    Dcl(Box<Dcl>),
}

/// Whether ZIP `method` is one this module decodes.
pub fn is_method(method: u32) -> bool {
    matches!(method, 1..=6 | 10)
}

pub struct LegacyDecoder {
    label: &'static str,
    method: Method,
    size: Option<u64>,
    inp: Input,
    out: Output,
    limit: i64,
    /// A corrupt symbol met with output held: raised once the output is gone, and by
    /// every call after.
    raise_after: Option<String>,
    paused: bool,
    done: bool,
    truncation: Option<&'static str>,
    unused: Vec<u8>,
}

impl LegacyDecoder {
    /// The decoder of ZIP `method` for `size` bytes (`None`: unknown); Implode reads
    /// bits 1 (8 KiB window) and 2 (literal tree) of `flags`, `EARLY` and `EXACT`. The
    /// caller checks the method (`is_method`) and that Reduce and Implode have a size.
    pub fn new(method: u32, size: Option<u64>, flags: u32) -> Self {
        let (label, method) = match method {
            1 => ("Shrink", Method::Shrink(Box::new(Shrink::new()))),
            6 => (
                "Implode",
                Method::Implode(Box::new(Implode {
                    large_window: flags & 0x2 != 0,
                    literal_tree: flags & 0x4 != 0,
                    // APPNOTE takes the shortest match from the literal-tree flag;
                    // PKZIP 1.01 and 1.02 took it from the window flag (`EARLY`).
                    min_match: if flags & (if flags & EARLY != 0 { 0x2 } else { 0x4 }) != 0 {
                        3
                    } else {
                        2
                    },
                    exact: flags & EXACT != 0,
                    trees: None,
                    history: Vec::new(),
                })),
            ),
            10 => (
                "DCL Implode",
                Method::Dcl(Box::new(Dcl {
                    header: None,
                    history: Vec::new(),
                    trimmed: 0,
                })),
            ),
            _ => (
                "Reduce",
                Method::Reduce(Box::new(Reduce {
                    factor: method - 1,
                    followers: None,
                    history: Vec::new(),
                    last: 0,
                    state: 0,
                    escaped: 0,
                    length: 0,
                })),
            ),
        };
        LegacyDecoder {
            label,
            method,
            size,
            inp: Input {
                data: Vec::new(),
                loaded: 0,
                bits: 0,
                nbits: 0,
                ended: false,
            },
            out: Output {
                pending: Vec::new(),
                start: 0,
                produced: 0,
            },
            limit: -1,
            raise_after: None,
            paused: false,
            done: false,
            truncation: None,
            unused: Vec::new(),
        }
    }

    fn unit(&mut self) -> Step<Unit> {
        let size = self.size;
        match &mut self.method {
            Method::Shrink(s) => s.unit(&mut self.inp, &mut self.out, size, &mut self.truncation),
            // Reduce and Implode are built with a size only.
            Method::Implode(s) => s.unit(&mut self.inp, &mut self.out, size.unwrap_or(0)),
            Method::Reduce(s) => s.unit(&mut self.inp, &mut self.out, size.unwrap_or(0)),
            Method::Dcl(s) => s.unit(&mut self.inp, &mut self.out),
        }
    }

    fn finish(&mut self) {
        self.done = true;
        self.paused = false;
        self.unused = self.inp.data[self.inp.loaded..].to_vec();
        self.inp.data = Vec::new();
        self.inp.loaded = 0;
    }

    /// Decode until the input runs out, the stream ends, or `limit` bytes are held.
    fn run(&mut self) -> std::result::Result<(), String> {
        if self.done {
            return Ok(());
        }
        loop {
            let mark = self.inp.mark();
            match self.unit() {
                Ok(Unit::Finished) => {
                    self.finish();
                    return Ok(());
                }
                Ok(Unit::Emitted) => {
                    if self.limit >= 0 && self.out.held() as u64 >= self.limit as u64 {
                        self.paused = true;
                        return Ok(());
                    }
                }
                Ok(Unit::Quiet) => {}
                Err(Halt::Stall) => {
                    self.inp.back_to(mark);
                    self.paused = false;
                    return Ok(());
                }
                Err(Halt::Ended) => {
                    self.truncation
                        .get_or_insert("the input ends inside a code");
                    self.finish();
                    return Ok(());
                }
                Err(Halt::Corrupt(message)) => return Err(message),
            }
        }
    }

    pub fn decompress(&mut self, data: &[u8], max_length: i64) -> Result<Vec<u8>> {
        if let Some(message) = &self.raise_after {
            if self.out.held() > 0 {
                return Ok(self.out.hand_out(max_length));
            }
            return Err(DecodeError::Corrupt(message.clone()));
        }
        if !data.is_empty() {
            if self.done {
                self.unused.extend_from_slice(data);
            } else {
                self.inp.data.drain(..self.inp.loaded);
                self.inp.loaded = 0;
                self.inp.data.extend_from_slice(data);
            }
        }
        if max_length < 0 || (self.out.held() as u64) < max_length as u64 {
            self.limit = max_length;
            if let Err(message) = self.run() {
                self.raise_after = Some(message.clone());
                if self.out.held() == 0 {
                    return Err(DecodeError::Corrupt(message));
                }
            }
        }
        Ok(self.out.hand_out(max_length))
    }

    /// The input ended: `Truncated` when the stream cannot end here.
    pub fn end_input(&mut self) -> Result<()> {
        if let Some(message) = &self.raise_after {
            return Err(DecodeError::Corrupt(message.clone()));
        }
        self.inp.ended = true;
        self.limit = -1;
        if let Err(message) = self.run() {
            self.raise_after = Some(message.clone());
            if self.out.held() == 0 {
                return Err(DecodeError::Corrupt(message));
            }
        }
        if let Some(truncation) = self.truncation {
            return Err(DecodeError::Truncated(format!(
                "{} stream is truncated ({truncation})",
                self.label
            )));
        }
        Ok(())
    }

    pub fn eof(&self) -> bool {
        self.done && self.truncation.is_none() && self.out.held() == 0
    }

    pub fn unused_data(&self) -> &[u8] {
        &self.unused
    }

    pub fn needs_input(&self) -> bool {
        self.raise_after.is_none() && self.out.held() == 0 && !self.paused
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn dcl_tables_are_complete() {
        let t = dcl_tables();
        for table in [&t.literals, &t.lengths, &t.distances] {
            assert!(table.iter().all(|&(_, length)| length > 0));
        }
    }
}
