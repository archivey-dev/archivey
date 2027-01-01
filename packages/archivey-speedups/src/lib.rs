//! Python bindings for archivey-speedups.
//!
//! The kernels (`kernels/`) know nothing about Python. This module gives them the
//! standard-library shapes of archivey's design (openspec change
//! `rust-codecs-package`, D2 and D3): `zlib.crc32`-style functions,
//! `lzma.LZMADecompressor`-style decompressors, length-keeping transforms, one-shot
//! block functions, and the `CodecError` family.
//!
//! Input: an immutable `bytes` object is read in place, and the GIL is released while
//! a kernel reads it (by the CRC only from 64 KiB up); any other buffer is copied
//! first, so no other thread can change the bytes a kernel is reading. The BCJ2
//! decoder holds the GIL: it reads its input streams by calling their `read()`.

mod crc32c_cpu;
pub mod kernels;

use std::borrow::Cow;

use kernels::error::DecodeError;
use kernels::{
    adc, bcj2, brotli, crc16, crc32c, filters, lzfse, lzh, lzo, lzw, lzx, ppmd, snappy, state,
    zip_legacy, zipcrypto,
};
use pyo3::buffer::PyBuffer;
use pyo3::exceptions::{PyEOFError, PyMemoryError, PyOverflowError, PyTypeError, PyValueError};
use pyo3::prelude::*;
use pyo3::sync::critical_section::with_critical_section;
use pyo3::types::{PyByteArray, PyBytes, PyDict, PyInt, PyMemoryView};
use pyo3::{PyTraverseError, PyVisit};

pyo3::create_exception!(
    _speedups,
    CodecError,
    PyValueError,
    "A codec refused its input."
);
pyo3::create_exception!(
    _speedups,
    CorruptDataError,
    CodecError,
    "The data is damaged."
);
pyo3::create_exception!(
    _speedups,
    TruncatedDataError,
    CodecError,
    "The data ends early."
);
pyo3::create_exception!(
    _speedups,
    UnsupportedDataError,
    CodecError,
    "The data, or a saved state, uses something this kernel does not read."
);

/// Each kernel's revision (design D4): raised whenever the kernel's output bytes,
/// error kinds or messages, or reported state change, and when it gains a method or an
/// attribute. A changed or removed signature, attribute name or error class takes a
/// new key instead.
const KERNELS: &[(&str, u32)] = &[
    ("adc", 1),
    ("arm64", 1),
    ("bcj2", 1),
    ("brotli", 1),
    ("crc16_arc", 1),
    ("crc32c", 1),
    ("lzfse", 1),
    ("lzh", 3),
    ("lzo1x", 1),
    ("lzvn", 1),
    ("lzw", 1),
    ("lzx", 2),
    ("ppmd", 1),
    ("riscv", 1),
    ("snappy", 1),
    ("zip_legacy", 2),
    ("zipcrypto", 1),
];

fn revision(name: &str) -> u32 {
    KERNELS
        .iter()
        .find(|(k, _)| *k == name)
        .map(|(_, r)| *r)
        .unwrap_or(0)
}

/// `hashlib` releases the GIL for inputs above 2 KiB; the CRC is cheap enough that the
/// release only pays off higher.
const GIL_RELEASE_BYTES: usize = 64 * 1024;

fn to_py0(err: DecodeError) -> PyErr {
    match err {
        DecodeError::Corrupt(m) => CorruptDataError::new_err(m),
        DecodeError::Truncated(m) => TruncatedDataError::new_err(m),
        DecodeError::Unsupported(m) => UnsupportedDataError::new_err(m),
        DecodeError::Value(m) => PyValueError::new_err(m),
        DecodeError::Memory(m) => PyMemoryError::new_err(m),
        DecodeError::Source(never) => match never {},
    }
}

fn to_py(err: DecodeError<PyErr>) -> PyErr {
    match err {
        DecodeError::Corrupt(m) => CorruptDataError::new_err(m),
        DecodeError::Truncated(m) => TruncatedDataError::new_err(m),
        DecodeError::Unsupported(m) => UnsupportedDataError::new_err(m),
        DecodeError::Value(m) => PyValueError::new_err(m),
        DecodeError::Memory(m) => PyMemoryError::new_err(m),
        DecodeError::Source(e) => e,
    }
}

/// The bytes of a bytes-like argument: borrowed from an immutable `bytes`, copied from
/// anything else that exports a buffer.
///
/// On a free-threaded interpreter another thread can write to a mutable input during
/// the call. A `bytearray`, given directly or through a `memoryview` of one, is copied
/// under its lock (a critical section; a no-op with the GIL), so the copy is never
/// torn by a write through the `bytearray`'s own methods. Any other mutable exporter
/// (`array.array`, `mmap`, a write through a second `memoryview`) has no lock to take:
/// as with CPython's own `zlib` and `hashlib`, the caller must not write to it during
/// the call. Either way the kernel reads only its own copy.
fn input<'a>(obj: &'a Bound<'_, PyAny>) -> PyResult<Cow<'a, [u8]>> {
    if let Ok(b) = obj.cast::<PyBytes>() {
        return Ok(Cow::Borrowed(b.as_bytes()));
    }
    if let Ok(b) = obj.cast::<PyByteArray>() {
        return Ok(Cow::Owned(b.to_vec()));
    }
    // The object whose lock guards the exported bytes: a memoryview's base, if any.
    let owner = match obj.cast::<PyMemoryView>() {
        Ok(view) => view.getattr("obj")?,
        Err(_) => obj.clone(),
    };
    if let Ok(buffer) = PyBuffer::<u8>::get(obj) {
        let copy = with_critical_section(&owner, || buffer.to_vec(obj.py()))?;
        return Ok(Cow::Owned(copy));
    }
    // A buffer of other items (`array.array("I")`, signed bytes), strided or not: its
    // bytes in order, as hashlib reads them. `tobytes()` takes any layout, where
    // `cast("B")` takes only a C-contiguous one.
    let view = PyMemoryView::from(obj)?;
    let bytes = with_critical_section(&owner, || view.call_method0("tobytes"))?;
    Ok(Cow::Owned(bytes.cast::<PyBytes>()?.as_bytes().to_vec()))
}

// ── Int arguments ───────────────────────────────────────────────────────────────────

// PyO3 raises `OverflowError` for an int outside a parameter's Rust type, with a
// message that differs by platform (a C `long` has 32 bits on Windows). These
// parameter types raise `ValueError` with a fixed message instead. A non-int still
// raises PyO3's `TypeError`. PyO3 adds a note (PEP 678) naming the argument to
// either error.

/// `obj` as a `T`, or `out_of_range()` for an int outside `T`.
fn int_arg<'py, T>(
    obj: Borrowed<'_, 'py, PyAny>,
    out_of_range: impl FnOnce() -> PyErr,
) -> PyResult<T>
where
    T: for<'a> FromPyObject<'a, 'py, Error = PyErr>,
{
    match obj.extract::<T>() {
        Err(e) if e.is_instance_of::<PyOverflowError>(obj.py()) => Err(out_of_range()),
        other => other,
    }
}

/// A parameter type `$ty` holding a `$int`: an int outside it raises `ValueError`
/// naming `$name` and the range.
macro_rules! int_param {
    ($ty:ident, $int:ty, $name:literal, $range:literal) => {
        #[derive(Clone, Copy)]
        struct $ty($int);

        impl<'a, 'py> FromPyObject<'a, 'py> for $ty {
            type Error = PyErr;

            fn extract(obj: Borrowed<'a, 'py, PyAny>) -> PyResult<Self> {
                int_arg(obj, || {
                    PyValueError::new_err(concat!($name, " is outside ", $range))
                })
                .map($ty)
            }
        }
    };
}

int_param!(StartOffset, u64, "start_offset", "0 to 2**64 - 1");
int_param!(OutputSize, u64, "output_size", "0 to 2**64 - 1");
int_param!(OutSize, u64, "out_size", "0 to 2**64 - 1");
int_param!(MaxSize, u64, "max_size", "0 to 2**64 - 1");
int_param!(MaxWidth, u32, "max_width", "9 to 16");

/// An LZX `window_bits`: an int outside `u32` is refused as the kernel refuses any
/// window it does not know, with `CorruptDataError`.
#[derive(Clone, Copy)]
struct WindowBits(u32);

impl<'a, 'py> FromPyObject<'a, 'py> for WindowBits {
    type Error = PyErr;

    fn extract(obj: Borrowed<'a, 'py, PyAny>) -> PyResult<Self> {
        int_arg(obj, || {
            CorruptDataError::new_err("LZX window bits outside 0 to 2**32 - 1")
        })
        .map(WindowBits)
    }
}

/// A `max_length`: any int. A negative one means no limit, and so does one past
/// `i64::MAX` in practice: it is taken as `i64::MAX`.
#[derive(Clone, Copy)]
struct MaxLength(i64);

impl<'a, 'py> FromPyObject<'a, 'py> for MaxLength {
    type Error = PyErr;

    fn extract(obj: Borrowed<'a, 'py, PyAny>) -> PyResult<Self> {
        match obj.extract::<i64>() {
            Ok(n) => Ok(MaxLength(n)),
            Err(e) if e.is_instance_of::<PyOverflowError>(obj.py()) => {
                // The sign of the int, not of the object: an `__index__` object does
                // not compare with 0.
                let int = obj.call_method0("__index__")?;
                Ok(MaxLength(if int.gt(0)? { i64::MAX } else { -1 }))
            }
            Err(e) => Err(e),
        }
    }
}

/// An `out_size` or `max_size` as a buffer size: on a 64-bit platform, the only kind
/// built, a `usize` holds any `u64`.
fn as_usize(n: u64) -> usize {
    usize::try_from(n).unwrap_or(usize::MAX)
}

// ── Saved state ─────────────────────────────────────────────────────────────────────

/// A saved state starts with the kernel's name and revision, so `from_state` refuses a
/// state from another kernel or another revision (design D3).
fn state_header(kernel: &str) -> Vec<u8> {
    let mut out = Vec::with_capacity(32);
    out.push(kernel.len() as u8);
    out.extend_from_slice(kernel.as_bytes());
    out.extend_from_slice(&revision(kernel).to_le_bytes());
    out
}

/// Reads a saved state's fields, refusing a cut-off state as damage.
struct StateReader<'a> {
    data: &'a [u8],
    pos: usize,
}

