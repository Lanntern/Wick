"""Same music: the same song saved more than once, even as different files (an MP3 and a FLAC, two
downloads at different bitrates, a copy with other tags).

"Same recording" listens to the songs: the first two minutes are decoded to a quiet 5.5 kHz mono signal
and turned into an audio fingerprint, 32 bits per 46 ms frame saying whether the energy in neighbouring
frequency bands rises or falls (the method in Haitsma & Kalker, "A Highly Robust Audio Fingerprinting
System", 2002). Encoding, bitrate, volume and sample rate barely change those bits; a different song
gets about half of them different. Songs are only compared when their lengths are within a few seconds,
first by their loudness over time (cheap), then bit by bit at the best alignment.

"Same title and artist" only reads the tags: fast, but a live version or a remix counts as the same song
unless its length differs.
"""

from __future__ import annotations

import os
import re
import threading
from collections import defaultdict
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from .. import tools
from ..formats import AUDIO_EXTS, plural
from ..probe import probe_audio
from . import common
from .extensions import TYPE_NAMES

if TYPE_CHECKING:
    import numpy as np

from .common import Candidate, Groups, ProgressFn, ScanResult, cancelled, popcount, read_each, walk_files

RATE = 5512
SECONDS = 120
WINDOW = 2048
HOP = 256
BANDS = 33
ENVELOPE_HOP = 8                 # frames per loudness step (~0.37 s)
MAX_SHIFT = 40                   # frames tried either side when aligning (~1.9 s)
SAME = 0.22                      # share of differing bits below which two songs are one recording
LENGTH_SLACK = 3.0               # seconds two copies' lengths may differ by
LOSSLESS = {"flac", "alac", "wavpack", "ape", "tta", "mlp", "truehd"}
_VERSION = 1                     # (bump when the fingerprint changes: cached ones are recomputed)


def decode(path: Path, seconds: int = SECONDS) -> np.ndarray | None:
    import numpy as np

    ffmpeg = tools.find_tool("ffmpeg")
    if not ffmpeg:
        return None
    try:
        p = tools.run([ffmpeg, *tools.FFMPEG_QUIET, "-i", str(path), "-map", "0:a:0", "-t", str(seconds),
                       "-ac", "1", "-ar", str(RATE), "-f", "s16le", "-"], timeout=120, check=False, text=False)
    except Exception:  # noqa: BLE001 - timeouts, missing ffmpeg
        from wick.log import ignored
        ignored("cleanup.music.decode")
        return None
    if p.returncode != 0 or len(p.stdout) < RATE * 2 * 5:
        return None
    return np.frombuffer(p.stdout, dtype="<i2").astype(np.float32) / 32768.0


@lru_cache(maxsize=1)
def _band_edges() -> np.ndarray:
    import numpy as np

    freqs = np.fft.rfftfreq(WINDOW, 1 / RATE)
    edges = np.geomspace(300, 2000, BANDS + 1)
    return np.searchsorted(freqs, edges)


@lru_cache(maxsize=1)
def _hann() -> np.ndarray:
    import numpy as np

    return np.hanning(WINDOW).astype(np.float32)


_AT_ONCE = 128          # frames worked on at a time: they stay in the processor's cache (twice as fast as all at once)


