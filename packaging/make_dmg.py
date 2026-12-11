"""The Mac download: a disk image that opens to Wick.app next to a shortcut to Applications, the usual "drag it
over" install. Compressed (UDZO) and checked by hdiutil after it's made.

Usage: python packaging/make_dmg.py dist/Wick.app Wick-macos-arm64.dmg
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

CREATE_TRIES = 4


def create(stage: Path, dmg: Path, wait: float = 5.0) -> None:
    """hdiutil now and then fails with "Resource busy" (a disk image service still holding something): try again
    a few times before giving up."""
    for attempt in range(1, CREATE_TRIES + 1):
        try:
            subprocess.run(["hdiutil", "create", "-volname", "Wick", "-srcfolder", str(stage), "-fs", "HFS+",
                            "-format", "UDZO", "-imagekey", "zlib-level=9", "-ov", str(dmg)], check=True)
            return
        except subprocess.CalledProcessError:
            if attempt == CREATE_TRIES:
                raise
            print(f"hdiutil create failed (try {attempt} of {CREATE_TRIES}); trying again", flush=True)
            time.sleep(wait * attempt)


def main(app: str, out: str) -> int:
    bundle, dmg = Path(app), Path(out)
    with tempfile.TemporaryDirectory(prefix="wick-dmg-") as tmp:
        stage = Path(tmp) / "Wick"
        stage.mkdir()
        # ditto keeps the bundle exactly as it is (links, attributes, the signature)
        subprocess.run(["ditto", str(bundle), str(stage / bundle.name)], check=True)
        os.symlink("/Applications", stage / "Applications")
        root = Path(__file__).resolve().parent.parent
        for name in ("README.md", "LICENSE", "THIRD-PARTY-NOTICES.md"):
            shutil.copy2(root / name, stage / name)
        dmg.unlink(missing_ok=True)
        create(stage, dmg)
    subprocess.run(["hdiutil", "verify", str(dmg)], check=True)
    print(f"{dmg}: {dmg.stat().st_size / 1e6:.0f} MB")
    return 0


if __name__ == "__main__":
    sys.exit(main(*(sys.argv[1:3] if len(sys.argv) > 2 else ("dist/Wick.app", "Wick-macos-arm64.dmg"))))
