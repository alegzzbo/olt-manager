"""Build the Linux deployment ZIP from the tracked working tree."""

import os
from pathlib import Path
import subprocess
from tempfile import NamedTemporaryFile
from zipfile import ZIP_DEFLATED, ZipFile


ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "archives" / "olt-man-deploy.zip"


def main():
    tracked = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT)
    OUTPUT.parent.mkdir(exist_ok=True)
    with NamedTemporaryFile(dir=OUTPUT.parent, delete=False) as temp:
        temporary = Path(temp.name)
    try:
        with ZipFile(temporary, "w", compression=ZIP_DEFLATED) as archive:
            for entry in tracked.split(b"\0"):
                name = os.fsdecode(entry)
                if not name or name.startswith("archives/") or name == OUTPUT.name:
                    continue
                archive.write(ROOT / name, name)
                if name == "deploy/olt-man.service.example":
                    archive.write(ROOT / name, "olt-man.service")
        temporary.replace(OUTPUT)
    finally:
        temporary.unlink(missing_ok=True)
    print(OUTPUT)


if __name__ == "__main__":
    main()
