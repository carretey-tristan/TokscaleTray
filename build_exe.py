"""Build TokscaleTray.exe (PyInstaller, one file, no console) next to this script.

    python -m pip install pyinstaller
    python build_exe.py

The Rust reader (reader/target/release/tokscale-reader.exe, `cargo build --release`) is packed inside; settings.json
and the caches stay next to the .exe (data.APP_DIR), so it shares them with a run from source in this folder.
"""

import shutil
import subprocess
import sys
from pathlib import Path

from PIL import Image

import tokscale_tray

ROOT = Path(__file__).parent
READER = ROOT / "reader" / "target" / "release" / "tokscale-reader.exe"
BUILD = ROOT / "build"


def app_icon(path):
    """The Tokscale mark on a dark rounded tile, at the sizes Explorer asks for."""
    big = Image.new("RGBA", (256, 256), (0, 0, 0, 0))
    from PIL import ImageDraw
    ImageDraw.Draw(big).rounded_rectangle([8, 8, 247, 247], radius=52, fill="#1d1c19")
    mark = tokscale_tray.make_icon(size=200, light=False)
    big.alpha_composite(mark, (28, 28))
    big.save(path, sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])


def main():
    if not READER.exists():
        sys.exit(f"missing {READER}: run `cargo build --release` in reader/ first")
    BUILD.mkdir(exist_ok=True)
    icon = BUILD / "tokscale.ico"
    app_icon(icon)
    subprocess.run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onefile", "--windowed",
                    "--name", "TokscaleTray", "--icon", str(icon),
                    "--add-binary", f"{READER};.",
                    "--hidden-import", "pystray._win32",  # pystray picks its backend at run time
                    "--distpath", str(ROOT), "--workpath", str(BUILD / "work"), "--specpath", str(BUILD),
                    str(ROOT / "tokscale_tray.py")], check=True)
    shutil.rmtree(BUILD, ignore_errors=True)
    print(f"built {ROOT / 'TokscaleTray.exe'}")


if __name__ == "__main__":
    main()
