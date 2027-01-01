"""The Clean Up tools: what each one looks for, its options, and how its results are grouped."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from PySide6.QtWidgets import QComboBox, QFileDialog, QSpinBox

from ..cleanup import (
    actions,
    appcompress,
    archives,
    backupcheck,
    backups,
    broken,
    caches,
    devclean,
    duplicates,
    empties,
    extensions,
    folders,
    installers,
    largefiles,
    macclean,
    music,
    pairs,
    proxies,
    similar,
    takeout,
    videos,
    winclean,
)
from ..cleanup import apps as apps_mod
from ..cleanup.common import Candidate
from ..fileops import BIN_NAME
from .app_controls import FileTypePicker, algorithm_picker
from .cleanup_section import Tool, ToolSection, existing_folders
from .controls import SizeInput
from .dialogs import dialog_buttons, dialog_layout, inform
from .prefs import stored
from .widgets import button, hbox

# ---------------------------------------------------------------- tool definitions

def _keep_options(sec: ToolSection):
    keep = QComboBox()
    for label, value in (("Oldest copy", "oldest"), ("Newest copy", "newest"), ("Shortest path", "shortest_path"),
                         ("Copy in a chosen folder…", "folder")):
        keep.addItem(label, value)
    keep.setCurrentIndex(max(0, keep.findData(stored(sec.qs, "cleanup/duplicates/keep", "oldest"))))
    keep.setToolTip("Which copy stays when files are identical")

    def changed():
        sec.qs.setValue("cleanup/duplicates/keep", keep.currentData())
        if keep.currentData() == "folder":
            d = QFileDialog.getExistingDirectory(sec, "Keep copies inside this folder", str(Path.home()))
            if d:
                sec.qs.setValue("cleanup/duplicates/prefer", d)
                keep.setToolTip(f"Keep the copy inside {d}")
            else:
                keep.setCurrentIndex(0)
    keep.currentIndexChanged.connect(changed)
    sec.extra_keep = keep
    sec.extra_min = _size_setting(sec, "cleanup/duplicates", 100 * 1024)
    return [("Keep", keep), ("Ignore files under", sec.extra_min)]


def _size_setting(sec: ToolSection, key: str, default: int,
                  old_unit: tuple[str, int] = ("min_kb", 1024)) -> SizeInput:
    """A size option, remembered in bytes (earlier versions kept a whole number of KB or MB)."""
    old = sec.qs.value(f"{key}/{old_unit[0]}", None)
    start = int(str(old)) * old_unit[1] if old is not None else default
    w = SizeInput(stored(sec.qs, f"{key}/min_bytes", start))
    w.changed.connect(lambda b: sec.qs.setValue(f"{key}/min_bytes", b))
    return w


def _scan_duplicates(sec: ToolSection, progress, cancel):
    prefer = stored(sec.qs, "cleanup/duplicates/prefer", "")
    return duplicates.find_duplicates(sec.folders, min_size=sec.extra_min.bytes(),
                                      keep=sec.extra_keep.currentData(), prefer=Path(prefer) if prefer else None,
                                      progress=progress, cancel=cancel)


def _similar_options(sec: ToolSection):
    how = QComboBox()
    for label, value in (("Nearly identical", "very"), ("Similar", "similar")):
        how.addItem(label, value)
    how.setCurrentIndex(max(0, how.findData(stored(sec.qs, "cleanup/similar/strictness", "very"))))
    how.setToolTip("Nearly identical finds re-saved, resized or slightly edited copies. Similar also finds burst "
                   "shots.")
    how.currentIndexChanged.connect(lambda: sec.qs.setValue("cleanup/similar/strictness", how.currentData()))
    sec.extra_how = how
    sec.extra_min = _size_setting(sec, "cleanup/similar", 50 * 1024)
    return [("Match", how), ("Ignore photos under", sec.extra_min)]


def _large_options(sec: ToolSection):
    sec.extra_min = _size_setting(sec, "cleanup/large", 500 * 1024 ** 2, old_unit=("min_mb", 1024 ** 2))
    kind = QComboBox()
    for value, label in largefiles.KINDS.items():
        kind.addItem(label, value)
    kind.setCurrentIndex(max(0, kind.findData(stored(sec.qs, "cleanup/large/kind", "all"))))
    kind.currentIndexChanged.connect(lambda: sec.qs.setValue("cleanup/large/kind", kind.currentData()))
    kind.setAccessibleName("Type of file")
    sec.extra_how = kind
    return [("Larger than", sec.extra_min), ("Type", kind)]


def _scan_large(sec: ToolSection, progress, cancel):
    return largefiles.find_large_files(sec.folders, sec.extra_min.bytes() / 1024 ** 2, sec.extra_how.currentData(), progress,
                                       cancel)


def _scan_similar(sec: ToolSection, progress, cancel):
    return similar.find_similar(sec.folders, strictness=sec.extra_how.currentData(),
                                min_size=sec.extra_min.bytes(), progress=progress, cancel=cancel)


def _videos_options(sec: ToolSection):
    how = QComboBox()
    for label, value in (("Nearly identical", "very"), ("Similar", "similar")):
        how.addItem(label, value)
    how.setCurrentIndex(max(0, how.findData(stored(sec.qs, "cleanup/videos/strictness", "very"))))
    how.setToolTip("Nearly identical finds the same video in another size or format. Similar also finds copies with "
                   "changed colors, a watermark or burned-in subtitles.")
    how.currentIndexChanged.connect(lambda: sec.qs.setValue("cleanup/videos/strictness", how.currentData()))
    sec.extra_how = how
    return [("Match", how)]


def _music_options(sec: ToolSection):
    how = QComboBox()
    for label, value in (("Same recording", "sound"), ("Same title and artist", "tags")):
        how.addItem(label, value)
    how.setCurrentIndex(max(0, how.findData(stored(sec.qs, "cleanup/music/by", "sound"))))
    how.setToolTip("Same recording listens to the songs, whatever their names and tags. Same title and artist only "
                   "reads the tags, which is faster.")
    how.currentIndexChanged.connect(lambda: sec.qs.setValue("cleanup/music/by", how.currentData()))
    sec.extra_how = how
    return [("Match", how)]


def _scan_music(sec: ToolSection, progress, cancel):
    phone = stored(sec.qs, "mirror/dest", "")      # (the phone copy is meant to repeat the library)
    return music.find_same_music(sec.folders, by=sec.extra_how.currentData(), exclude=[Path(phone)] if phone else [],
                                 progress=progress, cancel=cancel)


def _broken_options(sec: ToolSection):
    from PySide6.QtWidgets import QCheckBox

    box = QCheckBox("Play videos and music all the way through")
    box.setToolTip("Finds damage anywhere in a video or song, not just a missing end. Takes about as long as "
                   "converting them.")
    box.setChecked(stored(sec.qs, "cleanup/broken/thorough", False))
    box.toggled.connect(lambda on: sec.qs.setValue("cleanup/broken/thorough", on))
    sec.extra_thorough = box
    return [("", box)]


def _backup_options(sec: ToolSection):
    from PySide6.QtWidgets import QCheckBox

    key = "cleanup/backupcheck/backup"
    pick = button("", "", "folder")

    def show() -> None:
        chosen = stored(sec.qs, key, "")
        pick.setText((Path(chosen).name or chosen) if chosen else "Choose…")
        pick.setToolTip(chosen or "Choose the folder or drive your backup is on")

    def choose() -> None:
        d = QFileDialog.getExistingDirectory(sec, "Where the backup is", stored(sec.qs, key, "") or str(Path.home()))
        if d:
            sec.qs.setValue(key, d)
            show()

    pick.clicked.connect(choose)
    show()
    box = QCheckBox("Read every file")
    box.setToolTip("Compares what's in the files, so a damaged copy is found too. Takes as long as reading both folders. "
                   "Off: a file with the same name, size and date counts as the same.")
    box.setChecked(stored(sec.qs, "cleanup/backupcheck/contents", True))
    box.toggled.connect(lambda on: sec.qs.setValue("cleanup/backupcheck/contents", on))
    sec.extra_thorough = box
    return [("Backup", pick), ("", box)]


def _check_backup(sec: ToolSection, progress, cancel):
    backup = stored(sec.qs, "cleanup/backupcheck/backup", "")
    if not backup:
        raise backupcheck.NoBackup("Choose where the backup is first.")
    return backupcheck.check(sec.folders, Path(backup), sec.extra_thorough.isChecked(), progress, cancel)


def _pairs_options(sec: ToolSection):
    combo = QComboBox()
    combo.addItem("List the JPEGs (keep the RAW files)", "raw")
    combo.addItem("List the RAW files (keep the JPEGs)", "jpeg")
    combo.setCurrentIndex(max(0, combo.findData(stored(sec.qs, "cleanup/pairs/keep", "raw"))))
    combo.setAccessibleName("Which of each pair to list")
    combo.currentIndexChanged.connect(lambda _i: sec.qs.setValue("cleanup/pairs/keep", combo.currentData()))
    sec.extra_keep = combo
    return [("Of each pair", combo)]


def _similar_group_title(_g: str, items: list[Candidate]) -> str:
    keeper = items[0].keeper
    return f"{len(items) + 1} similar photos" + (f": keeping {keeper.name}" if keeper else "")


def _days_option(key: str, default: int, label: str, tip: str):
    def make(sec: ToolSection):
        spin = QSpinBox()
        spin.setRange(1, 3650)
        spin.setSuffix(" days")
        spin.setValue(stored(sec.qs, f"cleanup/{key}/days", default))
        spin.setToolTip(tip)
        spin.valueChanged.connect(lambda v: sec.qs.setValue(f"cleanup/{key}/days", v))
        sec.extra_days = spin
        return [(label, spin)]
    return make


def _appcompress_options(sec: ToolSection):

    from PySide6.QtWidgets import QCheckBox, QDialog, QWidget


    group, algorithm = algorithm_picker(stored(sec.qs, 'appcompress/algorithm', appcompress.DEFAULT_ALGORITHM))
    algorithm.setAccessibleName('App and game compression algorithm')
    algorithm.currentIndexChanged.connect(lambda: sec.qs.setValue('appcompress/algorithm', algorithm.currentData()))
    skip = FileTypePicker(stored(sec.qs, 'appcompress/skip', appcompress.DEFAULT_SKIP))
    skip.changed.connect(lambda: sec.qs.setValue('appcompress/skip', ','.join(skip.values())))
    explanation = ('Game updates replace compressed files with uncompressed ones. While Wick is open, it compresses '
                   'the new files once the update settles, with the same algorithm. Running games are skipped. Needs '
                   'local History on, which can also undo it.')
    box = QCheckBox('Compress again after game updates')
    box.setToolTip(explanation)
    box.setChecked(stored(sec.qs, 'appcompress/recompress', True))
    box.toggled.connect(lambda on: sec.qs.setValue('appcompress/recompress', on))
    help_button = button('?', '', None, explanation)
    help_button.setAccessibleName('Explain compression after game updates')
    help_button.clicked.connect(lambda: inform(sec, 'Why compress again after updates?', explanation))
    watch = QWidget()
    watch.setLayout(hbox(box, help_button, None))
    idle = QCheckBox('Wait for 5 minutes without input')
    idle.setChecked(stored(sec.qs, 'appcompress/idle_only', True))
    idle.setToolTip('Waits for 5 minutes without keyboard or mouse input to reduce interference with other work. '
                    'Running games and battery policy are checked too.')
    idle.toggled.connect(lambda on: sec.qs.setValue('appcompress/idle_only', on))
    tray = QCheckBox('Keep watching in the tray after closing')
    tray.setChecked(stored(sec.qs, 'appcompress/tray', False))
    tray.setToolTip('Wick stays running in the notification area. Use Quit in the tray menu to stop watching.')
    tray.toggled.connect(lambda on: sec.qs.setValue('appcompress/tray', on))
    sec.app_algorithm, sec.app_skip = algorithm, skip
    old = QCheckBox('Also suggest folders unchanged for 6 months')
    old.setChecked(stored(sec.qs, 'appcompress/old_folders', False))
    old.setToolTip('Looks in Documents, Downloads and Desktop for folders of 1 GB or more that nothing has changed '
                   'in for 6 months, and that aren\'t mostly photos, videos or archives (those are compressed '
                   'already). Their files open as usual; Windows decompresses them as they\'re read.')
    old.toggled.connect(lambda on: sec.qs.setValue('appcompress/old_folders', on))
    sec.app_old = old
    samples = QCheckBox('Test temporary samples for estimates (slower)')
    samples.setChecked(stored(sec.qs, 'appcompress/sample', False))
    samples.setToolTip('Reads small portions of up to 8 files and compresses temporary copies using the chosen '
                       'algorithm. Originals are not changed. Sample files are deleted afterward.')
    samples.toggled.connect(lambda on: sec.qs.setValue('appcompress/sample', on))

    def preferences():
        try:
            value = json.loads(stored(sec.qs, 'appcompress/folder_options', '{}'))
            return {k: v for k, v in value.items() if isinstance(v, dict)} if isinstance(value, dict) else {}
        except (ValueError, TypeError):
            return {}

    def options(path):
        own = preferences().get(os.path.normcase(os.path.abspath(path)), {})
        return {'algorithm': own.get('algorithm', algorithm.currentData()),
                'skip_extensions': sorted(appcompress.exclusions(own.get('skip_extensions', skip.values())))}

    def snapshot():
        return {'algorithm_name': algorithm.currentData(), 'skip_extensions': skip.values(), 'per_folder': preferences(),
                'sample': samples.isChecked()}

    sec.app_options, sec.app_snapshot = options, snapshot

    def refresh_options():
        if sec.result is None:
            return
        sec._remember_checks()
        for item in sec.result.items:
            selected = options(item.path)
            if any(item.extra.get(key) != value for key, value in selected.items()):
                item.extra.update(selected, estimate_pending=True)
                item.size = 0
        sec._fill(sec.result)

    algorithm.currentIndexChanged.connect(refresh_options)
    skip.changed.connect(refresh_options)
    own_button = button('Folder Settings…', '', None, 'Choose algorithm and exclusions for one checked folder')

    def edit():
        chosen = [c for _, c in sec._items(True)]
        if len(chosen) != 1:
            inform(sec, 'Check exactly one folder to change its settings.')
            return
        candidate = chosen[0]
        current = options(candidate.path)
        dialog = QDialog(sec)
        layout = dialog_layout(dialog, f'Settings for {candidate.title}',
                               'Saved for this folder, and used again when it\'s recompressed after updates.')
        own_group, combo = algorithm_picker(current['algorithm'])
        combo.setAccessibleName('Folder compression algorithm')
        fields = FileTypePicker(current['skip_extensions'])
        fields.setAccessibleName('Folder file types to skip')
        layout.addWidget(own_group)
        layout.addWidget(fields)
        layout.addLayout(dialog_buttons(dialog, ('Save Settings', dialog.accept)))
        if dialog.exec() == QDialog.DialogCode.Accepted:
            stored = preferences()
            stored[os.path.normcase(os.path.abspath(candidate.path))] = {
                'algorithm': combo.currentData(), 'skip_extensions': fields.values()}
            sec.qs.setValue('appcompress/folder_options', json.dumps(stored))
            refresh_options()

    own_button.clicked.connect(edit)
    community = button('Community Results…', '', None, 'Search optional public game compression estimates')

    def show_results():
        from .game_results import GameResultsDialog

        if sec.game_results is None:
            sec.game_results = GameResultsDialog(sec)
        sec.game_results.show()
        sec.game_results.raise_()

    community.clicked.connect(show_results)
    if sys.platform == "darwin":
        # APFS has one compression, and the community results are Windows games': hidden, but kept in the window
        # (the scan reads the algorithm; a widget left out of the layout would be deleted under it).
        for windows_only in (group, own_button, community):
            windows_only.hide()
        return [('', group), ('Skip file types', skip), ('', own_button), ('', community), ('', samples),
                ('', old), ('', watch), ('', idle), ('', tray)]
    return [('Algorithm', group), ('Skip file types', skip), ('', own_button), ('', community), ('', samples),
            ('', old), ('', watch), ('', idle), ('', tray)]


def _takeout_options(sec: ToolSection):
    albums = QComboBox()
    for label, value in (("As links, using no extra space", "link"), ("As copies", "copy"), ("Leave out", "skip")):
        albums.addItem(label, value)
    albums.setToolTip("Takeout puts a copy of every album photo in the year folders as well. Links keep your albums "
                      "as folders without storing each photo twice.")
    albums.setCurrentIndex(max(0, albums.findData(stored(sec.qs, "cleanup/takeout/albums", "link"))))
    albums.currentIndexChanged.connect(lambda: sec.qs.setValue("cleanup/takeout/albums", albums.currentData()))
    edited = QComboBox()
    for label, value in (("Keep both", "both"), ("Only the edited one", "edited"), ("Only the original", "original")):
        edited.addItem(label, value)
    edited.setToolTip("Photos you edited in Google Photos come out twice, as the original and an \"-edited\" copy.")
    edited.setCurrentIndex(max(0, edited.findData(stored(sec.qs, "cleanup/takeout/edited", "both"))))
    edited.currentIndexChanged.connect(lambda: sec.qs.setValue("cleanup/takeout/edited", edited.currentData()))
    sec.takeout_albums, sec.takeout_edited = albums, edited
    return [("Albums", albums), ("Edited photos", edited)]


def _scan_caches(_sec: ToolSection, progress, cancel):
    return caches.find_caches(progress, cancel)


def _setting_list(sec: ToolSection, key: str) -> list[str]:
    """A list setting's non-empty entries (QSettings gives back whatever was stored)."""
    value = sec.qs.value(key, [], list)
    return [str(x) for x in value if x] if isinstance(value, list) else []


