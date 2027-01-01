"""Searchable scans (ocr.py). The tests that read text need the engine: python scripts/fetch_tools.py --ocr."""

from __future__ import annotations

import hashlib
import io
import zipfile

import pytest
from PIL import Image, ImageDraw, ImageFont

from wick import convert, ocr
from wick.engine import DONE, SKIPPED, process_convert
from wick.plan import Plan
from wick.scanner import scan
from wick.settings import Settings


@pytest.fixture(scope="module", autouse=True)
def _qt():
    """Qt draws the pages here too, to look at the results."""
    from PySide6.QtWidgets import QApplication

    yield QApplication.instance() or QApplication([])


needs_engine = pytest.mark.skipif(not ocr.ready(["en"]), reason="needs the text recognition engine")
OPTS = convert.ConvertOptions(pdf_target="searchable")


def _page(*lines: str, size=(1240, 1754)) -> Image.Image:
    """A scanned A4 page at 150 dpi."""
    im = Image.new("L", size, 250)
    d = ImageDraw.Draw(im)
    for i, line in enumerate(lines):
        d.text((150, 150 + i * 60), line, fill=20, font=ImageFont.load_default(34))
    return im


def _scan(path, *pages: Image.Image) -> None:
    pages[0].save(path, "PDF", resolution=150, save_all=True, append_images=pages[1:])


def _convert(path, **settings):
    s = Settings(output_mode="beside", languages="en", convert_inputs=True, **settings)
    entry = next(e for e in scan(path.parent, s).entries if e.path == path)
    return process_convert(entry, Plan(True, "", ".pdf", route="searchable"), s, None, opts=OPTS)


def _text(path, page=0) -> str:
    from wick.pdftools import open_to_draw

    doc = open_to_draw(path)
    try:
        return doc.getAllText(page).text()
    finally:
        doc.close()


def _where(path, word: str) -> tuple[float, float]:
    """The middle of a word on the first page, as parts of the page's width and height as it's seen."""
    from wick.pdftools import open_to_draw

    doc = open_to_draw(path)
    try:
        box = doc.getSelectionAtIndex(0, doc.getAllText(0).text().index(word), len(word)).boundingRectangle()
        size = doc.pagePointSize(0)
        return box.center().x() / size.width(), box.center().y() / size.height()
    finally:
        doc.close()


@needs_engine
@pytest.mark.parametrize("folder", ["scans", "Bilder åäö", "写真"])
def test_a_scan_becomes_searchable_and_looks_the_same(tmp_path, folder):
    from wick.docfonts import same_pages

    src = tmp_path / folder / "scan.pdf"
    src.parent.mkdir()
    _scan(src, _page("Invoice number 48213", "Payment is due within thirty days"), _page("Second page", "with other words"))
    before = src.read_bytes()
    r = _convert(src)
    assert r.status == DONE, r.message
    assert "Invoice number 48213" in _text(r.output) and "other words" in _text(r.output, 1)
    assert src.read_bytes() == before and same_pages(src, r.output)
    assert sorted(p.name for p in src.parent.iterdir()) == sorted({"scan.pdf", r.output.name})


@needs_engine
@pytest.mark.parametrize("turn", [0, 90, 180, 270])
def test_the_text_lies_on_the_words_of_turned_and_cropped_pages(tmp_path, turn):
    """A page shown turned (its /Rotate) and only in part (its /CropBox): the text is where the word is seen."""
    import pikepdf

    upright = _page("", "", "", "", "", "Destination")
    seen = upright.crop((100, 200, 1240, 1000))
    whole = Image.new("L", (1340, 1100), 250)
    whole.paste(seen, (120, 90))
    src = tmp_path / "scan.pdf"
    _scan(src, whole.rotate(turn, expand=True))           # (stored turned left, shown turned right again)
    with pikepdf.open(src, allow_overwriting_input=True) as pdf:
        page = pdf.pages[0]
        page.Rotate = turn
        x0, y0, x1, y1 = (float(v) for v in page.mediabox)
        page.obj["/CropBox"] = [x0 + 20, y0 + 20, x1 - 20, y1 - 20]
        pdf.save(src)
    r = _convert(src)
    assert r.status == DONE, r.message
    font = ImageFont.load_default(34)
    left, top, right, bottom = ImageDraw.Draw(upright).textbbox((150, 450), "Destination", font=font)
    cut = 20 / 72 * 150
    want = ((left + right) / 2 - 100 + 120 - cut) / (1340 - 2 * cut), ((top + bottom) / 2 - 200 + 90 - cut) / (1100 - 2 * cut)
    assert _where(r.output, "Destination") == pytest.approx(want, abs=0.015)


