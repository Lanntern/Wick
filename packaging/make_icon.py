"""Write the app icon (wick.gui.main_window.app_icon, drawn in code) as a multi-size .ico for the .exe and
the installer, or as an .icns for the Mac app (drawn on macOS's icon grid, so it's the size of the other icons in
the Dock). Usage: python packaging/make_icon.py OUT.ico | OUT.icns"""

import io
import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PIL import Image
from PySide6.QtCore import QBuffer, QIODevice
from PySide6.QtWidgets import QApplication


def main(out: str) -> int:
    app = QApplication([])  # noqa: F841 - the icon is drawn with Qt
    from wick.gui.main_window import app_icon

    if out.endswith(".icns"):
        buf = QBuffer()
        buf.open(QIODevice.WriteOnly)
        app_icon(mac_grid=True).pixmap(1024, 1024).save(buf, "PNG")
        Image.open(io.BytesIO(bytes(buf.data()))).convert("RGBA").save(out, format="ICNS")
        print(f"Wrote {out}")
        return 0
    icon = app_icon(mac_grid=False)
    sizes = (16, 20, 24, 32, 40, 48, 64, 128, 256)
    frames = []
    for size in sizes:
        buf = QBuffer()
        buf.open(QIODevice.WriteOnly)
        icon.pixmap(size, size).save(buf, "PNG")
        frames.append(Image.open(io.BytesIO(bytes(buf.data()))).convert("RGBA"))
    frames[-1].save(out, format="ICO", sizes=[(s, s) for s in sizes], append_images=frames[:-1])
    print(f"Wrote {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "Wick.ico"))
