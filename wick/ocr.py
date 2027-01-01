"""Searchable scans: the text on a scanned PDF's pages, read by Tesseract and laid over them invisibly, so it can be
found, selected and copied. Nothing visible changes: every page must still draw exactly the same pixels.

Tesseract isn't part of Wick (few people need it, and it's 4 to 23 MB with its libraries, and a few MB more for each
language): it's downloaded the first time, after asking. The engine comes from the tesserocr project's packages on PyPI,
the one place with a current build for every system; only its libraries are used, through Tesseract's C interface. The
languages are Tesseract's own ("fast") files on GitHub. Everything is pinned here by size and SHA-256.
"""

from __future__ import annotations

import ctypes
import functools
import locale
import os
import platform
import shutil
import sys
import sysconfig
import tempfile
import threading
import zipfile
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from . import addons, icons, steps
from .images import NotWorthIt, VerificationFailed, work_name

VERSION = "5.5.4"
PACKAGE = "2.13.0"             # of tesserocr
_PYPI = "https://files.pythonhosted.org/packages/"
# This system: (where under _PYPI, bytes, SHA-256).
_ENGINES = {
    "win-amd64": ("29/85/a830f1af6c24f8bf11d6ef6c650a8b4bd4536af2a93f1f082489189dd1b7/"
        "tesserocr-2.13.0-cp312-cp312-win_amd64.whl",
        23_168_383, "2659f0ebd5b203e976a738140e1f9ccb25bb22cb672aa6a6efb809ae348551fd"),
    "macosx-arm64": ("ee/3e/6c7008897d6b7f06a8bde309ee6250ca36746f80a178549496a7bcfca3fd/"
        "tesserocr-2.13.0-cp312-cp312-macosx_15_0_arm64.whl",
        3_629_834, "9a172c4ec8d2eca0236bac569c8355a11b7210e34b3bc41c0d9874b9b3b19b8f"),
    "macosx-x86_64": ("1a/de/6977e09718eae17f03e8dd2a3ef68e7da01a8556b57a8cc3706372f5bc0e/"
        "tesserocr-2.13.0-cp312-cp312-macosx_15_0_x86_64.whl",
        4_098_504, "26c4a95bc2d269fa3db4ebdea0c985e7d153cefd7715f0e749924f0d51d14bb6"),
    "linux-x86_64": ("81/1f/b856cc14973005ed41680bc1a9709a6c2ce5bff8eb9cead7bf3b365154f8/"
        "tesserocr-2.13.0-cp312-cp312-manylinux_2_27_x86_64.manylinux_2_28_x86_64.whl",
        5_601_202, "a3e260356d153c080b1af169ea5858a3abfe71c86765b0aea32251295183dceb"),
    "linux-aarch64": ("34/2e/ba8df464e8f5a022ab36a5ad6936200ea2226976c74e99b046c048b53c77/"
        "tesserocr-2.13.0-cp312-cp312-manylinux_2_27_aarch64.manylinux_2_28_aarch64.whl",
        5_272_623, "b62bb5394e20cd94973c22d263750d03a14d5ed154989d76c095b710433c0683"),
}
_FONT = ("https://raw.githubusercontent.com/tesseract-ocr/tesseract/5.5.0/tessdata/pdf.ttf", 572,
         "c7845420925a23d88ed830a63957b8af85a66a8daf8d9fc90e843673b2ef1a59")      # (the text layer's font: no shapes)
