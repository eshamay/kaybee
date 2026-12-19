"""Build a reproducible trial ZIP from the same allowlist as the local marketplace."""

from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import stat
import sys
from zipfile import ZipFile, ZipInfo

if __package__:
    from . import build_plugin
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import build_plugin


ARCHIVE = f"kaybee-trial-{build_plugin.VERSION}.zip"
EXTRAS = {
    "QUICKSTART.md": "docs/trial/QUICKSTART.md",
    "RELEASE.md": "docs/release.md",
    "FEEDBACK.md": "docs/trial/FEEDBACK.md",
    "samples/ridge.md": "docs/trial/samples/ridge.md",
    "samples/shuttle.txt": "docs/trial/samples/shuttle.txt",
    "samples/shuttle-update.txt": "docs/trial/samples/shuttle-update.txt",
}


def files():
    package = build_plugin.contents()
    package[build_plugin.CATALOG] = build_plugin.catalog()
    return {
        **{"marketplace/" + name: data for name, data in package.items()},
        **{name: build_plugin.source(source) for name, source in EXTRAS.items()},
    }


def archive(entries):
    # Keep the package tiny and reproducible without depending on a compressor.
    # Include explicit directory permissions for unzip, including hidden paths.
    directories = {str(parent) + "/" for name in entries
                   for parent in Path(name).parents if parent != Path(".")}
    output = BytesIO()
    with ZipFile(output, "w") as bundle:
        for name in sorted(directories | entries.keys()):
            info = ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            if name in directories:
                info.external_attr = ((stat.S_IFDIR | 0o700) << 16) | 0x10
                bundle.writestr(info, b"")
            else:
                info.external_attr = (stat.S_IFREG | 0o600) << 16
                bundle.writestr(info, entries[name])
    with ZipFile(output) as bundle:
        build_plugin.require(sorted(directories | entries.keys()) == bundle.namelist())
        for name, data in entries.items():
            build_plugin.require(bundle.read(name) == data)
    return output.getvalue()


def build(output):
    """Create exactly one new delivery directory. Never replace a candidate."""
    target = Path(output)
    root = build_plugin.ROOT
    build_plugin.require(target.is_absolute() and target == target.resolve()
                         and target.name and not root.is_relative_to(target))
    if target.is_relative_to(root):
        build_plugin.require(target.parent == root / "dist"
                             and target.name.startswith("kaybee-trial-"))
    parent = target.parent.stat()
    build_plugin.require(parent.st_uid == os.getuid() and stat.S_IMODE(parent.st_mode) == 0o700)
    entries = files()
    data = archive(entries)
    digest = sha256(data).hexdigest()
    target.mkdir(mode=0o700)
    build_plugin.write(target, ARCHIVE, data)
    build_plugin.write(target, ARCHIVE + ".sha256", f"{digest}  {ARCHIVE}\n".encode())
    build_plugin.write(target, "QUICKSTART.md", entries["QUICKSTART.md"])
    build_plugin.require((target / ARCHIVE).read_bytes() == data)
    return {"archive": ARCHIVE, "sha256": digest, "bytes": len(data), "files": len(entries)}


if __name__ == "__main__":
    try:
        build_plugin.require(len(sys.argv) == 2)
        print(json.dumps(build(sys.argv[1]), sort_keys=True))
    except (OSError, ValueError, RuntimeError) as exc:
        sys.exit(f"Cannot build trial. Keep any partial output separate. {exc}")