def _protected(sec: ToolSection) -> list[str]:
    return _setting_list(sec, "cleanup/devclean/protected")


def _set_protected(sec: ToolSection, ids: list[str]) -> None:
    sec.qs.setValue("cleanup/devclean/protected", sorted(set(ids)))
    _refresh_protected(sec)


def _protected_name(pid: str) -> str:
    kind, _, value = pid.partition(":")
    if kind == "remote":
        return value.rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1] + "  (git remote)"
    return Path(value).name or value


def _refresh_protected(sec: ToolSection) -> None:
    btn = getattr(sec, "protected_btn", None)
    if btn is not None:
        n = len(_protected(sec))
        btn.setText(f"Protected ({n})" if n else "Protected")


def _dev_off(sec: ToolSection, what: str) -> list[str]:
    """Switched-off kinds ("kinds") or folder names ("names")."""
    return _setting_list(sec, f"cleanup/devclean/off_{what}")


def _set_dev_off(sec: ToolSection, what: str, values: list[str]) -> None:
    sec.qs.setValue(f"cleanup/devclean/off_{what}", sorted(set(values)))
    _refresh_kinds(sec)


def _refresh_kinds(sec: ToolSection) -> None:
    btn = getattr(sec, "kinds_btn", None)
    if btn is not None:
        off = len(_dev_off(sec, "kinds")) + len(_dev_off(sec, "names"))
        btn.setText(f"Show ({off} off)" if off else "Show")


