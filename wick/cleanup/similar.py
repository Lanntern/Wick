"""Similar photos: burst shots, re-saved and resized copies, near-duplicates.

Each photo gets a 64-bit difference hash ("dHash": does brightness rise or fall between neighbouring
pixels of a 9x8 thumbnail). Photos whose hashes differ in only a few bits look alike. Candidates are found
through 4 bands of 16 bits (two hashes within 3 bits must share a band exactly), then confirmed by the full
distance and the aspect ratio. Each connected set is split around its best copy (most pixels, then
sharpest, then largest), so every photo listed is within the limit of the one that stays.
"""

from __future__ import annotations

import os
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, cast

from ..formats import EXT_KIND, HEIC, IMAGE_KINDS, classify, plural, register_heif
from ..log import ignored
from . import common
from .common import Candidate, Groups, ProgressFn, ScanResult, Ticker, cancelled, popcount, read_each, walk_files

STRICTNESS = {"very": 3, "similar": 6}   # max differing bits of 64
_BANDS = 4
_MAX_BUCKET = 5000                        # more photos sharing one band than this is noise (flat images)


def fingerprint(path: Path) -> tuple[int, int, int] | None:
    """(dHash, width, height), or None for unreadable or nearly uniform images (blank, all black...)."""
    from PIL import Image, ImageOps, ImageStat


    if classify(path) == HEIC:
        register_heif()
    try:
        with Image.open(path) as im:
            w, h = im.size
            im.draft("L", (160, 160))          # JPEG: decode at reduced size (fast)
            pic = ImageOps.exif_transpose(im) or im
            if pic.size[0] < pic.size[1]:
                w, h = min(w, h), max(w, h)
            else:
                w, h = max(w, h), min(w, h)
            small = pic.convert("L").resize((9, 8), Image.Resampling.LANCZOS)
    except Exception:  # noqa: BLE001 - unreadable or unsupported
        from wick.log import ignored
        ignored("cleanup.similar.fingerprint")
        return None
    if ImageStat.Stat(small).stddev[0] < 4:
        return None
    px = list(small.tobytes())
    bits = 0
    for row in range(8):
        for col in range(8):
            bits = (bits << 1) | (px[row * 9 + col] > px[row * 9 + col + 1])
    return bits, w, h


def inspect(path: Path, px: int = 256):
    """(sharpness, px×px grayscale thumbnail) from one decode; (0.0, None) if unreadable.

    Sharpness is the edge energy of a copy reduced to fit 512 px (higher = sharper), used to pick which
    burst shot to keep; the thumbnail (orientation applied) tells re-saves apart from different shots."""
    from PIL import Image, ImageFilter, ImageOps, ImageStat

    try:
        with Image.open(path) as im:
            im.draft("L", (512, 512))          # JPEG: decode at reduced size (fast)
            gray = (ImageOps.exif_transpose(im) or im).convert("L")
            gray.thumbnail((512, 512))
            sharp = ImageStat.Stat(gray.filter(ImageFilter.FIND_EDGES)).var[0]
            return sharp, gray.resize((px, px), Image.Resampling.LANCZOS)
    except Exception:  # noqa: BLE001 - unreadable or unsupported
        ignored("similar photos: reading a picture")
        return 0.0, None


def sharpness(path: Path) -> float:
    """Edge energy of a reduced copy: higher = sharper."""
    return cast(float, inspect(path)[0])


def thumb(path: Path, px: int = 256):
    """A px×px grayscale thumbnail (orientation applied), or None."""
    return inspect(path, px)[1]


def looks_identical(a, b, tolerance: float = 2.5) -> bool:
    """Mean pixel difference of two thumbnails below ``tolerance`` (of 255): re-saves and resizes, not
    burst shots or edits."""
    from PIL import ImageChops, ImageStat

    if a is None or b is None:
        return False
    return ImageStat.Stat(ImageChops.difference(a, b)).mean[0] < tolerance


_LIVE_STILL = {".heic", ".heif", ".jpg", ".jpeg"}


def format_pair(path: Path, keeper: Path) -> bool:
    """The same shot saved twice: same folder and name, different image format (an iPhone import that wrote
    both IMG_1234.HEIC and IMG_1234.JPG)."""
    return (path.parent == keeper.parent and path.stem.lower() == keeper.stem.lower()
            and path.suffix.lower() != keeper.suffix.lower())


def live_companion(path: Path, keeper: Path) -> Path | None:
    """The Live Photo video (IMG_1234.MOV) that goes with ``path`` when it's removed, so it isn't left
    behind on its own. None when there isn't one, or when the copy that stays sits beside it with the same
    name (then the pair is still whole)."""
    if path.suffix.lower() not in _LIVE_STILL:
        return None
    for ext in (".MOV", ".mov"):
        mov = path.with_suffix(ext)
        if mov.is_file():
            if keeper.parent == path.parent and keeper.stem.lower() == path.stem.lower():
                return None
            return mov
    return None


