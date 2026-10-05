"""chrome_locator: the standalone real-Chrome resolver (env override, PATH shim for arm64 Linux)."""
import os
import stat

from anti_detection import chrome_locator as cl


def test_env_override_wins(tmp_path, monkeypatch):
    exe = tmp_path / "my-chrome"
    exe.write_text("#!/bin/sh\n")
    monkeypatch.setenv("STEALTH_CHROME_PATH", str(exe))
    assert cl.real_chrome_path() == str(exe)


def test_missing_override_is_ignored(monkeypatch):
    monkeypatch.setenv("STEALTH_CHROME_PATH", "/nonexistent/chrome-binary")
    assert cl.real_chrome_path() != "/nonexistent/chrome-binary"


def test_linux_path_shim_is_found(tmp_path, monkeypatch):
    shim = tmp_path / "google-chrome"
    shim.write_text("#!/bin/sh\nexec true\n")
    shim.chmod(shim.stat().st_mode | stat.S_IXUSR)
    monkeypatch.delenv("STEALTH_CHROME_PATH", raising=False)
    monkeypatch.setattr(cl.platform, "system", lambda: "Linux")
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ.get("PATH", ""))
    assert cl.real_chrome_path() == str(shim)


def test_never_raises(monkeypatch):
    monkeypatch.setattr(cl.platform, "system", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    assert cl.real_chrome_path() is None
