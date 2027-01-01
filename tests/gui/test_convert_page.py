"""The Convert page: per-file formats, documents, icons, PDFs, trimming, presets."""


import pytest
from PIL import Image

from .conftest import _wait


def test_convert_files_can_have_their_own_format(win, tmp_path, monkeypatch):
    from PySide6.QtCore import Qt

    from wick.gui import convert_settings

    for name in ("a.png", "b.png"):
        Image.new("RGB", (64, 48), "teal").save(tmp_path / name)
    conv = win.converter
    conv.clear()
    conv.image_target.setCurrentIndex(conv.image_target.findData("jpeg"))
    conv.add_paths([str(tmp_path)])
    assert _wait(lambda: not conv.busy() and conv.tree.topLevelItemCount() == 2, 30)
    entries = {e.path.name: e for e in conv.entries}
    menu = dict((x[0], x[1]) for x in conv.menu_entries([entries["b.png"]]) if x)
    webp = dict(menu["Convert To"])["WebP"]
    conv.tree.topLevelItem(0).setCheckState(0, Qt.Unchecked)       # (a left-out row stays left out)
    webp()
    rows = {conv.tree.topLevelItem(i).text(0): conv.tree.topLevelItem(i) for i in range(2)}
    assert rows["b.png"].text(4).startswith("WebP") and "own settings" in rows["b.png"].text(4)
    assert rows["a.png"].text(4).startswith("JPEG")
    assert sum(conv.tree.topLevelItem(i).checkState(0) == Qt.Checked for i in range(2)) == 1

    # The settings dialog changes only what was chosen for these files.
    def fake_exec(dlg):
        dlg.limit.setChecked(True)
        dlg.side.setValue(32)
        return dlg.DialogCode.Accepted
    monkeypatch.setattr(convert_settings.ConvertSettingsDialog, "exec", fake_exec)
    menu = dict((x[0], x[1]) for x in conv.menu_entries([entries["b.png"]]) if x)
    menu["Format and Settings…"]()
    assert conv.opts_for(entries["b.png"]).max_side == 32 and conv.opts_for(entries["b.png"]).image_target == "webp"
    assert conv.opts_for(entries["a.png"]).max_side == 0
    menu = dict((x[0], x[1]) for x in conv.menu_entries([entries["b.png"]]) if x)
    menu["Use the Page's Settings"]()
    assert conv.opts_for(entries["b.png"]).image_target == "jpeg"
    conv.clear()


def test_convert_lists_documents_and_offers_pandoc(win, tmp_path, monkeypatch):
    from wick import tools

    (tmp_path / "notes.md").write_text("# Notes\n")
    (tmp_path / "sheet.xlsx").write_bytes(b"PK")                      # (only an office app reads it: to PDF)
    real = tools.find_tool
    monkeypatch.setattr(tools, "find_tool", lambda n: None if n == "pandoc" else real(n))
    conv = win.converter
    conv.clear()
    conv.add_paths([str(tmp_path)])
    assert _wait(lambda: not conv.busy() and conv.tree.topLevelItemCount() == 2, 30)
    rows = {conv.tree.topLevelItem(i).text(0): conv.tree.topLevelItem(i) for i in range(2)}
    row = rows["notes.md"]
    assert row.text(conv.STATUS_COL) == "Needs Pandoc, see above"
    assert rows["sheet.xlsx"].text(conv.STATUS_COL) == "Only Office or LibreOffice can read this. Choose PDF instead."
    assert not conv.extra_row.isHidden() and "Pandoc" in conv.extra_note.text()
    monkeypatch.setattr(tools, "find_tool", real)
    conv.document_target.setCurrentIndex(conv.document_target.findData("none"))
    assert conv.extra_row.isHidden()                                  # (documents aren't being converted)
    conv.document_target.setCurrentIndex(conv.document_target.findData("docx"))
    conv.clear()


