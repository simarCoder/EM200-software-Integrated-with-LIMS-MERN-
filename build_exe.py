"""Build Windows .exe for Erba EM200 LIMS Bridge using PyInstaller."""

from pathlib import Path
import PyInstaller.__main__

BASE_DIR = Path(__file__).resolve().parent
SPEC_FILE = BASE_DIR / "EM200_LIMS_Bridge.spec"

if __name__ == "__main__":
    print("Building EM200_LIMS_Bridge.exe...")
    PyInstaller.__main__.run([
        str(SPEC_FILE),
        "--clean",
        "--noconfirm",
    ])
    print(f"Build complete! Check: {BASE_DIR / 'dist' / 'EM200_LIMS_Bridge' / 'EM200_LIMS_Bridge.exe'}")
