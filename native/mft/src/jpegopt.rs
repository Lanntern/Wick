//! Lossless JPEG optimization: the same coefficients stored as a progressive JPEG, in the scan layout that comes out
//! smallest. It makes exactly the file mozjpeg makes, byte for byte (the tests compare them), by the same search
//! (mozjpeg's jcmaster.c, jcphuff.c, jchuff.c). mozjpeg writes out every scan it considers, twice over; here a table
//! of what each block holds gives a scan's symbols, and so its size, and only the chosen scans, and those too close
//! to call, are written.
//!
//! Only ordinary pictures: 8-bit, Huffman-coded, grey or YCbCr, undamaged. For everything else it returns None, and
//! the caller uses mozjpeg, which knows how to deal with the rest.

use pyo3::prelude::*;
use pyo3::types::PyBytes;

use crate::priority;

/// More than one per block row and column can't happen in a picture this handles; more pixels go to mozjpeg.
const MAX_BLOCKS: usize = 1 << 23;
const MAX_CORR_BITS: usize = 1000;

fn be16(b: &[u8], at: usize) -> Option<usize> {
    Some(usize::from(*b.get(at)?) << 8 | usize::from(*b.get(at + 1)?))
}

// ------------------------------------------------------------------ reading

#[derive(Clone)]
struct Component {
    id: u8,
    h: usize,
    v: usize,
    quant: usize,
    /// Its size in blocks (without padding), and in blocks as stored in interleaved scans.
    wide: usize,
    high: usize,
    stride: usize,
    rows: usize,
    /// 64 coefficients per block, in zigzag order.
    coefs: Vec<i16>,
}

struct Picture {
    width: usize,
    height: usize,
    mcus_wide: usize,
    mcus_high: usize,
    components: Vec<Component>,
    /// Quantization tables as stored (zigzag order).
    quants: [Option<[u16; 64]>; 4],
    jfif: [u8; 7],
    markers: Vec<(u8, usize, usize)>,
}

const LOOK: usize = 9;

/// A Huffman table for decoding: codes up to LOOK bits by lookup, longer ones by length.
struct Decoder {
    look: Vec<u16>, // (length << 8 | symbol; 0: longer than LOOK bits, or no code)
    maxcode: [i32; 18],
    offset: [i32; 17],
    symbols: Vec<u8>,
}

impl Decoder {
    fn new(counts: &[u8], symbols: &[u8]) -> Option<Self> {
        let mut d = Decoder { look: vec![0; 1 << LOOK], maxcode: [-1; 18], offset: [0; 17], symbols: symbols.to_vec() };
        let (mut code, mut k) = (0i32, 0usize);
        for len in 1..=16usize {
            let n = usize::from(counts[len - 1]);
            d.offset[len] = k as i32 - code;
            for _ in 0..n {
                if len <= LOOK {
                    let first = (code as usize) << (LOOK - len);
                    let entry = (len as u16) << 8 | u16::from(symbols[k]);
                    d.look.get_mut(first..first + (1 << (LOOK - len)))?.fill(entry);
                }
                code += 1;
                k += 1;
            }
            if code > 1 << len {
                return None;
            }
            d.maxcode[len] = if n > 0 { code - 1 } else { -1 };
            code <<= 1;
        }
        d.maxcode[17] = i32::MAX;
        Some(d)
    }
}

/// The bits of one scan (between markers, stuffing taken out).
struct Bits<'a> {
    data: &'a [u8],
    at: usize,
    acc: u64,
    have: u32,
    /// Zero bits added past the end: a scan that uses one is cut short.
    made_up: u32,
}

impl<'a> Bits<'a> {
    fn new(data: &'a [u8], at: usize) -> Self {
        Bits { data, at, acc: 0, have: 0, made_up: 0 }
    }

    #[inline(always)]
    fn fill(&mut self) {
        if self.have > 32 {
            return;
        }
        if let Some(four) = self.data.get(self.at..self.at + 4) {
            let v = u32::from_be_bytes([four[0], four[1], four[2], four[3]]);
            if v & 0x8080_8080 & !v.wrapping_add(0x0101_0101) == 0 {
                // (no 0xFF among them)
                self.acc = self.acc << 32 | u64::from(v);
                self.have += 32;
                self.at += 4;
                return;
            }
        }
        self.fill_slowly();
    }

    #[cold]
    fn fill_slowly(&mut self) {
        while self.have <= 32 {
            let b = match self.data.get(self.at) {
                Some(0xFF) if self.data.get(self.at + 1) == Some(&0) => {
                    self.at += 2;
                    0xFF
                }
                Some(0xFF) | None => {
                    self.made_up += 8;
                    0
                }
                Some(&b) => {
                    self.at += 1;
                    b
                }
            };
            self.acc = self.acc << 8 | u64::from(b);
            self.have += 8;
        }
    }

    #[inline(always)]
    fn take(&mut self, n: u32) -> u32 {
        self.have -= n;
        (self.acc >> self.have) as u32 & ((1u32 << n) - 1)
    }

    #[inline(always)]
    fn symbol(&mut self, d: &Decoder) -> Option<u8> {
        self.fill();
        let e = d.look[(self.acc >> (self.have - LOOK as u32)) as usize & ((1 << LOOK) - 1)];
        if e != 0 {
            self.have -= u32::from(e >> 8);
            return Some(e as u8);
        }
        let top = (self.acc >> (self.have - 16)) as i32 & 0xFFFF;
        for len in LOOK + 1..=16 {
            let code = top >> (16 - len);
            if code <= d.maxcode[len] {
                self.have -= len as u32;
                return d.symbols.get((code + d.offset[len]) as usize).copied();
            }
        }
        None
    }

    /// `n` more bits as JPEG's signed number.
    #[inline(always)]
    fn number(&mut self, n: u32) -> i32 {
        if n == 0 {
            return 0;
        }
        let v = self.take(n) as i32;
        if v < 1 << (n - 1) {
            v - (1 << n) + 1
        } else {
            v
        }
    }

    /// At the end of a scan or restart interval: everything used up but the padding, and nothing made up.
    fn finish(&self) -> Option<usize> {
        let left = self.have.checked_sub(self.made_up)?;
        (left < 8 && matches!(self.data.get(self.at), Some(0xFF))).then_some(self.at)
    }
}