@needs_engine
def test_what_already_has_text_or_has_none_is_left_alone(tmp_path):
    scanned = tmp_path / "scan.pdf"
    _scan(scanned, _page("Read me once"))
    once = _convert(scanned)
    assert once.status == DONE, once.message
    again = _convert(once.output)
    assert again.status == SKIPPED and "already" in again.message
    empty = tmp_path / "empty.pdf"
    _scan(empty, _page())
    r = _convert(empty)
    assert r.status == SKIPPED and "No text was found" in r.message


@needs_engine
def test_many_pages_keep_their_own_text(tmp_path):
    """Read side by side, and a page without text in between stays without."""
    src = tmp_path / "scan.pdf"
    names = ["Alpha", "Bravo", "", "Delta", "Echo", "Foxtrot", "Golf"]
    _scan(src, *(_page(f"Chapter {n}") if n else _page() for n in names))
    r = _convert(src, encoder_threads=4)
    assert r.status == DONE, r.message
    assert [_text(r.output, i).strip() for i in range(len(names))] == [f"Chapter {n}" if n else "" for n in names]


def test_every_language_wick_knows_can_be_read():
    from wick.languages import LANGUAGES

    assert set(ocr._LANGUAGES) == set(LANGUAGES)
    assert [n for n, _size, _sha in ocr.files_for(["sv", "de"])] == ["swe", "deu", "eng"]
    assert all(len(sha) == 64 and size > 0 for files in ocr._LANGUAGES.values() for _n, size, sha in files)


def test_the_download_is_checked_and_only_gets_what_s_missing(tmp_path, monkeypatch):
    import urllib.request

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("tesserocr/module.pyd", b"python")
        z.writestr("tesserocr.libs/tesseract55.dll", b"library")
        z.writestr("tesserocr-2.dist-info/licenses/LICENSE", b"license")
    served = {"engine.whl": buf.getvalue(), "pdf.ttf": b"font", "eng.traineddata": b"english", "swe.traineddata": b"swedish"}
    asked: list[str] = []

    def urlopen(req, timeout=None, context=None):
        asked.append(req.full_url.rsplit("/", 1)[-1])
        return io.BytesIO(served[asked[-1]])

    def pin(name: str) -> tuple[int, str]:
        return len(served[name]), hashlib.sha256(served[name]).hexdigest()

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    monkeypatch.setenv("WICK_OCR_DIR", str(tmp_path / "ocr"))
    monkeypatch.setattr(ocr, "_ENGINES", {"test": ("x/engine.whl", *pin("engine.whl"))})
    monkeypatch.setattr(ocr, "_system", lambda: "test")
    monkeypatch.setattr(ocr, "_FONT", ("https://example.invalid/pdf.ttf", *pin("pdf.ttf")))
    monkeypatch.setattr(ocr, "_LANGUAGES", {"en": (("eng", *pin("eng.traineddata")),), "sv": (("swe", 7, "0" * 64),)})
    steps: list[tuple[int, int]] = []
    ocr.download(["en"], lambda d, t: steps.append((d, t)))
    assert asked == ["engine.whl", "pdf.ttf", "eng.traineddata"] and ocr.ready(["en"]) and not ocr.ready(["sv"])
    assert steps[-1][0] == steps[-1][1] == sum(len(served[n]) for n in asked)
    engine = tmp_path / "ocr" / "engine"
    assert sorted(p.relative_to(engine).as_posix() for p in engine.rglob("*") if p.is_file()) == \
        ["licenses/LICENSE", "tesseract55.dll"]
    asked.clear()
    with pytest.raises(ValueError, match="fingerprint"):
        ocr.download(["sv"])
    assert asked == ["swe.traineddata"] and not ocr.ready(["sv"])
    assert not [p for p in (tmp_path / "ocr").rglob(".*")]


def test_without_the_engine_nothing_is_changed(tmp_path, monkeypatch):
    monkeypatch.setenv("WICK_OCR_DIR", str(tmp_path / "none"))
    src = tmp_path / "scan.pdf"
    _scan(src, _page("Words"))
    with pytest.raises(RuntimeError, match="downloaded"):
        ocr.make_searchable(src, tmp_path / "out.pdf", ["en"])
    assert [p.name for p in tmp_path.iterdir()] == ["scan.pdf"]
