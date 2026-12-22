"""Build the optional Python zipapp for existing Python installations."""
from argparse import ArgumentParser
import hashlib
from pathlib import Path
import zipfile

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "conductor_fleet"


def build(file):
    file = Path(file).absolute()
    file.parent.mkdir(exist_ok=True, parents=True)
    names = [f for f in PACKAGE.glob("*.py") if f.is_file()]
    names += list((PACKAGE / "migrations").glob("[0-9]*.sql"))
    names += [PACKAGE / "web" / n for n in ("index.html", "app.js", "mark.svg", "menubar.png", "map.js",
                                            "views.js", "tasks.js", "style.css")]
    names.append(ROOT / "LICENSE")
    parts = {"__main__.py": (PACKAGE / "__main__.py").read_bytes()}
    for item in names:
        if item.is_symlink() or item.resolve() != item or not item.is_file():
            raise ValueError(f"Expected a regular source file at {item}")
        parts[item.relative_to(ROOT).as_posix()] = item.read_bytes()
    with file.open("xb") as target:
        target.write(b"#!/usr/bin/env python3\n")
        with zipfile.ZipFile(target, "w") as archive:
            for name, data in sorted(parts.items()):
                meta = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
                meta.create_system = 3
                meta.external_attr = 0o100644 << 16
                archive.writestr(meta, data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
    file.chmod(0o755)
    return hashlib.sha256(file.read_bytes()).hexdigest()


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    print(build(parser.parse_args().output))