struct Scan {
    ss: usize,
    se: usize,
    ah: u32,
    al: u32,
}

struct Reader<'a> {
    data: &'a [u8],
    dc: [Option<Decoder>; 4],
    ac: [Option<Decoder>; 4],
    restart: usize,
}

impl Reader<'_> {
    fn huffman(&mut self, mut seg: &[u8]) -> Option<()> {
        while !seg.is_empty() {
            let (head, counts) = (seg[0], seg.get(1..17)?);
            let n: usize = counts.iter().map(|&c| usize::from(c)).sum();
            let symbols = seg.get(17..17 + n)?;
            let slot = usize::from(head & 15);
            if n > 256 || slot > 3 || head >> 4 > 1 || (head >> 4 == 0 && symbols.iter().any(|&s| s > 11)) {
                return None;
            }
            let table = Decoder::new(counts, symbols)?;
            if head >> 4 == 0 {
                self.dc[slot] = Some(table);
            } else {
                self.ac[slot] = Some(table);
            }
            seg = &seg[17 + n..];
        }
        Some(())
    }

    /// Decode one scan into `pic`; where the next marker is.
    fn scan(
        &self,
        pic: &mut Picture,
        parts: &[(usize, usize, usize)],
        s: &Scan,
        at: usize,
        progressive: bool,
    ) -> Option<usize> {
        let single = parts.len() == 1;
        let (mcus_wide, mcus_high) = if single {
            let c = &pic.components[parts[0].0];
            (c.wide, c.high)
        } else {
            (pic.mcus_wide, pic.mcus_high)
        };
        let total = mcus_wide * mcus_high;
        let mut bits = Bits::new(self.data, at);
        let mut pred = [0i32; 4];
        let mut eobrun = 0u32;
        let (mut until_restart, mut restarts) = (self.restart, 0u8);
        // (each component's tables and how many blocks of it one MCU has)
        let mut plan = Vec::with_capacity(parts.len());
        for &(c, dc, ac) in parts {
            let needs_dc = s.ss == 0 && s.ah == 0;
            let needs_ac = s.se > 0;
            let dc = if needs_dc { Some(self.dc[dc].as_ref()?) } else { None };
            let ac = if needs_ac { Some(self.ac[ac].as_ref()?) } else { None };
            let comp = &pic.components[c];
            let (h, v) = if single { (1, 1) } else { (comp.h, comp.v) };
            plan.push((c, dc, ac, h, v));
        }
        for mcu in 0..total {
            if self.restart > 0 && until_restart == 0 {
                if eobrun > 0 {
                    return None;
                }
                let end = bits.finish()?;
                if self.data.get(end + 1) != Some(&(0xD0 + restarts)) {
                    return None;
                }
                restarts = (restarts + 1) & 7;
                bits = Bits::new(self.data, end + 2);
                pred = [0; 4];
                until_restart = self.restart;
            }
            until_restart = until_restart.wrapping_sub(1);
            let (mx, my) = (mcu % mcus_wide, mcu / mcus_wide);
            for &(c, dc, ac, h, v) in &plan {
                let comp = &mut pic.components[c];
                for y in 0..v {
                    for x in 0..h {
                        let b = ((my * v + y) * comp.stride + mx * h + x) * 64;
                        let block: &mut [i16; 64] = (&mut comp.coefs[b..b + 64]).try_into().ok()?;
                        if !progressive {
                            baseline(&mut bits, block, &mut pred[c], dc?, ac?)?;
                        } else if s.ss == 0 {
                            if s.ah == 0 {
                                let n = u32::from(bits.symbol(dc?)?);
                                pred[c] += bits.number(n);
                                block[0] = i16::try_from(pred[c] << s.al).ok()?;
                            } else {
                                bits.fill();
                                block[0] |= (bits.take(1) << s.al) as i16;
                            }
                        } else if s.ah == 0 {
                            ac_first(&mut bits, block, s, &mut eobrun, ac?)?;
                        } else {
                            ac_refine(&mut bits, block, s, &mut eobrun, ac?)?;
                        }
                    }
                }
            }
        }
        if eobrun > 0 {
            return None;
        }
        bits.finish()
    }
}

#[inline(always)]
fn baseline(bits: &mut Bits<'_>, block: &mut [i16; 64], pred: &mut i32, dc: &Decoder, ac: &Decoder) -> Option<()> {
    let n = u32::from(bits.symbol(dc)?);
    *pred += bits.number(n);
    block[0] = i16::try_from(*pred).ok()?;
    let mut k = 1;
    while k < 64 {
        let s = bits.symbol(ac)?;
        let (run, n) = (usize::from(s >> 4), u32::from(s & 15));
        if n == 0 {
            if run != 15 {
                if run != 0 {
                    return None;
                }
                break;
            }
            k += 16;
            continue;
        }
        k += run;
        *block.get_mut(k)? = bits.number(n) as i16;
        k += 1;
    }
    (k <= 64).then_some(())
}

fn ac_first(bits: &mut Bits<'_>, block: &mut [i16; 64], s: &Scan, eobrun: &mut u32, ac: &Decoder) -> Option<()> {
    if *eobrun > 0 {
        *eobrun -= 1;
        return Some(());
    }
    let mut k = s.ss;
    while k <= s.se {
        let sym = bits.symbol(ac)?;
        let (run, n) = (usize::from(sym >> 4), u32::from(sym & 15));
        if n == 0 {
            if run != 15 {
                *eobrun = (1 << run) - 1 + bits.take(run as u32);
                break;
            }
            k += 16;
            continue;
        }
        k += run;
        if k > s.se {
            return None;
        }
        block[k] = i16::try_from(bits.number(n) << s.al).ok()?;
        k += 1;
    }
    (k <= s.se + 1).then_some(())
}