def add_live_companion(path: Path, keeper: Path, size: int, extra: dict[str, object], detail: str) -> tuple[int, str]:
    """When ``path`` is a Live Photo still that goes, its video goes with it: listed in ``extra``, counted in the
    size and said in the detail. Returns the (size, detail) to show."""
    mov = live_companion(path, keeper)
    if mov is not None:
        try:
            size += mov.stat().st_size
            extra["companions"] = [str(mov)]
            detail += f". Live Photo: its video ({mov.name}) goes with it"
        except OSError:
            pass
    return size, detail


def _distance(a: int, b: int) -> int:
    return (a ^ b).bit_count()


def _close_pairs(hashes: list[int], ratios: list[float], limit: int, cancel) -> list[tuple[int, int]]:
    """Index pairs within ``limit`` bits and the same shape. Candidates must share one 16-bit band (any
    two hashes within 3 bits do; within 6, most do). Photos sorted by a band stand next to those that share it:
    each is compared with the next one, then (all at once, in numpy) the one after that, while the band lasts.
    Native code does the same where it's built, in about a third of the time."""
    if common.native is not None:
        return cast("list[tuple[int, int]]", common.native.close_pairs(hashes, ratios, limit, _BANDS, _MAX_BUCKET))
    import numpy as np

    h = np.array(hashes, dtype=np.uint64)
    r = np.array(ratios, dtype=np.float64)
    pairs: list[tuple[int, int]] = []
    for b in range(_BANDS):
        key = (h >> np.uint64(16 * b)) & np.uint64(0xFFFF)
        order = np.argsort(key, kind="stable")
        key, hs, rs = key[order], h[order], r[order]
        starts = np.flatnonzero(np.r_[key.size > 0, key[1:] != key[:-1]])
        sizes = np.diff(np.r_[starts, key.size])
        ends = np.repeat(np.where(sizes > _MAX_BUCKET, 0, starts + sizes), sizes)   # huge buckets are noise: skipped
        after = ends - np.arange(key.size) - 1          # how many of its bucket stand after each photo
        at, step = np.flatnonzero(after > 0), 1
        while at.size:
            if cancelled(cancel):
                return pairs
            i = at[popcount(hs[at] ^ hs[at + step]) <= limit]
            i = i[np.abs(rs[i] - rs[i + step]) <= 0.03 * rs[i]]
            pairs += zip(order[i].tolist(), order[i + step].tolist(), strict=True)
            step += 1
            at = at[after[at] >= step]
    return pairs


def _star_groups(members: list[int], prints, sharp: dict[int, float], files, limit: int
                 ) -> list[tuple[int, list[int]]]:
    """Split a connected set into groups around the copy that stays, so every photo listed is within
    ``limit`` of its keeper (look-alikes can chain: A~B and B~C without A~C).

    The keeper is the best copy: most pixels, then sharpest (within 10% of the sharpest counts as equal,
    so noise doesn't decide), then the largest file (higher quality), then the oldest."""
    top = max(sharp[i] for i in members) or 1.0
    left = sorted(members, key=lambda i: (prints[i][1] * prints[i][2], sharp[i] >= 0.9 * top,
                                          files[i][1].st_size, -files[i][1].st_mtime), reverse=True)
    out = []
    while len(left) > 1:
        best, rest = left[0], left[1:]
        hb, wb, hb_ = prints[best]
        ratio = wb / hb_
        near = [i for i in rest if _distance(prints[i][0], hb) <= limit
                and abs(prints[i][1] / prints[i][2] - ratio) <= 0.03 * ratio]
        if near:
            out.append((best, near))
            taken = set(near)
            left = [i for i in rest if i not in taken]
        else:
            left = rest
    return out


_WORKERS = min(8, os.cpu_count() or 2)


_PHOTO_EXTS = frozenset(e for e, kind in EXT_KIND.items() if kind in IMAGE_KINDS)


def find_similar(roots: list[Path], *, strictness: str = "very", min_size: int = 50 * 1024,
                 progress: ProgressFn | None = None, cancel: threading.Event | None = None) -> ScanResult:
    result = ScanResult("similar")
    limit = STRICTNESS.get(strictness, 3)
    files = []
    for path, st in walk_files(roots, cancel=cancel, exts=_PHOTO_EXTS):
        if st.st_size >= min_size and classify(path) in IMAGE_KINDS:
            files.append((path, st))
            if progress and len(files) % 500 == 0:
                progress(f"Finding photos… {len(files):,}", len(files), 0)
    prints = _fingerprints(files, progress, cancel) if not cancelled(cancel) else {}
    components: list[list[int]] = []
    if not cancelled(cancel):
        # Look-alikes, joined into connected sets.
        if progress:
            progress("Grouping similar photos…", 0, 0)
        ids = list(prints)
        pairs = _close_pairs([prints[i][0] for i in ids], [prints[i][1] / prints[i][2] for i in ids], limit, cancel)
        groups = Groups(ids)
        for a, b in pairs:
            groups.join(ids[a], ids[b])
        components = [g for g in groups.sets() if len(g) > 1]
    picked = _pick_keepers(components, files, prints, limit, progress, cancel) if not cancelled(cancel) else None
    if picked is None:
        result.cancelled = True
        return result
    sets, looks, sharp = picked
    sets.sort(key=lambda kg: sum(files[i][1].st_size for i in (kg[0], *kg[1])), reverse=True)
    for gi, (best, others) in enumerate(sets):
        result.items += [_look_alike(files, prints, sharp, i, best, looks[i], f"sim{gi}") for i in others]
    if sets:
        result.notes.append(f"{plural(len(sets), 'group')} of similar photos. Hover a "
                            "row to see it; right-click to keep a different one.")
    return result