def test_reading_scans_offers_its_download_first(win, tmp_path, monkeypatch):
    from PIL import Image

    from wick import addons, ocr
    from wick.gui import convert_tab

    Image.new("L", (200, 280), 255).save(tmp_path / "scan.pdf")
    monkeypatch.setenv("WICK_OCR_DIR", str(tmp_path / "ocr"))
    monkeypatch.setattr(ocr, "supported", lambda: True)
    monkeypatch.setattr(ocr, "_system", lambda: "linux-x86_64")
    monkeypatch.setattr(addons, "online", lambda: True)
    conv = win.converter
    conv.clear()
    conv.add_paths([str(tmp_path / "scan.pdf")])
    assert _wait(lambda: not conv.busy() and conv.tree.topLevelItemCount() == 1, 30)
    assert conv.extra_row.isHidden()
    conv.pdf_target.setCurrentIndex(conv.pdf_target.findData("searchable"))
    row = conv.tree.topLevelItem(0)
    assert row.text(conv.STATUS_COL) == "Needs text recognition, see above"
    assert not conv.extra_row.isHidden() and "English" in conv.extra_note.text()
    assert conv.extra_btn.text().startswith("Download Text Recognition (")
    asked = []
    monkeypatch.setattr(convert_tab, "ask", lambda *a: asked.append(a) or True)

    def download(keys, step):
        step(1, 2)
        monkeypatch.setattr(ocr, "missing", lambda _keys: [])

    monkeypatch.setattr(ocr, "download", download)
    conv.extra_btn.click()
    assert _wait(lambda: conv._extra_worker is None and conv.extra_row.isHidden(), 10)
    assert asked and conv.tree.topLevelItem(0).text(conv.STATUS_COL) == "Ready"
    conv.pdf_target.setCurrentIndex(conv.pdf_target.findData("none"))
    conv.clear()


def test_icon_sizes_and_website_icons_from_convert(win, tmp_path, monkeypatch):
    from wick import convert, icons
    from wick.gui.convert_settings import IMAGE, ConvertSettingsDialog

    dlg = ConvertSettingsDialog(convert.ConvertOptions(image_target="ico"), {IMAGE}, "Settings", parent=win)
    assert dlg.ico_preset.currentData() == "web" and dlg.ico_preset.isVisibleTo(dlg)
    dlg.ico_preset.setCurrentIndex(dlg.ico_preset.findData("mediawiki"))
    assert dlg._ico_sizes() == (16, 32, 48, 64)
    dlg.ico_boxes[256].setChecked(True)                                # a size of your own: "Choose sizes"
    assert dlg.ico_preset.currentData() == "custom"
    assert dlg.result_options().ico_sizes == (16, 32, 48, 64, 256)
    dlg.image_target.setCurrentIndex(dlg.image_target.findData("png"))
    assert not dlg.ico_preset.isVisibleTo(dlg)                         # (only for icons)
    dlg.deleteLater()

    logo = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    logo.paste((0, 128, 128, 255), (16, 16, 48, 48))                # (a logo cut out: transparent around it)
    logo.save(tmp_path / "logo.png")
    conv = win.converter
    conv.clear()
    conv.add_paths([str(tmp_path)])
    assert _wait(lambda: not conv.busy() and conv.tree.topLevelItemCount() == 1, 30)
    shown = []
    from wick.gui import dialogs, web_icons_dialog
    monkeypatch.setattr(dialogs, "choose", lambda _p, text, info, *a: shown.append((text, info)) or False)
    menu = dict((x[0], x[1]) for x in conv.menu_entries(conv.entries) if x)
    out = tmp_path / "logo website icons"

    monkeypatch.setattr(web_icons_dialog.WebIconsDialog, "exec", lambda self: 0)      # Cancel: nothing made
    menu["Make Website Icons…"]()
    assert not out.exists() and not shown

    previews = []

    def transparent(self) -> int:
        """Looks at the previews, then picks a transparent iPhone icon and saves."""
        previews.append([lab.pixmap().isNull() for lab in (self.tabs, self.phone, self.app)])
        assert self.chosen() == icons.AUTO
        self.background.setCurrentIndex(self.background.findData(None))
        self.background.activated.emit(self.background.currentIndex())
        assert self.chosen() is None and "black" in self.note.text()
        return 1

    monkeypatch.setattr(web_icons_dialog.WebIconsDialog, "exec", transparent)
    menu["Make Website Icons…"]()
    assert previews == [[False, False, False]]
    assert sorted(p.name for p in out.iterdir()) == sorted(n for n in icons.WEB_FILES if n != "icon.svg")
    with Image.open(out / "apple-touch-icon.png") as apple:                # kept transparent, as asked
        assert apple.convert("RGBA").getpixel((0, 0))[3] == 0
    assert shown and "<link rel=\"icon\"" in shown[0][1]
    from PySide6.QtWidgets import QApplication

    assert 'rel="manifest"' in QApplication.clipboard().text()
    conv.clear()