fn ac_refine(bits: &mut Bits<'_>, block: &mut [i16; 64], s: &Scan, eobrun: &mut u32, ac: &Decoder) -> Option<()> {
    let (plus, minus) = (1i16 << s.al, -1i16 << s.al);
    let correct = |bits: &mut Bits<'_>, v: &mut i16| -> Option<()> {
        bits.fill();
        if bits.take(1) == 1 {
            if *v & plus != 0 {
                return None; // (the bit is there already: damaged)
            }
            *v += if *v > 0 { plus } else { minus };
        }
        Some(())
    };
    let mut k = s.ss;
    if *eobrun == 0 {
        while k <= s.se {
            let sym = bits.symbol(ac)?;
            let (mut run, n) = (usize::from(sym >> 4), sym & 15);
            let mut new = 0;
            match n {
                0 if run != 15 => {
                    *eobrun = (1 << run) + bits.take(run as u32);
                    break;
                }
                0 => {}
                1 => new = if bits.take(1) == 1 { plus } else { minus },
                _ => return None,
            }
            loop {
                if k > s.se {
                    if new != 0 {
                        return None;
                    }
                    break;
                }
                if block[k] != 0 {
                    correct(bits, &mut block[k])?;
                } else {
                    if run == 0 {
                        if new != 0 {
                            block[k] = new;
                        }
                        k += 1;
                        break;
                    }
                    run -= 1;
                }
                k += 1;
            }
        }
    }
    if *eobrun > 0 {
        for v in &mut block[k..=s.se] {
            if *v != 0 {
                correct(bits, v)?;
            }
        }
        *eobrun -= 1;
    }
    Some(())
}

/// The picture's coefficients and markers; None for anything but an ordinary, undamaged JPEG.
fn read(data: &[u8]) -> Option<Picture> {
    if data.get(..2)? != [0xFF, 0xD8] {
        return None;
    }
    let mut r = Reader { data, dc: Default::default(), ac: Default::default(), restart: 0 };
    let mut quants: [Option<[u16; 64]>; 4] = [None; 4];
    let mut markers = Vec::new();
    let (mut jfif, mut saw_jfif, mut adobe) = ([1, 1, 0, 0, 1, 0, 1], false, None);
    let mut pic: Option<Picture> = None;
    let mut progressive = false;
    // (progressive: the bit each coefficient is known down to; -1: not yet sent)
    let mut known: Vec<[i8; 64]> = Vec::new();
    let mut at = 2;
    loop {
        if *data.get(at)? != 0xFF {
            return None;
        }
        while *data.get(at + 1)? == 0xFF {
            at += 1;
        }
        let marker = data[at + 1];
        if marker == 0xD9 {
            break;
        }
        let len = be16(data, at + 2)?;
        let (start, end) = (at + 4, at + 2 + len);
        let seg = data.get(start..end)?;
        at = end;
        match marker {
            0xDB => {
                if pic.is_some() {
                    return None; // (tables that change between scans)
                }
                let mut seg = seg;
                while !seg.is_empty() {
                    let (wide, slot) = (seg[0] >> 4, usize::from(seg[0] & 15));
                    let size = match wide {
                        0 => 64,
                        1 => 128,
                        _ => return None,
                    };
                    let body = seg.get(1..=size)?;
                    let mut table = [0; 64];
                    for (i, q) in table.iter_mut().enumerate() {
                        *q = if wide == 0 { u16::from(body[i]) } else { be16(body, 2 * i)? as u16 };
                    }
                    *quants.get_mut(slot)? = Some(table);
                    seg = &seg[1 + size..];
                }
            }
            0xC4 => r.huffman(seg)?,
            0xDD => r.restart = if len == 4 { be16(seg, 0)? } else { return None },
            0xC0..=0xC2 => {
                if pic.is_some() || *seg.first()? != 8 {
                    return None;
                }
                progressive = marker == 0xC2;
                let (height, width, n) = (be16(seg, 1)?, be16(seg, 3)?, usize::from(*seg.get(5)?));
                if width == 0 || height == 0 || !(n == 1 || n == 3) || seg.len() != 6 + 3 * n {
                    return None;
                }
                let mut components = Vec::new();
                for c in seg[6..].as_chunks::<3>().0 {
                    let (h, v) = (usize::from(c[1] >> 4), usize::from(c[1] & 15));
                    if !(1..=4).contains(&h) || !(1..=4).contains(&v) || c[2] > 3 {
                        return None;
                    }
                    components.push(Component {
                        id: c[0],
                        h,
                        v,
                        quant: usize::from(c[2]),
                        wide: 0,
                        high: 0,
                        stride: 0,
                        rows: 0,
                        coefs: Vec::new(),
                    });
                }
                let (hmax, vmax) = (components.iter().map(|c| c.h).max()?, components.iter().map(|c| c.v).max()?);
                let (mcus_wide, mcus_high) = (width.div_ceil(8 * hmax), height.div_ceil(8 * vmax));
                if n > 1 && components.iter().map(|c| c.h * c.v).sum::<usize>() > 10 {
                    return None;
                }
                let blocks: usize = components.iter().map(|c| mcus_wide * c.h * mcus_high * c.v).sum();
                if blocks > MAX_BLOCKS {
                    return None;
                }
                for c in &mut components {
                    c.wide = (width * c.h).div_ceil(8 * hmax);
                    c.high = (height * c.v).div_ceil(8 * vmax);
                    c.stride = mcus_wide * c.h;
                    c.rows = mcus_high * c.v;
                    c.coefs = vec![0; c.stride * c.rows * 64];
                }
                known = vec![[-1; 64]; n];
                pic = Some(Picture {
                    width,
                    height,
                    mcus_wide,
                    mcus_high,
                    components,
                    quants: [None; 4],
                    jfif: [0; 7],
                    markers: Vec::new(),
                });
            }
            0xDA => {
                let pic = pic.as_mut()?;
                let n = usize::from(*seg.first()?);
                if !(1..=pic.components.len()).contains(&n) || seg.len() != 4 + 2 * n {
                    return None;
                }
                let mut parts = Vec::new();
                for p in seg[1..=2 * n].as_chunks::<2>().0 {
                    let c = pic.components.iter().position(|c| c.id == p[0])?;
                    let (dc, ac) = (usize::from(p[1] >> 4), usize::from(p[1] & 15));
                    if dc > 3 || ac > 3 || parts.last().is_some_and(|&(last, _, _)| last >= c) {
                        return None;
                    }
                    parts.push((c, dc, ac));
                }
                let tail = &seg[1 + 2 * n..];
                let s = Scan {
                    ss: usize::from(tail[0]),
                    se: usize::from(tail[1]),
                    ah: u32::from(tail[2] >> 4),
                    al: u32::from(tail[2] & 15),
                };
                if progressive {
                    let band = if s.ss == 0 { s.se == 0 } else { s.ss <= s.se && s.se < 64 && n == 1 };
                    if !band || s.al > 13 || (s.ah != 0 && s.ah != s.al + 1) {
                        return None;
                    }
                } else if (s.ss, s.se, s.ah, s.al) != (0, 63, 0, 0) {
                    return None;
                }
                for &(c, _, _) in &parts {
                    for k in &mut known[c][s.ss..=s.se] {
                        // (each coefficient sent once, then refined a bit at a time)
                        if *k != if s.ah == 0 { -1 } else { s.ah as i8 } {
                            return None;
                        }
                        *k = s.al as i8;
                    }
                }
                at = r.scan(pic, &parts, &s, at, progressive)?;
            }
            0xE0..=0xEF | 0xFE => {
                if marker == 0xE0 && seg.len() >= 14 && seg.starts_with(b"JFIF\0") {
                    saw_jfif = true;
                    if seg[5] == 1 {
                        jfif[..2].copy_from_slice(&seg[5..7]);
                    }
                    jfif[2..].copy_from_slice(&seg[7..12]);
                } else if marker == 0xE0 && seg.starts_with(b"JFIF\0") {
                    return None;
                } else {
                    if marker == 0xEE && seg.starts_with(b"Adobe") {
                        adobe = Some(*seg.get(11)?);
                    }
                    markers.push((marker, start, end));
                }
            }
            _ => return None,
        }
    }
    let mut pic = pic?;
    if known.iter().flatten().any(|&k| k != 0) {
        return None; // (a scan is missing)
    }
    if pic.components.len() == 3 {
        let ids = [pic.components[0].id, pic.components[1].id, pic.components[2].id];
        let ycbcr = saw_jfif || adobe.map_or(ids == [1, 2, 3], |transform| transform == 1);
        if !ycbcr {
            return None;
        }
    }
    if pic.components.iter().any(|c| quants[c.quant].is_none()) {
        return None;
    }
    pic.quants = quants;
    pic.jfif = jfif;
    pic.markers = markers;
    Some(pic)
}