def fingerprint(samples: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """(32-bit code per frame, loudness envelope)."""
    import numpy as np

    frames = np.lib.stride_tricks.sliding_window_view(samples, WINDOW)[::HOP]
    energies, loudness = [], []
    for at in range(0, len(frames), _AT_ONCE):
        spectrum = np.fft.rfft(frames[at:at + _AT_ONCE] * _hann(), axis=1)
        power = spectrum.real ** 2 + spectrum.imag ** 2
        energies.append(np.add.reduceat(power, _band_edges()[:-1], axis=1)[:, :BANDS])
        loudness.append(power.sum(axis=1))
    energy = np.concatenate(energies)
    d = energy[:, :-1] - energy[:, 1:]                  # band m vs band m+1
    bits = (d[1:] - d[:-1]) > 0                          # ... rising or falling since the last frame
    codes = np.packbits(bits, axis=1, bitorder="little").view("<u4").ravel()
    loud = np.log1p(np.concatenate(loudness) * 1e3)
    m = len(loud) // ENVELOPE_HOP
    env = loud[: m * ENVELOPE_HOP].reshape(m, ENVELOPE_HOP).mean(axis=1)
    return codes.astype(np.uint32), env.astype(np.float32)


def bit_error(a: np.ndarray, b: np.ndarray, max_shift: int = MAX_SHIFT) -> float:
    """Share of differing fingerprint bits at the best alignment (0 = identical, ~0.5 = unrelated)."""
    if common.native is not None:
        return cast(float, common.native.bit_error(a.tobytes(), b.tobytes(), max_shift))
    best = 1.0
    for s in range(-max_shift, max_shift + 1):
        x, y = (a[s:], b) if s >= 0 else (a, b[-s:])
        n = min(len(x), len(y))
        if n < 100:
            continue
        best = min(best, int(popcount(x[:n] ^ y[:n]).sum()) / (n * 32))
    return best


def _envelopes(envs: list[np.ndarray]) -> np.ndarray:
    """Loudness envelopes as rows of equal length, each scaled to mean 0 and spread 1 (short ones padded)."""
    import numpy as np

    width = max((len(e) for e in envs), default=1)
    out = np.zeros((len(envs), width), dtype=np.float32)
    for r, e in enumerate(envs):
        if len(e) > 1 and e.std() > 0:
            out[r, :len(e)] = (e - e.mean()) / e.std()
    return out


def _envelope_close(a: np.ndarray, others: np.ndarray, shift: int = 5) -> np.ndarray:
    """For each row of ``others``: does its loudness over time follow ``a``'s at some small shift?"""
    import numpy as np

    width = len(a)
    best = np.full(len(others), -1.0, dtype=np.float32)
    for s in range(-shift, shift + 1):
        n = width - abs(s)
        x = a[max(0, s): max(0, s) + n]
        y = others[:, max(0, -s): max(0, -s) + n]
        best = np.maximum(best, (y @ x) / n)
    return best > 0.6


# ---------------------------------------------------------------- what a file is

def _norm(s: str) -> str:
    s = re.sub(r"\s*[\(\[](feat\.?|ft\.?|remaster(ed)?|explicit)[^\)\]]*[\)\]]", "", s.lower())
    return re.sub(r"[^\w]+", " ", s).strip()


def describe(path: Path) -> dict[str, Any] | None:

    info = probe_audio(path)
    if info is None or info.duration <= 0:
        return None
    t = info.tags
    return {"duration": info.duration, "codec": info.codec, "bit_rate": info.bit_rate,
            "rate": info.sample_rate, "bits": info.bits, "cover": info.cover_index >= 0,
            "title": t.get("title", ""), "artist": t.get("artist", "") or t.get("album_artist", ""),
            "album": t.get("album", ""), "tags": len(t)}


def quality_label(d: dict[str, Any], path: Path) -> str:

    ext = path.suffix.lower()
    fmt = TYPE_NAMES.get(ext, ext.lstrip(".").upper())
    if d["codec"] in LOSSLESS or d["codec"].startswith("pcm_"):
        depth = f"{d['bits']}-bit " if d.get("bits") else ""
        rate = f"{d['rate'] / 1000:g} kHz" if d.get("rate") else ""
        return f"{fmt}, lossless{', ' + depth + rate if rate else ''}"
    return f"{fmt}, {round(d['bit_rate'] / 1000)} kbps" if d.get("bit_rate") else fmt


def _rank(d: dict[str, Any], size: int) -> tuple[Any, ...]:
    """Which copy is best: lossless, then higher bitrate, then better tagged, then larger."""
    lossless = d["codec"] in LOSSLESS or d["codec"].startswith("pcm_")
    return (lossless, d.get("rate", 0) * d.get("bits", 0) if lossless else d.get("bit_rate", 0),
            d.get("cover", False), d.get("tags", 0), size)


# ---------------------------------------------------------------- the scan

def find_same_music(roots: list[Path], *, by: str = "sound", min_size: int = 500 * 1024,
                    exclude: list[Path] | None = None, progress: ProgressFn | None = None,
                    cancel: threading.Event | None = None) -> ScanResult:
    result = ScanResult("music")
    files = _music_files(roots, min_size, exclude, progress, cancel)
    if not cancelled(cancel):
        infos, prints = _listen(files, by, progress, cancel)
    if cancelled(cancel):
        result.cancelled = True
        return result
    if progress:
        progress("Comparing songs…", 0, 0)
    ids = sorted(infos, key=lambda i: infos[i]["duration"])
    groups = Groups(ids)
    if by == "sound":
        if not _join_by_sound(groups, ids, infos, prints, cancel):
            result.cancelled = True
            return result
    else:
        _join_by_tags(groups, ids, infos)
    sets = [g for g in groups.sets() if len(g) > 1]
    sets.sort(key=lambda g: sum(files[i][1].st_size for i in g), reverse=True)
    for gi, members in enumerate(sets):
        result.items += _copies(files, infos, members, f"music{gi}", by)
    if sets:
        result.notes.append(f"{plural(len(sets), 'song')} saved more than once. The best "
                            "copy of each stays; right-click to keep a different one.")
    elif not files:
        result.notes.append("No music here.")
    return result


def _music_files(roots: list[Path], min_size: int, exclude: list[Path] | None, progress: ProgressFn | None,
                 cancel: threading.Event | None) -> list[tuple[Path, os.stat_result]]:
    skip = [os.path.normcase(str(p)) for p in exclude or []]
    files: list[tuple[Path, os.stat_result]] = []
    for path, st in walk_files(roots, cancel=cancel, exts=AUDIO_EXTS):
        if path.suffix.lower() in AUDIO_EXTS and st.st_size >= min_size \
                and not any(os.path.normcase(str(path)).startswith(s + os.sep) for s in skip):
            files.append((path, st))
            if progress and len(files) % 500 == 0:
                progress(f"Finding music… {len(files):,}", len(files), 0)
    return files


def _listen(files: list[tuple[Path, os.stat_result]], by: str, progress: ProgressFn | None,
            cancel: threading.Event | None) -> tuple[dict[int, dict[str, Any]], dict[int, Any]]:
    """Each song's tags and length (and, by sound, its fingerprint): from the index when the file hasn't changed,
    else read now (several at a time) and remembered."""
    import numpy as np

    def read(p: Path) -> tuple[dict[str, Any] | None, Any] | None:
        info = describe(p)
        if info is None:
            return None
        samples = decode(p) if by == "sound" else None
        return info, fingerprint(samples) if samples is not None else None

    def fresh(kept: dict[str, Any]) -> bool:
        # (unreadable last time and unchanged since; or read, with a fingerprint if one is needed now)
        return kept.get("v") == _VERSION and (not kept.get("info") or by != "sound" or bool(kept.get("codes")))

    def store(song: tuple[dict[str, Any] | None, Any] | None) -> dict[str, Any]:
        info, fp = song or (None, None)
        return {"v": _VERSION, "info": info, "codes": fp[0].tobytes().hex() if fp is not None else "",
                "env": fp[1].tobytes().hex() if fp is not None else ""}

    def load(kept: dict[str, Any]) -> tuple[dict[str, Any] | None, Any] | None:
        if not kept.get("info"):
            return None
        fp = None
        if kept.get("codes"):
            fp = (np.frombuffer(bytes.fromhex(kept["codes"]), dtype="<u4"),
                  np.frombuffer(bytes.fromhex(kept["env"]), dtype="<f4"))
        return kept["info"], fp

    songs = read_each(files, "music", read, what="Listening" if by == "sound" else "Reading tags",
                      workers=min(8, os.cpu_count() or 2), progress=progress, cancel=cancel, fresh=fresh,
                      store=store, load=load)
    infos = {i: info for i, (info, _) in songs.items() if info is not None}
    prints = {i: fp for i, (_, fp) in songs.items() if fp is not None}
    return infos, prints


def _join_by_sound(groups: Groups, ids: list[int], infos: dict[int, dict[str, Any]], prints: dict[int, Any],
                   cancel: threading.Event | None) -> bool:
    """Songs of about the same length that sound the same. False if stopped."""
    import numpy as np

    heard = [i for i in ids if i in prints]
    env = _envelopes([prints[i][1] for i in heard])
    for n, a in enumerate(heard):
        if cancelled(cancel):
            return False
        end = n + 1
        while end < len(heard) and infos[heard[end]]["duration"] - infos[a]["duration"] <= LENGTH_SLACK:
            end += 1
        if end == n + 1:
            continue
        close = _envelope_close(env[n], env[n + 1:end])
        for k in np.flatnonzero(close):
            b = heard[n + 1 + int(k)]
            if groups.root(a) != groups.root(b) and bit_error(prints[a][0], prints[b][0]) <= SAME:
                groups.join(a, b)
    return True


def _join_by_tags(groups: Groups, ids: list[int], infos: dict[int, dict[str, Any]]) -> None:
    """Songs of about the same length with the same title and artist."""
    by_tag: dict[tuple[str, str], list[int]] = defaultdict(list)
    for i in ids:
        title, artist = _norm(infos[i]["title"]), _norm(infos[i]["artist"])
        if title and artist:
            by_tag[(title, artist)].append(i)
    for group in by_tag.values():
        for x, y in zip(group, group[1:], strict=False):
            if infos[y]["duration"] - infos[x]["duration"] <= LENGTH_SLACK:
                groups.join(x, y)


def _copies(files: list[tuple[Path, os.stat_result]], infos: dict[int, dict[str, Any]], members: list[int], group: str,
            by: str) -> list[Candidate]:
    """One song's extra copies: everything but the best one."""
    best = max(members, key=lambda i: _rank(infos[i], files[i][1].st_size))
    kp, kst = files[best]
    kq = quality_label(infos[best], kp)
    out = []
    for i in members:
        if i == best:
            continue
        p, st = files[i]
        q = quality_label(infos[i], p)
        worse = _rank(infos[i], st.st_size)[:2] <= _rank(infos[best], kst.st_size)[:2]
        same_kind = infos[i]["codec"] == infos[best]["codec"]
        detail = f"{q}; the copy that stays is {kq}" if q != kq else f"{q}, like the copy that stays"
        out.append(Candidate(
            path=p, size=st.st_size, keeper=kp, group=group, detail=detail,
            # A lossy copy of a lossless song is often kept on purpose (for a phone): not pre-selected.
            selected=worse and same_kind and by == "sound",
            extra={"same_volume": st.st_dev == kst.st_dev, "mtime_ns": st.st_mtime_ns, "label": q,
                   "keeper_label": kq}))
    return out


def group_title(_g: str, items: list[Candidate]) -> str:
    keeper = items[0].keeper
    return f"{len(items) + 1} copies of {keeper.stem if keeper else 'a song'}"


__all__ = ["find_same_music", "fingerprint", "bit_error", "decode", "group_title"]