def test_convert_from_the_context_menu(win, tmp_path):
    """Explorer's Convert with Wick ▸ JPEG: one launch per selected file, collected, converted next to
    the originals and started without asking; files already listed are left as they were."""
    from wick.gui import integration

    for name in ("a.png", "b.png", "keep.png"):
        Image.new("RGB", (64, 48), "teal").save(tmp_path / name)
    conv = win.converter
    conv.clear()
    smaller = conv.smaller.isChecked()
    conv.smaller.setChecked(False)         # this test deliberately exports tiny PNGs as larger JPEGs
    conv.output.setCurrentIndex(conv.output.findData("suffix"))       # (the page's choice doesn't apply here)
    conv.add_paths([str(tmp_path / "keep.png")])
    assert _wait(lambda: not conv.busy() and conv.tree.topLevelItemCount() == 1, 30)
    win.receive_paths([str(tmp_path / "a.png")], show=False, convert="jpeg")
    win.receive_paths([str(tmp_path / "b.png")], show=False, convert="jpeg")
    assert win.pages.currentWidget() is conv
    assert _wait(lambda: (tmp_path / "a.jpg").exists() and (tmp_path / "b.jpg").exists() and not conv.busy(), 60)
    assert not (tmp_path / "keep.jpg").exists() and (tmp_path / "a.png").exists()   # originals kept
    assert integration.CONVERT_MENUS["image"][0] == ("JPEG", "jpeg")
    labels = [label for label, _ in integration._convert_items("video")]
    assert labels[-1] == "Other Format…" and "GIF" in labels
    conv.output.setCurrentIndex(conv.output.findData("beside"))
    conv.smaller.setChecked(smaller)
    conv.clear()


def test_rows_that_become_convertible_are_ticked(win, tmp_path):
    from PySide6.QtCore import Qt

    Image.new("RGB", (64, 48), "teal").save(tmp_path / "a.png")
    conv = win.converter
    conv.clear()
    conv.image_target.setCurrentIndex(conv.image_target.findData("png"))
    conv.add_paths([str(tmp_path)])
    assert _wait(lambda: not conv.busy() and conv.tree.topLevelItemCount() == 1, 30)
    assert conv.tree.topLevelItem(0).text(conv.STATUS_COL).startswith("Already")
    conv.image_target.setCurrentIndex(conv.image_target.findData("webp"))
    assert conv.tree.topLevelItem(0).checkState(0) == Qt.Checked        # (it wasn't left out by you)
    conv.clear()


def test_convert_pdf_actions_and_combining(win, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QFileDialog

    from wick import pdftools
    from wick.gui import convert_tab, dialogs

    Image.new("RGB", (64, 48), "teal").save(tmp_path / "a.png")
    Image.new("RGB", (48, 64), "red").save(tmp_path / "b.jpg", quality=90)
    pdftools.combine([tmp_path / "a.png"], tmp_path / "doc.pdf")
    conv = win.converter
    conv.clear()
    conv.add_paths([str(tmp_path)])
    assert _wait(lambda: not conv.busy() and conv.tree.topLevelItemCount() == 3, 30)
    entries = {e.path.name: e for e in conv.entries}
    assert entries["doc.pdf"].kind == "pdf"
    menu = dict(x for x in conv.menu_entries([entries["doc.pdf"]]) if x)
    pdf_menu = dict(x for x in menu["PDF"] if x)
    monkeypatch.setattr(convert_tab.ConvertTab, "_ask_password", lambda self, *a, **k: "s3cret")
    pdf_menu["Add a Password…"]()
    o = conv.opts_for(entries["doc.pdf"])
    assert o.pdf_target == "protect" and o.pdf_password == "s3cret"
    row = next(conv.tree.topLevelItem(i) for i in range(3) if conv.tree.topLevelItem(i).text(0) == "doc.pdf")
    assert row.text(4).startswith("With a password")

    dest = tmp_path / "both.pdf"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (str(dest), ""))
    monkeypatch.setattr(dialogs, "choose", lambda *a, **k: False)
    menu = dict(x for x in conv.menu_entries([entries["b.jpg"], entries["a.png"]]) if x)
    menu["Combine Into One PDF…"]()
    assert _wait(lambda: dest.exists() and not conv.busy(), 30)
    assert pdftools.page_count(dest) == 2
    conv.clear()