_LANGUAGE_URL = "https://raw.githubusercontent.com/tesseract-ocr/tessdata_fast/4.1.0/{}.traineddata"
# A language (languages.LANGUAGES) -> Tesseract's files for it: (name, bytes, SHA-256).
_LANGUAGES: dict[str, tuple[tuple[str, int, str], ...]] = {
    "ar": (("ara", 1_432_056, "e3206d3dc87fd50c24a0fb9f01838615911d25168f4e64415244b67d2bb3e729"),),
    "bg": (("bul", 1_675_212, "aebc9b0fcc8cfaf8a9f38a02bb7b85052bd850744696a2c11cf0081820e5b21e"),),
    "bn": (("ben", 855_841, "31163084c279aaebd376216f0c3d5c17ad4b5fee8db49dae79c20000b5de5964"),),
    "ca": (("cat", 1_146_012, "250db73cd5b380d2798581295dc12f20d0828cdb335a65d833d12dfdbf57117d"),),
    "cs": (("ces", 3_795_684, "934bcaf97ef3348413263331131c9fa7f55f30db333c711929c124fb635f7e1b"),),
    "cy": (("cym", 2_208_919, "7f6ee3374749645a7c92dfe773f5c3d6492194d371712ecfd775edc53c363fb4"),),
    "da": (("dan", 2_580_059, "acb1fd074487a31d1294fcdfd7d7c673467ffd8aeacb2ccd61ebcbf04eb4e2fa"),),
    "de": (("deu", 1_525_436, "19d219bbb6672c869d20a9636c6816a81eb9a71796cb93ebe0cb1530e2cdb22d"),),
    "el": (("ell", 1_419_514, "4fba8a0b461038d51f1c20d043d4f2ac38c4e778f1b90830847f7bd8fa3ba726"),),
    "en": (("eng", 4_113_088, "7d4322bd2a7749724879683fc3912cb542f19906c83bcc1a52132556427170b2"),),
    "es": (("spa", 2_294_433, "6f2e04d02774a18f01bed44b1111f2cd7f3ba7ac9dc4373cd3f898a40ea6b464"),),
    "et": (("est", 4_458_101, "515d4a773682b286369511e83fe412bcff16a92a886f99c761c1d760a7e30456"),),
    "eu": (("eus", 5_175_921, "40e7418296c355d9fd9ca843d115c51e740089e576e887443e61704823cd6624"),),
    "fa": (("fas", 431_500, "db1c0a91208aff00d3cf1ed2c1d23f76419afd5f024688b4f71adc3f2ce4a505"),),
    "fi": (("fin", 7_865_732, "61a04cd62b507c3d9ae0e1cda399e6715ebf49dea9df47897c8acdcd3bd3e13c"),),
    "fil": (("fil", 1_841_715, "2b17f68014ab44b88b5e2334ebcd0ce0090d9af7c6fbef6fab22e0bbd9a934dd"),),
    "fr": (("fra", 1_130_365, "ced037562e8c80c13122dece28dd477d399af80911a28791a66a63ac1e3445ca"),),
    "ga": (("gle", 1_181_824, "2fe9ba6119aac7e2a20d6cfb69ed91afe9520f41bc7e3a903f84280f2663858d"),),
    "gl": (("glg", 2_554_555, "7947619c5544d86849f563bd737ad90dbea9f5319fbd838c4747a7a1cd40b260"),),
    "he": (("heb", 961_404, "11f9e43ab227f786352a50f75c94c2e9906f1baba86d93276da19da7ce0904db"),),
    "hi": (("hin", 1_122_751, "4c73ffc59d497c186b19d1e90f5d721d678ea6b2e277b719bee4e2af12271825"),),
    "hr": (("hrv", 4_103_348, "9e515d9832ce259dbab550b1cc6b998f8b929faf2edacaaca981b05adb130571"),),
    "hu": (("hun", 5_296_273, "35067e7cfe102dcdc953f9a758fdfaa6296b17a1ee6d874ee780fa306430b9fb"),),
    "hy": (("hye", 3_463_717, "b701d0d95799a716143dedb0197504e56f27a1bb133d6607ff5778c6988cb67c"),),
    "id": (("ind", 1_122_661, "69786901da87ab8766c1ea7fbb10b28f2110c14da3f6c8f2735df131fba95d88"),),
    "is": (("isl", 2_278_973, "5ec828c363f3f0062c3caf08216677cf5f3c0c981b05fab445123a16b98f10a9"),),
    "it": (("ita", 2_701_314, "b8f89e1e785118dac4d51ae042c029a64edb5c3ee42ef73027a6d412748d8827"),),
    "ja": (("jpn", 2_471_260, "1f5de9236d2e85f5fdf4b3c500f2d4926f8d9449f28f5394472d9e8d83b91b4d"),),
    "ka": (("kat", 2_524_769, "557abb6f1c68bc1b286f1bdd00bb6b82f85a427a91899807dab6c2f6c7986731"),),
    "kk": (("kaz", 4_734_644, "fcc01eed3815a42b9c6321c4c9d3606f39b166cbf95ade98b7d8d12063eae53d"),),
    "ko": (("kor", 1_677_415, "6b85e11d9bbf07863b97b3523b1b112844c43e713df8b66418a081fd1060b3b2"),),
    "lt": (("lit", 3_154_896, "1e383df5b055583bc01cb5764ecdf74c540753f2cb3f8205e7105361da4bc989"),),
    "lv": (("lav", 2_717_247, "7d9eaf22254b381f18b806cd6cb647862a397a7221adbce3e22cc421793a8847"),),
    "mk": (("mkd", 1_600_188, "58622bf154830fa62103359938564aeb8112b929759e22a48224f3ecfaac34c6"),),
    "ms": (("msa", 1_747_801, "e41a3e5febfec50c90371eb1cbb17a48b10cad387900e3420b1f134c1b766cba"),),
    "mt": (("mlt", 2_308_796, "3040b443d5d49e4183da0eaaf58d1033c3a616153d35d2342a56777f9bbb31c7"),),
    "nb": (("nor", 3_610_079, "0451eb4f8049ae78196806bf878a389a2f40f1386fe038568cf4441226ba6ef2"),),
    "nl": (("nld", 6_050_296, "ced0e5e046a84c908a6aa7accbef9a232c4a5d9a8276691b81c6ee64d02963f6"),),
    "pl": (("pol", 4_765_518, "c4476cdbc0e33d898d32345122b7be1cbf85ace15f920f06c7714756e1ef79b2"),),
    "pt": (("por", 1_982_756, "c4932b937207a9514b7514d518b931a99938c02a28a5a5a553f8599ed58b7deb"),),
    "ro": (("ron", 2_376_323, "9adfde6b51ba4b97efd10ea37c3070fd3fc2bad7815e81f5c3c198cd96216cc9"),),
    "ru": (("rus", 3_861_738, "e16e5e036cce1d9ec2b00063cf8b54472625b9e14d893a169e2b0dedeb4df225"),),
    "sk": (("slk", 4_427_661, "fbcc400a9c74c6a13d922fcb1211b655d1b165387b675ed75cd2dbd756b974a5"),),
    "sl": (("slv", 3_003_829, "b937632c17ce5fdf20535d25feec044da10a0c4c8234f4302d5606fd671cf60d"),),
    "sq": (("sqi", 1_874_705, "1d89621d9afe8ddf35b403ecf8951edea52c3a960d241f287b1a7b2c5ba8daac"),),
    "sr": (("srp", 2_149_931, "aa41ae3d9cc705e60d398ab38a5c3cc8b772c0d420c7d4f0859beb13d0e321b6"),
           ("srp_latn", 3_281_787, "54b2e001bd8a336bdffc249c1487b8b7cb712f0a031f2551930ba050ebefa2a0"),),
    "sv": (("swe", 4_167_034, "f7304988d41f833efebcc2d529df54b1903ecebbc3da1faabd19a0fddd4fe586"),),
    "sw": (("swa", 2_167_651, "395439d1ec308535066cbaea9b15e0e4cc81f8609170af76ab7e7e8d3ec42f3e"),),
    "ta": (("tam", 3_237_963, "d02fbec24be4b07e32e80d0ccfc3b6b67a3c5d61c9d0a7c8532677990912c6ec"),),
    "te": (("tel", 2_769_654, "d10691fddd5b67802e1c12800ebb321d3b8bcd8d24a2ac3ff206f93188c04ab5"),),
    "th": (("tha", 1_072_600, "294227cc2d1292b0acb28d61d4115c88252b96d466ca90b417cf4cf0c67bf07c"),),
    "tr": (("tur", 4_550_554, "7393381111e1152420fc4092cb44eef4237580d21b92bf30d7d221aad192c6b7"),),
    "uk": (("ukr", 3_825_102, "d59e53e2bded32f4445f124b4b00240fcac7e8044c003ab822ccb94f0b3db59b"),),
    "ur": (("urd", 1_398_718, "62e8250ce2a994106e313a82e26a516a39e2cf159d0ce3c5b5008387fd0d555f"),),
    "vi": (("vie", 531_275, "79df64caf7bcfb2a27df5042ecb6121e196eada34da774956995747636d5bfa1"),),
    "zh": (("chi_sim", 2_469_156, "a5fcb6f0db1e1d6d8522f39db4e848f05984669172e584e8d76b6b3141e1f730"),
           ("chi_tra", 2_366_642, "529c5b5797d64b126065cd55f2bb4c7fd7b15790798091b1ff259941a829330b"),),
}
DPI = 300                        # what Tesseract reads best, and what most scans are
MAX_PIXELS = 60_000_000          # a page larger than this (A2 and up) is drawn smaller
_MIN_CONFIDENCE = 30             # (of 100) under this, what was "read" on a page is a photo's texture, not text
_MAX_THREADS = 4