// ------------------------------------------------------------------ the picture's nonzero coefficients

/// One component's AC coefficients that aren't zero, block after block: position (zigzag) << 16 | sign << 15 | size.
struct Sparse {
    entries: Vec<u32>,
    /// Where each block's entries end.
    ends: Vec<u32>,
}

impl Sparse {
    fn new(c: &Component) -> Option<Self> {
        let mut s =
            Sparse { entries: Vec::with_capacity(c.wide * c.high * 8), ends: Vec::with_capacity(c.wide * c.high) };
        for row in 0..c.high {
            let from = row * c.stride * 64;
            for block in c.coefs[from..from + c.wide * 64].as_chunks::<64>().0 {
                let mut mask = 0u64;
                for (i, eight) in block.as_chunks::<8>().0.iter().enumerate() {
                    let mut m = 0u64;
                    for (j, &v) in eight.iter().enumerate() {
                        m |= u64::from(v != 0) << j;
                    }
                    mask |= m << (8 * i);
                }
                mask &= !1;
                while mask != 0 {
                    let k = mask.trailing_zeros();
                    mask &= mask - 1;
                    let v = block[k as usize];
                    let size = u32::from(v.unsigned_abs());
                    if size > 1023 {
                        return None; // (more bits than an 8-bit JPEG may have)
                    }
                    s.entries.push(k << 16 | u32::from(v < 0) << 15 | size);
                }
                s.ends.push(u32::try_from(s.entries.len()).ok()?);
            }
        }
        Some(s)
    }
}

// ------------------------------------------------------------------ one scan

/// Where a scan's symbols go: counted, or written.
trait Sink {
    /// A symbol and the `n` (up to 16) bits after it.
    fn symbol(&mut self, symbol: u32, bits: u32, n: u32);
    /// Bits without a symbol, one per byte.
    fn loose(&mut self, bits: &[u8]);
}

struct Counter {
    freq: [u32; 257],
    loose: usize,
}

impl Counter {
    fn new() -> Self {
        Counter { freq: [0; 257], loose: 0 }
    }
}

impl Sink for Counter {
    #[inline(always)]
    fn symbol(&mut self, symbol: u32, _bits: u32, _n: u32) {
        self.freq[symbol as usize] += 1;
    }

    #[inline(always)]
    fn loose(&mut self, bits: &[u8]) {
        self.loose += bits.len();
    }
}

struct Writer {
    out: Vec<u8>,
    codes: [u32; 257], // (length << 16 | code)
    acc: u64,
    have: u32,
}

impl Writer {
    #[inline(always)]
    fn put(&mut self, bits: u32, n: u32) {
        self.acc = self.acc << n | u64::from(bits);
        self.have += n;
        if self.have >= 32 {
            self.have -= 32;
            let v = (self.acc >> self.have) as u32;
            if v & 0x8080_8080 & !v.wrapping_add(0x0101_0101) == 0 {
                self.out.extend_from_slice(&v.to_be_bytes());
            } else {
                self.stuffed(v);
            }
        }
    }

    #[cold]
    fn stuffed(&mut self, v: u32) {
        for b in v.to_be_bytes() {
            self.byte(b);
        }
    }

    fn byte(&mut self, b: u8) {
        self.out.push(b);
        if b == 0xFF {
            self.out.push(0);
        }
    }

    /// Everything written, filled up to a whole byte with ones.
    fn finish(mut self) -> Vec<u8> {
        let pad = (8 - self.have % 8) % 8;
        self.acc = self.acc << pad | ((1 << pad) - 1);
        self.have += pad;
        while self.have > 0 {
            self.have -= 8;
            self.byte((self.acc >> self.have) as u8);
        }
        self.out
    }
}