def test_turning_from_the_convert_menu_adds_up(win, tmp_path):
    Image.new("RGB", (64, 48), "teal").save(tmp_path / "a.jpg")
    conv = win.converter
    conv.clear()
    conv.add_paths([str(tmp_path)])
    assert _wait(lambda: not conv.busy() and conv.tree.topLevelItemCount() == 1, 30)
    e = conv.entries[0]

    def do(label):
        menu = dict(x for x in conv.menu_entries([e]) if x)
        dict(x for x in menu["Rotate"] if x)[label]()

    do("Right")
    assert (conv.opts_for(e).turn, conv.opts_for(e).image_target) == (90, "keep")
    do("Right")
    assert conv.opts_for(e).turn == 180
    do("Mirror")                                   # after an upside-down turn, a mirror is still left to right
    assert conv.opts_for(e).flip == "h"
    do("Flip Upside Down")                         # both mirrors: turned upside down again, no mirror
    assert (conv.opts_for(e).turn, conv.opts_for(e).flip) == (0, "")
    assert "Nothing to change" in conv.tree.topLevelItem(0).text(conv.STATUS_COL)
    conv.clear()


def test_trim_from_convert(win, tmp_path, monkeypatch):
    from wick.gui import dialogs
    from wick.gui.trim_dialog import TrimDialog, clock, parse_clock

    from ..conftest import ffmpeg, have

    if not have("ffmpeg", "ffprobe"):
        pytest.skip("ffmpeg not installed")
    assert parse_clock("1:23.4") == 83.4 and parse_clock("0:01:00") == 60 and parse_clock("x") is None
    assert clock(83.44) == "1:23.4"
    ffmpeg("-f", "lavfi", "-i", "sine=d=4", str(tmp_path / "song.mp3"))
    conv = win.converter
    conv.clear()
    conv.add_paths([str(tmp_path)])
    assert _wait(lambda: not conv.busy() and conv.tree.topLevelItemCount() == 1, 30)

    def fake_exec(dlg):
        assert not dlg.save.isEnabled()                       # (nothing cut off yet)
        dlg.fields[0].setText("1")
        dlg._typed(0)
        dlg.sliders[1].setValue(30)
        assert dlg.times() == (1.0, 3.0) and dlg.save.isEnabled()
        return dlg.DialogCode.Accepted
    monkeypatch.setattr(TrimDialog, "exec", fake_exec)
    monkeypatch.setattr(dialogs, "choose", lambda *a, **k: False)
    menu = dict(x for x in conv.menu_entries(conv.entries) if x)
    menu["Trim…"]()
    out = tmp_path / "song (trimmed).mp3"
    assert _wait(lambda: out.exists() and not conv.busy(), 30)
    from wick.cutjoin import duration_of

    assert abs(duration_of(out) - 2.0) < 0.1
    conv.clear()


