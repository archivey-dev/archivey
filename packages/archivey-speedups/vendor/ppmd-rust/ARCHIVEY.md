# ppmd-rust in archivey-speedups

This is [ppmd-rust](https://github.com/hasenbanck/ppmd-rust) 1.6.0 from crates.io, a
Rust port of 7-Zip's PPMd code (CC0-1.0 or MIT-0), without its tests and CI files.

It is vendored for one patch. Upstream writes zeros into the whole model memory when it
makes a decoder. An archive declares that size, so a member of a few bytes could make
each read write up to `DecoderLimits.max_decoder_memory` (2 GiB by default). The patch
asks the allocator for zeroed memory instead, which costs nothing until the model uses
it.

The patched places are marked `archivey patch`: `Memory::new` in
`src/internal/memory.rs`, and the `unsafe_code` lint in `src/lib.rs`. `Cargo.toml`
leaves out the test targets.

When a release of ppmd-rust allocates this way, delete this directory and depend on that
release.
