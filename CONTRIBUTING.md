# Contributing to Wick

Thanks for helping! Bug reports, ideas and pull requests are all welcome.

## Running from source

Requires Python 3.11 or newer.

```bash
pip install -e .
```

Then get the encoders:

* **Windows:** `python scripts/fetch_tools.py` downloads ffmpeg/ffprobe, cjxl/djxl/cjpegli and gifsicle into `tools/`.
* **Linux:** `sudo apt install ffmpeg gifsicle`, then `python scripts/fetch_tools.py --libjxl` for cjxl/djxl/cjpegli 0.11
  (distro libjxl is often too old). `--ffmpeg` downloads the static FFmpeg build CI uses, instead of the distro's.

Start the app with `wick`.

Optional, for fast whole-drive scans on Windows and faster photo and song matching: native code (`native/mft`, Rust).
Without it the same reader runs in Python, about ten times slower. With [Rust](https://rustup.rs) installed:

```bash
pip install ./native/mft
```

## Reporting problems

- **Bugs:** open an issue with what you did, what happened, and what you expected. Settings → About → About
  Wick → **Copy Versions** gives the version details worth pasting in.
- **Security problems:** please don't open a public issue; see [SECURITY.md](SECURITY.md).

## Pull requests

1. **Sign the Contributor License Agreement.** On your first pull request a bot asks you to sign
   [CLA.md](CLA.md) by posting a comment; that one comment covers all your future contributions (signatures are
   kept on the `cla-signatures` branch). You keep the
   copyright in your work. The agreement lets the maintainer keep the project's licensing flexible (for
   example, move to a newer license) without tracking down every contributor. Pull requests can't be merged
   until it's signed.
2. **Keep it focused.** One change per pull request, with a short description of what it changes and why.
   For a bigger change, open an issue first so we can agree on the approach.
3. **Run the checks** (CI runs them too): `python scripts/check.py` and `python -m pytest -n auto --dist loadgroup`, after
   `pip install --require-hashes -r requirements.txt -r .github/requirements-lint.txt -r .github/requirements-test.txt`.
   `pip install pre-commit && pre-commit install` runs them before each commit and push.
   Tests that need the encoders skip themselves when the tools aren't installed.
4. **Add a test** for a bug fix or new behavior where you can.
5. **Be careful with people's files.** Wick replaces and deletes files, so anything touching that path
   needs to keep the existing guarantees: verify before replacing, originals to the Recycle Bin, everything
   undoable.

The code conventions are checks now (`tests/test_code_rules.py`, ruff, mypy); what they can't judge is in
[AGENTS.md](AGENTS.md). Publishing a release: [docs/releasing.md](docs/releasing.md).

## License

Wick is licensed under the GNU General Public License, version 3 only ([LICENSE](LICENSE)). By
contributing you agree to [CLA.md](CLA.md).

The Wick name and icon are not covered by the code's license; see the end of the
[README](README.md#license).