@dataclass(frozen=True)
class Part:
    """One file to download, and where it goes: a file, or a folder a package's libraries are unpacked into."""

    url: str
    size: int
    sha256: str
    dest: Path


# ---------------------------------------------------------------- what's downloaded

def folder() -> Path:
    given = os.environ.get("WICK_OCR_DIR")           # (tests and the release check: fetched once, kept)
    return Path(given) if given else addons.folder() / f"tesseract-{VERSION}"


def _system() -> str:
    """The key in _ENGINES of the engine this copy of Wick can load ("" if there's none)."""
    if sys.platform == "darwin":
        return f"macosx-{platform.machine()}" if int(platform.mac_ver()[0].split(".")[0] or 0) >= 15 else ""
    if sys.platform == "linux":
        kind, version = platform.libc_ver()
        if kind != "glibc" or tuple(int(x) for x in version.split(".")[:2]) < (2, 28):
            return ""
    return sysconfig.get_platform()                  # (this process's own: "win-amd64" on an ARM computer too)


def supported() -> bool:
    return _system() in _ENGINES


def files_for(keys: list[str]) -> list[tuple[str, int, str]]:
    """Tesseract's files for these languages, in their order: English always, for the names, addresses and numbers
    found in any document."""
    return [f for k in dict.fromkeys([*keys, "en"]) for f in _LANGUAGES.get(k, ())]