impl Sink for Writer {
    #[inline(always)]
    fn symbol(&mut self, symbol: u32, bits: u32, n: u32) {
        let code = self.codes[symbol as usize];
        self.put((code & 0xFFFF) << n | bits, (code >> 16) + n);
    }

    #[inline(always)]
    fn loose(&mut self, bits: &[u8]) {
        for &b in bits {
            self.put(b.into(), 1);
        }
    }
}

/// Blocks in a row that end with zeros, sent as one symbol, and the correction bits that go after it.
struct EndOfBands {
    run: u32,
    waiting: Vec<u8>,
}

impl EndOfBands {
    fn new() -> Self {
        EndOfBands { run: 0, waiting: Vec::with_capacity(MAX_CORR_BITS) }
    }

    #[inline(always)]
    fn flush(&mut self, to: &mut impl Sink) {
        if self.run > 0 {
            let n = self.run.ilog2();
            to.symbol(n << 4, self.run & ((1 << n) - 1), n);
            self.run = 0;
            if !self.waiting.is_empty() {
                to.loose(&self.waiting);
                self.waiting.clear();
            }
        }
    }
}

/// The first scan of coefficients `ss..=se`, without their lowest `al` bits.
fn first(c: &Sparse, ss: u32, se: u32, al: u32, to: &mut impl Sink) {
    let mut ends = EndOfBands::new();
    let mut from = 0;
    for &end in &c.ends {
        let mut next = ss;
        for &e in &c.entries[from as usize..end as usize] {
            let k = e >> 16;
            let size = (e & 0x7FFF) >> al;
            if k < ss || size == 0 {
                continue;
            }
            if k > se {
                break;
            }
            ends.flush(to);
            let mut run = k - next;
            while run > 15 {
                to.symbol(0xF0, 0, 0);
                run -= 16;
            }
            let n = size.ilog2() + 1;
            let bits = if e & 0x8000 != 0 { !size & ((1 << n) - 1) } else { size };
            to.symbol(run << 4 | n, bits, n);
            next = k + 1;
        }
        if next <= se {
            ends.run += 1;
            if ends.run == 0x7FFF {
                ends.flush(to);
            }
        }
        from = end;
    }
    ends.flush(to);
}

/// The scan that adds bit `al` to every AC coefficient.
fn refine(c: &Sparse, al: u32, to: &mut impl Sink) {
    let mut ends = EndOfBands::new();
    let mut from = 0;
    let mut correct = [0u8; 64];
    for &end in &c.ends {
        let block = &c.entries[from as usize..end as usize];
        from = end;
        // (after the last coefficient that becomes nonzero in this scan, runs fold into the end of the band)
        let last_new = block.iter().rfind(|&&e| (e & 0x7FFF) >> al == 1).map_or(0, |&e| e >> 16);
        let (mut next, mut run, mut corrected) = (1, 0, 0);
        for &e in block {
            let size = (e & 0x7FFF) >> al;
            if size == 0 {
                continue;
            }
            let k = e >> 16;
            run += k - next;
            next = k + 1;
            while run > 15 && k <= last_new {
                ends.flush(to);
                to.symbol(0xF0, 0, 0);
                run -= 16;
                to.loose(&correct[..corrected]);
                corrected = 0;
            }
            if size > 1 {
                correct[corrected] = (size & 1) as u8;
                corrected += 1;
                continue;
            }
            ends.flush(to);
            to.symbol(run << 4 | 1, u32::from(e & 0x8000 == 0), 1);
            to.loose(&correct[..corrected]);
            corrected = 0;
            run = 0;
        }
        if run | (64 - next) > 0 || corrected > 0 {
            ends.run += 1;
            ends.waiting.extend_from_slice(&correct[..corrected]);
            if ends.run == 0x7FFF || ends.waiting.len() > MAX_CORR_BITS - 64 + 1 {
                ends.flush(to);
            }
        }
    }
    ends.flush(to);
}

/// A component without its lowest `al` bits, counted so that how often each symbol comes up in a first scan of any
/// band follows from a look at each block instead of at each coefficient.
struct Level {
    /// How often each symbol comes up at each position, when the scan starts at the first AC coefficient...
    counts: Vec<[u32; 256]>,
    /// ...with the symbols themselves, block after block.
    symbols: Vec<u8>,
    /// Each block's nonzero positions, and where its symbols start.
    blocks: Vec<(u64, u32)>,
}

impl Level {
    fn new(c: &Sparse, al: u32) -> Self {
        let mut l = Level {
            counts: vec![[0; 256]; 64],
            symbols: Vec::with_capacity(c.entries.len()),
            blocks: Vec::with_capacity(c.ends.len()),
        };
        let mut from = 0;
        for &end in &c.ends {
            let (mut next, mut mask, start) = (1, 0u64, l.symbols.len() as u32);
            for &e in &c.entries[from as usize..end as usize] {
                let size = (e & 0x7FFF) >> al;
                if size == 0 {
                    continue;
                }
                let k = e >> 16;
                let run = k - next;
                let symbol = (run & 15) << 4 | (size.ilog2() + 1);
                let counts = &mut l.counts[k as usize & 63];
                counts[symbol as usize & 255] += 1;
                counts[0xF0] += run >> 4;
                l.symbols.push(symbol as u8);
                mask |= 1 << k;
                next = k + 1;
            }
            l.blocks.push((mask, start));
            from = end;
        }
        l
    }

    /// How often each symbol comes up in the first scan of `ss..=se`.
    fn band(&self, ss: u32, se: u32) -> [u32; 257] {
        let mut freq = [0u32; 257];
        for counts in &self.counts[ss as usize..=se as usize] {
            for (f, n) in freq.iter_mut().zip(counts) {
                *f += n;
            }
        }
        let band = (u64::MAX >> (63 - se)) & (u64::MAX << ss);
        let below = (1u64 << ss) - 1;
        let mut run = 0u32;
        for &(mask, start) in &self.blocks {
            let m = mask & band;
            if m != 0 {
                if run > 0 {
                    freq[(run.ilog2() << 4) as usize] += 1;
                    run = 0;
                }
                if ss > 1 {
                    // (its first symbol: the run of zeros starts at the band, not at the coefficient before it)
                    let k = m.trailing_zeros();
                    let before = mask & below;
                    let was = k - (64 - before.leading_zeros()).max(1);
                    let now = k - ss;
                    if was != now {
                        let symbol = self.symbols[(start + before.count_ones()) as usize];
                        freq[usize::from(symbol)] -= 1;
                        freq[(now << 4 & 0xF0 | u32::from(symbol & 15)) as usize] += 1;
                        freq[0xF0] = freq[0xF0] + (now >> 4) - (was >> 4);
                    }
                }
            }
            run += u32::from(m >> se == 0);
            if run == 0x7FFF {
                freq[14 << 4] += 1;
                run = 0;
            }
        }
        if run > 0 {
            freq[(run.ilog2() << 4) as usize] += 1;
        }
        freq
    }
}

