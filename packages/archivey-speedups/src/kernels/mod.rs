//! The kernels: pure Rust, no Python. Each mirrors one archivey Python decoder.

#![forbid(unsafe_code)]

pub mod adc;
pub mod bcj2;
pub mod brotli;
pub mod crc16;
pub mod crc32c;
pub mod error;
pub mod filters;
pub mod huffman;
pub mod lzfse;
pub mod lzh;
pub mod lzo;
pub mod lzw;
pub mod lzx;
pub mod ppmd;
pub mod snappy;
pub mod state;
pub mod zip_legacy;
pub mod zipcrypto;