def _kinds_button(sec: ToolSection):
    """Switch whole kinds of folder on or off (every node_modules, every virtual environment...), plus the
    single folder names switched off from the context menu."""
    from PySide6.QtWidgets import QMenu

    btn = button("Show", "", "eye", "Choose which kinds of folders and caches to look for")
    menu = QMenu(btn)
    menu.setObjectName("checkMenu")      # (room for the check marks: style.py)

    def toggle(kind: str, on: bool) -> None:
        off = [k for k in _dev_off(sec, "kinds") if k != kind]
        _set_dev_off(sec, "kinds", off if on else off + [kind])

    def fill():
        menu.clear()
        off = set(_dev_off(sec, "kinds"))
        for kind, label in devclean.KINDS.items():
            a = menu.addAction(label)
            a.setCheckable(True)
            a.setChecked(kind not in off)
            a.toggled.connect(lambda on, k=kind: toggle(k, on))
        names = _dev_off(sec, "names")
        if names:
            menu.addSeparator()
            for name in names:
                def suggest_again(n: str = name) -> None:
                    _set_dev_off(sec, "names", [x for x in _dev_off(sec, "names") if x != n])

                menu.addAction(f"Suggest {name} Folders Again", suggest_again)
        menu.addSeparator()
        a = menu.addAction("Changes apply to the next scan.")
        a.setEnabled(False)

    menu.aboutToShow.connect(fill)
    btn.setMenu(menu)
    sec.kinds_btn = btn
    _refresh_kinds(sec)
    return btn


