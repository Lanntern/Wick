"""Rules about the code itself that linters don't check."""

import ast
import re
import sys
from pathlib import Path

import pytest

WICK = Path(__file__).resolve().parent.parent / "wick"


def _module(path: Path) -> list[str]:
    parts = list(path.relative_to(WICK.parent).with_suffix("").parts)
    return parts[:-1] if parts[-1] == "__init__" else parts


def test_no_module_uses_another_modules_private_names():
    """A name starting with "_" is that module's own business. One that others need gets a public name."""
    found = []
    for path in sorted(WICK.rglob("*.py")):
        here = _module(path)
        package = here if path.name == "__init__.py" else here[:-1]
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.ImportFrom):
                continue
            target = (package[:len(package) - node.level + 1] if node.level else []) + (node.module or "").split(".")
            target = [t for t in target if t]
            for alias in node.names:
                private = alias.name.startswith("_") and not alias.name.startswith("__")
                is_module = WICK.parent.joinpath(*target, alias.name + ".py").exists()   # (a private module: fine)
                if private and not is_module:
                    found.append(f"{path.relative_to(WICK.parent)}: {'.'.join(target)}.{alias.name}")
    assert not found, "\n".join(found)


TESTS = Path(__file__).resolve().parent


def _attribute_text(node: ast.AST) -> str:
    """'os.name' for os.name, 'sys.platform' for sys.platform, else ''."""
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        return f"{node.value.id}.{node.attr}"
    return ""


def test_the_app_tells_systems_apart_by_sys_platform_only():
    """One way to ask which system this is (sys.platform), so a test that fakes another system changes one
    thing and is sure the code sees it; mypy also understands sys.platform checks, and not os.name."""
    found = []
    for path in sorted(WICK.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if _attribute_text(node) == "os.name":
                found.append(f"{path.relative_to(WICK.parent)}:{node.lineno}")
    assert not found, "use sys.platform:\n" + "\n".join(found)


def test_tests_fake_another_system_through_sys_platform():
    """Changing os.name in a test does nothing (the app reads sys.platform), so the test would quietly run the
    real system's code: on Windows, that once meant a real message box and a test that never finished."""
    found = []
    for path in sorted(TESTS.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call) or not node.args:
                continue
            first = node.args[0]
            # monkeypatch.setattr(os, "name", ...) / setattr(os, "name", ...)
            if (isinstance(first, ast.Name) and first.id == "os" and len(node.args) > 1
                    and isinstance(node.args[1], ast.Constant) and node.args[1].value == "name"):
                found.append(f"{path.relative_to(TESTS.parent)}:{node.lineno}")
            # monkeypatch.setattr("os.name", ...) / patch("os.name", ...)
            if isinstance(first, ast.Constant) and first.value == "os.name":
                found.append(f"{path.relative_to(TESTS.parent)}:{node.lineno}")
    assert not found, "patch sys.platform instead:\n" + "\n".join(found)


def _handles(handler: ast.ExceptHandler) -> bool:
    """The handler re-raises, writes the error to the log, or passes it on (as a message or a result)."""
    for node in ast.walk(handler):
        if isinstance(node, ast.Raise):
            return True
        if isinstance(node, ast.Call):
            f = node.func
            name = f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else ""
            if name in {"ignored", "exception", "warning", "error", "info", "debug"}:
                return True
        if handler.name and isinstance(node, ast.Name) and node.id == handler.name:
            return True
    return False


def test_no_error_is_swallowed_without_a_trace():
    """A catch-all (``except Exception``) re-raises, logs the error (log.ignored keeps "this is optional" from
    hiding a real bug) or hands it on: never a silent ``pass``. Where the error is known, catch that one."""
    found = []
    for path in sorted(WICK.rglob("*.py")):
        if path.name == "_ssimulacra2.py":       # (vendored)
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.ExceptHandler):
                continue
            t = node.type
            caught = [] if t is None else t.elts if isinstance(t, ast.Tuple) else [t]
            names = {e.id if isinstance(e, ast.Name) else e.attr if isinstance(e, ast.Attribute) else ""
                     for e in caught} or {"<bare>"}
            if names & {"Exception", "BaseException", "<bare>"} and not _handles(node):
                found.append(f"{path.relative_to(WICK.parent)}:{node.lineno}")
    assert not found, "\n".join(found)


