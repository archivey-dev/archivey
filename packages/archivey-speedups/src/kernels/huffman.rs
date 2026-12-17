//! Canonical Huffman decoding tables read most significant bit first, shared by the
//! LZX and LZH kernels: a port of archivey's `huffman_table.build_table` (which
//! `lzh_decoder.py` keeps a copy of).

use crate::kernels::error::{DecodeError, Result};

pub const MAX_CODE: u32 = 16;
pub const ROOT_BITS: u32 = 10;

fn corrupt<T, E>(msg: impl Into<String>) -> Result<T, E> {
    Err(DecodeError::Corrupt(msg.into()))
}

/// A two-level decoding table, as in the Python decoder: a root entry
/// `symbol << 5 | length`, or `!(start << 5 | bits)` pointing to a sub-table.
#[derive(Clone)]
pub struct Tree {
    pub table: Vec<i32>,
    pub root: u32,
}

/// The decoding table for the canonical code of `lengths[:count]`, as archivey's
/// shared `huffman_table.build_table`; its errors name the tree `"{name} {what}"`.
/// A length above 16 (an LZX delta that wrapped below 0) gives its symbol no code, as
/// in lzxd. With `may_be_empty`, `None` for a tree whose lengths are all 0; any other
/// empty tree, and a code that overfills or underfills the code space, is damage.
pub fn build_table<E>(
    lengths: &[u8],
    count: usize,
    name: &str,
    what: &str,
    may_be_empty: bool,
) -> Result<Option<Tree>, E> {
    let mut by_length: [Vec<usize>; (MAX_CODE + 1) as usize] = Default::default();
    let mut nonzero = false;
    for (symbol, &len) in lengths[..count].iter().enumerate() {
        if len != 0 {
            nonzero = true;
            if u32::from(len) <= MAX_CODE {
                by_length[len as usize].push(symbol);
            }
        }
    }
    if !nonzero {
        if may_be_empty {
            return Ok(None);
        }
        return corrupt(format!("{name} {what} tree has no codes"));
    }
    let longest = (1..=MAX_CODE as usize)
        .rev()
        .find(|&n| !by_length[n].is_empty())
        .unwrap_or(0);
    if longest == 0 {
        return corrupt(format!("{name} {what} tree does not fill its code space"));
    }
    let root = (longest as u32).min(ROOT_BITS);
    let full: u64 = 1 << MAX_CODE;
    let shift = MAX_CODE - root;
    let mut pos: u64 = 0;
    let mut table = vec![0i32; 1 << root];
    let mut long_codes: Vec<(u64, u32, usize)> = Vec::new();
    for length in 1..=longest as u32 {
        let span: u64 = 1 << (MAX_CODE - length);
        let symbols = &by_length[length as usize];
        if pos + span * symbols.len() as u64 > full {
            return corrupt(format!("{name} {what} tree overfills its code space"));
        }
        if length <= root {
            let fill = 1usize << (root - length);
            for &symbol in symbols {
                let at = (pos >> shift) as usize;
                let v = ((symbol as i32) << 5) | length as i32;
                table[at..at + fill].fill(v);
                pos += span;
            }
        } else {
            for &symbol in symbols {
                long_codes.push((pos, length, symbol));
                pos += span;
            }
        }
    }
    if pos != full {
        return corrupt(format!("{name} {what} tree does not fill its code space"));
    }
    let low: u64 = (1 << shift) - 1;
    let mut i = 0;
    while i < long_codes.len() {
        let prefix = long_codes[i].0 >> shift;
        let mut j = i;
        while j + 1 < long_codes.len() && long_codes[j + 1].0 >> shift == prefix {
            j += 1;
        }
        let bits = long_codes[j].1 - root;
        let start = table.len();
        table.resize(start + (1 << bits), 0);
        table[prefix as usize] = !(((start as i32) << 5) | bits as i32);
        for &(code_pos, length, symbol) in &long_codes[i..=j] {
            let at = start + ((code_pos & low) >> (shift - bits)) as usize;
            let fill = 1usize << (root + bits - length);
            let v = ((symbol as i32) << 5) | (length - root) as i32;
            table[at..at + fill].fill(v);
        }
        i = j + 1;
    }
    Ok(Some(Tree { table, root }))
}