/// The best code for these frequencies, as mozjpeg makes it (jpeg_gen_optimal_table): how many codes of each length,
/// and the symbols by length.
fn optimal(freq: &[u32; 257]) -> Option<([u8; 17], Vec<u8>)> {
    let mut symbols: Vec<usize> = (0..256).filter(|&i| freq[i] > 0).collect();
    symbols.push(256); // (so that no real symbol gets the code of all ones)
    let n = symbols.len();
    let mut f: Vec<u32> = symbols.iter().map(|&i| freq[i]).collect();
    f[n - 1] = 1;
    let (mut size, mut other) = (vec![0usize; n], vec![usize::MAX; n]);
    loop {
        let (mut c1, mut c2) = (usize::MAX, usize::MAX);
        let (mut v, mut v2) = (1_000_000_000u32, 1_000_000_000u32);
        for (i, &x) in f.iter().enumerate() {
            if x <= v2 {
                if x <= v {
                    (c2, v2) = (c1, v);
                    (c1, v) = (i, x);
                } else {
                    (c2, v2) = (i, x);
                }
            }
        }
        if c2 == usize::MAX {
            break;
        }
        f[c1] += f[c2];
        f[c2] = 1_000_000_001;
        size[c1] += 1;
        while other[c1] != usize::MAX {
            c1 = other[c1];
            size[c1] += 1;
        }
        other[c1] = c2;
        size[c2] += 1;
        while other[c2] != usize::MAX {
            c2 = other[c2];
            size[c2] += 1;
        }
    }
    let mut bits = [0i32; 33];
    for &s in &size {
        *bits.get_mut(s)? += 1;
    }
    let mut place = [0usize; 33];
    let mut p = 0;
    for i in 1..33 {
        place[i] = p;
        p += bits[i] as usize;
    }
    // Codes over 16 bits aren't allowed: shorten them (the standard's K.2).
    for i in (17..33).rev() {
        while bits[i] > 0 {
            let mut j = i - 2;
            while bits[j] == 0 {
                j -= 1;
            }
            bits[i] -= 2;
            bits[i - 1] += 1;
            bits[j + 1] += 2;
            bits[j] -= 1;
        }
    }
    let longest = (0..=16).rev().find(|&i| bits[i] != 0)?;
    bits[longest] -= 1;
    let mut counts = [0; 17];
    for (c, &b) in counts.iter_mut().zip(&bits) {
        *c = u8::try_from(b).ok()?;
    }
    let mut sorted = vec![0; n - 1];
    for i in 0..n - 1 {
        sorted[place[size[i]]] = symbols[i] as u8;
        place[size[i]] += 1;
    }
    Some((counts, sorted))
}

/// A scan's Huffman table: as the file stores it, and the codes to write with (length << 16 | code).
struct Table {
    stored: Vec<u8>,
    codes: [u32; 257],
}

impl Table {
    /// `slot`: 0x10 for AC, plus its number.
    fn new(slot: u8, freq: &[u32; 257]) -> Option<Self> {
        let (counts, symbols) = optimal(freq)?;
        let mut stored = vec![slot];
        stored.extend_from_slice(&counts[1..]);
        stored.extend_from_slice(&symbols);
        let mut codes = [0; 257];
        let (mut code, mut k) = (0u32, 0);
        for (len, &n) in counts.iter().enumerate().skip(1) {
            for _ in 0..n {
                codes[usize::from(symbols[k])] = (len as u32) << 16 | code;
                code += 1;
                k += 1;
            }
            code <<= 1;
        }
        Some(Table { stored, codes })
    }
}

/// A scan's tables and header.
fn scan_header(tables: &[&Table], parts: &[(u8, u8)], (ss, se, ah, al): (u8, u8, u8, u8)) -> Vec<u8> {
    let mut out = vec![0xFF, 0xC4];
    let len: usize = tables.iter().map(|t| t.stored.len()).sum();
    out.extend_from_slice(&(len as u16 + 2).to_be_bytes());
    tables.iter().for_each(|t| out.extend_from_slice(&t.stored));
    out.extend_from_slice(&[0xFF, 0xDA, 0, 6 + 2 * parts.len() as u8, parts.len() as u8]);
    parts.iter().for_each(|&(id, slots)| out.extend_from_slice(&[id, slots]));
    out.extend_from_slice(&[ss, se, ah << 4 | al]);
    out
}