def test_convert_presets_from_the_page_and_the_context_menu(win, tmp_path, monkeypatch):
    from wick import journal, undo
    from wick.gui import convert_presets, convert_tab, integration

    conv = win.converter
    conv.clear()
    conv.image_target.setCurrentIndex(conv.image_target.findData("webp"))
    conv.output.setCurrentIndex(conv.output.findData("beside"))
    conv.originals.setCurrentIndex(conv.originals.findData("move"))
    conv.originals_dir.setText(str(tmp_path / "done"))
    monkeypatch.setattr(convert_tab, "ask_text", lambda *a, **k: "Web pictures")
    conv._save_preset()
    presets = convert_presets.load(conv.qs)
    assert "image" in convert_presets.kinds(presets["Web pictures"])     # (and whatever else the page converts)
    assert "originals moved to a folder" in convert_presets.describe(presets["Web pictures"])
    labels = [label for label, _ in integration._convert_items("image", presets)]
    assert "Web pictures" in labels and labels[-1] == "Other Format…"

    # Change the page, then run the preset from Explorer: its own choices apply, not the page's.
    conv.image_target.setCurrentIndex(conv.image_target.findData("png"))
    conv.originals.setCurrentIndex(conv.originals.findData("keep"))
    Image.new("RGB", (64, 48), "teal").save(tmp_path / "a.jpg")
    win.receive_paths([str(tmp_path / "a.jpg")], show=False, convert="preset:Web pictures")
    assert _wait(lambda: (tmp_path / "a.webp").exists() and not conv.busy(), 60)
    assert not (tmp_path / "a.jpg").exists() and (tmp_path / "done" / "a.jpg").exists()   # the original moved
    run = journal.list_runs()[0]
    undo.undo_run(run.run_id)
    assert (tmp_path / "a.jpg").exists() and not (tmp_path / "a.webp").exists()          # and came back

    assert conv.apply_preset("Web pictures")
    assert conv.image_target.currentData() == "webp" and conv.originals.currentData() == "move"
    conv._delete_preset("Web pictures")
    assert "Web pictures" not in convert_presets.load(conv.qs)
    conv.originals.setCurrentIndex(conv.originals.findData("keep"))
    conv.clear()


def test_what_is_already_in_the_chosen_format_and_keeping_larger_results(win):
    """An HEVC MP4 isn't "already" an H.264 MP4: it was skipped as "Already Video" when someone chose H.264 so it
    would play everywhere. And a format chosen is kept even when it's larger (JPEG to PNG almost always is)."""
    from pathlib import Path

    from wick.formats import PICTURE, VIDEO
    from wick.gui.convert_tab import already
    from wick.probe import VideoInfo
    from wick.scanner import FileEntry

    def clip(codec: str) -> FileEntry:
        return FileEntry(Path("clip.mp4"), 1, VIDEO, 0, video=VideoInfo(codec, 1920, 1080, "yuv420p", 30, 10, 1, 0))

    assert already(clip("hevc"), ("mp4_h264", ".mp4")) == ""
    assert already(clip("h264"), ("mp4_h264", ".mp4")) == "H.264 MP4"
    assert already(clip("hevc"), ("mp4_hevc", ".mp4")) == "HEVC MP4"
    photo = FileEntry(Path("a.jpeg"), 1, PICTURE, 0)
    assert already(photo, ("jpeg", ".jpg")) == "JPEG" and already(photo, ("png", ".png")) == ""
    assert not win.converter.smaller.isChecked() and not win.converter.opts().only_if_smaller