impl<'a> StateReader<'a> {
    fn open(kernel: &str, data: &'a [u8]) -> PyResult<Self> {
        let cut = || CorruptDataError::new_err(format!("the {kernel} state is cut off"));
        let n = *data.first().ok_or_else(cut)? as usize;
        let name = data.get(1..1 + n).ok_or_else(cut)?;
        let rev = data.get(1 + n..5 + n).ok_or_else(cut)?;
        let rev = u32::from_le_bytes([rev[0], rev[1], rev[2], rev[3]]);
        if name != kernel.as_bytes() || rev != revision(kernel) {
            return Err(UnsupportedDataError::new_err(format!(
                "a state from {} revision {rev}, not {kernel} revision {}",
                String::from_utf8_lossy(name),
                revision(kernel)
            )));
        }
        Ok(StateReader { data, pos: 5 + n })
    }

    fn take(&mut self, n: usize, kernel: &str) -> PyResult<&'a [u8]> {
        let got = self
            .data
            .get(self.pos..self.pos + n)
            .ok_or_else(|| CorruptDataError::new_err(format!("the {kernel} state is cut off")))?;
        self.pos += n;
        Ok(got)
    }

    fn u32(&mut self, kernel: &str) -> PyResult<u32> {
        let b = self.take(4, kernel)?;
        Ok(u32::from_le_bytes([b[0], b[1], b[2], b[3]]))
    }

    fn u64(&mut self, kernel: &str) -> PyResult<u64> {
        let b = self.take(8, kernel)?;
        let mut a = [0u8; 8];
        a.copy_from_slice(b);
        Ok(u64::from_le_bytes(a))
    }

    /// The kernel's own reader for the rest of the state.
    fn rest(&self, kernel: &'a str) -> state::Reader<'a> {
        state::Reader::new(kernel, self.data, self.pos)
    }

    fn finish(&self, kernel: &str) -> PyResult<()> {
        if self.pos != self.data.len() {
            return Err(CorruptDataError::new_err(format!(
                "{} bytes follow the {kernel} state",
                self.data.len() - self.pos
            )));
        }
        Ok(())
    }
}

// ── CRC-16/ARC ──────────────────────────────────────────────────────────────────────

fn crc16_update(py: Python<'_>, crc: u16, data: &Bound<'_, PyAny>) -> PyResult<u16> {
    let data = input(data)?;
    if data.len() >= GIL_RELEASE_BYTES {
        let slice: &[u8] = &data;
        Ok(py.detach(|| crc16::crc16_arc(slice, crc)))
    } else {
        Ok(crc16::crc16_arc(&data, crc))
    }
}

/// CRC-16/ARC of `data`, continuing from `value`, like `zlib.crc32`. Unlike
/// `zlib.crc32`, `value` must be in 0 to 0xFFFF: an int outside it raises `ValueError`.
#[pyfunction]
#[pyo3(signature = (data, value = None, /))]
fn crc16_arc(
    py: Python<'_>,
    data: &Bound<'_, PyAny>,
    value: Option<&Bound<'_, PyAny>>,
) -> PyResult<u32> {
    let Some(value) = value else {
        return Ok(u32::from(crc16_update(py, 0, data)?));
    };
    // A CRC-16 has 16 bits: a value outside them is refused rather than masked, since
    // it can only be a caller's mistake. Any int is compared, however large.
    let value: u16 = int_arg(value.as_borrowed(), || {
        PyValueError::new_err("CRC-16 value is outside 0 to 0xFFFF")
    })?;
    Ok(u32::from(crc16_update(py, value, data)?))
}

// ── CRC-32C ─────────────────────────────────────────────────────────────────────────

/// CRC-32C (Castagnoli) of `data`, continuing from `value`, like `zlib.crc32`. Unlike
/// `zlib.crc32`, `value` must be in 0 to 0xFFFFFFFF: an int outside it raises
/// `ValueError`.
#[pyfunction]
#[pyo3(name = "crc32c", signature = (data, value = None, /))]
fn crc32c_py(
    py: Python<'_>,
    data: &Bound<'_, PyAny>,
    value: Option<&Bound<'_, PyAny>>,
) -> PyResult<u32> {
    let value: u32 = match value {
        None => 0,
        Some(value) => int_arg(value.as_borrowed(), || {
            PyValueError::new_err("CRC-32C value is outside 0 to 0xFFFFFFFF")
        })?,
    };
    let data = input(data)?;
    let slice: &[u8] = &data;
    let crc = |data: &[u8], crc: u32| {
        crc32c_cpu::crc32c(data, crc).unwrap_or_else(|| crc32c::crc32c(data, crc))
    };
    // Snappy's chunks are at most 64 KiB, at most about 30 microseconds each: too short
    // for a release of the GIL to pay.
    if slice.len() > GIL_RELEASE_BYTES {
        Ok(py.detach(|| crc(slice, value)))
    } else {
        Ok(crc(slice, value))
    }
}

// ── LZO1X ───────────────────────────────────────────────────────────────────────────

/// Decode one LZO1X block: exactly `out_size` bytes (lzop records each block's
/// size), or at most `max_size` (SquashFS records only the most a block may decode
/// to). Exactly one of the two is given; neither allocates past it.
#[pyfunction]
#[pyo3(signature = (block, /, *, out_size = None, max_size = None))]
fn lzo1x_decompress<'py>(
    py: Python<'py>,
    block: &Bound<'py, PyAny>,
    out_size: Option<OutSize>,
    max_size: Option<MaxSize>,
) -> PyResult<Bound<'py, PyBytes>> {
    let out_size = out_size.map(|OutSize(n)| as_usize(n));
    let max_size = max_size.map(|MaxSize(n)| as_usize(n));
    let limit = match (out_size, max_size) {
        (Some(n), None) | (None, Some(n)) => n,
        _ => {
            return Err(PyTypeError::new_err(
                "lzo1x.decompress() takes exactly one of out_size= and max_size=",
            ))
        }
    };
    let data = input(block)?;
    let slice: &[u8] = &data;
    let out = py
        .detach(|| lzo::lzo1x_decompress(slice, limit))
        .map_err(to_py0)?;
    if let Some(n) = out_size {
        if out.len() != n {
            return Err(CorruptDataError::new_err(format!(
                "the block decodes to {} bytes, not {n}",
                out.len()
            )));
        }
    }
    Ok(PyBytes::new(py, &out))
}

// ── ADC, LZFSE and LZVN ─────────────────────────────────────────────────────────────

/// The output limit of a one-shot block function given `out_size` (exact) or
/// `max_size` (a bound): exactly one of the two.
fn one_size(name: &str, out_size: Option<usize>, max_size: Option<usize>) -> PyResult<usize> {
    match (out_size, max_size) {
        (Some(n), None) | (None, Some(n)) => Ok(n),
        _ => Err(PyTypeError::new_err(format!(
            "{name}() takes exactly one of out_size= and max_size="
        ))),
    }
}

/// Run a one-shot kernel on `block` without the GIL, and hold its output to
/// `out_size` when that was given.
fn one_shot<'py>(
    py: Python<'py>,
    block: &Bound<'py, PyAny>,
    limit: usize,
    out_size: Option<usize>,
    kernel: fn(&[u8], usize) -> kernels::error::Result<Vec<u8>>,
) -> PyResult<Bound<'py, PyBytes>> {
    let data = input(block)?;
    let slice: &[u8] = &data;
    let out = py.detach(|| kernel(slice, limit)).map_err(to_py0)?;
    if let Some(n) = out_size {
        if out.len() != n {
            return Err(CorruptDataError::new_err(format!(
                "the data decodes to {} bytes, not {n}",
                out.len()
            )));
        }
    }
    Ok(PyBytes::new(py, &out))
}

/// Decode one ADC run (old UDIF disk images), the whole input: exactly `out_size`
/// bytes, or at most `max_size`. Neither allocates past it.
#[pyfunction]
#[pyo3(signature = (data, /, *, out_size = None, max_size = None))]
fn adc_decompress<'py>(
    py: Python<'py>,
    data: &Bound<'py, PyAny>,
    out_size: Option<OutSize>,
    max_size: Option<MaxSize>,
) -> PyResult<Bound<'py, PyBytes>> {
    let out_size = out_size.map(|OutSize(n)| as_usize(n));
    let max_size = max_size.map(|MaxSize(n)| as_usize(n));
    let limit = one_size("adc.decompress", out_size, max_size)?;
    one_shot(py, data, limit, out_size, adc::adc_decompress)
}

/// Decode one raw Snappy block, the whole input: exactly `out_size` bytes, or at most
/// `max_size`. The block declares its own size, which is checked first.
#[pyfunction]
#[pyo3(signature = (block, /, *, out_size = None, max_size = None))]
fn snappy_decompress<'py>(
    py: Python<'py>,
    block: &Bound<'py, PyAny>,
    out_size: Option<OutSize>,
    max_size: Option<MaxSize>,
) -> PyResult<Bound<'py, PyBytes>> {
    let out_size = out_size.map(|OutSize(n)| as_usize(n));
    let max_size = max_size.map(|MaxSize(n)| as_usize(n));
    let limit = one_size("snappy.decompress", out_size, max_size)?;
    one_shot(py, block, limit, out_size, snappy::snappy_decompress)
}

/// Decode a whole LZFSE stream (blocks up to `bvx$`, nothing after it): exactly
/// `out_size` bytes, or at most `max_size`. Neither allocates past it.
#[pyfunction]
#[pyo3(signature = (data, /, *, out_size = None, max_size = None))]
fn lzfse_decompress<'py>(
    py: Python<'py>,
    data: &Bound<'py, PyAny>,
    out_size: Option<OutSize>,
    max_size: Option<MaxSize>,
) -> PyResult<Bound<'py, PyBytes>> {
    let out_size = out_size.map(|OutSize(n)| as_usize(n));
    let max_size = max_size.map(|MaxSize(n)| as_usize(n));
    let limit = one_size("lzfse.decompress", out_size, max_size)?;
    one_shot(py, data, limit, out_size, lzfse::lzfse_decompress)
}

