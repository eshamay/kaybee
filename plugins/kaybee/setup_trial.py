"""Create a disposable local Codex profile or operate one prepared selection."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib

PYTHON = "/opt/homebrew/Cellar/python@3.14/3.14.6/Frameworks/Python.framework/Versions/3.14/bin/python3.14"
PLUGIN = "kaybee@kaybee-local"
VERSION = "0.2.0"
SCRIPT = Path(__file__).resolve()


def require(ok, text):
    if not ok:
        raise ValueError(text)


def cli(profile, *args):
    """Use only the trial profile for CLI state, including prerequisite checks."""
    cmd = shutil.which("codex")
    require(cmd, "Install Codex CLI 0.178.0 first.")
    env = dict(HOME=str(profile.parent), CODEX_HOME=str(profile),
               PATH=os.environ.get("PATH", os.defpath))
    result = subprocess.run([cmd, "--no-daemon", *args], cwd=profile.parent, env=env,
                            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=90)
    require(result.returncode == 0, "Codex failed at " + " ".join(args[:2]) +
            ". Check the CLI, local policy and trial profile.")
    return result.stdout.strip()


def check():
    require(Path(PYTHON).is_file(), "The pinned Homebrew Python 3.14.6 is missing.")
    probe = subprocess.run([PYTHON, "-I", "-S", "-B", str(SCRIPT.with_name("run.py"))],
                           input=b'{"version":1,"op":"status"}', capture_output=True,
                           timeout=15, env={"HOME": "/dev/null"})
    require(probe.returncode == 1 and not probe.stderr and
            json.loads(probe.stdout)["ok"] is False,
            "Check the packaged runner, Apple silicon, Python 3.14.6 and SQLite 3.53.4.")
    with tempfile.TemporaryDirectory(prefix="kaybee-check-") as tmp:
        profile = Path(tmp).resolve() / "codex"
        profile.mkdir(mode=0o700)
        require(cli(profile, "--version") == "codex-cli 0.178.0",
                "Requires Codex CLI 0.178.0.")
    print("Prerequisites match the trial runtime.")


def paths(data):
    if isinstance(data, dict):
        for key, value in data.items():
            if key == "installedPath" and isinstance(value, str):
                yield Path(value)
            else:
                yield from paths(value)
    elif isinstance(data, list):
        for value in data:
            yield from paths(value)


def installed(profile):
    root = profile / "plugins" / "cache" / "kaybee-local" / "kaybee"
    target = root / VERSION
    require(list(root.iterdir()) == [target] and target.resolve() == target
            and (target / "caller.py").is_file(), "Missing or ambiguous installed version.")
    return target


def configure(profile, caller, home):
    config = profile / "config.toml"
    cfg = tomllib.loads(config.read_text())
    require(cfg["plugins"][PLUGIN]["enabled"] is True and
            "kaybee" not in cfg.get("mcp_servers", {}), "Unexpected plugin configuration.")
    args = ["-I", "-S", "-B", str(caller), str(home), "serve"]
    with config.open("a") as sink:
        sink.write('\n[mcp_servers.kaybee]\nenabled = true\n')
        sink.write("command = " + json.dumps(PYTHON) + "\n")
        sink.write("args = " + json.dumps(args, ensure_ascii=False) + "\n")
    require(tomllib.loads(config.read_text())["mcp_servers"]["kaybee"]["args"] == args,
            "Caller registration failed.")


def setup(path):
    require(path.is_absolute() and path.resolve() == path and
            path.is_relative_to("/private/tmp") and not path.exists(),
            "Choose a new physical directory under /private/tmp.")
    root = SCRIPT.parents[2]
    require((root / ".agents/plugins/marketplace.json").is_file(),
            "Run setup from the extracted marketplace.")
    path.mkdir(mode=0o700)
    profile, home = path / "codex", path / "reports"
    profile.mkdir(mode=0o700)
    home.mkdir(mode=0o700)
    cli(profile, "plugin", "marketplace", "add", str(root), "--json")
    response = json.loads(cli(profile, "plugin", "add", PLUGIN, "--json"))
    target = installed(profile)
    require(list(paths(response)) == [target], "Unexpected plugin location.")
    configure(profile, target / "caller.py", home)
    shutil.copyfile(target / "setup_trial.py", profile / "kaybee.py")
    print("Trial installed. Set CODEX_HOME for this terminal to", profile)
    print('Next run python3 "$CODEX_HOME/kaybee.py" exhibit create or trial create.')


def disable(profile, home):
    # A running worker also checks this marker before accepting a new request.
    (home / "disabled").touch(mode=0o600)
    config = profile / "config.toml"
    contents = config.read_text()
    for table in ('plugins."kaybee@kaybee-local"', 'mcp_servers.kaybee'):
        heading = re.escape(f"[{table}]")
        contents = re.sub(r"(?m)(^" + heading + r"[ \t]*\n(?:^[^\[\n]*\n)*?^enabled\s*=\s*)true\b",
                          r"\g<1>false", contents)
    parsed = tomllib.loads(contents)
    require(parsed["plugins"][PLUGIN]["enabled"] is False and
            parsed["mcp_servers"]["kaybee"]["enabled"] is False,
            "Requests stopped. Check the disposable profile configuration.")
    config.write_text(contents)
    print("Requests disabled. Keep the trial reports directory.")


def main(argv):
    os.umask(0o077)
    require(bool(argv), "Specify --check or a fresh /private/tmp directory.")
    if SCRIPT.name == "setup_trial.py":
        require(len(argv) == 1, "Expected one fresh directory or --check.")
        check()
        if argv != ["--check"]:
            setup(Path(argv[0]))
        return
    profile = SCRIPT.parent
    home = profile.parent / "reports"
    require(profile.name == "codex" and profile.is_relative_to("/private/tmp") and home.is_dir(),
            "Use the trial profile launcher.")
    if argv in (["disable"], ["remove"]):
        disable(profile, home)
        if argv == ["remove"]:
            cli(profile, "plugin", "remove", PLUGIN)
            print("Plugin removed. The trial profile and marketplace registration remain.")
        return
    target = installed(profile)
    result = subprocess.run([PYTHON, "-I", "-S", "-B", str(target / "caller.py"),
                             str(home), *argv], stdin=subprocess.DEVNULL)
    sys.exit(result.returncode)


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (ValueError, OSError, KeyError, subprocess.SubprocessError) as exc:
        sys.exit(f"Trial stopped. {exc}")
