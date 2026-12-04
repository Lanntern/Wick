"""Rules about the code itself that linters don't check."""

import ast
from pathlib import Path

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