/// Decode raw LZVN (opcodes up to the end-of-stream opcode, nothing after it), as
/// HFS+ compressed files store it: exactly `out_size` bytes, or at most `max_size`.
#[pyfunction]
#[pyo3(signature = (data, /, *, out_size = None, max_size = None))]
fn lzvn_decompress<'py>(
    py: Python<'py>,
    data: &Bound<'py, PyAny>,
    out_size: Option<OutSize>,
    max_size: Option<MaxSize>,
) -> PyResult<Bound<'py, PyBytes>> {
    let out_size = out_size.map(|OutSize(n)| as_usize(n));
    let max_size = max_size.map(|MaxSize(n)| as_usize(n));
    let limit = one_size("lzvn.decompress", out_size, max_size)?;
    one_shot(py, data, limit, out_size, lzfse::lzvn_decompress)
}

// ── ARM64 and RISC-V branch filters ─────────────────────────────────────────────────

#[derive(Clone, Copy, PartialEq)]
enum Branch {
    Arm64,
    Riscv,
}

impl Branch {
    fn kernel(self) -> &'static str {
        match self {
            Branch::Arm64 => "arm64",
            Branch::Riscv => "riscv",
        }
    }

    /// The most `decode()` holds back: ARM64 instructions are 4 bytes, so a cut one
    /// leaves at most 3; the RISC-V filter needs 8 bytes to read an instruction pair,
    /// so it holds at most 7.
    fn max_held(self) -> usize {
        match self {
            Branch::Arm64 => 3,
            Branch::Riscv => 7,
        }
    }

    fn decode(self, data: &[u8], pc: u64) -> Vec<u8> {
        match self {
            Branch::Arm64 => filters::arm64_decode(data, pc),
            Branch::Riscv => filters::riscv_decode(data, pc),
        }
    }
}

/// A branch filter's decoder: each `decode()` returns what can be decoded so far and
/// holds back the bytes an instruction cut at the end may still need; `flush()`
/// returns those unchanged, as liblzma and 7-Zip do at the end of the input.
#[derive(Clone)]
struct BranchState {
    kind: Branch,
    pc: u64,
    held: Vec<u8>,
    total_in: u64,
    total_out: u64,
}

impl BranchState {
    fn decode(&mut self, py: Python<'_>, data: &Bound<'_, PyAny>) -> PyResult<Vec<u8>> {
        let data = input(data)?;
        if data.is_empty() {
            // As archivey's Python filter decoder: an empty chunk decodes nothing.
            return Ok(Vec::new());
        }
        self.total_in += data.len() as u64;
        let mut buf = std::mem::take(&mut self.held);
        buf.extend_from_slice(&data);
        let (kind, pc) = (self.kind, self.pc);
        let out = py.detach(|| kind.decode(&buf, pc));
        self.held = buf[out.len()..].to_vec();
        self.pc = self.pc.wrapping_add(out.len() as u64);
        self.total_out += out.len() as u64;
        Ok(out)
    }

    fn flush(&mut self) -> Vec<u8> {
        let out = std::mem::take(&mut self.held);
        self.pc = self.pc.wrapping_add(out.len() as u64);
        self.total_out += out.len() as u64;
        out
    }

    fn getstate(&self) -> Vec<u8> {
        let mut out = state_header(self.kind.kernel());
        out.extend_from_slice(&self.pc.to_le_bytes());
        out.extend_from_slice(&self.total_in.to_le_bytes());
        out.extend_from_slice(&self.total_out.to_le_bytes());
        out.push(self.held.len() as u8);
        out.extend_from_slice(&self.held);
        out
    }

    fn from_state(kind: Branch, state: &[u8]) -> PyResult<Self> {
        let k = kind.kernel();
        let mut r = StateReader::open(k, state)?;
        let pc = r.u64(k)?;
        let total_in = r.u64(k)?;
        let total_out = r.u64(k)?;
        let n = r.take(1, k)?[0] as usize;
        if n > kind.max_held() {
            return Err(CorruptDataError::new_err(format!(
                "the {k} state holds back {n} bytes"
            )));
        }
        let held = r.take(n, k)?.to_vec();
        r.finish(k)?;
        Ok(BranchState {
            kind,
            pc,
            held,
            total_in,
            total_out,
        })
    }
}

macro_rules! branch_decoder {
    ($rust:ident, $name:literal, $kind:expr) => {
        #[pyclass(module = "archivey_speedups.filters", name = $name)]
        #[derive(Clone)]
        struct $rust {
            inner: BranchState,
        }

        #[pymethods]
        impl $rust {
            #[new]
            #[pyo3(signature = (start_offset = StartOffset(0)))]
            fn new(start_offset: StartOffset) -> Self {
                let StartOffset(start_offset) = start_offset;
                $rust {
                    inner: BranchState {
                        kind: $kind,
                        pc: start_offset,
                        held: Vec::new(),
                        total_in: 0,
                        total_out: 0,
                    },
                }
            }

            fn decode<'py>(
                &mut self,
                py: Python<'py>,
                data: &Bound<'py, PyAny>,
            ) -> PyResult<Bound<'py, PyBytes>> {
                let out = self.inner.decode(py, data)?;
                Ok(PyBytes::new(py, &out))
            }

            fn flush<'py>(&mut self, py: Python<'py>) -> Bound<'py, PyBytes> {
                PyBytes::new(py, &self.inner.flush())
            }

            fn copy(&self) -> Self {
                self.clone()
            }

            fn getstate<'py>(&self, py: Python<'py>) -> Bound<'py, PyBytes> {
                PyBytes::new(py, &self.inner.getstate())
            }

            #[classmethod]
            fn from_state(
                _cls: &Bound<'_, pyo3::types::PyType>,
                state: &Bound<'_, PyAny>,
            ) -> PyResult<Self> {
                let state = input(state)?;
                Ok($rust {
                    inner: BranchState::from_state($kind, &state)?,
                })
            }

            #[getter]
            fn total_in(&self) -> u64 {
                self.inner.total_in
            }

            #[getter]
            fn total_out(&self) -> u64 {
                self.inner.total_out
            }
        }
    };
}

branch_decoder!(Arm64Decoder, "Arm64Decoder", Branch::Arm64);
branch_decoder!(RiscvDecoder, "RiscvDecoder", Branch::Riscv);

// ── ZipCrypto ───────────────────────────────────────────────────────────────────────

/// Traditional PKWARE encryption (ZipCrypto): a stream cipher, so `decrypt()` returns
/// exactly as many bytes as it is given.
#[pyclass(module = "archivey_speedups.zipcrypto", name = "Decryptor")]
#[derive(Clone)]
struct ZipCryptoDecryptor {
    keys: zipcrypto::Keys,
    total_in: u64,
}

#[pymethods]
impl ZipCryptoDecryptor {
    #[new]
    fn new(password: &Bound<'_, PyAny>) -> PyResult<Self> {
        let password = input(password)?;
        Ok(ZipCryptoDecryptor {
            keys: zipcrypto::Keys::new(&password),
            total_in: 0,
        })
    }

    fn decrypt<'py>(
        &mut self,
        py: Python<'py>,
        data: &Bound<'py, PyAny>,
    ) -> PyResult<Bound<'py, PyBytes>> {
        let data = input(data)?;
        let mut buf = data.into_owned();
        let mut keys = self.keys;
        py.detach(|| keys.decrypt_in_place(&mut buf));
        self.keys = keys;
        self.total_in += buf.len() as u64;
        Ok(PyBytes::new(py, &buf))
    }

    fn copy(&self) -> Self {
        self.clone()
    }

    fn getstate<'py>(&self, py: Python<'py>) -> Bound<'py, PyBytes> {
        let mut out = state_header("zipcrypto");
        for k in [self.keys.k0, self.keys.k1, self.keys.k2] {
            out.extend_from_slice(&k.to_le_bytes());
        }
        out.extend_from_slice(&self.total_in.to_le_bytes());
        PyBytes::new(py, &out)
    }

    #[classmethod]
    fn from_state(
        _cls: &Bound<'_, pyo3::types::PyType>,
        state: &Bound<'_, PyAny>,
    ) -> PyResult<Self> {
        let state = input(state)?;
        let mut r = StateReader::open("zipcrypto", &state)?;
        let keys = zipcrypto::Keys {
            k0: r.u32("zipcrypto")?,
            k1: r.u32("zipcrypto")?,
            k2: r.u32("zipcrypto")?,
        };
        let total_in = r.u64("zipcrypto")?;
        r.finish("zipcrypto")?;
        Ok(ZipCryptoDecryptor { keys, total_in })
    }

    #[getter]
    fn total_in(&self) -> u64 {
        self.total_in
    }
}

// ── Unix compress (LZW) ─────────────────────────────────────────────────────────────

/// Unix `compress` (`.Z`) with the `lzma.LZMADecompressor` interface, plus `flush()`:
/// the format has no end marker, so the caller says when the input has ended.
///
/// `max_length` bounds what each call decodes, `flush()` included: the kernel's
/// final, uncapped pass runs only once less than one code of input is left.
#[pyclass(module = "archivey_speedups.lzw", name = "Decompressor")]
#[derive(Clone)]
struct LzwDecompressor {
    inner: lzw::LzwState,
    /// Decoded output past the last call's `max_length`, from `held_pos` on: the
    /// kernel stops after the entry that reaches its cap, and one entry can be long.
    held: Vec<u8>,
    held_pos: usize,
    /// `flush()` was called: the input has ended.
    flushed: bool,
    /// The header is read from the stream, so offsets count its 3 bytes.
    header_in_stream: bool,
    /// Where the last CLEAR's segment ends: (input, output) offsets.
    clear_at: (u64, u64),
    clear_offsets: Vec<(u64, u64)>,
    /// Bytes passed to `decompress()`.
    fed: u64,
    /// The kernel raised: it raises again, and no state is saved.
    failed: bool,
    total_out: u64,
}

impl LzwDecompressor {
    fn held_len(&self) -> usize {
        self.held.len() - self.held_pos
    }

    fn note_units(&mut self, units: lzw::Units) {
        if self.clear_at == (0, 0) && self.header_in_stream && self.inner.header_params.is_some() {
            self.clear_at = (3, 0);
        }
        for (decomp, comp) in units {
            self.clear_at.0 += comp as u64;
            self.clear_at.1 += decomp as u64;
            self.clear_offsets.push(self.clear_at);
        }
    }

    /// One kernel step: decode under `budget`, or after `flush()` with less than one
    /// code left, run the final pass.
    fn step(&mut self, py: Python<'_>, budget: i64) -> Result<Vec<u8>, DecodeError> {
        let inner = &mut self.inner;
        let (out, units) = if self.flushed && inner.needs_input() {
            inner.flush()?
        } else {
            let before = inner.held_input();
            let (out, units) = py.detach(|| inner.feed(&[], budget))?;
            if self.flushed && out.is_empty() && inner.held_input() == before {
                // Nothing moved: what is left is the kernel's to finish.
                let (more, more_units) = inner.flush()?;
                let mut units = units;
                units.extend(more_units);
                (more, units)
            } else {
                (out, units)
            }
        };
        self.note_units(units);
        Ok(out)
    }

