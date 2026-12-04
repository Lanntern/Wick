# CI checks

The required job names stay `lint`, `linux` and `windows`; `windows-gui` runs the Windows GUI tests beside
`windows` (the core tests). Both platforms run the full test suite. New PR pushes cancel superseded runs;
packaging runs on main, version tags and manual dispatch only. macOS runs as its own check (`macos.yml`), and
inside this workflow only for version tags.

## Quick CI for small changes

A pull request with the `quick-ci` label runs only `lint` and `linux`: `windows`, `windows-gui` and `macos`
show as skipped (GitHub counts a skipped required check as passed). Use it for changes that can't behave
differently on Windows or a Mac: wording, comments, a test-only fix, Linux-only code. The label is read when a
commit is pushed, so add it before pushing (adding or removing it alone starts nothing). Main runs every check
again after the merge.

## Thorough checks on main

`WICK_THOROUGH` is set on main, version tags and manual runs. Pull requests read the file table of a small NTFS
drive CI makes (seconds); with it set, the whole system drive is read too (millions of records, about 90 s).

## Test coverage

Linux and Windows both measure which lines the tests run. The `coverage` job combines the two (each system's
own code counts: the Recycle Bin, NTFS compression and jump lists only run on Windows), puts the table in its
summary, keeps the HTML report as an artifact, and fails below the floor in `pyproject.toml`. Each system's
own share is in its job summary. Mac-only code shows as not run.

## Where time is saved

- Dependencies install with uv (`uv pip install`, the same pinned versions and `--require-hashes` checks as
  pip, several times faster); its download cache is keyed on the requirements files.
- mypy restores its incremental cache from a compatible earlier run. The key includes its pinned version,
  runtime requirements and configuration; source changes are checked by mypy itself.
- Windows starts Everything before installing Python dependencies. Nothing waits for its index: the core tests
  start straight away, and only Everything's own test waits for it (up to four minutes) while the others run.
- The Windows GUI tests have their own job, beside the core tests. There they run one at a time (the windows
  share one real desktop, and keyboard focus can't be shared); the three layout checks run side by side.
- On Linux (offscreen, nothing shared) the GUI tests run in parallel too, each file's tests on one worker
  (they share that file's window: `tests/conftest.py` groups them).
- Each GUI file's window is deleted when the file is done. Closed windows used to stay alive, and every later
  theme change restyled all of them: the last files ran several times slower.
- Core/integration tests run in parallel, one worker per CPU (pytest-xdist, `--dist loadgroup`).
- Core/integration tests and the main GUI/style/layout tests run in separate Python processes, without
  repeating dependency installation. This limits state leaking between media workers and the GUI tests.

The first cache fill is not representative of later runs. Runner queue time is outside these caches;
no runtime reduction is promised for an overloaded GitHub runner.

## Progress and hangs

CI prints every test name with unbuffered output and saves JUnit XML reports for seven days, including
on failures when reports were produced. The GUI process still runs after a core-test failure, provided
dependency installation succeeded and the workflow was not cancelled.

After five minutes in one test, the timeout watchdog dumps thread stacks and terminates the test
process with a failure. The native faulthandler watchdog is also configured to exit on timeout, for
C-extension hangs. Step time limits remain a backstop if teardown has disabled the native timer and
blocked the Python watchdog. Termination can prevent a final JUnit report; the test name and stack dump remain
in the Actions log. The step and job time limits are additional backstops.

Everything and ReFS integration retain their existing optional setup behavior. When Everything setup
succeeds, its real integration test is required; otherwise the test explicitly skips. ReFS coverage runs
when the runner can create the test volume.

## Parallel core tests

Each worker is its own process, so it has its own History and app data (`tests/conftest.py` makes a sandbox
per process) and its own Qt application. Recycle Bin tests only look up the files they sent, by their unique
original paths. What's still shared across processes is grouped: tests that write the signed-in user's registry
(Explorer menus, Default apps, notifications, the jump list) carry `xdist_group("windows-shell")`, so one worker
runs them one after another. A new test that changes shared Windows state needs that marker too (or its own
group). The GUI, style and layout tests run in their own pytest process.
