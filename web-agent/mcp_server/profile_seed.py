"""First-run profile seeding (Phase 9 — per-user profile routing).

A packaged install ships the CODE (and the generic ``*.example.*`` templates) in a read-only
bundle, while the user's editable profile lives in a writable per-OS app-data dir resolved by
``app_paths.profile_dir()``. On the very first launch that dir is empty — so ``setup-profile`` /
``setup-from-resume`` would have nothing to fill and the apply skills nothing to read.

``seed_profile_if_empty()`` copies the bundled ``*.example.*`` templates into the profile dir
under their REAL names (``config.example.yml`` → ``config.yml`` …) and creates the empty
``voice/`` + ``portfolio/`` + output dirs, giving the wizard a writable base to fill in.

Safety:
  • NO-OP in dev/owner runs — when ``profile_dir()`` resolves to the bundle itself (the repo
    job-search/ dir, because ``config.yml`` already lives there), nothing is copied or touched.
  • NO-OP once seeded — if the profile dir already has a ``.seed_complete`` sentinel, it's left alone.
  • Per-file ``if not exists`` copy — an existing file is never overwritten (idempotent).
  • Interrupted runs complete — a partial dir (e.g. only ``config.yml`` written) will have its
    missing files seeded on the next call, because the sentinel is written LAST.

Pure module — importable + unit-testable without the MCP runtime.
"""
import shutil
import sys
from pathlib import Path

def _bundle_root() -> Path:
    """Where the bundled ``*.example.*`` templates live. In a frozen PyInstaller build the spec
    lands them under ``sys._MEIPASS`` (at the layout in ``_TEMPLATES``); in dev/source it's the
    repo ``job-search/`` dir (this file's grandparent)."""
    meipass = getattr(sys, "_MEIPASS", None)
    return Path(meipass) if meipass else Path(__file__).resolve().parents[1]


_BUNDLE = _bundle_root()  # source of the *.example.* templates

try:
    from app_paths import profile_dir
except ImportError:  # imported as mcp_server.profile_seed
    from mcp_server.app_paths import profile_dir

# Bundled template (relative to _BUNDLE) → real per-user filename (".example" stripped).
_TEMPLATES = (
    "config.example.yml",
    "preferences.example.yml",
    "profile_answers.example.yml",
    "geo_allowlist.example.yml",
    "role_preferences.example.yml",
    "resume-builder/personas.example.yml",
    "resume-builder/profile_data.example.yml",
    "voice/voiceprint.example.md",
)

# Empty dirs the wizard + apply flow expect to write into ("memory" = the per-user agent memory the
# `remember` tool writes; the index file is created lazily by agent_memory on first read/write).
_EMPTY_DIRS = ("voice", "portfolio", "cover-letters", "resume-builder/output", "memory")


def seed_profile_if_empty() -> dict:
    """Seed the per-user profile dir from bundled templates on first launch. Returns a small
    status dict {seeded: bool, ...}. Idempotent + dev-safe (see module docstring)."""
    target = profile_dir()
    try:
        same = target.resolve() == _BUNDLE.resolve()
    except Exception:
        same = False
    if same:
        return {"seeded": False, "reason": "profile_dir is the bundle (dev/owner) — nothing to seed"}
    if (target / ".seed_complete").exists():
        return {"seeded": False, "reason": "already seeded", "target": str(target)}

    target.mkdir(parents=True, exist_ok=True)
    copied = []
    for rel in _TEMPLATES:
        src = _BUNDLE / rel
        if not src.exists():
            continue
        dst = target / rel.replace(".example", "")
        dst.parent.mkdir(parents=True, exist_ok=True)
        if not dst.exists():
            shutil.copy2(src, dst)
            copied.append(str(dst.relative_to(target)))
    for d in _EMPTY_DIRS:
        (target / d).mkdir(parents=True, exist_ok=True)

    # Seed the cross-user DEFAULT agent-memory pack (generic, de-personalized application lessons) so a
    # new user's agent starts from a learned baseline instead of cold. Copied (not read-only) so the
    # user can edit/override; per-file "if not exists" keeps it idempotent.
    mem_defaults = _BUNDLE / "memory_defaults"
    seeded_memories = []
    if mem_defaults.is_dir():
        mem_dir = target / "memory"
        mem_dir.mkdir(parents=True, exist_ok=True)
        for src in sorted(mem_defaults.glob("*.md")):
            dst = mem_dir / src.name
            if not dst.exists():
                shutil.copy2(src, dst)
                seeded_memories.append(src.name)

    (target / ".seed_complete").touch()

    return {"seeded": True, "target": str(target), "copied": copied,
            "default_memories": seeded_memories}


if __name__ == "__main__":  # manual: python3.11 profile_seed.py
    import json
    print(json.dumps(seed_profile_if_empty(), indent=2))
