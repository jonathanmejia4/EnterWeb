r"""hosts — resolve THE host for this box, once.

    from hosts import resolve
    _host = resolve()          # module-level, at import: resolved once per process
    _host.lock_state(profile)  # no os.name / sys.platform anywhere else

Resolution order:
  1. ENTERWEB_HOST=macos|windows|linux — an explicit override. Tests use it to
     exercise the OTHER hosts' pure-Python parts on this box; anything that
     shells out to a binary that OS does not have (pbcopy, vm_stat,
     memory_pressure, osascript) still cannot be exercised and the tests say so
     rather than pretending.
  2. os.name == "nt"        -> WindowsHost
  3. sys.platform == "darwin" -> MacHost
  4. everything else        -> LinuxHost

THIS FILE AND ITS SIBLINGS ARE THE ONLY PLACE IN web-agent/ ALLOWED TO NAME AN
OS. The closed-world gate is:

    grep -rn "os.name\|sys.platform\|platform.system" web-agent --include=*.py

which must show hits only under web-agent/hosts/ plus the tests' own `os.name`
skips. Enumerate from that command, never from memory.

Host instances are stateless and cached per host name, so `resolve()` is cheap
and `resolve("macos") is resolve("macos")`. The env var is read on every call so
a test can switch hosts; production code resolves once at import.
"""

import os
import sys

from .base import Host
from .linux import LinuxHost
from .macos import MacHost
from .windows import WindowsHost

__all__ = ["Host", "MacHost", "WindowsHost", "LinuxHost", "resolve", "native_name", "HOSTS"]

HOSTS = {
    "macos": MacHost,
    "windows": WindowsHost,
    "linux": LinuxHost,
}

_CACHE = {}


def native_name() -> str:
    """The host name this box actually is, ignoring ENTERWEB_HOST."""
    if os.name == "nt":
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    return "linux"


def resolve(name: str = None) -> Host:
    """The Host for this box (or the one named). Cached per name.

    Raises ValueError for an unknown explicit `name`; an unknown ENTERWEB_HOST
    value is ignored with a warning rather than crashing the server at import,
    because a typo in an env var must never take the MCP server down.
    """
    key = (name or "").strip().lower()
    if not key:
        env = os.environ.get("ENTERWEB_HOST", "").strip().lower()
        if env and env not in HOSTS:
            import logging
            logging.getLogger(__name__).warning(
                "hosts: ignoring ENTERWEB_HOST=%r (expected one of %s)", env, ", ".join(sorted(HOSTS)))
            env = ""
        key = env or native_name()
    if key not in HOSTS:
        raise ValueError(f"unknown host {key!r} (expected one of {', '.join(sorted(HOSTS))})")
    if key not in _CACHE:
        _CACHE[key] = HOSTS[key]()
    return _CACHE[key]
