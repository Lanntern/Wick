"""What the docs say about the code, checked against the code: the documented commands parse, the MCP tool table
matches the tools the server offers, paths and links point at real files, and the version has release notes.
These used to be things a contributor had to remember to update by hand."""

from __future__ import annotations

import re
import shlex
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
DOCS = sorted([*ROOT.glob("*.md"), *(ROOT / "docs").glob("**/*.md"), *(ROOT / "packaging").glob("**/*.md"),
               *(ROOT / "skills").glob("**/*.md"), ROOT / "llms.txt"])


def _text(p: Path) -> str:
    return p.read_text(encoding="utf-8")


def _code_blocks(md: str) -> list[str]:
    return re.findall(r"^ *```[^\n]*\n(.*?)^ *```", md, flags=re.S | re.M)


# ---------------------------------------------------------------- the command line


def documented_commands(md: str) -> list[str]:
    """The ``wick ...`` lines in a page's code blocks, without their trailing comments."""
    found = []
    for block in _code_blocks(md):
        for line in block.splitlines():
            line = re.sub(r"\s+#.*$", "", line).strip()
            if line.startswith("wick ") and "<" not in line:
                found.append(line)
    return found


def unparseable(commands: list[str]) -> list[str]:
    from wick.cli import build_parser

    bad = []
    for c in commands:
        try:
            build_parser().parse_args(shlex.split(c.replace("\\", "/"))[1:])
        except SystemExit:
            bad.append(c)
    return bad


def test_every_documented_command_parses(capsys):
    commands = [c for p in DOCS for c in documented_commands(_text(p))]
    assert len(commands) >= 10, "the command examples moved: point this test at them"
    assert not unparseable(commands), capsys.readouterr().err


def test_a_command_with_a_wrong_option_is_caught(capsys):
    assert unparseable(["wick run D:/Photos --no-such-option"]) and not unparseable(["wick run D:/Photos -y"])
    capsys.readouterr()


# ---------------------------------------------------------------- the MCP server


def tool_table(md: str) -> dict[str, bool]:
    """docs/mcp.md's table: tool name → whether it says the tool changes files."""
    return {m[1]: m[2].strip().startswith("Yes")
            for m in re.finditer(r"^\| `(\w+)` \|[^|]*\| ([^|]+)\|", md, flags=re.M)}


def test_the_documented_mcp_tools_are_the_ones_offered(tmp_path):
    from wick.mcp_server import Server

    offered = {t["name"]: not t["annotations"]["readOnlyHint"] for t in Server([str(tmp_path)]).tools()}
    assert tool_table(_text(ROOT / "docs" / "mcp.md")) == offered


def test_the_documented_mcp_defaults_are_the_real_ones():
    from wick.mcp_server import DEFAULT_MAX_FILES

    assert f"`--max-files=N` (the largest run allowed; {DEFAULT_MAX_FILES} by default)" in _text(ROOT / "docs" / "mcp.md")


# ---------------------------------------------------------------- paths and links

_TOP = {p.name for p in ROOT.iterdir()}


def _headings(page: Path) -> set[str]:
    """The ``#section`` names GitHub gives a page's headings."""
    return {re.sub(r"[^\w\- ]", "", h.strip().lower()).replace(" ", "-")
            for h in re.findall(r"^#+\s+(.*)$", _text(page), flags=re.M)}


def missing_paths(md: str, here: Path) -> list[str]:
    """Relative links, and backticked paths into the repo (``wick/walk.py``, ``docs/mcp.md``), that lead nowhere."""
    found = []
    for target in re.findall(r"\]\(([^)\s]+)\)", md):
        if re.match(r"[a-z]+:", target):
            continue
        file, _, section = target.partition("#")
        page = here.parent / file if file else here
        if not page.exists() or (section and page.suffix == ".md" and section not in _headings(page)):
            found.append(target)
    for path in re.findall(r"`([\w.-]+/[\w./-]*\w)`", md):
        if path.split("/")[0] in _TOP and "*" not in path and "X.Y.Z" not in path and not (ROOT / path).exists():
            found.append(path)
    return found


