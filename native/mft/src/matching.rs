//! The two inner loops of Clean Up's matching: look-alike photos (wick/cleanup/similar.py) and the same song
//! (wick/cleanup/music.py). Each gives exactly what its Python twin gives; the tests compare them.

use pyo3::prelude::*;

/// Runs ``$body`` compiled for processors with AVX2 and POPCNT (nearly all since 2013) where there is one: counting
/// bits takes one instruction there, a dozen without.
macro_rules! fastest {
    ($name:ident, $body:ident, ($($arg:ident: $ty:ty),*), $out:ty) => {
        fn $name($($arg: $ty),*) -> $out {
            #[cfg(target_arch = "x86_64")]
            {
                #[target_feature(enable = "avx2,popcnt")]
                fn wide($($arg: $ty),*) -> $out {
                    $body($($arg),*)
                }
                if is_x86_feature_detected!("avx2") && is_x86_feature_detected!("popcnt") {
                    // SAFETY: the processor has both, as just checked.
                    return unsafe { wide($($arg),*) };
                }
            }
            $body($($arg),*)
        }
    };
}

#[inline(always)]
fn pairs_in_order(h: &[u64], r: &[f64], limit: u32, bands: u32, max_bucket: usize) -> Vec<(u32, u32)> {
    let mut pairs = Vec::new();
    let mut order: Vec<u32> = Vec::with_capacity(h.len());
    for band in 0..bands {
        let key = |i: u32| (h[i as usize] >> (16 * band)) as u16;
        order.clear();
        order.extend(0..h.len() as u32);
        order.sort_by_key(|&i| key(i));
        for bucket in order.chunk_by(|&a, &b| key(a) == key(b)) {
            if bucket.len() > max_bucket {
                continue; // (huge buckets are noise)
            }
            for (at, &i) in bucket.iter().enumerate() {
                let (hash, ratio) = (h[i as usize], r[i as usize]);
                for &j in &bucket[at + 1..] {
                    if (hash ^ h[j as usize]).count_ones() <= limit && (ratio - r[j as usize]).abs() <= 0.03 * ratio {
                        pairs.push((i, j));
                    }
                }
            }
        }
    }
    pairs
}

fastest!(pairs, pairs_in_order, (h: &[u64], r: &[f64], limit: u32, bands: u32, max_bucket: usize), Vec<(u32, u32)>);

/// Pairs of photos (by position) whose hashes share a 16-bit band, differ in at most ``limit`` bits, and whose
/// shapes (width / height) agree within 3%.
#[pyfunction]
pub fn close_pairs(
    py: Python<'_>,
    hashes: Vec<u64>,
    ratios: Vec<f64>,
    limit: u32,
    bands: u32,
    max_bucket: usize,
) -> PyResult<Vec<(u32, u32)>> {
    if hashes.len() != ratios.len() || bands > 4 {
        return Err(pyo3::exceptions::PyValueError::new_err("One ratio per hash, and at most 4 bands"));
    }
    Ok(py.detach(|| pairs(&hashes, &ratios, limit, bands, max_bucket)))
}

#[inline(always)]
fn differing_bits(a: &[[u8; 4]], b: &[[u8; 4]]) -> u64 {
    a.iter().zip(b).map(|(x, y)| u64::from((u32::from_ne_bytes(*x) ^ u32::from_ne_bytes(*y)).count_ones())).sum()
}

fastest!(differing, differing_bits, (a: &[[u8; 4]], b: &[[u8; 4]]), u64);

/// The share of differing bits between two fingerprints (32-bit codes) at the best shift of up to ``max_shift``.
#[pyfunction]
pub fn bit_error(py: Python<'_>, a: &[u8], b: &[u8], max_shift: usize) -> f64 {
    let (a, b) = (a.as_chunks::<4>().0, b.as_chunks::<4>().0);
    py.detach(|| {
        let mut best = 1.0f64;
        for shift in 0..=max_shift {
            for (x, y) in [(a.get(shift..), Some(b)), (Some(a), b.get(shift..))] {
                let (Some(x), Some(y)) = (x, y) else { continue };
                let n = x.len().min(y.len());
                if n >= 100 {
                    best = best.min(differing(&x[..n], &y[..n]) as f64 / (n * 32) as f64);
                }
            }
        }
        best
    })
}
