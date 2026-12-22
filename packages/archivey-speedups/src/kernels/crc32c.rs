//! CRC-32C (Castagnoli: polynomial 0x1EDC6F41, reflected, initial value and final XOR
//! all ones), as Snappy's framing format checks its chunks. 16 bytes per step with 16
//! tables. The processor's own instruction would need `unsafe` code.

const POLY: u32 = 0x82F6_3B78;

const fn tables() -> [[u32; 256]; 16] {
    let mut t = [[0u32; 256]; 16];
    let mut i = 0;
    while i < 256 {
        let mut c = i as u32;
        let mut k = 0;
        while k < 8 {
            c = if c & 1 != 0 { (c >> 1) ^ POLY } else { c >> 1 };
            k += 1;
        }
        t[0][i] = c;
        i += 1;
    }
    let mut n = 1;
    while n < 16 {
        let mut i = 0;
        while i < 256 {
            let prev = t[n - 1][i];
            t[n][i] = (prev >> 8) ^ t[0][(prev & 0xFF) as usize];
            i += 1;
        }
        n += 1;
    }
    t
}

static TABLES: [[u32; 256]; 16] = tables();

/// The CRC of `data`, continuing from `crc` (0 to start), like `zlib.crc32`.
pub fn crc32c(data: &[u8], crc: u32) -> u32 {
    let t = &TABLES;
    let mut crc = !crc;
    let mut steps = data.chunks_exact(16);
    for step in &mut steps {
        let mut b = [0u8; 16];
        b.copy_from_slice(step);
        for (x, c) in b.iter_mut().zip(crc.to_le_bytes()) {
            *x ^= c;
        }
        crc = t[15][b[0] as usize]
            ^ t[14][b[1] as usize]
            ^ t[13][b[2] as usize]
            ^ t[12][b[3] as usize]
            ^ t[11][b[4] as usize]
            ^ t[10][b[5] as usize]
            ^ t[9][b[6] as usize]
            ^ t[8][b[7] as usize]
            ^ t[7][b[8] as usize]
            ^ t[6][b[9] as usize]
            ^ t[5][b[10] as usize]
            ^ t[4][b[11] as usize]
            ^ t[3][b[12] as usize]
            ^ t[2][b[13] as usize]
            ^ t[1][b[14] as usize]
            ^ t[0][b[15] as usize];
    }
    for &b in steps.remainder() {
        crc = (crc >> 8) ^ t[0][((crc ^ u32::from(b)) & 0xFF) as usize];
    }
    !crc
}

#[cfg(test)]
mod tests {
    use super::crc32c;

    #[test]
    fn check_value() {
        // The CRC catalogue's check value for CRC-32/ISCSI.
        assert_eq!(crc32c(b"123456789", 0), 0xE306_9283);
        // RFC 3720 B.4: 32 zero bytes, and 32 bytes of ones.
        assert_eq!(crc32c(&[0; 32], 0), 0x8A91_36AA);
        assert_eq!(crc32c(&[0xFF; 32], 0), 0x62A8_AB43);
    }

    #[test]
    fn goes_on_from_a_value_at_every_cut() {
        let data: Vec<u8> = (0..100u32).map(|i| (i * 37) as u8).collect();
        let whole = crc32c(&data, 0);
        for cut in 0..=data.len() {
            assert_eq!(crc32c(&data[cut..], crc32c(&data[..cut], 0)), whole);
        }
    }
}