def test_powershell_is_only_started_by_wick_powershell():
    """PowerShell, and above all anything run as administrator, goes through wick/powershell.py: fixed scripts,
    with what varies passed as checked data (a script file in %TEMP% run as administrator could be swapped
    for other code first)."""
    found = []
    for path in sorted(WICK.rglob("*.py")):
        if path.name == "powershell.py":
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            first = node.elts[0] if isinstance(node, ast.List) and node.elts else None
            starts_powershell = (isinstance(first, ast.Constant) and isinstance(first.value, str)
                                 and first.value.lower().startswith("powershell"))
            elevates = (isinstance(node, ast.Constant) and isinstance(node.value, str)
                        and "-verb runas" in node.value.lower())
            if starts_powershell or elevates:
                found.append(f"{path.relative_to(WICK.parent)}:{node.lineno}")
    assert not found, "use wick.powershell:\n" + "\n".join(found)


def test_ffmpeg_is_started_with_the_shared_options():
    """Every ffmpeg command starts from tools.FFMPEG_BASE / FFMPEG_QUIET / FFMPEG_JOB, so all of them read no
    keyboard input and print the same way (asking ffmpeg for its filter list or an encoder's help is fine)."""
    found = []
    for path in sorted(WICK.rglob("*.py")):
        if path.name == "tools.py":
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Constant) and node.value == "-nostdin":
                found.append(f"{path.relative_to(WICK.parent)}:{node.lineno}")
    assert not found, "use tools.FFMPEG_QUIET (or FFMPEG_BASE / FFMPEG_JOB):\n" + "\n".join(found)


# ---------------------------------------------------------------- rules that used to be prose in CONTRIBUTING.md
# Each checker takes a file's source, so the tests below can show it rejecting a sample violation: the evidence
# that the rule no longer needs writing down.

def catch_alls_without_a_reason(source: str) -> list[int]:
    """A catch-all says why it can't name the error: ``# noqa: BLE001 - why`` (untrusted files, third-party code
    that raises anything, a worker thread that reports every error...)."""
    return [i for i, line in enumerate(source.splitlines(), 1)
            if "noqa: BLE001" in line and not re.search(r"noqa: BLE001 - \S.{8,}", line)]


def complexity_waivers(source: str) -> list[int]:
    """A function too branchy for ruff's C901 is split into named steps, never waved through with a noqa."""
    return [i for i, line in enumerate(source.splitlines(), 1) if re.search(r"noqa:[^#]*C901", line)]


_WALKERS = {"walk", "rglob"}          # os.walk, Path.walk, Path.rglob