def missing(keys: list[str]) -> list[Part]:
    """What's still to download to read these languages ([] when it's all here, or can't be)."""
    if not supported():
        return []
    at = folder()
    where, size, sha = _ENGINES[_system()]
    data = at / "tessdata"
    parts = [Part(_PYPI + where, size, sha, at / "engine"), Part(*_FONT, data / "pdf.ttf"),
             *(Part(_LANGUAGE_URL.format(n), size, sha, data / f"{n}.traineddata") for n, size, sha in files_for(keys))]
    return [p for p in parts if not p.dest.exists()]


def ready(keys: list[str]) -> bool:
    return supported() and not missing(keys)


def download(keys: list[str], progress: Callable[[int, int], None] | None = None,
             cancel: threading.Event | None = None) -> None:
    parts = missing(keys)
    total, done = sum(p.size for p in parts), 0
    for part in parts:
        part.dest.parent.mkdir(parents=True, exist_ok=True)

        def step(got: int, _size: int, before: int = done) -> None:
            if progress:
                progress(before + got, total)

        with addons.fetched(part.url, part.sha256, part.size, "text recognition", part.dest.parent, step, cancel) as tmp:
            if part.dest.suffix:
                os.replace(tmp, part.dest)
            else:
                _unpack(tmp, part.dest)
        done += part.size