    /// Up to `max_length` bytes: held output first, then what the kernel decodes.
    fn produce(&mut self, py: Python<'_>, max_length: i64) -> PyResult<Vec<u8>> {
        let want = if max_length < 0 {
            usize::MAX
        } else {
            max_length as usize
        };
        self.clear_offsets.clear();
        let mut out = Vec::new();
        loop {
            let n = self.held_len().min(want - out.len());
            out.extend_from_slice(&self.held[self.held_pos..self.held_pos + n]);
            self.held_pos += n;
            if out.len() >= want {
                break;
            }
            let done = if self.flushed {
                self.inner.is_finished()
            } else {
                self.inner.needs_input()
            };
            if done {
                break;
            }
            let budget = if max_length < 0 {
                -1
            } else {
                (want - out.len()) as i64
            };
            match self.step(py, budget) {
                Ok(more) => {
                    let empty = more.is_empty();
                    self.held.drain(..self.held_pos);
                    self.held_pos = 0;
                    self.held.extend_from_slice(&more);
                    if empty && !self.flushed {
                        break;
                    }
                }
                // The kernel raises the same error again on the next call: give back
                // the bytes before it first.
                Err(_) if !out.is_empty() => {
                    self.failed = true;
                    break;
                }
                Err(e) => {
                    self.failed = true;
                    return Err(to_py0(e));
                }
            }
        }
        if self.held_pos == self.held.len() {
            self.held.clear();
            self.held_pos = 0;
        }
        self.total_out += out.len() as u64;
        Ok(out)
    }
}

#[pymethods]
impl LzwDecompressor {
    #[new]
    #[pyo3(signature = (*, max_width = None, block_mode = None, nine_bit_widens = None))]
    fn new(
        max_width: Option<MaxWidth>,
        block_mode: Option<bool>,
        nine_bit_widens: Option<bool>,
    ) -> PyResult<Self> {
        let max_width = max_width.map(|MaxWidth(w)| w);
        // As in the Python twin, `max_width` needs `block_mode`, and a lone
        // `block_mode` is ignored (the header is read from the stream).
        if max_width.is_some() && block_mode.is_none() {
            return Err(PyValueError::new_err(
                "give block_mode with max_width (a stream without its header)",
            ));
        }
        if let Some(w) = max_width {
            if !(9..=16).contains(&w) {
                return Err(PyValueError::new_err("max_width is outside 9 to 16"));
            }
        }
        Ok(LzwDecompressor {
            inner: lzw::LzwState::new(max_width, block_mode, nine_bit_widens),
            held: Vec::new(),
            held_pos: 0,
            flushed: false,
            header_in_stream: max_width.is_none(),
            clear_at: (0, 0),
            clear_offsets: Vec::new(),
            fed: 0,
            failed: false,
            total_out: 0,
        })
    }

    #[pyo3(signature = (data, max_length = MaxLength(-1)))]
    fn decompress<'py>(
        &mut self,
        py: Python<'py>,
        data: &Bound<'py, PyAny>,
        max_length: MaxLength,
    ) -> PyResult<Bound<'py, PyBytes>> {
        let MaxLength(max_length) = max_length;
        if self.eof() {
            return Err(PyEOFError::new_err("End of stream already reached"));
        }
        if self.flushed {
            return Err(PyValueError::new_err("decompress() after flush()"));
        }
        let data = input(data)?;
        self.clear_offsets.clear();
        if self.inner.is_finished() {
            // Restored after the final pass of a capped `flush()`: the kernel takes no
            // more input, so the input given again is not counted, and `total_in`
            // stays where the original's ended.
        } else if !data.is_empty() && self.held_len() > 0 {
            // Output from an earlier call is still owed: queue the input and decode no
            // more until it drains, so `held` never holds more than one entry (the
            // bound `from_state` checks).
            self.inner.queue(&data);
            self.fed += data.len() as u64;
        } else if !data.is_empty() {
            // A feed with no room decodes at most one entry: mostly it queues the input.
            let slice: &[u8] = &data;
            let inner = &mut self.inner;
            let got = py.detach(|| inner.feed(slice, 0));
            // The kernel queues the input whether or not it then fails.
            self.fed += data.len() as u64;
            match got {
                Ok((out, units)) => {
                    self.held.extend_from_slice(&out);
                    self.note_units(units);
                }
                // Output decoded before the error comes first; the kernel raises the
                // same error again on the call after it.
                Err(_) if self.held_len() > 0 => self.failed = true,
                Err(e) => {
                    self.failed = true;
                    return Err(to_py0(e));
                }
            }
        }
        let first = std::mem::take(&mut self.clear_offsets);
        let out = self.produce(py, max_length)?;
        let mut all = first;
        all.append(&mut self.clear_offsets);
        self.clear_offsets = all;
        Ok(PyBytes::new(py, &out))
    }

    /// Mark the end of the input and return the rest of the output, at most
    /// `max_length` bytes a call; `eof` is true once all of it is returned.
    #[pyo3(signature = (max_length = MaxLength(-1)))]
    fn flush<'py>(
        &mut self,
        py: Python<'py>,
        max_length: MaxLength,
    ) -> PyResult<Bound<'py, PyBytes>> {
        let MaxLength(max_length) = max_length;
        self.flushed = true;
        let out = self.produce(py, max_length)?;
        Ok(PyBytes::new(py, &out))
    }

    fn copy(&self) -> Self {
        self.clone()
    }

    /// The decoder's state (design D3): the dictionary, the bits of a partly read
    /// code and the output not yet returned; none of the input it holds. Feed the
    /// restored decoder from `total_in`.
    ///
    /// After `flush()` too: the restored decoder is one before `flush()`, so give it
    /// the input from `total_in` and call `flush()` at its end. Once the final pass
    /// has run, it needs no input, and keeps that pass's `truncation`.
    fn getstate<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyBytes>> {
        if self.failed || self.inner.failed() {
            return Err(PyValueError::new_err("getstate() after an error"));
        }
        let mut out = state_header("lzw");
        self.inner.save(&mut out);
        state::put_bytes(&mut out, &self.held[self.held_pos..]);
        out.push(u8::from(self.header_in_stream));
        state::put_u64(&mut out, self.clear_at.0);
        state::put_u64(&mut out, self.clear_at.1);
        state::put_u64(&mut out, self.total_in());
        state::put_u64(&mut out, self.total_out);
        Ok(PyBytes::new(py, &out))
    }

    #[classmethod]
    fn from_state(
        _cls: &Bound<'_, pyo3::types::PyType>,
        state: &Bound<'_, PyAny>,
    ) -> PyResult<Self> {
        let state = input(state)?;
        let head = StateReader::open("lzw", &state)?;
        let mut r = head.rest("lzw");
        let inner = lzw::LzwState::load(&mut r).map_err(to_py0)?;
        let held = r.bytes(1 << 16).map_err(to_py0)?.to_vec();
        let header_in_stream = r.bool().map_err(to_py0)?;
        let clear_at = (r.u64().map_err(to_py0)?, r.u64().map_err(to_py0)?);
        let fed = r.u64().map_err(to_py0)?;
        let total_out = r.u64().map_err(to_py0)?;
        r.finish().map_err(to_py0)?;
        let produced = total_out.checked_add(held.len() as u64);
        // A CLEAR's segment ends after its group padding, which may not have arrived:
        // the last CLEAR offset is ahead of `total_in` by the padding still to skip.
        let consumed = fed.checked_add(inner.pending_skip());
        if consumed.is_none_or(|c| clear_at.0 > c) || produced.is_none_or(|p| clear_at.1 > p) {
            return Err(CorruptDataError::new_err(
                "the lzw state holds offsets that do not agree",
            ));
        }
        Ok(LzwDecompressor {
            inner,
            held,
            held_pos: 0,
            flushed: false,
            header_in_stream,
            clear_at,
            clear_offsets: Vec::new(),
            fed,
            failed: false,
            total_out,
        })
    }

    #[getter]
    fn eof(&self) -> bool {
        self.flushed && self.inner.is_finished() && self.held_len() == 0
    }

    #[getter]
    fn needs_input(&self) -> bool {
        !self.flushed && self.held_len() == 0 && self.inner.needs_input()
    }

    #[getter]
    fn unused_data<'py>(&self, py: Python<'py>) -> Bound<'py, PyBytes> {
        // The stream ends where its input ends: nothing follows it.
        PyBytes::new(py, b"")
    }

    /// After `flush()`, what showed that the stream was cut short, else `None`.
    #[getter]
    fn truncation(&self) -> Option<String> {
        self.inner.truncation.clone()
    }

    /// The header's maximum code width and block mode, once read (or as given).
    #[getter]
    fn header_params(&self) -> Option<(u32, bool)> {
        self.inner.header_params
    }

    #[getter]
    fn nine_bit_widens(&self) -> Option<bool> {
        self.inner.nine_bit_widens
    }

    /// The CLEAR codes the last call passed, as (input offset, output offset) pairs
    /// counted as `total_in` and `total_out` count: where a decoder made with this
    /// stream's `header_params` can start with a fresh dictionary. Each call reports
    /// only its own, so a caller that wants them all collects them.
    #[getter]
    fn clear_offsets(&self) -> Vec<(u64, u64)> {
        self.clear_offsets.clone()
    }

    /// Input bytes used: those passed in, less what the decoder holds undecoded.
    #[getter]
    fn total_in(&self) -> u64 {
        self.fed - self.inner.held_input() as u64
    }

    #[getter]
    fn total_out(&self) -> u64 {
        self.total_out
    }
}

// ── LZX ─────────────────────────────────────────────────────────────────────────────

/// How much input the LZX kernel takes from the queue at a time, so that the bytes it
/// holds stay near what the frame in progress reads.
const LZX_FEED: usize = 32 * 1024;

/// The LZX kernel ran out of the input given so far, before the end of the input.
struct NeedMore;

struct Feed<'a> {
    data: &'a [u8],
    pos: usize,
    ended: bool,
}

