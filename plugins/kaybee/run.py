"""Run one local trial request with the packaged K1 reader."""

import sys

PREFIX = "/opt/homebrew/Cellar/python@3.14/3.14.6/Frameworks/Python.framework/Versions/3.14"
PYTHON = PREFIX + "/bin/python3.14"
# The macOS framework launcher preserves sys.executable but replaces argv[0].
FRAMEWORK = PREFIX + "/Resources/Python.app/Contents/MacOS/Python"
LIB = PREFIX + "/lib/python3.14"
ZIP = PREFIX + "/lib/python314.zip"
REFUSAL = "Kaybee unavailable. Check the package and interpreter."


def require(condition):
    if not condition:
        raise ValueError(REFUSAL)


def load():
    trial = (sys.argv[1:] in (["--trial"], ["--trial", "create"]) or
             (len(sys.argv) == 5 and sys.argv[1] == "--trial"
              and sys.argv[2] in ("add", "observe", "correct")))
    require(sys.platform == "darwin" and sys.implementation.name == "cpython"
            and sys.version_info[:3] == (3, 14, 6) and sys.executable == PYTHON
            and sys.orig_argv == [FRAMEWORK, "-I", "-S", "-B", __file__, *sys.argv[1:]]
            and (trial or len(sys.argv) == 1 or (len(sys.argv) == 3 and sys.argv[1] == "--exhibit"
                                        and sys.argv[2] in ("create", "bulletin", "catalog",
                                                            "correction", "preview", "review")))
            and sys.flags.isolated and sys.flags.no_site and sys.flags.dont_write_bytecode
            and sys.path == [ZIP, LIB, LIB + "/lib-dynload"])

    import os
    require(os.uname().machine == "arm64" and not os.path.lexists(ZIP)
            and not any(key.startswith("DYLD_") for key in os.environ))
    import json
    from pathlib import Path
    import stat
    import unicodedata
    import sqlite3
    import _sqlite3
    from contextlib import closing
    from importlib import import_module

    require(unicodedata.unidata_version == "16.0.0" and sqlite3.sqlite_version == "3.53.4"
            and sqlite3.__file__ == LIB + "/sqlite3/__init__.py"
            and _sqlite3.__file__ == LIB + "/lib-dynload/_sqlite3.cpython-314-darwin.so")
    script = Path(__file__)
    require(script.resolve(strict=True) == script and script.name == "run.py")
    root = script.parent
    for path in (script, root / "plugin.json"):
        info = path.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
    manifest = json.loads((root / "plugin.json").read_bytes())
    require(manifest["name"] == "kaybee" and manifest["version"] == "0.2.0"
            and manifest["$schema"] == "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json")

    # Check exact directory contents before allowing import machinery to see
    # core. Python can load existing bytecode even with -B.
    core = root / "core"
    package = core / "kaybee"
    local = package / "local"
    modules = {}
    for directory, names in (
        (core, ("kaybee",)),
        (package, ("__init__.py", "validation.py", "evidence.py", "local")),
        (local, ("__init__.py", "format.py", "query.py", "store.py", "policy.py",
                 "gate.py", "command.py", "check.py")),
    ):
        require(stat.S_ISDIR(directory.lstat().st_mode) and set(os.listdir(directory)) == set(names))
        for name in names:
            if name.endswith(".py"):
                path = directory / name
                info = path.lstat()
                require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
                origin = directory if name == "__init__.py" else path.with_suffix("")
                modules[".".join(origin.relative_to(core).parts)] = path

    require(not any(name == "kaybee" or name.startswith("kaybee.") for name in sys.modules))
    sys.path.insert(0, str(core))
    for name, path in modules.items():
        module = import_module(name)
        require(module.__file__ == module.__spec__.origin == str(path))
        if path.name == "__init__.py":
            require(list(module.__path__) == [str(path.parent)])
    require(sys.path == [str(core), ZIP, LIB, LIB + "/lib-dynload"])
    from kaybee.local import store, command
    with closing(sqlite3.connect(":memory:")) as db:
        require(db.execute("SELECT sqlite_source_id()").fetchone() == (store.SQLITE_SOURCE,))
    return command.main


if __name__ == "__main__":
    try:
        main = load()
    except Exception:
        print(REFUSAL, file=sys.stderr)
        sys.exit(2)
    sys.exit(main())