def _unpack(wheel: Path, dest: Path) -> None:
    """The libraries of a package (not its Python module), side by side as they look for each other, and the licenses."""
    made = Path(tempfile.mkdtemp(prefix=".unpack-", dir=dest.parent))
    try:
        with zipfile.ZipFile(wheel) as z:
            for name in z.namelist():
                inside = PurePosixPath(name)
                library = inside.parent.name in ("tesserocr.libs", ".dylibs")
                if name.endswith("/") or not (library or "licenses" in inside.parts):
                    continue
                out = made / inside.name if library else made.joinpath(*inside.parts[1:])
                out.parent.mkdir(parents=True, exist_ok=True)
                with z.open(name) as src, open(out, "wb") as f:
                    shutil.copyfileobj(src, f)
        os.replace(made, dest)
    finally:
        shutil.rmtree(made, ignore_errors=True)


# ---------------------------------------------------------------- Tesseract's C interface

_P, _S, _I = ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int
_FUNCTIONS = {
    "TessBaseAPICreate": (_P,), "TessBaseAPIDelete": (None, _P), "TessBaseAPIInit3": (_I, _P, _S, _S),
    "TessBaseAPISetImage": (None, _P, _S, _I, _I, _I, _I), "TessBaseAPISetSourceResolution": (None, _P, _I),
    "TessBaseAPIRecognize": (_I, _P, _P), "TessBaseAPIMeanTextConf": (_I, _P), "TessBaseAPISetVariable": (_I, _P, _S, _S),
    "TessPDFRendererCreate": (_P, _S, _S, _I), "TessDeleteResultRenderer": (None, _P),
    "TessResultRendererBeginDocument": (_I, _P, _S), "TessResultRendererAddImage": (_I, _P, _P),
    "TessResultRendererEndDocument": (_I, _P),
}


@functools.cache
def _library(engine: Path) -> ctypes.CDLL:
    found = next((p for p in sorted(engine.iterdir()) if p.name.startswith(("tesseract", "libtesseract"))), None)
    if found is None:
        raise RuntimeError("Text recognition isn't complete; remove it in Wick's data folder to download it again")
    lib = ctypes.CDLL(str(found))
    for name, (result, *args) in _FUNCTIONS.items():
        f = getattr(lib, name)
        f.restype, f.argtypes = result, args
    return lib


@contextmanager
def _utf8_paths() -> Iterator[None]:
    """Tesseract opens files by narrow names, which Windows reads in the old code page ("Bilder åäö" works on some
    computers, "写真" on few) unless the C library's locale is UTF-8."""
    if sys.platform != "win32":
        yield
        return
    before = locale.setlocale(locale.LC_CTYPE)
    locale.setlocale(locale.LC_CTYPE, ".UTF-8")
    try:
        yield
    finally:
        locale.setlocale(locale.LC_CTYPE, before)


class _Reader:
    """Tesseract with its languages loaded (used by one thread at a time)."""

    def __init__(self, languages: str) -> None:
        self.data = str(folder() / "tessdata").encode()
        self.lib = _library(folder() / "engine")
        self.api = self.lib.TessBaseAPICreate()
        if self.lib.TessBaseAPIInit3(self.api, self.data, languages.encode()) != 0:
            self.close()
            raise RuntimeError("Text recognition couldn't start")

    def close(self) -> None:
        self.lib.TessBaseAPIDelete(self.api)

    def read(self, pixels: bytes, width: int, height: int, dpi: int, out: Path) -> bool:
        """The text on a gray picture as a PDF page of the same size with only invisible text, at ``out``. False when
        there's none to speak of."""
        lib, api = self.lib, self.api
        lib.TessBaseAPISetImage(api, pixels, width, height, 1, width)
        lib.TessBaseAPISetSourceResolution(api, dpi)
        if lib.TessBaseAPIRecognize(api, None) != 0:
            raise RuntimeError("The text couldn't be read")
        if lib.TessBaseAPIMeanTextConf(api) < _MIN_CONFIDENCE:
            return False
        renderer = lib.TessPDFRendererCreate(str(out.with_suffix("")).encode(), self.data, 1)
        try:
            if not (lib.TessResultRendererBeginDocument(renderer, b"") and lib.TessResultRendererAddImage(renderer, api)
                    and lib.TessResultRendererEndDocument(renderer)):
                raise RuntimeError("The text couldn't be saved")
        finally:
            lib.TessDeleteResultRenderer(renderer)
        return True


# ---------------------------------------------------------------- a PDF

