"""The local WSL build must never update to a stock wheel or change a working install on conflict."""
import hashlib
import importlib.util
from pathlib import Path
import subprocess
import sys

import pytest

from freehand import cli


@pytest.fixture
def updater():
    path = Path(__file__).resolve().parents[1] / "scripts/update_wsl.py"
    spec = importlib.util.spec_from_file_location("update_wsl", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_local_update_stays_managed_even_if_its_script_is_missing(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(cli, "__version__", "0.1.5+main.f0e2395.fast.d6d9dff")
    cmd = cli.update_command(tmp_path, tmp_path / "site-packages/freehand/__init__.py")
    assert cmd == [sys.executable, "-I", str(tmp_path / ".local/share/freehand-main/update.py")]
    assert cli.update_command(tmp_path, tmp_path / "src/freehand/__init__.py") is None


def test_current_install_does_not_rebuild(tmp_path, updater, monkeypatch):
    patch = tmp_path / "local.patch"
    patch.write_bytes(b"local")
    digest = hashlib.sha256(patch.read_bytes()).hexdigest()[:12]
    monkeypatch.setattr(updater, "upstream", lambda work: "a" * 40)
    monkeypatch.setattr(updater, "version", lambda name: "0.1.5+main.aaaaaaaaaaaa.fast." + digest)
    monkeypatch.setattr(updater, "checkout", lambda *args: pytest.fail("No clone needed"))
    updater.update(tmp_path / "env", tmp_path)


@pytest.mark.parametrize("conflict", [True, False])
def test_apply_local_changes_to_a_new_main(tmp_path, updater, conflict):
    source = tmp_path / "src"
    source.mkdir()

    def git(*args):
        return subprocess.check_output(["git", "-c", "user.name=Test", "-c", "user.email=test@localhost", *args],
                                       cwd=source)

    git("init", "-q")
    for name, text in (("src/freehand/__init__.py", '__version__ = "0.1.6"'),
                       ("src/freehand/runtime/agent.py", 'VERSION = "0.1.6"'),
                       ("desktop/package.json", '"version": "0.1.6"'),
                       ("desktop/package-lock.json", '"version": "0.1.6"\n"version": "0.1.6"')):
        path = source / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(text + "\n")
    ui = source / "ui.py"
    base = "commands\n" + "unchanged\n" * 6 + "original\n"
    ui.write_text(base)
    git("add", ".")
    git("commit", "-qm", "base")
    ui.write_text(base.replace("commands", "/fast /speed"))
    patch = tmp_path / "local.patch"
    patch.write_bytes(git("diff", "--full-index"))
    ui.write_text(base.replace("commands" if conflict else "original", "upstream"))
    git("commit", "-qam", "next main")
    if conflict:
        with pytest.raises(subprocess.CalledProcessError):
            updater.prepare(source, patch, "+main.abc.fast.def")
    else:
        assert updater.prepare(source, patch, "+main.abc.fast.def") == "0.1.6+main.abc.fast.def"
        assert "/fast /speed" in ui.read_text() and "upstream" in ui.read_text()


@pytest.mark.skipif(sys.platform != "linux", reason="WSL uses Linux directory exchange")
@pytest.mark.parametrize("fail", ["prepare", "build", None])
def test_only_a_verified_candidate_replaces_the_install(tmp_path, updater, monkeypatch, fail):
    live = tmp_path / "live"
    live.mkdir()
    (live / "version").write_text("old")
    (tmp_path / "local.patch").write_bytes(b"patch")

    def prepare(*args):
        if fail == "prepare":
            raise ValueError("conflict")
        return "next"

    def build(work, source, prefix, wheels, label):
        candidate = work / "new"
        candidate.mkdir()
        (candidate / "version").write_text(label)
        if fail == "build":
            raise ValueError("test failure")
        return candidate

    for key, value in dict(upstream=lambda work: "a" * 40, version=lambda name: "old",
                           checkout=lambda work, head: work, prepare=prepare, build=build).items():
        monkeypatch.setattr(updater, key, value)
    if fail:
        with pytest.raises(ValueError):
            updater.update(live, tmp_path)
    else:
        updater.update(live, tmp_path)
    assert (live / "version").read_text() == ("old" if fail else "next")
    assert not list(tmp_path.glob(".freehand-update-*"))


def test_windows_git_receives_proxy_through_wslenv(tmp_path, updater, monkeypatch):
    monkeypatch.setenv("FREEHAND_UPDATE_PROXY", "http://proxy.example")
    monkeypatch.setenv("WSLENV", "EXISTING/w")
    monkeypatch.setattr(updater, "GIT", "git.exe")

    def capture(command, *, env, **kwargs):
        assert command == ("git.exe", "ls-remote")
        assert env["GIT_CONFIG_KEY_0"] == "http.proxy" and env["GIT_CONFIG_VALUE_0"] == "http://proxy.example"
        assert set(env["WSLENV"].split(":")) == {
            "EXISTING/w", "GIT_CONFIG_COUNT/w", "GIT_CONFIG_KEY_0/w", "GIT_CONFIG_VALUE_0/w"}

    monkeypatch.setattr(subprocess, "run", capture)
    updater.run(tmp_path, "git.exe", "ls-remote")