impl lzx::Input for Feed<'_> {
    type Error = NeedMore;
    fn more(&mut self) -> Result<Option<Vec<u8>>, NeedMore> {
        if self.pos < self.data.len() {
            let end = (self.pos + LZX_FEED).min(self.data.len());
            let chunk = self.data[self.pos..end].to_vec();
            self.pos = end;
            Ok(Some(chunk))
        } else if self.ended {
            Ok(None)
        } else {
            Err(NeedMore)
        }
    }
}

fn lzx_error(err: DecodeError<NeedMore>) -> PyErr {
    match err {
        DecodeError::Corrupt(m) => CorruptDataError::new_err(m),
        DecodeError::Truncated(m) => TruncatedDataError::new_err(m),
        DecodeError::Unsupported(m) => UnsupportedDataError::new_err(m),
        DecodeError::Value(m) => PyValueError::new_err(m),
        DecodeError::Memory(m) => PyMemoryError::new_err(m),
        DecodeError::Source(NeedMore) => PyValueError::new_err("LZX input ran out"),
    }
}

/// A decode error as kept to be raised again: its kind and message.
fn lzx_error_parts(err: DecodeError<NeedMore>) -> (u8, String) {
    match err {
        DecodeError::Corrupt(m) => (0, m),
        DecodeError::Truncated(m) => (1, m),
        DecodeError::Unsupported(m) => (2, m),
        DecodeError::Value(m) => (3, m),
        DecodeError::Memory(m) => (4, m),
        DecodeError::Source(NeedMore) => (3, "LZX input ran out".into()),
    }
}

fn lzx_error_again(err: &(u8, String)) -> PyErr {
    let m = err.1.clone();
    lzx_error(match err.0 {
        0 => DecodeError::Corrupt(m),
        1 => DecodeError::Truncated(m),
        2 => DecodeError::Unsupported(m),
        4 => DecodeError::Memory(m),
        _ => DecodeError::Value(m),
    })
}

/// A member's declared size: a size past `u64` is never reached, so it reads as
/// `u64::MAX`; one below 0 is refused.
/// A ZIP member's general-purpose flags: any int, `None` inside when it is past 16
/// bits or below 0 (the constructor refuses it with a `ValueError`).
#[derive(Clone, Copy)]
struct ZipFlags(Option<u16>);

impl<'a, 'py> FromPyObject<'a, 'py> for ZipFlags {
    type Error = PyErr;

    fn extract(obj: Borrowed<'a, 'py, PyAny>) -> PyResult<Self> {
        Ok(ZipFlags(
            small_int(&obj)?.and_then(|f| u16::try_from(f).ok()),
        ))
    }
}

/// An int argument as an `i64`: `None` when it is an int out of that range, the
/// extraction's error (a `TypeError`) when it is not an int.
fn small_int(value: &Bound<'_, PyAny>) -> PyResult<Option<i64>> {
    match value.extract::<i64>() {
        Ok(value) => Ok(Some(value)),
        Err(err) if !value.is_instance_of::<PyInt>() => Err(err),
        Err(_) => Ok(None),
    }
}

fn member_size(size: &Bound<'_, PyAny>) -> PyResult<u64> {
    size_arg(size)?.ok_or_else(|| PyValueError::new_err("a member size below 0"))
}

/// A member size as [`member_size`] reads it, with `None` for one below 0: the
/// extraction's error (a `TypeError`) when it is not an int.
fn size_arg(size: &Bound<'_, PyAny>) -> PyResult<Option<u64>> {
    match size.extract::<u64>() {
        Ok(size) => Ok(Some(size)),
        Err(err) if !size.is_instance_of::<PyInt>() => Err(err),
        Err(_) if size.lt(0)? => Ok(None),
        Err(_) => Ok(Some(u64::MAX)),
    }
}

// ── LZH ─────────────────────────────────────────────────────────────────────────────

/// One LHA or ARJ member: LHA's `-lh1-`, `-lh4-` to `-lh7-`, `-lhx-`, `-lk7-`, `-lzs-`
/// and `-lz5-`, ARJ's methods 1 to 3 (`"arj"`) or 4 (`"arj4"`), or Zoo's LZW
/// (`"zoo_lzw"`), with the interface of `lzma.LZMADecompressor` plus `flush()` and
/// `ends_clean`.
#[pyclass(module = "archivey_speedups.lzh", name = "Decompressor")]
struct LzhDecompressor {
    inner: lzh::LzhDecoder,
    /// After a decode error: the error, raised again by every later call.
    failed: Option<DecodeError>,
}

impl LzhDecompressor {
    fn run<'py>(&mut self, py: Python<'py>, max_length: i64) -> PyResult<Bound<'py, PyBytes>> {
        let want = usize::try_from(max_length).unwrap_or(usize::MAX);
        let inner = &mut self.inner;
        match py.detach(|| inner.output(want)) {
            Ok(out) => Ok(PyBytes::new(py, &out)),
            Err(e) => {
                self.failed = Some(e.clone());
                Err(to_py0(e))
            }
        }
    }
}

#[pymethods]
impl LzhDecompressor {
    #[new]
    fn new(method: &str, size: &Bound<'_, PyAny>) -> PyResult<Self> {
        if !lzh::is_method(method) {
            return Err(PyValueError::new_err("no LZH method has that name"));
        }
        let size = member_size(size)?;
        let inner = lzh::LzhDecoder::new(method, size)
            .ok_or_else(|| PyValueError::new_err("no LZH method has that name"))?;
        Ok(LzhDecompressor {
            inner,
            failed: None,
        })
    }

    #[pyo3(signature = (data, max_length = MaxLength(-1)))]
    fn decompress<'py>(
        &mut self,
        py: Python<'py>,
        data: &Bound<'py, PyAny>,
        max_length: MaxLength,
    ) -> PyResult<Bound<'py, PyBytes>> {
        if let Some(e) = &self.failed {
            return Err(to_py0(e.clone()));
        }
        if self.inner.ended() {
            return Err(PyValueError::new_err("decompress() after flush()"));
        }
        if self.inner.eof() {
            return Err(PyEOFError::new_err("End of stream already reached"));
        }
        let data = input(data)?;
        self.inner.give(&data);
        self.run(py, max_length.0)
    }

    /// Mark the end of the input and return the rest of the output, at most
    /// `max_length` bytes a call.
    #[pyo3(signature = (max_length = MaxLength(-1)))]
    fn flush<'py>(
        &mut self,
        py: Python<'py>,
        max_length: MaxLength,
    ) -> PyResult<Bound<'py, PyBytes>> {
        if let Some(e) = &self.failed {
            return Err(to_py0(e.clone()));
        }
        self.inner.end_input();
        self.run(py, max_length.0)
    }

    #[getter]
    fn eof(&self) -> bool {
        self.inner.eof()
    }

    #[getter]
    fn needs_input(&self) -> bool {
        self.failed.is_none() && self.inner.needs_input()
    }

    /// At `eof`, whether the data ended with the member: its last command did not go
    /// past the size, and only zero bits are left of the input given.
    #[getter]
    fn ends_clean(&self) -> bool {
        self.inner.ends_clean()
    }
}

// ── ZIP legacy methods ──────────────────────────────────────────────────────────────

/// One member of ZIP's Shrink (1), Reduce (2 to 5), Implode (6) or DCL Implode (10),
/// with the interface of `lzma.LZMADecompressor` plus `end_input()`, as archivey's
/// `Decompressor` protocol has it for a format with no end marker.
#[pyclass(module = "archivey_speedups.zip_legacy", name = "Decompressor")]
struct ZipLegacyDecompressor {
    inner: zip_legacy::LegacyDecoder,
}

#[pymethods]
impl ZipLegacyDecompressor {
    #[new]
    #[pyo3(signature = (method, size, flags = ZipFlags(Some(0))))]
    fn new(
        method: &Bound<'_, PyAny>,
        size: Option<&Bound<'_, PyAny>>,
        flags: ZipFlags,
    ) -> PyResult<Self> {
        // Every argument's type first (flags while the arguments are parsed), then each
        // value, in the twin's order.
        let method = small_int(method)?;
        let size = size.map(size_arg).transpose()?;
        let method = method
            .and_then(|m| u32::try_from(m).ok())
            .filter(|&m| zip_legacy::is_method(m))
            .ok_or_else(|| PyValueError::new_err("no legacy ZIP method has that number"))?;
        let size = match size {
            Some(None) => return Err(PyValueError::new_err("a member size below 0")),
            Some(Some(size)) => Some(size),
            None => None,
        };
        let flags = flags
            .0
            .ok_or_else(|| PyValueError::new_err("ZIP's general-purpose flags are 16 bits"))?;
        if size.is_none() && (2..=6).contains(&method) {
            return Err(PyValueError::new_err(
                "Reduce and Implode need the member's size",
            ));
        }
        Ok(ZipLegacyDecompressor {
            inner: zip_legacy::LegacyDecoder::new(method, size, u32::from(flags)),
        })
    }

    #[pyo3(signature = (data, max_length = MaxLength(-1)))]
    fn decompress<'py>(
        &mut self,
        py: Python<'py>,
        data: &Bound<'py, PyAny>,
        max_length: MaxLength,
    ) -> PyResult<Bound<'py, PyBytes>> {
        let data = input(data)?;
        let inner = &mut self.inner;
        let out = py
            .detach(|| inner.decompress(&data, max_length.0))
            .map_err(to_py0)?;
        Ok(PyBytes::new(py, &out))
    }

    /// The input ended: raise when the stream cannot end here.
    fn end_input(&mut self, py: Python<'_>) -> PyResult<()> {
        let inner = &mut self.inner;
        py.detach(|| inner.end_input()).map_err(to_py0)
    }

    #[getter]
    fn eof(&self) -> bool {
        self.inner.eof()
    }

    #[getter]
    fn unused_data<'py>(&self, py: Python<'py>) -> Bound<'py, PyBytes> {
        PyBytes::new(py, self.inner.unused_data())
    }

    #[getter]
    fn needs_input(&self) -> bool {
        self.inner.needs_input()
    }
}

// ── Brotli ──────────────────────────────────────────────────────────────────────────

/// One Brotli stream, with the interface of `lzma.LZMADecompressor`: `eof` is set where
/// the stream ends, and `unused_data` is the input after it. A stream that ends early
/// raises nothing: `eof` stays false. The window, 16 MiB at most, grows with the output;
/// `MemoryError` when it cannot be allocated.
#[pyclass(module = "archivey_speedups.brotli", name = "Decompressor")]
struct BrotliDecompressor {
    inner: brotli::BrotliDecoder,
}

