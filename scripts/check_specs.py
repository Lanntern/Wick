"""Model-check the TLA+ specs in docs/specs with TLC.

Each spec has a config per design: `*_TRUE.cfg` is what Wick does now and must hold in every state; `*_FALSE.cfg`
is what it did before and must still fail (so the model is known to catch the bug it was written for).

    python scripts/check_specs.py

Needs Java; downloads the pinned TLC jar (checksum checked) into tools/ the first time.
"""

from __future__ import annotations

import hashlib
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SPECS = ROOT / "docs" / "specs"
JAR = ROOT / "tools" / "tla2tools-1.7.4.jar"
# A fixed release: v1.8.0 is a rolling pre-release, rebuilt in place (its checksum changes).
URL = "https://github.com/tlaplus/tlaplus/releases/download/v1.7.4/tla2tools.jar"
SHA256 = "936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88"


def _jar() -> Path:
    if not JAR.exists():
        JAR.parent.mkdir(exist_ok=True)
        with urllib.request.urlopen(URL, timeout=120) as r:
            data = r.read()
        if hashlib.sha256(data).hexdigest() != SHA256:
            raise SystemExit(f"{URL}: checksum mismatch")
        JAR.write_bytes(data)
    return JAR


def main() -> int:
    java = shutil.which("java")
    if java is None:
        print("::error::Java is needed to run TLC", file=sys.stderr)
        return 1
    jar, bad = _jar(), []
    for cfg in sorted(SPECS.glob("*_*.cfg")):
        spec = SPECS / (cfg.stem.rsplit("_", 1)[0] + ".tla")
        should_hold = cfg.stem.endswith("_TRUE")
        with tempfile.TemporaryDirectory() as meta:
            out = subprocess.run([java, "-XX:+UseParallelGC", "-cp", str(jar), "tlc2.TLC", "-config", str(cfg),
                                  "-metadir", meta, "-workers", "auto", str(spec)],
                                 capture_output=True, text=True, cwd=SPECS, check=False).stdout
        held = "No error has been found" in out
        violated = "is violated" in out
        states = next((line for line in out.splitlines() if "distinct states found" in line), "")
        verdict = "holds" if held else "violated" if violated else "TLC failed"
        print(f"{cfg.name}: {verdict} ({states.strip()})")
        if (should_hold and not held) or (not should_hold and not violated):
            bad.append(cfg.name)
            print(out, file=sys.stderr)
    if bad:
        print(f"::error::Not as expected: {', '.join(bad)}", file=sys.stderr)
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
