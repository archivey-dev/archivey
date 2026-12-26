//! CRC-32C with the processor's own instruction, about 10 times faster than the tables
//! in `kernels/crc32c.rs`, which every other processor uses.
//!
//! This module is outside `kernels`, which forbids `unsafe` code: a function compiled
//! for an instruction that not every processor has can only be called in an `unsafe`
//! block. That call, written once for x86-64 and once for ARM64, is the only `unsafe`
//! code here, and it runs right after the check that this processor has the
//! instruction. The function itself is safe Rust.

/// The CRC of `data`, continuing from `crc` (0 to start), or `None` where the processor
/// has no instruction for it.
pub fn crc32c(data: &[u8], crc: u32) -> Option<u32> {
    #[cfg(target_arch = "x86_64")]
    if std::arch::is_x86_feature_detected!("sse4.2") {
        // SAFETY: this processor has SSE4.2, the only feature the function needs.
        return Some(unsafe { cpu::update(data, crc) });
    }
    #[cfg(target_arch = "aarch64")]
    if std::arch::is_aarch64_feature_detected!("crc") {
        // SAFETY: this processor has the CRC extension, the only feature the function
        // needs.
        return Some(unsafe { cpu::update(data, crc) });
    }
    let _ = (data, crc);
    None
}

#[cfg(any(target_arch = "x86_64", target_arch = "aarch64"))]
mod cpu {
    #[cfg(target_arch = "aarch64")]
    use std::arch::aarch64::{__crc32cb, __crc32cd};
    #[cfg(target_arch = "x86_64")]
    use std::arch::x86_64::{_mm_crc32_u64, _mm_crc32_u8};

    const POLY: u32 = 0x82F6_3B78;
    /// The bytes of one of the three parts that are computed side by side.
    const PART: usize = 1024;

    /// `SKIP[i][b]`: what `PART` zero bytes after it make of a CRC whose byte `i` is `b`
    /// and whose other bytes are 0.
    static SKIP: [[u32; 256]; 4] = {
        let mut bits = [0u32; 32];
        let mut i = 0;
        while i < 32 {
            let mut c = 1u32 << i;
            let mut k = 0;
            while k < PART * 8 {
                c = if c & 1 != 0 { (c >> 1) ^ POLY } else { c >> 1 };
                k += 1;
            }
            bits[i] = c;
            i += 1;
        }
        let mut t = [[0u32; 256]; 4];
        let mut i = 0;
        while i < 32 {
            let mut b = 0;
            while b < 256 {
                if b >> (i % 8) & 1 != 0 {
                    t[i / 8][b] ^= bits[i];
                }
                b += 1;
            }
            i += 1;
        }
        t
    };

    fn skip_part(crc: u32) -> u32 {
        let [a, b, c, d] = crc.to_le_bytes();
        SKIP[0][usize::from(a)]
            ^ SKIP[1][usize::from(b)]
            ^ SKIP[2][usize::from(c)]
            ^ SKIP[3][usize::from(d)]
    }

    #[cfg(target_arch = "x86_64")]
    #[inline]
    #[target_feature(enable = "sse4.2")]
    fn eight(crc: u32, bytes: &[u8; 8]) -> u32 {
        _mm_crc32_u64(u64::from(crc), u64::from_le_bytes(*bytes)) as u32
    }

    #[cfg(target_arch = "x86_64")]
    #[inline]
    #[target_feature(enable = "sse4.2")]
    fn one(crc: u32, byte: u8) -> u32 {
        _mm_crc32_u8(crc, byte)
    }

    #[cfg(target_arch = "aarch64")]
    #[inline]
    #[target_feature(enable = "crc")]
    fn eight(crc: u32, bytes: &[u8; 8]) -> u32 {
        __crc32cd(crc, u64::from_le_bytes(*bytes))
    }

    #[cfg(target_arch = "aarch64")]
    #[inline]
    #[target_feature(enable = "crc")]
    fn one(crc: u32, byte: u8) -> u32 {
        __crc32cb(crc, byte)
    }

    /// The instruction takes about three cycles, but a new one can start in each, so
    /// three parts are computed side by side and then joined.
    #[cfg_attr(target_arch = "x86_64", target_feature(enable = "sse4.2"))]
    #[cfg_attr(target_arch = "aarch64", target_feature(enable = "crc"))]
    pub fn update(data: &[u8], crc: u32) -> u32 {
        let mut crc = !crc;
        let (groups, rest) = data.as_chunks::<{ 3 * PART }>();
        for group in groups {
            let (steps, _) = group.as_chunks::<8>();
            let (first, others) = steps.split_at(PART / 8);
            let (second, third) = others.split_at(PART / 8);
            let (mut crc2, mut crc3) = (0, 0);
            for ((a, b), c) in first.iter().zip(second).zip(third) {
                crc = eight(crc, a);
                crc2 = eight(crc2, b);
                crc3 = eight(crc3, c);
            }
            crc = skip_part(skip_part(crc) ^ crc2) ^ crc3;
        }
        let (steps, rest) = rest.as_chunks::<8>();
        for step in steps {
            crc = eight(crc, step);
        }
        for &b in rest {
            crc = one(crc, b);
        }
        !crc
    }
}

#[cfg(test)]
mod tests {
    use crate::kernels::crc32c::crc32c as tables;

    #[test]
    fn gives_what_the_tables_give() {
        // Every length around one group of three parts and around two, from starts with
        // every alignment, going on from a CRC that is not 0.
        let data: Vec<u8> = (0..7000u32).map(|i| ((i * i) >> 3) as u8).collect();
        let lengths = (0..70).chain(3040..3110).chain(6100..6200);
        for n in lengths {
            for start in 0..9 {
                let data = &data[start..start + n];
                if let Some(crc) = super::crc32c(data, 0x1234_5678) {
                    assert_eq!(crc, tables(data, 0x1234_5678), "{n} bytes from {start}");
                }
            }
        }
    }

    #[test]
    #[cfg(any(
        target_arch = "x86_64",
        all(target_arch = "aarch64", target_os = "macos")
    ))]
    fn runs_where_every_processor_we_test_on_has_it() {
        assert!(super::crc32c(b"", 0).is_some());
    }
}
