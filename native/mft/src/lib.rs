//! The per-record half of Wick's NTFS file table reader (wick/ntfs.py): Python reads the volume in chunks and
//! hands them here; this applies each record's fixups, walks its attributes and keeps what a scan needs (name,
//! parent folder, size, date, attributes). It does exactly what `ntfs._parse` does, which stays as the fallback
//! and as the reference the tests compare this with, record for record, error for error.

mod jpegopt;
mod looks;
mod matching;
mod priority;

use std::collections::HashMap;

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

const ROOT: u64 = 5;
const FILETIME_EPOCH: u64 = 116_444_736_000_000_000;
const REF_MASK: u64 = 0xFFFF_FFFF_FFFF;

/// A record field that runs past the record's end (Python's struct.unpack_from raises there too).
struct Truncated;

fn u16_at(b: &[u8], at: usize) -> Result<u16, Truncated> {
    b.get(at..at + 2).map(|s| u16::from_le_bytes([s[0], s[1]])).ok_or(Truncated)
}

fn u32_at(b: &[u8], at: usize) -> Result<u32, Truncated> {
    b.get(at..at + 4).map(|s| u32::from_le_bytes(s.try_into().unwrap())).ok_or(Truncated)
}

fn u64_at(b: &[u8], at: usize) -> Result<u64, Truncated> {
    b.get(at..at + 8).map(|s| u64::from_le_bytes(s.try_into().unwrap())).ok_or(Truncated)
}

/// Python's slice `b[start:end]`: clamped to the buffer, never an error.
fn clamped(b: &[u8], start: usize, end: usize) -> &[u8] {
    let s = start.min(b.len());
    &b[s..end.clamp(s, b.len())]
}

/// UTF-16-LE as Python decodes it with errors="replace".
fn utf16(b: &[u8]) -> String {
    let units: Vec<u16> = b.as_chunks::<2>().0.iter().map(|c| u16::from_le_bytes(*c)).collect();
    let mut out = String::with_capacity(units.len());
    let mut it = char::decode_utf16(units.iter().copied()).peekable();
    while let Some(c) = it.next() {
        match c {
            Ok(c) => out.push(c),
            Err(e) => {
                // A high surrogate cut short by the end (only an odd byte after it): Python reports both as one error.
                let high = (0xD800..0xDC00).contains(&e.unpaired_surrogate());
                if high && it.peek().is_none() && b.len() % 2 == 1 {
                    out.push('\u{FFFD}');
                    return out;
                }
                out.push('\u{FFFD}');
            }
        }
    }
    if b.len() % 2 == 1 {
        out.push('\u{FFFD}');
    }
    out
}

/// The update sequence array: each sector's last 2 bytes are stored there. False if the record is torn.
fn fixup(buf: &mut [u8], sector: usize) -> bool {
    let (Ok(usa_off), Ok(usa_count)) = (u16_at(buf, 4), u16_at(buf, 6)) else { return false };
    let (usa_off, usa_count) = (usa_off as usize, usa_count as usize);
    if usa_off + usa_count * 2 > buf.len() || usa_count < 2 {
        return false;
    }
    let usn = [buf[usa_off], buf[usa_off + 1]];
    for i in 1..usa_count {
        let Some(end) = (i * sector).checked_sub(2) else { return false };
        if end + 2 > buf.len() {
            break;
        }
        if buf[end..end + 2] != usn {
            return false;
        }
        buf[end] = buf[usa_off + 2 * i];
        buf[end + 1] = buf[usa_off + 2 * i + 1];
    }
    true
}

struct Attr<'a> {
    kind: u32,
    named: bool,
    resident: bool,
    value: &'a [u8],
    start_vcn: u64,
    real_size: u64,
}

/// Every attribute in the record, as `ntfs._attributes` reads them.
fn attributes(rec: &[u8]) -> Result<Vec<Attr<'_>>, Truncated> {
    let mut out = Vec::new();
    let mut off = u16_at(rec, 0x14)? as usize;
    while off + 16 <= rec.len() {
        let kind = u32_at(rec, off)?;
        let length = u32_at(rec, off + 4)? as usize;
        if kind == 0xFFFF_FFFF || length < 16 || off + length > rec.len() {
            break;
        }
        let (nonres, name_len) = (rec[off + 8], rec[off + 9] as usize);
        let name_off = u16_at(rec, off + 10)? as usize;
        let named = name_len > 0 && !clamped(rec, off + name_off, off + name_off + 2 * name_len).is_empty();
        if nonres == 0 {
            let vlen = u32_at(rec, off + 16)? as usize;
            let voff = u16_at(rec, off + 20)? as usize;
            let value = clamped(rec, off + voff, off + voff + vlen);
            out.push(Attr { kind, named, resident: true, value, start_vcn: 0, real_size: 0 });
        } else {
            let start_vcn = u64_at(rec, off + 16)?;
            u16_at(rec, off + 32)?; // (the run list's offset: read, as the Python does)
            let real_size = u64_at(rec, off + 48)?;
            out.push(Attr { kind, named, resident: false, value: &[], start_vcn, real_size });
        }
        off += length;
    }
    Ok(out)
}