/// The DC coefficients of every component, together in one scan.
fn dc_scan(pic: &Picture) -> Option<Vec<u8>> {
    let single = pic.components.len() == 1;
    let (mcus_wide, mcus_high) =
        if single { (pic.components[0].wide, pic.components[0].high) } else { (pic.mcus_wide, pic.mcus_high) };
    let mut freq = [[0u32; 257]; 2];
    let mut list: Vec<(usize, u32, u32)> = Vec::new(); // (table, bits, how many)
    let mut pred = [0i32; 3];
    for my in 0..mcus_high {
        for mx in 0..mcus_wide {
            // (padding blocks repeat the block before them, whichever component it is of)
            let mut before = 0;
            for (ci, c) in pic.components.iter().enumerate() {
                let slot = usize::from(ci > 0);
                let (h, v) = if single { (1, 1) } else { (c.h, c.v) };
                for y in 0..v {
                    for x in 0..h {
                        let (bx, by) = (mx * h + x, my * v + y);
                        if bx < c.wide && by < c.high {
                            before = i32::from(c.coefs[(by * c.stride + bx) * 64]);
                        }
                        let diff = before - pred[ci];
                        pred[ci] = before;
                        let n = if diff == 0 { 0 } else { diff.unsigned_abs().ilog2() + 1 };
                        if n > 11 {
                            return None;
                        }
                        let bits = (if diff < 0 { diff - 1 } else { diff }) as u32 & ((1 << n) - 1);
                        freq[slot][n as usize] += 1;
                        list.push((slot, bits, n));
                    }
                }
            }
        }
    }
    let tables: Vec<Table> =
        (0..=u8::from(!single)).map(|i| Table::new(i, &freq[usize::from(i)])).collect::<Option<_>>()?;
    let parts: Vec<(u8, u8)> = pic.components.iter().enumerate().map(|(i, c)| (c.id, u8::from(i > 0) << 4)).collect();
    let out = scan_header(&tables.iter().collect::<Vec<_>>(), &parts, (0, 0, 0, 0));
    let mut to = Writer { out, codes: [0; 257], acc: 0, have: 0 };
    for (slot, bits, n) in list {
        let code = tables[slot].codes[n as usize];
        to.put((code & 0xFFFF) << n | bits, (code >> 16) + n);
    }
    Some(to.finish())
}

/// A scan the search considers: which one, its table, and its size (without the zero bytes that JPEG puts after
/// every 0xFF byte, which take writing it to know: about one byte in 256).
struct Candidate {
    component: usize,
    ss: u8,
    se: u8,
    ah: u8,
    al: u8,
    table: Table,
    size: usize,
    written: Option<Vec<u8>>,
}

/// One component to search, with the slot of its Huffman tables.
struct Part<'a> {
    id: u8,
    slot: u8,
    c: &'a Sparse,
}

impl Candidate {
    fn new(component: usize, p: &Part<'_>, (ss, se, ah, al): (u8, u8, u8, u8), seen: &Counter) -> Option<Self> {
        let table = Table::new(0x10 | p.slot, &seen.freq)?;
        let bits: usize = (0..256)
            .map(|s| {
                // (an end-of-band symbol's bits are counted in its upper half)
                let after = if s & 15 > 0 {
                    s & 15
                } else if s == 0xF0 {
                    0
                } else {
                    s >> 4
                };
                seen.freq[s] as usize * ((table.codes[s] >> 16) as usize + after)
            })
            .sum();
        // (marker, length, table; marker, length, one component, band, bits)
        let size = 4 + table.stored.len() + 10 + (bits + seen.loose).div_ceil(8);
        Some(Candidate { component, ss, se, ah, al, table, size, written: None })
    }