#[pymethods]
impl BrotliDecompressor {
    #[new]
    fn new() -> Self {
        BrotliDecompressor {
            inner: brotli::BrotliDecoder::new(),
        }
    }

    #[pyo3(signature = (data, max_length = MaxLength(-1)))]
    fn decompress<'py>(
        &mut self,
        py: Python<'py>,
        data: &Bound<'py, PyAny>,
        max_length: MaxLength,
    ) -> PyResult<Bound<'py, PyBytes>> {
        let data = input(data)?;
        let inner = &mut self.inner;
        let out = py
            .detach(|| inner.decompress(&data, max_length.0))
            .map_err(to_py0)?;
        Ok(PyBytes::new(py, &out))
    }

    #[getter]
    fn eof(&self) -> bool {
        self.inner.eof()
    }

    #[getter]
    fn unused_data<'py>(&self, py: Python<'py>) -> Bound<'py, PyBytes> {
        PyBytes::new(py, self.inner.unused_data())
    }

    #[getter]
    fn needs_input(&self) -> bool {
        self.inner.needs_input()
    }
}

// ── PPMd ────────────────────────────────────────────────────────────────────────────

int_param!(PpmdVariant, u32, "variant", "7 to 8");
int_param!(PpmdOrder, u32, "order", "2 to 64");
int_param!(PpmdMemSize, u32, "mem_size", "0 to 2**32 - 1");
int_param!(PpmdRestore, u32, "restore_method", "0 to 1");

/// One PPMd stream, with the interface of `lzma.LZMADecompressor` plus `end_input()`:
/// 7z's PPMd7 (`variant` 7, which needs `size`) or ZIP method 98's PPMd8 (`variant` 8).
///
/// A symbol starts only with 160 bytes of input at hand or after `end_input()`: call
/// that where the input ends, then `decompress(b"")` until `eof`. With a `size` the
/// stream must end there: `unused_data` is not empty when it goes on, and a PPMd8 stream
/// without its end mark there raises `CorruptDataError`. The model's memory is allocated
/// with the first bytes; `MemoryError` when it cannot be.
#[pyclass(module = "archivey_speedups.ppmd", name = "Decompressor")]
struct PpmdDecompressor {
    inner: ppmd::PpmdDecoder,
}

#[pymethods]
impl PpmdDecompressor {
    #[new]
    #[pyo3(signature = (variant, order, mem_size, *, restore_method = PpmdRestore(0), size = None))]
    fn new(
        variant: PpmdVariant,
        order: PpmdOrder,
        mem_size: PpmdMemSize,
        restore_method: PpmdRestore,
        size: Option<&Bound<'_, PyAny>>,
    ) -> PyResult<Self> {
        let size = size.map(member_size).transpose()?;
        let restore = match restore_method.0 {
            0 => ppmd_rust::RestoreMethod::Restart,
            1 => ppmd_rust::RestoreMethod::CutOff,
            _ => return Err(PyValueError::new_err("restore_method is outside 0 to 1")),
        };
        let variant = match variant.0 {
            7 => ppmd::Variant::Ppmd7,
            8 => ppmd::Variant::Ppmd8(restore),
            _ => return Err(PyValueError::new_err("variant is outside 7 to 8")),
        };
        let inner = ppmd::PpmdDecoder::new(variant, order.0, mem_size.0, size).map_err(to_py0)?;
        Ok(PpmdDecompressor { inner })
    }

    #[pyo3(signature = (data, max_length = MaxLength(-1)))]
    fn decompress<'py>(
        &mut self,
        py: Python<'py>,
        data: &Bound<'py, PyAny>,
        max_length: MaxLength,
    ) -> PyResult<Bound<'py, PyBytes>> {
        let data = input(data)?;
        let inner = &mut self.inner;
        let out = py
            .detach(|| inner.decompress(&data, max_length.0))
            .map_err(to_py0)?;
        Ok(PyBytes::new(py, &out))
    }

    /// The input ended: `decompress(b"")` gives the rest of the output.
    fn end_input(&mut self) {
        self.inner.end_input();
    }

    #[getter]
    fn eof(&self) -> bool {
        self.inner.eof()
    }

    #[getter]
    fn unused_data<'py>(&self, py: Python<'py>) -> Bound<'py, PyBytes> {
        PyBytes::new(py, self.inner.unused_data())
    }

    #[getter]
    fn needs_input(&self) -> bool {
        self.inner.needs_input()
    }
}

/// LZX as Microsoft cabinets store it, with the `lzma.LZMADecompressor` interface.
///
/// Output comes in frames of 32 KiB, the last one shorter, returned in `max_length`
/// slices. The kernel decodes as far as the input given goes: when it runs out inside
/// a frame, it keeps its place (the start of the symbol it could not finish) and goes
/// on from there with the next input, so each input byte is decoded once. A frame's
/// output comes once the whole frame is decoded, and the look-ahead of its last
/// symbols may need the first bytes after it: call `flush()` at the end of the input
/// for the rest. After `flush()` the kernel reads up to two zero bytes past the
/// input, as libmspack's lzxd does.
#[pyclass(module = "archivey_speedups.lzx", name = "Decompressor")]
#[derive(Clone)]
struct LzxDecompressor {
    inner: lzx::LzxDecoder,
    /// Input not yet given to the kernel, from `cursor` on.
    pending: Vec<u8>,
    cursor: usize,
    /// The last frame, returned up to `out_pos`.
    out: Vec<u8>,
    out_pos: usize,
    output_size: Option<u64>,
    /// `flush()` was called: the input has ended.
    ended: bool,
    /// Without an output size: the input ended at a frame boundary.
    finished: bool,
    /// The kernel used all the input given and needs more for the next frame.
    starved: bool,
    /// After a decode error: the error, raised again by every later decoding call while
    /// it is held (the kernel is left where the error found it).
    failed: Option<(u8, String)>,
    /// Bytes the kernel took from the queue.
    taken: u64,
    total_out: u64,
    /// Restored from a state saved at `eof`: the state's `total_in` already stops
    /// where the stream does, and the input after it is given again, so the words
    /// the bit buffer fetched ahead are not given back a second time.
    split_at_end: bool,
}

impl LzxDecompressor {
    fn fresh(window_bits: u32, output_size: Option<u64>) -> PyResult<Self> {
        Ok(LzxDecompressor {
            inner: lzx::LzxDecoder::new(window_bits).map_err(to_py0)?,
            pending: Vec::new(),
            cursor: 0,
            out: Vec::new(),
            out_pos: 0,
            output_size,
            ended: false,
            finished: false,
            starved: true,
            failed: None,
            taken: 0,
            total_out: 0,
            split_at_end: false,
        })
    }

    fn queued(&self) -> usize {
        self.pending.len() - self.cursor
    }

    fn drained(&self) -> bool {
        self.out_pos == self.out.len()
    }

    /// The next frame's size, or `None` when the output is complete.
    fn next_frame(&mut self) -> Option<usize> {
        let decoded = self.inner.decoded();
        match self.output_size {
            Some(size) => {
                let left = size.saturating_sub(decoded);
                (left > 0).then(|| left.min(lzx::FRAME_SIZE as u64) as usize)
            }
            None => {
                // A frame in progress may hold all its input in the bit buffer.
                // A stream ends between blocks: one that ends inside a block is cut.
                if self.ended
                    && self.queued() == 0
                    && self.inner.unread_input().is_empty()
                    && self.inner.frame_in_progress().is_none()
                    && !self.inner.inside_block()
                {
                    self.finished = true;
                    None
                } else {
                    Some(lzx::FRAME_SIZE)
                }
            }
        }
    }

    /// Input the kernel used, counting the words its bit buffer fetched ahead.
    fn consumed(&self) -> u64 {
        self.taken - self.inner.unread_input().len() as u64
    }

    /// The output is complete, but the stream still owes the pad byte of an odd
    /// uncompressed block and no input holds it yet: the stream does not end until
    /// it arrives, or until `flush()` says it never will.
    fn pad_pending(&self) -> bool {
        !self.ended
            && !self.split_at_end
            && self.inner.owes_pad_byte()
            && self.inner.unread_input().is_empty()
            && self.queued() == 0
    }

    /// At the end: 1 when the pad byte the stream owes is in the input (the kernel's
    /// unread bytes or the queue), else 0.
    fn pad_byte(&self) -> usize {
        let available = self.inner.unread_input().len() + self.queued();
        usize::from(self.inner.owes_pad_byte() && available > 0)
    }

    /// At the end, the input after the stream: the words fetched ahead for the last
    /// frame's symbols, then the unread input and the queue, less an owed pad byte.
    fn after_stream(&self) -> Vec<u8> {
        if self.split_at_end {
            return self.pending[self.cursor..].to_vec();
        }
        let mut rest = self.inner.lookahead().to_vec();
        rest.extend_from_slice(self.inner.unread_input());
        rest.extend_from_slice(&self.pending[self.cursor..]);
        let pad = self.pad_byte();
        let at = self.inner.lookahead().len();
        rest.drain(at..at + pad);
        rest
    }

    fn at_end(&self) -> bool {
        self.finished || self.output_size == Some(self.inner.decoded())
    }

    fn run(&mut self, py: Python<'_>, max_length: i64) -> PyResult<Vec<u8>> {
        let want = if max_length < 0 {
            usize::MAX
        } else {
            max_length as usize
        };
        let mut result = Vec::new();
        loop {
            if let Some(err) = &self.failed {
                if self.drained() && result.is_empty() {
                    return Err(lzx_error_again(err));
                }
            }
            let n = (self.out.len() - self.out_pos).min(want - result.len());
            result.extend_from_slice(&self.out[self.out_pos..self.out_pos + n]);
            self.out_pos += n;
            self.total_out += n as u64;
            if result.len() >= want {
                break;
            }
            let Some(frame) = self.next_frame() else {
                break;
            };
            if self.failed.is_some() {
                break;
            }
            // The kernel keeps its place when the input runs out, so a try with no new
            // input would only run out again.
            if self.starved && !self.ended && self.queued() == 0 {
                break;
            }
            let ended = self.ended;
            let (inner, data) = (&mut self.inner, &self.pending[self.cursor..]);
            let (got, used) = py.detach(|| {
                let mut feed = Feed {
                    data,
                    pos: 0,
                    ended,
                };
                let got = inner.decode_frame(frame, &mut feed);
                (got, feed.pos)
            });
            // The kernel keeps the input it took, whether the frame ended or not.
            self.cursor += used;
            self.taken += used as u64;
            if self.cursor > LZX_FEED && self.cursor * 2 > self.pending.len() {
                self.pending.drain(..self.cursor);
                self.cursor = 0;
            }
            match got {
                Ok(bytes) => {
                    self.out = bytes;
                    self.out_pos = 0;
                    self.starved = false;
                }
                Err(DecodeError::Source(NeedMore)) => {
                    self.starved = true;
                    break;
                }
                // Give back the bytes before the error first; the next call raises it.
                Err(e) => {
                    let err = lzx_error_parts(e);
                    let raise = result.is_empty();
                    self.failed = Some(err);
                    if raise {
                        return Err(lzx_error_again(self.failed.as_ref().unwrap()));
                    }
                    break;
                }
            }
        }
        Ok(result)
    }
}