def _dev_options(sec: ToolSection):
    from PySide6.QtWidgets import QMenu

    opts = _days_option("devclean", 30, "Pre-select projects untouched for",
                        "Projects with changed files or git activity more recently are listed but not "
                        "pre-selected")(sec)
    btn = button("Protected", "", "lock", "These projects and folders are never listed. Right-click a result to add "
                                          "it here.")
    menu = QMenu(btn)

    def fill():
        menu.clear()
        ids = _protected(sec)
        if not ids:
            a = menu.addAction("Nothing is protected yet. Right-click a result to protect its project.")
            a.setEnabled(False)
            return
        for pid in ids:
            def unprotect(p: str = pid) -> None:
                _set_protected(sec, [x for x in _protected(sec) if x != p])

            menu.addAction(f"Stop Protecting {_protected_name(pid)}", unprotect)

    menu.aboutToShow.connect(fill)
    btn.setMenu(menu)
    sec.protected_btn = btn
    _refresh_protected(sec)
    return opts + [("", btn), ("", _kinds_button(sec))]


def _dev_menu(sec: ToolSection, items: list[Candidate]):
    """Right-click: never clean this project (remembered by its git remote, so moving it keeps it
    protected) or this one folder."""
    projects = {c.extra["project_id"]: Path(c.extra["project"]).name for c in items if c.extra.get("project_id")}
    entries = []

    def protect(ids: list[str]) -> None:
        _set_protected(sec, _protected(sec) + ids)
        if sec.result is not None:
            prot = set(_protected(sec))
            sec._remember_checks()
            sec.result.items = [c for c in sec.result.items if c.extra.get("project_id") not in prot
                                and "path:" + os.path.normcase(str(c.path)) not in prot]
            sec._fill(sec.result)

    if len(projects) == 1:
        (pid, name), = projects.items()
        entries.append((f"Never Clean {name}", lambda: protect([pid])))
    elif projects:
        entries.append((f"Never Clean These {len(projects)} Projects", lambda: protect(list(projects))))
    names = sorted({c.path.name for c in items if not c.extra.get("docker") and c.extra.get("project")})
    if len(names) == 1:
        def hide_name(name=names[0]) -> None:
            _set_dev_off(sec, "names", _dev_off(sec, "names") + [name])
            if sec.result is not None:
                sec._remember_checks()
                sec.result.items = [c for c in sec.result.items if c.path.name != name or not c.extra.get("project")]
                sec._fill(sec.result)

        entries.append((f"Never Suggest {names[0]} Folders", hide_name))
    if len(items) == 1 and not items[0].extra.get("docker"):
        c = items[0]
        entries.append(("Never Clean This Folder", lambda: protect(["path:" + os.path.normcase(str(c.path))])))
    return entries