    fn write(&mut self, parts: &[Part<'_>]) -> &[u8] {
        let p = &parts[self.component];
        self.written.get_or_insert_with(|| {
            let mut out = Vec::with_capacity(self.size + self.size / 64 + 16);
            out.extend_from_slice(&scan_header(
                &[&self.table],
                &[(p.id, p.slot)],
                (self.ss, self.se, self.ah, self.al),
            ));
            let mut to = Writer { out, codes: self.table.codes, acc: 0, have: 0 };
            if self.ah == 0 {
                first(p.c, self.ss.into(), self.se.into(), self.al.into(), &mut to);
            } else {
                refine(p.c, self.al.into(), &mut to);
            }
            to.finish()
        })
    }
}

/// Whether the scans of `a` are smaller than those of `b`. Decided from the counted sizes unless it's close; then
/// they are written out.
fn smaller(a: &mut [&mut Candidate], b: &mut [&mut Candidate], parts: &[Part<'_>]) -> bool {
    let size = |scans: &[&mut Candidate]| scans.iter().map(|c| c.size).sum::<usize>();
    let (x, y) = (size(a), size(b));
    // (over 10,850 pairs, the counted sizes were in the wrong order only up to 0.12% apart)
    if x.abs_diff(y) > x.max(y) / 300 + 64 {
        return x < y;
    }
    let exact = |scans: &mut [&mut Candidate]| scans.iter_mut().map(|c| c.write(parts).len()).sum::<usize>();
    exact(a) < exact(b)
}

/// The chosen scans of luma (one component) or chroma (two): the bands, and the bits added to them later, from the
/// lowest bit up.
struct Chosen {
    bands: Vec<Vec<u8>>,
    refinements: Vec<Vec<Vec<u8>>>,
}

/// Both results, worked out side by side when there are threads for it.
fn both<A: Send, B: Send>(at_once: bool, a: impl FnOnce() -> A + Send, b: impl FnOnce() -> B) -> (A, B) {
    if !at_once {
        return (a(), b());
    }
    let level = priority::current();
    std::thread::scope(|scope| {
        let a = scope.spawn(move || {
            priority::set(level);
            a()
        });
        let b = b();
        (a.join().unwrap_or_else(|panic| std::panic::resume_unwind(panic)), b)
    })
}

fn search(parts: &[Part<'_>], al_max: u8, at_once: bool) -> Option<Chosen> {
    let band = |levels: &[Level], ss: u8, se: u8, al: u8| -> Option<Vec<Candidate>> {
        let one = |(i, l): (usize, &Level)| {
            let seen = Counter { freq: l.band(ss.into(), se.into()), loose: 0 };
            Candidate::new(i, &parts[i], (ss, se, 0, al), &seen)
        };
        levels.iter().enumerate().map(one).collect()
    };
    let levels = |al: u8| -> Vec<Level> { parts.iter().map(|p| Level::new(p.c, al.into())).collect() };
    let mut refinements: Vec<Vec<Candidate>> = Vec::new();
    let mut level = levels(0);
    let mut best = band(&level, 1, 8, 0)?;
    best.extend(band(&level, 9, 63, 0)?);
    let mut best_al = 0;
    // How many low bits are worth sending later.
    for al in 1..=al_max {
        let count = |(i, p): (usize, &Part<'_>)| {
            let mut seen = Counter::new();
            refine(p.c, u32::from(al) - 1, &mut seen);
            Candidate::new(i, p, (1, 63, al, al - 1), &seen)
        };
        let (more, next) =
            both(at_once, || parts.iter().enumerate().map(count).collect::<Option<Vec<_>>>(), || levels(al));
        let mut more = more?;
        let mut bands = band(&next, 1, 8, al)?;
        bands.extend(band(&next, 9, 63, al)?);
        // (the refinements both have don't matter)
        let mut with: Vec<&mut Candidate> = bands.iter_mut().chain(&mut more).collect();
        if !smaller(&mut with, &mut best.iter_mut().collect::<Vec<_>>(), parts) {
            break;
        }
        (best, best_al, level) = (bands, al, next);
        refinements.push(more);
    }
    // Where to split the coefficients into two bands, if at all.
    let mut bands = band(&level, 1, 63, best_al)?;
    let mut best_split = 0;
    for (i, split) in [2u8, 8, 5, 12, 18].into_iter().enumerate() {
        let (low, high) = (band(&level, 1, split, best_al)?, band(&level, split + 1, 63, best_al)?);
        let mut two: Vec<Candidate> = low.into_iter().zip(high).flat_map(|(a, b)| [a, b]).collect();
        let less = smaller(&mut two.iter_mut().collect::<Vec<_>>(), &mut bands.iter_mut().collect::<Vec<_>>(), parts);
        if less {
            (bands, best_split) = (two, i + 1);
        }
        if (i == 1 && best_split == 0) || (i == 2 && best_split != 2) || (i == 3 && best_split != 4) {
            break;
        }
    }
    let level = priority::current();
    std::thread::scope(|scope| {
        for c in bands.iter_mut().chain(refinements.iter_mut().flatten()).filter(|c| c.written.is_none()) {
            if at_once {
                scope.spawn(move || {
                    priority::set(level);
                    c.write(parts);
                });
            } else {
                c.write(parts);
            }
        }
    });
    let bytes = |scans: Vec<Candidate>| scans.into_iter().filter_map(|c| c.written).collect::<Vec<_>>();
    Some(Chosen { bands: bytes(bands), refinements: refinements.into_iter().map(bytes).collect() })
}

/// Below this many bytes, starting threads takes longer than they save.
const WORTH_THREADS: usize = 300_000;

fn write(data: &[u8], pic: &Picture, markers: bool, threads: usize) -> Option<Vec<u8>> {
    let sparse: Vec<Sparse> = pic.components.iter().map(Sparse::new).collect::<Option<_>>()?;
    let parts: Vec<Part<'_>> = pic
        .components
        .iter()
        .zip(&sparse)
        .enumerate()
        .map(|(i, (c, s))| Part { id: c.id, slot: u8::from(i > 0), c: s })
        .collect();
    let (luma, chroma) = parts.split_at(1);
    let at_once = threads > 1 && data.len() > WORTH_THREADS;
    let (luma, chroma) = if chroma.is_empty() {
        (search(luma, 3, at_once)?, None)
    } else {
        let (luma, chroma) = both(at_once, || search(luma, 3, at_once), || search(chroma, 2, at_once));
        (luma?, Some(chroma?))
    };

    let mut out = Vec::with_capacity(data.len());
    out.extend_from_slice(&[0xFF, 0xD8, 0xFF, 0xE0, 0, 16]);
    out.extend_from_slice(b"JFIF\0");
    out.extend_from_slice(&pic.jfif);
    out.extend_from_slice(&[0, 0]);
    for &(marker, start, end) in pic.markers.iter().filter(|_| markers) {
        out.extend_from_slice(&[0xFF, marker]);
        out.extend_from_slice(&((end - start + 2) as u16).to_be_bytes());
        out.extend_from_slice(&data[start..end]);
    }
    let mut dqt = Vec::new();
    let mut sent = [false; 4];
    for c in &pic.components {
        if !std::mem::replace(&mut sent[c.quant], true) {
            let table = pic.quants[c.quant].as_ref()?;
            let wide = table.iter().any(|&q| q > 255);
            dqt.push(u8::from(wide) << 4 | c.quant as u8);
            for &q in table {
                if wide {
                    dqt.push((q >> 8) as u8);
                }
                dqt.push(q as u8);
            }
        }
    }
    out.extend_from_slice(&[0xFF, 0xDB]);
    out.extend_from_slice(&(dqt.len() as u16 + 2).to_be_bytes());
    out.extend_from_slice(&dqt);
    let n = pic.components.len() as u8;
    out.extend_from_slice(&[0xFF, 0xC2, 0, 8 + 3 * n, 8]);
    out.extend_from_slice(&(pic.height as u16).to_be_bytes());
    out.extend_from_slice(&(pic.width as u16).to_be_bytes());
    out.push(n);
    for c in &pic.components {
        out.extend_from_slice(&[c.id, (c.h << 4 | c.v) as u8, c.quant as u8]);
    }
    out.extend_from_slice(&dc_scan(pic)?);
    luma.bands.iter().for_each(|s| out.extend_from_slice(s));
    let none = Chosen { bands: Vec::new(), refinements: Vec::new() };
    let grey = chroma.is_none();
    let chroma = chroma.unwrap_or(none);
    // The low bits both have come last, together; what only one has, right after its bands.
    let shared = if grey { 0 } else { luma.refinements.len().min(chroma.refinements.len()) };
    luma.refinements[shared..].iter().rev().flatten().for_each(|s| out.extend_from_slice(s));
    chroma.bands.iter().for_each(|s| out.extend_from_slice(s));
    chroma.refinements[shared..].iter().rev().flatten().for_each(|s| out.extend_from_slice(s));
    for al in (0..shared).rev() {
        luma.refinements[al].iter().for_each(|s| out.extend_from_slice(s));
        chroma.refinements[al].iter().for_each(|s| out.extend_from_slice(s));
    }
    out.extend_from_slice(&[0xFF, 0xD9]);
    Some(out)
}

/// `data` optimized without loss, with its other markers (metadata, colour profile) or without, or None for a JPEG
/// this leaves to mozjpeg (see the top).
#[pyfunction]
pub fn optimize_jpeg<'py>(py: Python<'py>, data: &[u8], markers: bool, threads: usize) -> Option<Bound<'py, PyBytes>> {
    let out = py.detach(|| write(data, &read(data)?, markers, threads));
    out.map(|o| PyBytes::new(py, &o))
}