def test_music_in_the_list_points_to_music_for_your_phone(win, tmp_path):
    """"Music for your phone" converts a whole library, but it lived only on Watch Folders, where nobody looking
    to convert music would find it: Convert mentions it once there's music in the list."""
    import wave

    with wave.open(str(tmp_path / "song.wav"), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(b"\0\0" * 800)
    conv = win.converter
    conv.clear()
    assert conv.music_note.isHidden()
    conv.add_paths([str(tmp_path)])
    assert _wait(lambda: not conv.busy() and conv.tree.topLevelItemCount() == 1, 30)
    assert not conv.music_note.isHidden()
    conv.music_note.linkActivated.emit("music")
    assert win.pages.currentWidget() is win.watch
    conv.clear()
    assert conv.music_note.isHidden()
    win.go_to(conv)


def test_only_the_relevant_choices_and_one_file_shown_large(win, tmp_path):
    """A PNG on its own: no video, music or document formats on the page, and the file shown large with its own
    format choice, which leaves the page's choice (for the next files) alone. Two files: the list again."""
    from PySide6.QtCore import Qt

    Image.new("RGB", (64, 48), "teal").save(tmp_path / "a.png")
    conv = win.converter
    conv.clear()
    smaller = conv.smaller.isChecked()
    conv.smaller.setChecked(False)
    conv.image_target.setCurrentIndex(conv.image_target.findData("png"))
    targets = (conv.image_target, conv.video_target, conv.audio_target, conv.document_target, conv.pdf_target,
               conv.font_target)
    assert all(not w.isHidden() for w in targets)                        # (nothing listed: every kind)
    conv.add_paths([str(tmp_path / "a.png")])
    assert _wait(lambda: not conv.busy() and conv.tree.topLevelItemCount() == 1, 30)
    one = conv.single
    assert not one.isHidden() and conv.list_card.isHidden()
    assert all(w.isHidden() for w in targets)    # (not the others' formats, nor the image one: the file has its own)
    assert one.name.text() == "a.png" and "64 × 48" in one.details.text()
    assert one.target.currentIndex() == -1 and "already PNG" in one.status.text()
    assert not one.go.isEnabled()

    one.target.setCurrentIndex(one.target.findData("jpeg"))
    one.target.activated.emit(one.target.currentIndex())
    assert conv.image_target.currentData() == "png"                       # (the page's choice is kept)
    assert conv.opts_for(conv.entries[0]).image_target == "jpeg" and conv.quality.isVisibleTo(conv)
    assert one.status.text() == "Ready to convert to JPEG." and one.go.isEnabled()
    one.go.click()
    assert _wait(lambda: (tmp_path / "a.jpg").exists() and not conv.busy(), 60)
    assert _wait(lambda: one.result.isVisibleTo(one), 10)
    assert (tmp_path / "a.png").exists()

    Image.new("RGB", (64, 48), "teal").save(tmp_path / "b.png")
    conv.add_paths([str(tmp_path / "b.png")])
    assert _wait(lambda: not conv.busy() and conv.tree.topLevelItemCount() == 2, 30)
    assert one.isHidden() and not conv.list_card.isHidden()
    assert not conv.image_target.isHidden() and conv.video_target.isHidden()
    assert conv.tree.topLevelItem(0).checkState(0) in (Qt.Checked, Qt.Unchecked)
    conv.smaller.setChecked(smaller)
    conv.clear()
    assert all(not w.isHidden() for w in targets)


def test_paste_adds_copied_files_to_the_page(win, tmp_path):
    from PySide6.QtCore import QMimeData, QUrl
    from PySide6.QtWidgets import QApplication

    Image.new("RGB", (64, 48), "teal").save(tmp_path / "copied.png")
    conv = win.converter
    conv.clear()
    win.go_to(conv)
    data = QMimeData()
    data.setUrls([QUrl.fromLocalFile(str(tmp_path / "copied.png"))])
    QApplication.clipboard().setMimeData(data)
    win.setFocus()
    win.paste()
    assert _wait(lambda: not conv.busy() and conv.tree.topLevelItemCount() == 1, 30)
    assert conv.entries[0].path.name == "copied.png"
    conv.clear()


def test_a_file_made_from_several_is_made_in_the_worker_and_put_in_place(win, tmp_path, monkeypatch):
    """Combine into a PDF: Pillow and pikepdf work in the restricted worker, the PDF replaces the one there (which
    goes to the Trash), and nothing is left beside it."""
    from wick.gui import convert_tab, dialogs

    for name in ("a.jpg", "b.jpg"):
        Image.new("RGB", (64, 48), "teal").save(tmp_path / name)
    dest = tmp_path / "out" / "Both.pdf"
    dest.parent.mkdir()
    dest.write_text("the old one")
    trashed = []
    monkeypatch.setattr(convert_tab, "move_to_trash", lambda p: (trashed.append(p.read_text()), p.unlink()))
    monkeypatch.setattr(dialogs, "choose", lambda *a, **k: False)
    monkeypatch.setattr(Image, "open", lambda *a, **k: pytest.fail("a picture was opened in Wick itself"))
    from wick import pdftools

    conv = win.converter
    paths = [tmp_path / "a.jpg", tmp_path / "b.jpg"]
    conv.run_made(dest, lambda out, step, cancel: pdftools.combine(paths, out, "picture", step, cancel), paths,
                  "2 files → one PDF", "Combining")
    assert _wait(lambda: conv._made_worker is None, 60)
    assert pdftools.page_count(dest) == 2 and trashed == ["the old one"]
    assert [p.name for p in dest.parent.iterdir()] == ["Both.pdf"]
