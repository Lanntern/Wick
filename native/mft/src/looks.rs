//! How alike two pictures look (SSIMULACRA2), for Smart quality (wick/quality.py). It tries several qualities of one
//! picture, so the original is prepared once; the official `ssimulacra2` program, which stays as the fallback and as
//! the reference the tests compare this with, prepares it again for every try.

use fast_ssim2::{PixelFormat, PixelView, Ssimulacra2Reference};
use pyo3::exceptions::{PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use rayon::{ThreadPool, ThreadPoolBuilder};

use crate::priority;

fn invalid(e: impl std::fmt::Display) -> PyErr {
    PyValueError::new_err(e.to_string())
}

/// Display P3 to linear sRGB (both D65); colours outside sRGB go below 0 or above 1, as in the official program.
const P3_TO_SRGB: [[f32; 3]; 3] =
    [[1.224_940_2, -0.224_940_18, 0.0], [-0.042_056_955, 1.042_057, 0.0], [-0.019_637_555, -0.078_636_05, 1.098_273_6]];

fn linear_from_p3(rgb: &[u8]) -> Vec<f32> {
    let table: Vec<f32> = (0..=255u8)
        .map(|v| {
            let v = f64::from(v) / 255.0;
            (if v <= 0.040_45 { v / 12.92 } else { ((v + 0.055) / 1.055).powf(2.4) }) as f32
        })
        .collect();
    let mut out = Vec::with_capacity(rgb.len());
    for px in rgb.as_chunks::<3>().0 {
        let [r, g, b] = px.map(|v| table[usize::from(v)]);
        out.extend(P3_TO_SRGB.map(|m| m[0] * r + m[1] * g + m[2] * b));
    }
    out
}

/// An original, ready to be compared with results of the same size, on its own `threads` (the score is the same with
/// any number). Pixels are 8-bit RGB, in sRGB or Display P3.
#[pyclass(frozen)]
pub struct Original {
    prepared: Ssimulacra2Reference,
    pool: ThreadPool,
    size: (u32, u32),
    p3: bool,
}

/// `f` of a view of the pixels.
fn viewing<R>(rgb: &[u8], (w, h): (u32, u32), p3: bool, f: impl FnOnce(&PixelView<'_>) -> PyResult<R>) -> PyResult<R> {
    let row = w as usize * 3;
    if rgb.len() != row * h as usize {
        return Err(invalid("the pixels don't match the size"));
    }
    if p3 {
        let linear = linear_from_p3(rgb);
        let bytes: &[u8] = bytemuck::cast_slice(&linear);
        f(&PixelView::new(bytes, w, h, row * 4, PixelFormat::RGBF32_LINEAR).map_err(invalid)?)
    } else {
        f(&PixelView::new(rgb, w, h, row, PixelFormat::RGB8_SRGB).map_err(invalid)?)
    }
}

#[pymethods]
impl Original {
    #[new]
    fn new(py: Python<'_>, rgb: &[u8], width: u32, height: u32, p3: bool, threads: usize) -> PyResult<Self> {
        let size = (width, height);
        let level = priority::current();
        let pool = ThreadPoolBuilder::new()
            .num_threads(threads.max(1))
            .start_handler(move |_| priority::set(level))
            .build()
            .map_err(|e| PyRuntimeError::new_err(e.to_string()))?;
        let prepare = || viewing(rgb, size, p3, |v| Ssimulacra2Reference::new(v).map_err(invalid));
        let prepared = py.detach(|| pool.install(prepare))?;
        Ok(Self { prepared, pool, size, p3 })
    }

    /// 100: the same; about 90 and up can't be told apart.
    fn score(&self, py: Python<'_>, rgb: &[u8]) -> PyResult<f64> {
        let compare = || viewing(rgb, self.size, self.p3, |v| self.prepared.compare(v).map_err(invalid));
        py.detach(|| self.pool.install(compare))
    }
}
