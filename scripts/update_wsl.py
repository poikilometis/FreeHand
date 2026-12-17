"""Build Microsoft/FreeHand main with the local speed controls, then switch the WSL installation."""
from __future__ import annotations

import ctypes
import fcntl
import hashlib
from importlib.metadata import version
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile


REMOTE = "https://github.com/microsoft/FreeHand.git"
GIT = shutil.which("git.exe") or "git"
STATE = Path(__file__).resolve().parent


def run(cwd, *args, capture=False, **extra):
    # The command can be run from any project, including inside a Git hook or an activated virtualenv.
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "PYTHON", "PIP_", "VIRTUAL_ENV"))}
    env.update(PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", PIP_NO_INDEX="1", PIP_DISABLE_PIP_VERSION_CHECK="1")
    if args[0] == GIT and os.environ.get("FREEHAND_UPDATE_PROXY"):
        # Keep credentials out of the command line and any exception that prints it.
        env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.proxy",
                   GIT_CONFIG_VALUE_0=os.environ["FREEHAND_UPDATE_PROXY"])
        if GIT.endswith(".exe"):
            names = "GIT_CONFIG_COUNT/w:GIT_CONFIG_KEY_0/w:GIT_CONFIG_VALUE_0/w"
            env["WSLENV"] = ":".join(filter(None, (env.get("WSLENV"), names)))
    env.update(extra)
    result = subprocess.run(args, cwd=cwd, check=True, env=env, stdin=subprocess.DEVNULL, timeout=300,
                            stdout=subprocess.PIPE if capture else None, text=True)
    return result.stdout.strip() if capture else None


def upstream(work):
    head = run(work, GIT, "ls-remote", "--exit-code",
               REMOTE, "refs/heads/main", capture=True).split()[0]
    if not re.fullmatch("[0-9a-f]{40}", head):
        raise ValueError("Unexpected upstream revision")
    return head


def checkout(work, head):
    run(work, GIT, "clone", "-q", "--bare", "--single-branch", "--no-tags",
        "--branch", "main", REMOTE, "upstream.git")
    run(work, "git", "clone", "-q", "--local", "upstream.git", "source")
    source = work / "source"
    if run(source, "git", "rev-parse", "HEAD", capture=True) != head:
        raise ValueError("main moved during the download. Run freehand update again.")
    return source


def prepare(source, patch, suffix):
    # Full blob IDs allow Git to merge unrelated upstream edits to the same file.
    run(source, "git", "apply", "--3way", "--quiet", patch)
    init = source / "src/freehand/__init__.py"
    match = re.search(r'^__version__ = "([^"+]+)"$', init.read_text(), re.M)
    if not match:
        raise ValueError("Unknown FreeHand version format")
    original = match.group(1)
    label = original + suffix
    for name, prefix, count in (("src/freehand/__init__.py", "__version__ = ", 1),
                                ("src/freehand/runtime/agent.py", "VERSION = ", 1),
                                ("desktop/package.json", '"version": ', 1),
                                ("desktop/package-lock.json", '"version": ', 2)):
        path = source / name
        text = path.read_text()
        old = f'{prefix}"{original}"'
        if text.count(old) != count:
            raise ValueError(f"Check the upstream version in {name}")
        path.write_text(text.replace(old, f'{prefix}"{label}"'))
    return label


def build(work, source, prefix, wheels, label):
    candidate = work / "candidate"
    shutil.copytree(prefix, candidate, symlinks=True)
    python = candidate / "bin/python"
    pip = [python, "-m", "pip", "--disable-pip-version-check", "--quiet"]
    tools = work / "tools"
    run(work, *pip, "install", "--no-deps", "--no-index", "--find-links", wheels,
        "--target", tools, "setuptools>=77", "wheel", "packaging", "pytest", "pluggy", "iniconfig")
    run(source, *pip, "wheel", "--no-build-isolation", "--no-deps", "--no-index",
        "--wheel-dir", work, ".", PYTHONPATH=str(tools))
    wheel, = work.glob("freehand_ai-*.whl")
    run(work, *pip, "install", "--no-index", "--find-links", wheels, wheel)
    run(work, *pip, "check")
    # Run against the installed wheel. The repository's pytest defaults would import src/ instead.
    test_home = work / "test-home"
    test_home.mkdir()
    run(source, python, "-m", "pytest", "-q", "-o", "pythonpath=tests", "tests/test_speed.py",
        PYTHONPATH=str(tools), HOME=str(test_home), FREEHAND_HOME=str(test_home / ".freehand"))
    run(work, python, "-I", "-c", """
from pathlib import Path
import sys, freehand
from freehand import cli, ui
assert {"/fast", "/speed"} <= ui.COMMANDS.keys()
assert freehand.__version__ == sys.argv[1]
cmd = cli.update_command(Path(sys.prefix), Path(freehand.__file__))
assert cmd == [sys.executable, "-I", str(Path.home() / ".local/share/freehand-main/update.py")]
""", label)
    # The copied environment's existing entry points already name the live path. pip just rewrote this one.
    entry = candidate / "bin/freehand"
    data = entry.read_bytes()
    if not data.startswith(b"#!" + bytes(python) + b"\n"):
        raise ValueError("Unexpected freehand launcher")
    entry.write_bytes(data.replace(bytes(python), bytes(prefix / "bin/python"), 1))
    return candidate


def activate(prefix, candidate):
    # Linux RENAME_EXCHANGE keeps both paths valid even if the updater is interrupted during activation.
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.renameat2(-100, bytes(prefix), -100, bytes(candidate), 2) != 0:
        raise OSError(ctypes.get_errno(), "Cannot exchange FreeHand environments")


def update(prefix, state):
    patch = state / "local.patch"
    digest = hashlib.sha256(patch.read_bytes()).hexdigest()[:12]
    with tempfile.TemporaryDirectory(dir=prefix.parent, prefix=".freehand-update-") as tmp:
        work = Path(tmp)
        head = upstream(work)
        suffix = f"+main.{head[:12]}.fast.{digest}"
        if version("freehand-ai").endswith(suffix):
            print(f"FreeHand is current at {head[:12]} with /fast and /speed.")
            return
        print(f"Building main {head[:12]} with /fast and /speed…", flush=True)
        source = checkout(work, head)
        try:
            label = prepare(source, patch, suffix)
        except subprocess.CalledProcessError as exc:
            raise ValueError(f"Cannot apply {patch} to {head[:12]}. The current installation is unchanged.") from exc
        candidate = build(work, source, prefix, state / "wheels", label)
        activate(prefix, candidate)
        print(f"Installed FreeHand {label} with /fast and /speed.")


def main():
    prefix = Path(sys.prefix)
    if prefix != Path.home() / ".venvs/freehand" or prefix.is_symlink():
        print("Run this updater from the FreeHand WSL environment.", file=sys.stderr)
        return 1
    try:
        with (STATE / "update.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print("Another FreeHand update is running.", file=sys.stderr)
                return 1
            update(prefix, STATE)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"FreeHand update stopped. Check the proxy, local patch and build dependencies.\n{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