fn filetime(ft: u64) -> f64 {
    if ft > FILETIME_EPOCH {
        (ft - FILETIME_EPOCH) as f64 / 1e7
    } else {
        0.0
    }
}

struct Node {
    index: u64,
    name: String,
    parent: i64,
    is_dir: bool,
    size: u64,
    mtime: f64,
    attrs: u32,
    rank: u8,
}

/// Records fed in order; ``finish`` gives every file and folder in use.
#[pyclass(module = "wick_mft")]
struct Parser {
    record_size: usize,
    sector: usize,
    nodes: Vec<Node>,
    pending_sizes: HashMap<u64, u64>,
    buf: Vec<u8>,
}

impl Parser {
    fn parse(&mut self, raw: &[u8], index: u64) -> Result<(), Truncated> {
        if raw.len() < self.record_size || &raw[..4] != b"FILE" {
            return Ok(());
        }
        self.buf.clear();
        self.buf.extend_from_slice(raw);
        if !fixup(&mut self.buf, self.sector) {
            return Ok(());
        }
        let rec = &self.buf[..];
        let flags = u16_at(rec, 0x16)?;
        if flags & 0x1 == 0 {
            return Ok(()); // not in use (a deleted file)
        }
        let base = u64_at(rec, 0x20)? & REF_MASK;
        let attrs = attributes(rec)?;
        if base != 0 {
            // an extension record: only its file size matters here
            for a in attrs {
                if a.kind == 0x80 && !a.named && !a.resident && a.start_vcn == 0 {
                    self.pending_sizes.insert(base, a.real_size);
                }
            }
            return Ok(());
        }
        let mut node = Node {
            index,
            name: String::new(),
            parent: -1,
            is_dir: flags & 0x2 != 0,
            size: 0,
            mtime: 0.0,
            attrs: 0,
            rank: 9,
        };
        for a in attrs {
            match a.kind {
                0x10 if a.resident && a.value.len() >= 36 => {
                    node.mtime = filetime(u64_at(a.value, 8)?);
                    node.attrs = u32_at(a.value, 32)?;
                }
                0x30 if a.resident && a.value.len() >= 66 => {
                    let parent = u64_at(a.value, 0)? & REF_MASK;
                    let (name_len, namespace) = (a.value[64] as usize, a.value[65]);
                    let rank = match namespace {
                        1 | 3 => 0,
                        0 => 1,
                        2 => 2,
                        _ => 3,
                    };
                    if rank < node.rank {
                        node.name = utf16(clamped(a.value, 66, 66 + 2 * name_len));
                        node.parent = parent as i64;
                        node.rank = rank;
                    }
                }
                0x80 if !a.named => {
                    if a.resident {
                        node.size = a.value.len() as u64;
                    } else if a.start_vcn == 0 {
                        node.size = a.real_size;
                    }
                }
                _ => {}
            }
        }
        if !node.name.is_empty() || index == ROOT {
            self.nodes.push(node);
        }
        Ok(())
    }
}

#[pymethods]
impl Parser {
    #[new]
    fn new(record_size: usize, sector: usize) -> PyResult<Self> {
        if record_size < 512 || sector == 0 {
            return Err(PyValueError::new_err("Unexpected NTFS geometry"));
        }
        Ok(Parser { record_size, sector, nodes: Vec::new(), pending_sizes: HashMap::new(), buf: Vec::new() })
    }

    /// The records in ``data`` (whole records, back to back), the first being number ``first_index``.
    fn feed(&mut self, py: Python<'_>, data: &[u8], first_index: u64) -> PyResult<()> {
        let size = self.record_size;
        py.detach(|| {
            for (k, raw) in data.chunks(size).enumerate() {
                self.parse(raw, first_index + k as u64).map_err(|_| k)?;
            }
            Ok(())
        })
        .map_err(|k: usize| PyValueError::new_err(format!("NTFS record {} runs past its end", first_index + k as u64)))
    }

    /// Every file and folder in use: (record, name, parent, is folder, size, modified, attributes), in record order.
    #[allow(clippy::type_complexity)]
    fn finish(&mut self) -> Vec<(u64, String, i64, bool, u64, f64, u32)> {
        let at: HashMap<u64, usize> = self.nodes.iter().enumerate().map(|(i, n)| (n.index, i)).collect();
        for (base, size) in self.pending_sizes.drain() {
            if let Some(&i) = at.get(&base) {
                let n = &mut self.nodes[i];
                if !n.is_dir && n.size == 0 {
                    n.size = size;
                }
            }
        }
        self.nodes.drain(..).map(|n| (n.index, n.name, n.parent, n.is_dir, n.size, n.mtime, n.attrs)).collect()
    }
}

/// (For the tests: names decoded as the parser decodes them.)
#[pyfunction]
fn _utf16_for_tests(data: &[u8]) -> String {
    utf16(data)
}

#[pymodule]
fn wick_mft(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<Parser>()?;
    m.add_class::<looks::Original>()?;
    m.add_function(wrap_pyfunction!(jpegopt::optimize_jpeg, m)?)?;
    m.add_function(wrap_pyfunction!(matching::close_pairs, m)?)?;
    m.add_function(wrap_pyfunction!(matching::bit_error, m)?)?;
    m.add_function(wrap_pyfunction!(_utf16_for_tests, m)?)?;
    Ok(())
}