def folder_walks(source: str) -> list[int]:
    """Folder walks go through wick/walk.py: it never follows links or junctions (os.walk follows junctions on
    Windows, so a junction in a folder being cleaned could reach files outside it), skips unreadable folders
    and lists each folder once."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in _WALKERS
                and not (isinstance(node.func.value, ast.Name) and node.func.value.id in {"walk", "self"})):
            found.append(node.lineno)
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in {"glob", "iglob"}
                and any(isinstance(a, ast.Constant) and "**" in str(a.value) for a in node.args)):
            found.append(node.lineno)
    return found


# Standard-library modules a function may import where it's used: system-specific ones, and ones measured to
# take 2 ms or more to import (python -X importtime, after the modules every Wick process already has). Any
# other import goes at the top of the module. (Third-party libraries and Wick's own modules may be imported
# lazily: heavy libraries for start-up time, Wick's for import cycles, pages built when first opened and names
# tests replace.)
LAZY_STDLIB = {
    "ctypes", "winreg", "msvcrt", "_winapi", "winsound", "resource", "fcntl", "termios", "pwd", "grp",  # one system
    "urllib", "multiprocessing", "concurrent", "statistics", "plistlib", "zipfile", "tarfile", "tempfile",  # slow
}


def lazy_stdlib_imports(source: str) -> list[int]:
    """Imports inside functions are for slow or system-specific modules only (see LAZY_STDLIB)."""
    found = []
    for fn in ast.walk(ast.parse(source)):
        if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        for node in ast.walk(fn):
            if isinstance(node, ast.ImportFrom) and not node.level and node.module:
                top = node.module.split(".")[0]
            elif isinstance(node, ast.Import):
                top = node.names[0].name.split(".")[0]
            else:
                continue
            if top in sys.stdlib_module_names and top not in LAZY_STDLIB:
                found.append(node.lineno)
    return sorted(set(found))


def unexplained_sleeps(source: str) -> list[int]:
    """Tests wait for a condition (an event, a barrier, a loop with a deadline), not a fixed time. A sleep is
    fine inside a polling loop, or with a comment saying what it stands for (work, a pause for a screenshot)."""
    lines = source.splitlines()
    loops = [n for n in ast.walk(ast.parse(source)) if isinstance(n, ast.For | ast.While)]
    found = []
    for node in ast.walk(ast.parse(source)):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "sleep"
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "time"):
            continue
        polling = any(loop.lineno < node.lineno <= (loop.end_lineno or 0) for loop in loops)
        if not polling and "#" not in lines[node.lineno - 1]:
            found.append(node.lineno)
    return found


def _each(paths, check) -> list[str]:
    return [f"{p.relative_to(WICK.parent)}:{n}" for p in paths for n in check(p.read_text(encoding="utf-8"))]


APP = [p for p in sorted(WICK.rglob("*.py")) if p.name != "_ssimulacra2.py"]


def test_every_catch_all_says_why():
    assert not _each(APP, catch_alls_without_a_reason), "add '- why' after noqa: BLE001"


def test_no_function_is_waved_past_the_complexity_limit():
    assert not _each(APP, complexity_waivers), "split the function into named steps"


def test_folder_walks_go_through_wick_walk():
    assert not _each([p for p in APP if p.name != "walk.py"], folder_walks), "use wick.walk.folders"


def test_only_slow_or_system_specific_modules_are_imported_inside_functions():
    assert not _each(APP, lazy_stdlib_imports), "import it at the top (or add it to LAZY_STDLIB, measured)"


def test_tests_wait_for_conditions_not_times():
    assert not _each(sorted(TESTS.rglob("*.py")), unexplained_sleeps), \
        "wait for a condition (or say on the line what the sleep stands for)"


def ignored_labels_elsewhere(source: str, module: str) -> list[int]:
    """Lines whose ``ignored("place")`` names another module: the log would send the reader to the wrong file
    (after a function moves, its label tends to stay behind)."""
    found = []
    for n, line in enumerate(source.splitlines(), 1):
        for label in re.findall(r"""ignored\(\s*["']([^"']+)["']""", line):
            place = re.split(r"[:\s]", label)[0].split(".")
            if not (".".join(place[:len(module.split("."))]) == module or place[0] == module.split(".")[-1]):
                found.append(n)
    return found


def test_errors_carried_on_after_are_logged_under_their_own_module():
    found = [f"{p}:{n}" for p in APP for n in ignored_labels_elsewhere(
        p.read_text(encoding="utf-8"), ".".join(p.relative_to(WICK).with_suffix("").parts))]
    assert not found, "name the module the ignored() call is in"
    assert ignored_labels_elsewhere('ignored("video._clip")\n', "video_encoders") == [1]
    assert not ignored_labels_elsewhere('ignored("gui.background.clear")\nignored("background: x")\n',
                                        "gui.background")


def test_every_module_says_what_it_is_for():
    """The module list lives in the modules (their docstrings), not in a hand-kept map in the docs."""
    assert not [str(p) for p in APP if not ast.get_docstring(ast.parse(p.read_text(encoding="utf-8")))]


@pytest.mark.parametrize("check,bad,good", [
    (catch_alls_without_a_reason, "except Exception:  # noqa: BLE001\n", "except Exception:  # noqa: BLE001 - "
                                                                           "untrusted file\n"),
    (complexity_waivers, "def f():  # noqa: C901\n", "def f():\n"),
    (folder_walks, "import os\nfor d, _, fs in os.walk(p):\n    pass\n", "for f in walk.folders([p]):\n    pass\n"),
    (folder_walks, "for p in root.rglob('*.jpg'):\n    pass\n", "for p in root.glob('*.jpg'):\n    pass\n"),
    (lazy_stdlib_imports, "def f():\n    import shutil\n", "def f():\n    import ctypes\n"),
    (unexplained_sleeps, "import time\ntime.sleep(0.5)\n", "import time\nwhile x:\n    time.sleep(0.05)\n"),
    ])
def test_each_rule_rejects_a_violation_and_accepts_the_fix(check, bad, good):
    assert check(bad) and not check(good)
