"""Stage a local marketplace in an unused directory. Never install or replace."""

from hashlib import sha256
import json
import os
from pathlib import Path
import stat
import sys


ROOT = Path(__file__).resolve().parents[1]
PLUGIN = "plugins/kaybee"
VERSION = "0.4.0"
SKILLS = ("kaybee-create", "kaybee-add-source", "kaybee-ask", "kaybee-draft")
SOURCES = sorted([
    f"{PLUGIN}/plugin.json", f"{PLUGIN}/adapter.py", f"{PLUGIN}/channel.py",
    *(f"{PLUGIN}/skills/{name}/SKILL.md" for name in SKILLS),
])
CATALOG = ".agents/plugins/marketplace.json"
MARKETPLACE = {
    "name": "kaybee-gateway",
    "interface": {"displayName": "Kaybee Gateway"},
    "plugins": [{
        "name": "kaybee", "source": {"source": "local", "path": "./plugins/kaybee"},
        "category": "Productivity",
        "policy": {"installation": "AVAILABLE", "authentication": "ON_INSTALL"},
    }],
}


def require(condition):
    if not condition:
        raise ValueError("Unexpected package inputs, destination or inventory")


def read(path):
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
        require(info == os.fstat(file.fileno()))
        data = file.read(info.st_size + 1)
        after = os.fstat(file.fileno())
    require(os.path.samestat(info, path.lstat()) and len(data) == info.st_size
            and info.st_mtime_ns == after.st_mtime_ns and info.st_ctime_ns == after.st_ctime_ns)
    require(data and b"\x00" not in data)
    data.decode("utf-8")
    return data


def source(name):
    path = ROOT
    for part in Path(name).parts:
        require(part in os.listdir(path))
        path /= part
        require(not path.is_symlink())
    return read(path)


def unique_fields(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs))
    return result


def contents():
    require(source("tools/plugin-files.txt") == ("\n".join(SOURCES) + "\n").encode())
    package = ROOT / PLUGIN
    require(set(os.listdir(package)) == {"adapter.py", "channel.py", "plugin.json", "skills"})
    require(set(os.listdir(package / "skills")) == set(SKILLS))
    for name in SKILLS:
        require(os.listdir(package / "skills" / name) == ["SKILL.md"])
    files = {name: source(name) for name in SOURCES}
    manifest = json.loads(files[f"{PLUGIN}/plugin.json"], object_pairs_hook=unique_fields)
    require(type(manifest) is dict and set(manifest) == {
        "$schema", "name", "description", "version", "extensions"
    })
    require(manifest["$schema"] == "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"
            and manifest["name"] == "kaybee" and manifest["version"] == VERSION
            and type(manifest["description"]) is str and manifest["description"].strip()
            and manifest["extensions"] == {"com.openai": {"interface": {"displayName": "Kaybee Gateway"}}})
    for skill in SKILLS:
        body = files[f"{PLUGIN}/skills/{skill}/SKILL.md"]
        require(body.startswith(f"---\nname: {skill}\ndescription: ".encode()))
        require(b"channel.request" in body and b"single-use" in body and b"No shell" in body)
    return files


def destination(output):
    path = Path(output)
    require(path.is_absolute() and path.resolve() == path and path != ROOT
            and not path.is_relative_to(ROOT) and not ROOT.is_relative_to(path))
    require(not any(ancestor.samefile(ROOT) for ancestor in path.parents))
    parent = path.parent.stat()
    require(parent.st_uid == os.getuid() and stat.S_IMODE(parent.st_mode) == 0o700)
    return path


def inventory(root, files):
    """Compare exact names, types, modes and bytes before returning the digest."""
    directories = {str(d) for name in files for d in Path(name).parents}
    children = {d: set() for d in directories}
    for name in (directories | set(files)) - {"."}:
        path = Path(name)
        children[str(path.parent)].add(path.name)
    result = {}
    for name in sorted(directories | set(files)):
        path = root / name
        info = path.lstat()
        mode = stat.S_IMODE(info.st_mode)
        require(info.st_uid == os.getuid())
        if name in directories:
            require(stat.S_ISDIR(info.st_mode) and mode == 0o700)
            require(set(os.listdir(path)) == children[name])
            result[name] = [mode, 0, None]
        else:
            require(mode == 0o600 and read(path) == files[name])
            result[name] = [mode, info.st_size, sha256(files[name]).hexdigest()]
    encoded = json.dumps(result, sort_keys=True, separators=(",", ":")).encode()
    return {"inventory": result, "sha256": sha256(encoded).hexdigest()}


def catalog():
    return (json.dumps(MARKETPLACE, indent=2, sort_keys=True) + "\n").encode()


def verify(output):
    root = destination(output)
    require(root.name in os.listdir(root.parent))
    return inventory(root, {**contents(), CATALOG: catalog()})


def write(root, name, data):
    path = root
    for part in Path(name).parts[:-1]:
        path /= part
        path.mkdir(mode=0o700, exist_ok=True)
        require(stat.S_ISDIR(path.lstat().st_mode))
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    with os.fdopen(os.open(root / name, flags, 0o600), "wb") as file:
        file.write(data)


def build(output):
    root = destination(output)
    files = contents()
    root.mkdir(mode=0o700)
    for name, data in files.items():
        write(root, name, data)
    inventory(root, files)
    write(root, CATALOG, catalog())
    return verify(root)


if __name__ == "__main__":
    try:
        require(len(sys.argv) == 2)
        print(json.dumps(build(sys.argv[1]), sort_keys=True, separators=(",", ":")))
    except (OSError, ValueError, RuntimeError):
        sys.exit("Staging refused. Keep any partial output separate and unused.")