@pytest.mark.parametrize("page", DOCS, ids=lambda p: str(p.relative_to(ROOT)))
def test_paths_and_links_in_the_docs_exist(page):
    assert not missing_paths(_text(page), page)


def missing_tests(md: str) -> list[str]:
    """``tests/x.py::name`` (or ``::Class::name``) references whose test isn't there."""
    found = []
    for file, names in re.findall(r"`(tests/[\w/]+\.py)::([\w:]+)`", md):
        path = ROOT / file
        if not path.is_file() or not re.search(rf"^\s*def {names.split('::')[-1]}\(", _text(path), flags=re.M):
            found.append(f"{file}::{names}")
    return found


def test_the_safety_page_names_real_tests():
    """docs/safety.md backs each promise with a test; a renamed or removed test must update the page."""
    md = _text(ROOT / "docs" / "safety.md")
    assert len(re.findall(r"`tests/", md)) >= 20
    assert not missing_tests(md)
    assert missing_tests("`tests/test_mcp.py::test_nope` `tests/nope.py::test_x`") == [
        "tests/test_mcp.py::test_nope", "tests/nope.py::test_x"]


def test_a_dead_link_or_path_is_caught():
    assert missing_paths("see [the guide](docs/nope.md), [a part](docs/mcp.md#nope) and `wick/nope.py`",
                         ROOT / "README.md") == ["docs/nope.md", "docs/mcp.md#nope", "wick/nope.py"]
    assert not missing_paths("see [the guide](docs/mcp.md), [Verifying a release](docs/features.md#verifying-a-release), "
                             "`wick/walk.py` and [site](https://x.org)", ROOT / "README.md")


# ---------------------------------------------------------------- the version


def test_the_version_is_set_in_one_place_and_has_release_notes():
    import wick

    setters = [p for p in (ROOT / "wick").rglob("*.py") if re.search(r"^__version__\s*=", _text(p), flags=re.M)]
    assert setters == [ROOT / "wick" / "__init__.py"]
    assert (ROOT / "docs" / "releases" / f"v{wick.__version__}.md").is_file(), "write the release notes"


# ---------------------------------------------------------------- the checks themselves


def test_ci_and_the_commit_hooks_run_the_shared_checks():
    """CI, the hooks and contributors run scripts/check.py, so the lint commands are written down once."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("check", ROOT / "scripts" / "check.py")
    assert spec and spec.loader
    check = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(check)
    workflow, hooks = _text(ROOT / ".github" / "workflows" / "build.yml"), _text(ROOT / ".pre-commit-config.yaml")
    for name in check.CHECKS:
        assert re.search(rf"scripts/check\.py[^\n]*\b{name}\b", workflow + hooks), name
    assert not re.search(r"^\s*(python -m )?(ruff check|mypy wick|vulture)\b", workflow, flags=re.M), \
        "run it through scripts/check.py"


def test_the_required_ci_jobs_keep_their_names():
    """Branch protection requires these by name: renaming one would leave pull requests waiting forever."""
    jobs = re.findall(r"^  ([\w-]+):\n", _text(ROOT / ".github" / "workflows" / "build.yml"), flags=re.M)
    assert {"lint", "linux", "windows"} <= set(jobs)


def test_what_agents_md_names_exists():
    """The judgment rules name a marker and a label: they must still be the ones the tests and CI use."""
    agents = _text(ROOT / "AGENTS.md")
    tests = "".join(_text(p) for p in (ROOT / "tests").rglob("*.py"))
    for marker in re.findall(r'xdist_group\("([\w-]+)"\)', agents):
        assert f'xdist_group("{marker}")' in tests, marker
    for label in re.findall(r"The `([\w-]+)` label", agents):
        assert label in _text(ROOT / ".github" / "workflows" / "build.yml"), label
