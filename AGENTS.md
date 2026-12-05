# Working on Wick

`python scripts/check.py` runs the lint job: ruff, vulture, mypy per system, and the code and docs rules
(`tests/test_code_rules.py`, `tests/test_repo_rules.py`), whose failure messages say what to do.
`python -m pytest -n auto --dist loadgroup` runs the tests; encoder tests skip without `python scripts/fetch_tools.py`.

What the checks can't judge:

- **People's files.** Anything that replaces, moves or deletes a file keeps the guarantees: the result is verified
  before it replaces the original, originals go to the Recycle Bin / Trash (never deleted outright), and every
  run can be undone from History. Extend the model in `tests/test_invariants.py` with the change.
- **A bug fix comes with a test** that fails without it; a property test (`tests/test_bug_properties.py`) when the
  bug is a kind of input rather than one input.
- **Catch the error you expect.** A catch-all is only for untrusted files and third-party code that raises anything.
- **Lazy imports** are only for heavy libraries (Pillow, numpy, pikepdf, fontTools, Qt outside `wick/gui/`), import
  cycles, pages built when first opened, and names tests replace on their module.
- **Tests that change shared Windows state** (the user's registry: Explorer menus, default apps, notifications,
  the jump list) carry `xdist_group("windows-shell")` (`WINDOWS_SHELL` in `tests/test_units.py`).
- **The `quick-ci` label** (lint and Linux only) is for changes that can't behave differently on Windows or a
  Mac: wording, comments, test-only fixes, Linux-only code. Add it before pushing.
- **Releases** follow `docs/releasing.md`; a version tag is pushed only when the maintainer asks.