#[pymethods]
impl LzxDecompressor {
    #[new]
    #[pyo3(signature = (window_bits, *, output_size = None))]
    fn new(window_bits: WindowBits, output_size: Option<OutputSize>) -> PyResult<Self> {
        Self::fresh(window_bits.0, output_size.map(|OutputSize(n)| n))
    }

    /// Give the declared output size once it is known, before the last frame ends.
    ///
    /// Only between frames: before the first, or once a frame's output is decoded.
    /// While a frame waits for input, or after a decode error, it raises `ValueError`.
    fn set_output_size(&mut self, output_size: OutputSize) -> PyResult<()> {
        let OutputSize(output_size) = output_size;
        if self.failed.is_some() {
            return Err(PyValueError::new_err(
                "set_output_size() after a decode error",
            ));
        }
        if self.inner.frame_in_progress().is_some() {
            return Err(PyValueError::new_err(
                "set_output_size() while a frame waits for input",
            ));
        }
        let decoded = self.inner.decoded();
        if output_size < decoded {
            return Err(PyValueError::new_err(format!(
                "an output size of {output_size}, below the {decoded} bytes already decoded"
            )));
        }
        // Only the last frame is short: a stream that ended with one has no more.
        if output_size > decoded && !decoded.is_multiple_of(lzx::FRAME_SIZE as u64) {
            return Err(PyValueError::new_err(format!(
                "an output size of {output_size}, past the end of a stream whose last \
                 frame ended short at {decoded} bytes"
            )));
        }
        self.output_size = Some(output_size);
        // A frame that ran out of input before it read anything may now be shorter,
        // or not wanted: try it again.
        self.starved = false;
        Ok(())
    }

    #[pyo3(signature = (data, max_length = MaxLength(-1)))]
    fn decompress<'py>(
        &mut self,
        py: Python<'py>,
        data: &Bound<'py, PyAny>,
        max_length: MaxLength,
    ) -> PyResult<Bound<'py, PyBytes>> {
        let MaxLength(max_length) = max_length;
        if self.eof() {
            return Err(PyEOFError::new_err("End of stream already reached"));
        }
        if self.ended {
            return Err(PyValueError::new_err("decompress() after flush()"));
        }
        let data = input(data)?;
        // After a decode error the input is of no use: the call gives the output
        // before the error, then raises it.
        if self.failed.is_none() {
            self.pending.extend_from_slice(&data);
        }
        let out = self.run(py, max_length)?;
        Ok(PyBytes::new(py, &out))
    }

    /// Mark the end of the input and return the rest of the output, at most
    /// `max_length` bytes a call; a frame the input still does not cover raises
    /// `TruncatedDataError`.
    #[pyo3(signature = (max_length = MaxLength(-1)))]
    fn flush<'py>(
        &mut self,
        py: Python<'py>,
        max_length: MaxLength,
    ) -> PyResult<Bound<'py, PyBytes>> {
        let MaxLength(max_length) = max_length;
        self.ended = true;
        let out = self.run(py, max_length)?;
        Ok(PyBytes::new(py, &out))
    }

    fn copy(&self) -> Self {
        self.clone()
    }

    /// The decoder's state (design D3): the window, the trees, the bits of a partly
    /// read word and the output not yet returned; none of the queued input. Feed the
    /// restored decoder from `total_in` while it `needs_input`, then `flush()`.
    ///
    /// After `flush()` too: the restored decoder is one before `flush()`, so give it
    /// all the input from `total_in` (none, once the decoder has read past the end of
    /// its input) and call `flush()` at its end.
    fn getstate<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyBytes>> {
        if self.failed.is_some() {
            return Err(PyValueError::new_err("getstate() after a decode error"));
        }
        let mut out = state_header("lzx");
        self.inner.save(&mut out);
        state::put_bytes(&mut out, &self.out[self.out_pos..]);
        match self.output_size {
            Some(n) => {
                out.push(1);
                state::put_u64(&mut out, n);
            }
            None => out.push(0),
        }
        out.push(u8::from(self.eof()));
        state::put_u64(&mut out, self.total_in());
        Ok(PyBytes::new(py, &out))
    }

    #[classmethod]
    fn from_state(
        _cls: &Bound<'_, pyo3::types::PyType>,
        state: &Bound<'_, PyAny>,
    ) -> PyResult<Self> {
        let state = input(state)?;
        let head = StateReader::open("lzx", &state)?;
        let mut r = head.rest("lzx");
        let inner = lzx::LzxDecoder::load(&mut r).map_err(to_py0)?;
        let out = r.bytes(lzx::FRAME_SIZE).map_err(to_py0)?.to_vec();
        let output_size = if r.bool().map_err(to_py0)? {
            Some(r.u64().map_err(to_py0)?)
        } else {
            None
        };
        let split_at_end = r.bool().map_err(to_py0)?;
        let total_in = r.u64().map_err(to_py0)?;
        r.finish().map_err(to_py0)?;
        let decoded = inner.decoded();
        // A frame in progress has the size the next call asks for, or that call
        // refuses it with an error that is not about the data.
        let frame_agrees = inner.frame_in_progress().is_none_or(|(size, _)| {
            let next = match output_size {
                Some(n) => n.saturating_sub(decoded).min(lzx::FRAME_SIZE as u64) as usize,
                None => lzx::FRAME_SIZE,
            };
            size == next
        });
        // The input taken counts the bytes the bit buffer and the input buffer hold.
        let held = (inner.lookahead().len() + inner.unread_input().len()) as u64;
        if (out.len() as u64) > decoded
            || output_size.is_some_and(|n| n < decoded)
            || !frame_agrees
            || total_in < held
        {
            return Err(CorruptDataError::new_err(
                "the lzx state holds sizes that do not agree",
            ));
        }
        Ok(LzxDecompressor {
            total_out: decoded - out.len() as u64,
            inner,
            pending: Vec::new(),
            cursor: 0,
            out,
            out_pos: 0,
            output_size,
            ended: false,
            finished: false,
            starved: true,
            failed: None,
            taken: total_in,
            split_at_end,
        })
    }

    #[getter]
    fn eof(&self) -> bool {
        self.drained() && self.at_end() && !self.pad_pending()
    }

    #[getter]
    fn needs_input(&self) -> bool {
        self.failed.is_none()
            && !self.ended
            && self.drained()
            // Input queued by a call that decoded nothing is still to be read.
            && (!self.at_end() && self.starved && self.queued() == 0
                || self.at_end() && self.pad_pending())
    }

    /// After `eof`, the input that follows the stream.
    #[getter]
    fn unused_data<'py>(&self, py: Python<'py>) -> Bound<'py, PyBytes> {
        if !self.eof() {
            return PyBytes::new(py, b"");
        }
        PyBytes::new(py, &self.after_stream())
    }

    #[getter]
    fn output_size(&self) -> Option<u64> {
        self.output_size
    }

    /// Input bytes used. Mid-stream it counts the words fetched ahead for the next
    /// symbols, as a saved state does; at `eof` it stops where the stream does, where
    /// `unused_data` starts.
    #[getter]
    fn total_in(&self) -> u64 {
        if self.eof() && !self.split_at_end {
            self.consumed() - self.inner.lookahead().len() as u64 + self.pad_byte() as u64
        } else {
            self.consumed()
        }
    }

    #[getter]
    fn total_out(&self) -> u64 {
        self.total_out
    }
}

fn cleared() -> PyErr {
    PyValueError::new_err("the decoder's input was cleared")
}

/// The four input streams' `read` methods, counting the bytes each returned.
struct PyStreams<'a, 'py> {
    reads: &'a [Bound<'py, PyAny>; 4],
    counts: &'a mut [u64; 4],
}

impl bcj2::Streams for PyStreams<'_, '_> {
    type Error = PyErr;
    fn read(&mut self, which: usize, n: usize) -> Result<Vec<u8>, PyErr> {
        let data = self.reads[which].call1((n,))?;
        // Read as `input()` reads an argument: a buffer's bytes, copied as a buffer.
        let data = input(&data)?.into_owned();
        if data.len() > n {
            return Err(PyValueError::new_err(format!(
                "read({n}) returned {} bytes",
                data.len()
            )));
        }
        self.counts[which] += data.len() as u64;
        Ok(data)
    }
}

/// 7-Zip's BCJ2 x86 filter: four input streams (main, call, jump, rc) give one
/// output of exactly `out_size` bytes, read with `read(max_length)`.
///
/// The streams are objects with `read(n)`. An input that ends before the output is
/// complete raises `TruncatedDataError` naming the stream, and bytes left in main,
/// call or jump after the last output byte raise `CorruptDataError`. The bytes
/// decoded before an error are returned first; the error comes with the next call.
/// No `copy()`: two copies would share the streams' read positions.
#[pyclass(module = "archivey_speedups.bcj2", name = "Decompressor")]
struct Bcj2Decompressor {
    inner: bcj2::Bcj2,
    /// `None` once the garbage collector cleared them: a stream object may hold the
    /// decoder, a cycle the collector must see (`__traverse__`) to free.
    reads: Option<[Py<PyAny>; 4]>,
    out_size: u64,
    /// Decoded output not yet returned, from `pending_pos` on.
    pending: Vec<u8>,
    pending_pos: usize,
    /// Bytes each stream's `read` returned (plus the restored `total_in`).
    counts: [u64; 4],
    /// The end check passed.
    checked: bool,
    /// The error that stopped decoding, raised once the bytes before it are returned.
    /// Kept as the exception object, which `__traverse__` visits: its traceback can
    /// hold a frame that holds this decoder.
    failure: Option<Py<PyAny>>,
    total_out: u64,
}

