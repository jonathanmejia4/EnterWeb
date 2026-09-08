"""LinuxHost — MacHost with the four macOS-only behaviours turned back off.

It subclasses MacHost rather than Host so that a future POSIX fix (locks,
process table, secure writes, flock) lands on both without being written twice;
what Linux does NOT share with macOS is exactly the list below, and each of those
is one explicit override.

Every override restores base.Host's behaviour, which is what this code already
did on Linux before the host layer existed — MacHost's macOS-only paths are all
guarded by `sys.platform != "darwin"` internally, so a Linux box fell through to
the same base behaviour. These overrides make that fall-through explicit instead
of incidental, so a Linux run under ENTERWEB_HOST=linux on any box behaves the
same way.

WHAT LINUX INHERITS FROM MacHost (all pure POSIX, unchanged):
  * SingletonLock lock state and clearing
  * the `ps -ax -o pid=,command=` no-psutil process fallback (procps accepts the
    BSD syntax)
  * fcntl.flock, os.execv, os.kill(pid, 0), the O_CREAT|0o600 secure write
  * is_chrome_process — NOTE the inherited test is case-sensitive
    (`"Chrome" in name`), while Linux Chrome/Chromium process names are
    lowercase ('chrome', 'chromium'). That is what this codebase has always
    done on Linux and ruling 1 binds the Linux path to a pure move, so it is
    preserved verbatim and recorded here as a known gap rather than silently
    changed on an OS this unit cannot test.
"""

from pathlib import Path

from .base import Host
from .macos import MacHost


class LinuxHost(MacHost):
    """Linux. Only the four genuinely macOS-only behaviours are overridden."""

    name = "linux"

    def memory_pressure(self, compressed_mb: int = 0) -> dict:
        """No /usr/bin/memory_pressure and no vm_stat on Linux — the shared
        psutil path in base.Host is the whole story (source=psutil)."""
        return Host.memory_pressure(self, compressed_mb=compressed_mb)

    async def copy_to_clipboard(self, text: str) -> None:
        """No pbcopy. xclip/xsel are not dependencies and there is no display in
        a headless run, so this is an explicit no-op like base.Host's."""
        return await Host.copy_to_clipboard(self, text)

    async def drive_file_open_dialog(self, file_path: str, wait_for_dialog_ms: int = 1200) -> dict:
        """No osascript. Driving a GTK/Qt file chooser would need xdotool, which
        is not a dependency — base.Host's refusal envelope is the honest answer."""
        return await Host.drive_file_open_dialog(self, file_path, wait_for_dialog_ms)

    def platform_data_dir(self, app_name: str) -> Path:
        """$XDG_CONFIG_HOME/<app> (fallback ~/.config/<app>) — base.Host's rule."""
        return Host.platform_data_dir(self, app_name)

    def device_scale_factor(self, screen_w: int) -> float:
        """1.0 — let the browser auto-detect. Retina's logical-pixel rule is a
        macOS display convention and does not apply here."""
        return Host.device_scale_factor(self, screen_w)

    def bundled_browsers_root(self) -> Path:
        """$XDG_CACHE_HOME/ms-playwright (fallback ~/.cache/ms-playwright) —
        base.Host's rule, which IS the Linux convention."""
        return Host.bundled_browsers_root(self)

    def _browser_candidates(self, channel: str) -> list:
        """Distro package locations; browser_executable() also falls through to
        PATH, which is where google-chrome / chromium normally are."""
        table = {
            "chrome": ["/usr/bin/google-chrome", "/usr/bin/google-chrome-stable",
                       "/opt/google/chrome/chrome"],
            "chrome-beta": ["/usr/bin/google-chrome-beta"],
            "chromium": ["/usr/bin/chromium", "/usr/bin/chromium-browser",
                         "/snap/bin/chromium"],
            "msedge": ["/usr/bin/microsoft-edge", "/opt/microsoft/msedge/msedge"],
        }
        return table.get((channel or "chrome").strip().lower(), [])