def _scan_dev(sec: ToolSection, progress, cancel):
    return devclean.find_dev_clutter(sec.folders, sec.extra_days.value(), protected=set(_protected(sec)),
                                     kinds_off=set(_dev_off(sec, "kinds")), names_off=set(_dev_off(sec, "names")),
                                     progress=progress, cancel=cancel)


def _dup_group_title(_g: str, items: list[Candidate]) -> str:
    keeper = items[0].keeper
    return f"{len(items) + 1} copies" + (f" of {keeper.name}" if keeper else "")


def tools() -> list[Tool]:
    return [
        Tool("duplicates", "Duplicates",
             "Finds files with exactly the same contents, whatever their names. Keep one copy and move the others "
             f"to the {BIN_NAME}, or replace them with hard links so every copy keeps working but the space is only "
             "used once.",
             lambda: existing_folders("Pictures", "Videos", "Documents", "Downloads", "Desktop", "Music"),
             _scan_duplicates,
             [(actions.HARDLINK, "Replace with Hard Links", ""), (actions.TRASH, f"Move to {BIN_NAME}", "primary")],
             options=_keep_options, group_title=_dup_group_title),
        Tool("similar", "Similar Photos",
             "Finds photos that look alike even when the files are different, like re-saved, resized or edited "
             "copies, and burst shots on Similar. The best photo in each group stays. Only obvious copies are "
             "selected for you, and you can hover a row to see the photo.",
             lambda: existing_folders("Pictures", "Desktop", "Downloads"), _scan_similar,
             [(actions.TRASH, f"Move to {BIN_NAME}", "primary")],
             options=_similar_options, group_title=_similar_group_title),
        Tool("videos", "Similar Videos",
             "Finds the same video saved more than once, like a smaller copy, another format or a second download. "
             "The copy with the most pixels stays, and lower-resolution copies that look the same are selected for "
             "you.",
             lambda: existing_folders("Videos", "Pictures", "Downloads", "Desktop"),
             lambda s, p, c: videos.find_similar_videos(s.folders, strictness=s.extra_how.currentData(),
                                                        progress=p, cancel=c),
             [(actions.TRASH, f"Move to {BIN_NAME}", "primary")], options=_videos_options,
             group_title=videos.group_title),
        Tool("music", "Same Music",
             "Finds songs saved more than once, even as different files, like an MP3 and a FLAC of the same "
             "recording. The best-quality copy stays. Only copies in the same format as that one are selected for "
             "you.",
             lambda: existing_folders("Music", "Downloads", "Desktop", "Documents"), _scan_music,
             [(actions.TRASH, f"Move to {BIN_NAME}", "primary")], options=_music_options,
             group_title=music.group_title),
        Tool("large", "Large Files",
             "The biggest files in these folders, like old videos, disk images and forgotten downloads. Nothing is "
             "selected for you.",
             lambda: [Path.home()], _scan_large, [(actions.TRASH, f"Move to {BIN_NAME}", "primary")],
             options=_large_options),
        Tool("folders", "Folder Sizes",
             "How much space each folder takes, biggest first. Open a folder to see what's inside. Folders that "
             "apps and Windows need can't be selected.",
             lambda: [Path.home()], lambda s, p, c: folders.find_folder_sizes(s.folders, p, c),
             [(actions.TRASH, f"Move to {BIN_NAME}", "primary")]),
        Tool("extensions", "Wrong Extensions",
             "Files whose contents are another type than their name says, like a PNG called .jpg or an iPhone "
             "photo (HEIC) called .jpg. Some apps refuse to open them. Renaming fixes that, and can be undone.",
             lambda: [Path.home()], lambda s, p, c: extensions.find_wrong_extensions(s.folders, p, c),
             [(actions.RENAME, "Fix Names", "primary")]),
        Tool("broken", "Broken Files",
             "Photos, videos, music, archives and PDFs that can't be opened, or were cut short by an interrupted "
             "download or copy. Files that won't open at all are selected for you. Damaged ones often still partly "
             "open, so those are up to you.",
             lambda: existing_folders("Pictures", "Videos", "Music", "Documents", "Downloads", "Desktop"),
             lambda s, p, c: broken.find_broken(s.folders, s.extra_thorough.isChecked(), p, c),
             [(actions.TRASH, f"Move to {BIN_NAME}", "primary")], options=_broken_options),
        Tool("backupcheck", "Check a Backup",
             "Before you delete files to free up space: checks that each one is in your backup, and lists what's missing, "
             "different or can't be read. A copy counts wherever it is in the backup. Nothing is changed.",
             lambda: existing_folders("Pictures", "Videos", "Documents"), _check_backup, [], folder_label="Originals in",
             options=_backup_options, report=True),
        Tool("archives", "Archives",
             "Finds .zip, .7z and .tar archives that have already been extracted next to themselves. An archive is "
             "only suggested when every file in it is present and identical in the extracted folder.",
             lambda: existing_folders("Downloads", "Desktop", "Documents"), lambda s, p, c: archives.find_extracted_archives(
                 s.folders, progress=p, cancel=c),
             [(actions.TRASH, f"Move to {BIN_NAME}", "primary")]),
        Tool("installers", "Installers",
             "Installers and disk images you downloaded a while ago. Installers for programs you seem to have "
             "installed are marked.",
             lambda: existing_folders("Downloads"),
             lambda s, p, c: installers.find_installers(s.folders, s.extra_days.value(), p, c),
             [(actions.TRASH, f"Move to {BIN_NAME}", "primary")],
             options=_days_option("installers", 30, "Older than", "Only list files older than this")),
        Tool("proxies", "Camera Proxies",
             "Low-resolution copies and thumbnails that GoPro, DJI and Insta360 cameras save next to every video "
             "for their phone apps. A file is only listed when its full video is right beside it.",
             lambda: existing_folders("Videos", "Pictures", "Desktop", "Downloads"),
             lambda s, p, c: proxies.find_proxies(s.folders, p, c),
             [(actions.TRASH, f"Move to {BIN_NAME}", "primary")]),
        Tool("pairs", "RAW + JPEG",
             "Photos the camera saved twice, as RAW and as JPEG or HEIC. One of each pair is listed; which one is "
             "up to you, and nothing is selected for you.",
             lambda: existing_folders("Pictures", "Desktop", "Downloads"),
             lambda s, p, c: pairs.find_pairs(s.folders, s.extra_keep.currentData(), p, c),
             [(actions.TRASH, f"Move to {BIN_NAME}", "primary")], options=_pairs_options),
        Tool("backups", "Phone Backups",
             "iPhone and iPad backups made by iTunes or Apple Devices, and Samsung Smart Switch backups, newest "
             "first. Each can be tens of gigabytes; nothing is selected for you.",
             None, lambda _s, p, c: backups.find_backups(p, c),
             [(actions.TRASH, f"Move to {BIN_NAME}", "primary")],
             available=lambda: "" if sys.platform == "win32" or sys.platform == "darwin" else
             "Available on Windows and macOS."),
        Tool("apps", "Apps",
             ("Installed apps, with the ones you haven't opened in months first. Uninstalling moves the app to the "
              "Trash with the files it keeps in your Library, like its settings, caches and container, so History "
              "can put everything back." if sys.platform == "darwin" else
              "Installed apps, with the ones you haven't opened in months first. Uninstalling runs the app's own "
              f"uninstaller, then moves the folders it left behind to the {BIN_NAME}."),
             None, lambda _s, p, c: apps_mod.find_apps(p, c),
             [(actions.UNINSTALL, "Uninstall…", "primary")],
             note=("When an app was last opened comes from Spotlight. Folders only named like an app, in "
                   "Application Support, stay: they can hold your own work." if sys.platform == "darwin" else
                   "When an app was last opened comes from Windows' own records for your account. Apps started "
                   "another way, like by a game launcher, may show no record."),
             available=lambda: "" if apps_mod.supported() else "Available on Windows and macOS."),
        Tool("leftovers", "App Leftovers",
             ("Folders in your Library that no installed app seems to use and that haven't changed in months, "
              "often left by apps you removed. Nothing is selected for you." if sys.platform == "darwin" else
              "Folders in AppData and ProgramData that no installed app seems to use and that haven't changed in "
              "months, often left by apps you removed. Nothing is selected for you."),
             None, lambda _s, p, c: apps_mod.find_leftovers(p, c),
             [(actions.TRASH, f"Move to {BIN_NAME}", "primary")],
             available=lambda: "" if apps_mod.supported() else "Available on Windows and macOS."),
        Tool("empty", "Empty Items",
             "Empty folders and empty files. Files that matter even when empty, like .gitkeep, are left alone.",
             lambda: existing_folders("Documents", "Downloads", "Desktop", "Pictures"),
             lambda s, p, c: empties.find_empty(s.folders, p, c),
             [(actions.TRASH, f"Move to {BIN_NAME}", "primary")]),
        Tool("caches", "Caches",
             "Caches that browsers, chat apps, creative apps and games rebuild by themselves. Developer caches are "
             "on the Developer tab.",
             None, _scan_caches, [(actions.TRASH, f"Move to {BIN_NAME}", "primary")]),
        Tool("devclean", "Developer",
             "Folders in your code projects that tools can rebuild, like node_modules, build output and virtual "
             "environments, plus package caches like npm, Gradle and pip. Source code and anything in git is left "
             "alone.",
             lambda: [Path.home()], _scan_dev, [(actions.TRASH, f"Move to {BIN_NAME}", "primary")],
             folder_label="Projects in",
             options=_dev_options, menu=_dev_menu,
             note="A folder is only listed when the file that rebuilds it sits next to it, like package.json "
                  f"beside node_modules. Everything goes to the {BIN_NAME}, so you can restore it later.",
             group_title=devclean.group_title),
        Tool("winclean", "Windows",
             "Files Windows leaves behind, like the previous installation after a big update, update downloads, "
             "error reports, memory dumps and old temporary files.",
             None, lambda _s, p, c: winclean.find(p, c), [(actions.TRASH, "Clean Up", "primary")],
             note="System items are removed with the same Windows tools Disk Cleanup uses. Your own files go to "
                  f"the {BIN_NAME}.",
             available=lambda: "" if winclean.supported() else "Available on Windows only."),
        Tool("macclean", "Mac",
             "What a Mac collects: Xcode's build data and old device support, caches, Mail's copies of opened "
             "attachments, iPhone update files and old installers. Data left by removed apps is in App "
             "Leftovers.",
             None, lambda _s, p, c: macclean.find(p, c), [(actions.TRASH, f"Move to {BIN_NAME}", "primary")],
             note="Only what's rebuilt or downloaded again by itself is selected for you.",
             available=lambda: "" if macclean.supported() else "Available on macOS only."),
        Tool("appcompress", "Compress Apps",
             ("Compresses apps and games with APFS's own compression. They keep working as usual, and macOS "
              "decompresses files as they're read." if sys.platform == "darwin" else
              "Compresses games and apps on NTFS drives. They keep working as usual, and Windows decompresses files "
              "as they're read."),
             appcompress.default_sources,
             lambda s, p, c: appcompress.find_compressible(
                 appcompress.expand_sources(s.folders) + (appcompress.old_folders(
                     existing_folders("Documents", "Downloads", "Desktop"), c) if s.app_old.isChecked() else []),
                 p, c, **s.app_scan_options),
             [(actions.COMPACT, "Compress Folders", "primary"), (actions.DECOMPACT, "Decompress Folders", "secondary")],
             options=_appcompress_options,
             available=lambda: "" if appcompress.supported() else
             "Available on Windows (NTFS drives) and Macs (APFS drives)."),
        Tool("takeout", "Google Takeout",
             "Turns a Google Photos Takeout into one folder of photos and videos, each with the date it was taken. "
             "Google stores those dates in separate files, so without this every photo shows the export date. If "
             "it's stopped, running it again picks up where it left off.",
             lambda: existing_folders("Downloads"), lambda s, p, c: takeout.find(s.folders, p, c),
             [(actions.TAKEOUT, "Merge Into Folder…", "primary")], folder_label="Takeout files in",
             options=_takeout_options),
    ]