def make_searchable(src: Path, dest: Path, keys: list[str], threads: int = 1,
                    progress: Callable[[int, int], None] | None = None, cancel: threading.Event | None = None) -> None:
    """``src`` with the text of its scanned pages over them, invisible, at ``dest``. Pages that have text already are
    left as they are."""
    from PySide6.QtPdf import QPdfDocument

    from .documents import pdf_problem
    from .pdftools import draw_page, open_to_draw

    problem = pdf_problem(src)
    if problem:
        raise NotWorthIt(problem)
    if not ready(keys):
        raise RuntimeError("Text recognition isn't downloaded yet")
    icons.qt_app()
    work = work_name(src.parent, "", "-text")
    work.mkdir()
    doc: QPdfDocument = open_to_draw(src)
    try:
        todo = [i for i in range(doc.pageCount()) if not doc.getAllText(i).text().strip()]
        if not todo:
            raise NotWorthIt("Its text can already be searched")
        found = _read_pages(doc, todo, work, "+".join(n for n, _size, _sha in files_for(keys)), threads, draw_page,
                            progress, cancel)
        if not found:
            raise NotWorthIt("No text was found on its pages")
        _lay_over(src, dest, found)
    finally:
        doc.close()
        shutil.rmtree(work, ignore_errors=True)
    _check(src, dest, list(found))


def _read_pages(doc, todo: list[int], work: Path, languages: str, threads: int, draw_page, progress, cancel) -> dict[int, Path]:
    """{page: its text as a PDF page}. Pages are drawn here (Qt's PDF module isn't for several threads) and read side by
    side, with no more drawn ahead than are being read."""
    from PIL import Image

    found: dict[int, Path] = {}
    count = min(max(1, threads), _MAX_THREADS, len(todo))
    with _utf8_paths(), ThreadPoolExecutor(count) as pool:
        readers = [_Reader(languages) for _ in range(count)]
        free = list(readers)

        def read(i: int, page: Image.Image, dpi: int) -> tuple[int, Path | None]:
            reader = free.pop()
            try:
                out = work / f"{i}.pdf"
                return i, out if reader.read(page.tobytes(), page.width, page.height, dpi, out) else None
            finally:
                free.append(reader)

        try:
            running: list[Future[tuple[int, Path | None]]] = []
            done = 0
            for i in [*todo, *[-1] * count]:             # (-1: no more to start, only waiting for the last ones)
                if len(running) >= count or (i < 0 and running):
                    k, out = running.pop(0).result()
                    if out is not None:
                        found[k] = out
                    done += 1
                    if progress:
                        progress(done, len(todo))
                if cancel is not None and cancel.is_set():
                    raise InterruptedError()
                if i >= 0:
                    pts = doc.pagePointSize(i)
                    inches = max(pts.width() * pts.height() / 72 / 72, 1e-6)
                    dpi = max(70, min(DPI, int((MAX_PIXELS / inches) ** 0.5)))       # (70: Tesseract's least)
                    running.append(pool.submit(read, i, draw_page(doc, i, dpi).convert("L"), dpi))
        finally:
            pool.shutdown(wait=True, cancel_futures=True)
            for r in readers:
                r.close()
    return found


def _lay_over(src: Path, dest: Path, found: dict[int, Path]) -> None:
    import pikepdf

    with pikepdf.open(src) as pdf:
        for i, text in found.items():
            page = pdf.pages[i]
            with pikepdf.open(text) as layer:
                # (over what's seen of the page; a turned page's text is turned with it)
                page.add_overlay(layer.pages[0], pikepdf.Rectangle(page.cropbox))
        pdf.save(dest)


def _check(src: Path, dest: Path, pages: list[int]) -> None:
    from .docfonts import same_pages
    from .pdftools import open_to_draw

    steps.report("Checking the result")
    if not same_pages(src, dest):
        raise VerificationFailed("A page looks different")
    doc = open_to_draw(dest)
    try:
        if not all(doc.getAllText(i).text().strip() for i in pages):
            raise VerificationFailed("The text can't be found in the result")
    finally:
        doc.close()


__all__ = ["download", "files_for", "make_searchable", "missing", "ready", "supported"]