impl Bcj2Decompressor {
    fn build(streams: [&Bound<'_, PyAny>; 4], inner: bcj2::Bcj2, out_size: u64) -> PyResult<Self> {
        let mut reads = Vec::with_capacity(4);
        for s in streams {
            reads.push(s.getattr("read")?.unbind());
        }
        let reads: [Py<PyAny>; 4] = reads
            .try_into()
            .map_err(|_| PyValueError::new_err("BCJ2 takes four streams"))?;
        Ok(Bcj2Decompressor {
            inner,
            reads: Some(reads),
            out_size,
            pending: Vec::new(),
            pending_pos: 0,
            counts: [0; 4],
            checked: false,
            failure: None,
            total_out: 0,
        })
    }

    fn step(&mut self, py: Python<'_>) {
        let Some(r) = self.reads.as_ref() else {
            self.fail(py, cleared());
            return;
        };
        let reads = [
            r[0].bind(py).clone(),
            r[1].bind(py).clone(),
            r[2].bind(py).clone(),
            r[3].bind(py).clone(),
        ];
        let mut streams = PyStreams {
            reads: &reads,
            counts: &mut self.counts,
        };
        let left = self.out_size - self.inner.decoded();
        if left == 0 {
            match self.inner.check_inputs_finished(&mut streams) {
                Ok(()) => self.checked = true,
                Err(e) => self.fail(py, to_py(e)),
            }
            return;
        }
        if self.pending_pos > 0 {
            self.pending.drain(..self.pending_pos);
            self.pending_pos = 0;
        }
        if let Err(e) = self
            .inner
            .decode_block(left, &mut self.pending, &mut streams)
        {
            self.fail(py, to_py(e));
        }
    }

    fn fail(&mut self, py: Python<'_>, err: PyErr) {
        self.failure = Some(err.into_value(py).into_any());
    }

    fn raise_failure(&self, py: Python<'_>) -> Option<PyErr> {
        self.failure
            .as_ref()
            .map(|e| PyErr::from_value(e.bind(py).clone()))
    }
}

#[pymethods]
impl Bcj2Decompressor {
    #[new]
    #[pyo3(signature = (main, call, jump, rc, *, out_size))]
    fn new(
        main: &Bound<'_, PyAny>,
        call: &Bound<'_, PyAny>,
        jump: &Bound<'_, PyAny>,
        rc: &Bound<'_, PyAny>,
        out_size: OutSize,
    ) -> PyResult<Self> {
        Self::build([main, call, jump, rc], bcj2::Bcj2::new(), out_size.0)
    }

    fn __traverse__(&self, visit: PyVisit<'_>) -> Result<(), PyTraverseError> {
        for r in self.reads.iter().flatten() {
            visit.call(r)?;
        }
        if let Some(e) = &self.failure {
            visit.call(e)?;
        }
        Ok(())
    }

    fn __clear__(&mut self) {
        self.reads = None;
        self.failure = None;
    }

    /// Up to `max_length` bytes of output (all of it when negative); `b""` at the end.
    /// `read(0)` decodes nothing and reads no input: it raises an error the decoder
    /// holds, else returns `b""`.
    #[pyo3(signature = (max_length = MaxLength(-1)))]
    fn read<'py>(
        &mut self,
        py: Python<'py>,
        max_length: MaxLength,
    ) -> PyResult<Bound<'py, PyBytes>> {
        let MaxLength(max_length) = max_length;
        if max_length == 0 {
            if let Some(err) = self.raise_failure(py) {
                return Err(err);
            }
            return Ok(PyBytes::new(py, b""));
        }
        let want = if max_length < 0 {
            usize::MAX
        } else {
            max_length as usize
        };
        let mut result = Vec::new();
        loop {
            let n = (self.pending.len() - self.pending_pos).min(want - result.len());
            result.extend_from_slice(&self.pending[self.pending_pos..self.pending_pos + n]);
            self.pending_pos += n;
            self.total_out += n as u64;
            if result.len() >= want || self.checked {
                break;
            }
            if let Some(err) = self.raise_failure(py) {
                if result.is_empty() {
                    return Err(err);
                }
                break;
            }
            self.step(py);
        }
        // The read that returns the last output byte also runs the end check, so `eof`
        // is true after it; an error from the check is raised by the next call.
        if !self.checked
            && self.failure.is_none()
            && self.inner.decoded() == self.out_size
            && self.pending_pos == self.pending.len()
        {
            self.step(py);
            if result.is_empty() {
                if let Some(err) = self.raise_failure(py) {
                    return Err(err);
                }
            }
        }
        Ok(PyBytes::new(py, &result))
    }

    /// The decoder's state (design D3): the range coder, the output position and the
    /// output not yet returned; none of the streams' buffered bytes. A read decodes to
    /// the end of a 64 KiB `main` chunk, so a state can hold up to five times that
    /// (each converted branch adds 4 bytes), even after a small `read()`. Restore it with
    /// `from_state(state, main, call, jump, rc)`, each stream placed at its
    /// `total_in`.
    fn getstate<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyBytes>> {
        if self.failure.is_some() {
            return Err(PyValueError::new_err("getstate() after an error"));
        }
        let mut out = state_header("bcj2");
        self.inner.save(&mut out);
        state::put_u64(&mut out, self.out_size);
        out.push(u8::from(self.checked));
        state::put_bytes(&mut out, &self.pending[self.pending_pos..]);
        let (a, b, c, d) = self.total_in();
        for t in [a, b, c, d] {
            state::put_u64(&mut out, t);
        }
        Ok(PyBytes::new(py, &out))
    }

    #[classmethod]
    #[pyo3(signature = (state, main, call, jump, rc))]
    fn from_state(
        _cls: &Bound<'_, pyo3::types::PyType>,
        state: &Bound<'_, PyAny>,
        main: &Bound<'_, PyAny>,
        call: &Bound<'_, PyAny>,
        jump: &Bound<'_, PyAny>,
        rc: &Bound<'_, PyAny>,
    ) -> PyResult<Self> {
        let state = input(state)?;
        let head = StateReader::open("bcj2", &state)?;
        let mut r = head.rest("bcj2");
        let inner = bcj2::Bcj2::load(&mut r).map_err(to_py0)?;
        let out_size = r.u64().map_err(to_py0)?;
        let checked = r.bool().map_err(to_py0)?;
        let pending = r.bytes(bcj2::MAX_BLOCK_OUTPUT).map_err(to_py0)?.to_vec();
        let mut counts = [0u64; 4];
        for c in counts.iter_mut() {
            *c = r.u64().map_err(to_py0)?;
        }
        r.finish().map_err(to_py0)?;
        let decoded = inner.decoded();
        if decoded > out_size
            || (pending.len() as u64) > decoded
            || (checked && decoded != out_size)
        {
            return Err(CorruptDataError::new_err(
                "the bcj2 state holds sizes that do not agree",
            ));
        }
        let mut d = Self::build([main, call, jump, rc], inner, out_size)?;
        d.total_out = decoded - pending.len() as u64;
        d.pending = pending;
        d.checked = checked;
        d.counts = counts;
        Ok(d)
    }

    /// True once all `out_size` bytes are returned and the end check passed.
    #[getter]
    fn eof(&self) -> bool {
        self.checked && self.pending_pos == self.pending.len()
    }

    #[getter]
    fn out_size(&self) -> u64 {
        self.out_size
    }

    /// Output bytes decoded so far, returned or not: a read decodes to the end of a
    /// `main` chunk, so this runs ahead of `total_out`. The end check runs once the
    /// read that returns the last byte drains them.
    #[getter]
    fn decoded(&self) -> u64 {
        self.inner.decoded()
    }

    /// Bytes used from each stream: (main, call, jump, rc).
    #[getter]
    fn total_in(&self) -> (u64, u64, u64, u64) {
        let unread = self.inner.unread();
        let t: [u64; 4] = std::array::from_fn(|i| self.counts[i] - unread[i] as u64);
        (t[0], t[1], t[2], t[3])
    }

    #[getter]
    fn total_out(&self) -> u64 {
        self.total_out
    }
}

#[pymodule(gil_used = false)]
fn _speedups(m: &Bound<'_, PyModule>) -> PyResult<()> {
    let py = m.py();
    let kernels = PyDict::new(py);
    for (name, rev) in KERNELS {
        kernels.set_item(name, rev)?;
    }
    m.add("KERNELS", kernels)?;
    m.add("CodecError", py.get_type::<CodecError>())?;
    m.add("CorruptDataError", py.get_type::<CorruptDataError>())?;
    m.add("TruncatedDataError", py.get_type::<TruncatedDataError>())?;
    m.add(
        "UnsupportedDataError",
        py.get_type::<UnsupportedDataError>(),
    )?;
    m.add_function(wrap_pyfunction!(crc16_arc, m)?)?;
    m.add_function(wrap_pyfunction!(crc32c_py, m)?)?;
    m.add("snappy_decompress", wrap_pyfunction!(snappy_decompress, m)?)?;
    m.add("lzo1x_decompress", wrap_pyfunction!(lzo1x_decompress, m)?)?;
    m.add("adc_decompress", wrap_pyfunction!(adc_decompress, m)?)?;
    m.add("lzfse_decompress", wrap_pyfunction!(lzfse_decompress, m)?)?;
    m.add("lzvn_decompress", wrap_pyfunction!(lzvn_decompress, m)?)?;
    m.add("Arm64Decoder", py.get_type::<Arm64Decoder>())?;
    m.add("RiscvDecoder", py.get_type::<RiscvDecoder>())?;
    m.add("ZipCryptoDecryptor", py.get_type::<ZipCryptoDecryptor>())?;
    m.add("LzwDecompressor", py.get_type::<LzwDecompressor>())?;
    m.add("LzxDecompressor", py.get_type::<LzxDecompressor>())?;
    m.add("LzhDecompressor", py.get_type::<LzhDecompressor>())?;
    m.add(
        "ZipLegacyDecompressor",
        py.get_type::<ZipLegacyDecompressor>(),
    )?;
    m.add("BrotliDecompressor", py.get_type::<BrotliDecompressor>())?;
    m.add("PpmdDecompressor", py.get_type::<PpmdDecompressor>())?;
    m.add("Bcj2Decompressor", py.get_type::<Bcj2Decompressor>())?;
    Ok(())
}