def _fingerprints(files: list[Any], progress: ProgressFn | None, cancel: threading.Event | None
                  ) -> dict[int, tuple[int, int, int]]:
    """Each photo's look (a difference hash, with its size): from the index when unchanged, else read now (in a
    decoder worker with fewer rights)."""
    from ..sandbox import similar_fingerprint

    if any(classify(p) == HEIC for p, _ in files):
        from ..scanner import preload_codecs

        preload_codecs(heif=True)   # import on this thread before the workers use it
    return read_each(files, "dhash", similar_fingerprint, what="Reading photos", workers=_WORKERS,
                     progress=progress, cancel=cancel, store=lambda fp: list(fp or ()),
                     load=lambda kept: cast("tuple[int, int, int]", tuple(kept)) if kept else None)


def _pick_keepers(components: list[list[int]], files: list[Any], prints: dict[int, tuple[int, int, int]], limit: int,
                  progress: ProgressFn | None, cancel: threading.Event | None):
    """The photo to keep in each set, and whether each other one looks the same: one decode per photo (in
    parallel), sharpness picking the burst shot to keep and the thumbnail telling a re-save from a different
    shot. Sets are done in batches so thumbnails don't pile up. None if stopped."""
    from ..sandbox import similar_inspect

    components = sorted(components, key=len)
    total = sum(len(g) for g in components)
    ticker = Ticker(progress)
    sets: list[tuple[int, list[int]]] = []   # (keeper, others)
    looks: dict[int, bool] = {}
    sharp: dict[int, float] = {}
    with ThreadPoolExecutor(max_workers=_WORKERS) as pool:
        batch: list[list[int]] = []
        for n, g in enumerate(components):
            batch.append(g)
            if sum(len(x) for x in batch) < 512 and n != len(components) - 1:
                continue
            if cancelled(cancel):
                return None
            members = [i for x in batch for i in x]
            px = 256 if len(members) <= 4096 else 128

            def look(i: int, px: int = px):
                out = similar_inspect(files[i][0], px) if not cancelled(cancel) else (0.0, None)
                ticker.step("Choosing the best copies", total)
                return out

            seen = dict(zip(members, pool.map(look, members), strict=True))
            sharp.update((i, seen[i][0]) for i in members)
            for x in batch:
                for keeper, others in _star_groups(x, prints, sharp, files, limit):
                    sets.append((keeper, others))
                    for i in others:
                        looks[i] = looks_identical(seen[i][1], seen[keeper][1])
            batch = []
    return None if cancelled(cancel) else (sets, looks, sharp)


def _look_alike(files: list[Any], prints: dict[int, tuple[int, int, int]], sharp: dict[int, float], i: int, best: int, same: bool,
                group: str) -> Candidate:
    """Photo ``i`` as a look-alike of ``best`` (the one that stays)."""
    kp, kst = files[best]
    p, st = files[i]
    smaller = prints[i][1] * prints[i][2] < prints[best][1] * prints[best][2]
    why = ["lower resolution"] if smaller else []
    if sharp[i] < sharp[best] * 0.85:
        why.append("less sharp")
    detail = "Looks the same as the copy that stays" if same else "Similar to the copy that stays"
    if why:
        detail += f" ({', '.join(why)})"
    if format_pair(p, kp):
        detail = (f"The same photo saved as {p.suffix[1:].upper()} and {kp.suffix[1:].upper()}; the "
                  f"{kp.suffix[1:].upper()} stays" + (" (opens everywhere)" if kp.suffix.lower() in
                                                     (".jpg", ".jpeg") else ""))
    extra: dict[str, object] = {"same_volume": st.st_dev == kst.st_dev, "mtime_ns": st.st_mtime_ns,
                                "distance": _distance(prints[i][0], prints[best][0])}
    size = st.st_size
    size, detail = add_live_companion(p, kp, size, extra, detail)
    return Candidate(path=p, size=size, keeper=kp, group=group, detail=detail,
                     selected=same and (smaller or st.st_size <= kst.st_size),   # only obvious copies pre-selected
                     extra=extra)


__all__ = ["find_similar", "fingerprint", "inspect", "sharpness", "STRICTNESS"]
