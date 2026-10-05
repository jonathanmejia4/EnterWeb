"""Per-user agent memory for the EnterJobs apply agent.

Mirrors the connection-side Claude Code memory (a MEMORY.md index + one fact per file) so the agent
COMPOUNDS how THIS candidate likes applications done — preferences, corrections, recurring
instructions — instead of starting every run cold. Static profile files (config.yml / VERIFIED_FACTS
/ voice) are identity written once at onboarding; THIS is the growing memory of *how to work*.

Lives under ``profile_dir()/memory`` (Phase 9: per-user, update-safe, never bundled). The runtime
injects the index into the system prompt (so it survives context resets for free); the agent appends
via the ``remember`` MCP tool when the user states a preference or corrects it, and reads a specific
fact via ``recall_memory`` / by Read()ing the file path.

Memory file format (one fact per file, ``memory/<slug>.md``):

    ---
    name: <kebab-slug>
    description: <one-line — used for recall relevance + the index hook>
    metadata:
      type: user | feedback | project | reference
    ---
    <the fact; for feedback/project, follow with **Why:** and **How to apply:** lines>

Pure module — importable + unit-testable without the MCP runtime.
"""
import re
from pathlib import Path

try:
    from app_paths import profile_dir
except ImportError:  # imported as mcp_server.agent_memory
    from mcp_server.app_paths import profile_dir

# ---------------------------------------------------------------------------
# Credential-pattern guard (KR2 — defense-in-depth sink guard)
# Wave-1 W1k already blocks the `remember` MCP tool at the PreToolUse-hook
# layer (run_json.py).  This hardens write_memory ITSELF so a caller that
# bypasses the hook cannot store ATS credentials in agent memory.
# Pattern: any body that looks like a stored secret (password/secret/token/
# api_key/credential keyword followed by a value, or bearer-token form).
# A normal preference note ("keep cover letters under 150 words") won't match.
# ---------------------------------------------------------------------------
_CREDENTIAL_PATTERN = re.compile(
    r"""
    (?:
        # keyword=value  or  keyword: value  patterns
        (?:password|passwd|secret|token|api[_\s]?key|apikey
           |credential|auth[_\s]?key|access[_\s]?key|private[_\s]?key
           |client[_\s]?secret|bearer)
        \s*[:=]\s*\S
    )
    |
    (?:
        # bare bearer token header form
        Bearer\s+[A-Za-z0-9\-_]{8,}
    )
    """,
    re.IGNORECASE | re.VERBOSE,
)

_VALID_TYPES = ("user", "feedback", "project", "reference")
_INDEX_NAME = "MEMORY.md"
_INDEX_HEADER = "# EnterJobs Agent Memory — how this candidate likes applications done\n"


def _memory_dir() -> Path:
    d = profile_dir() / "memory"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _index_path() -> Path:
    return _memory_dir() / _INDEX_NAME


def _slugify(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (name or "").strip().lower()).strip("-")
    return s or "memory"


def _parse_frontmatter(text: str) -> "tuple[dict, str]":
    """Return ({name, description, type}, body) from a memory file's text."""
    meta = {"name": "", "description": "", "type": "feedback"}
    body = text
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n?(.*)$", text, re.S)
    if m:
        fm, body = m.group(1), m.group(2)
        for line in fm.splitlines():
            line = line.strip()
            if line.startswith("name:"):
                meta["name"] = line.split(":", 1)[1].strip()
            elif line.startswith("description:"):
                meta["description"] = line.split(":", 1)[1].strip()
            elif line.startswith("type:"):
                meta["type"] = line.split(":", 1)[1].strip()
    return meta, body.strip()


def list_memories() -> "list[dict]":
    """Every memory file (excluding the index), as {name, description, type, path, body}."""
    out = []
    d = _memory_dir()
    for p in sorted(d.glob("*.md")):
        if p.name == _INDEX_NAME:
            continue
        meta, body = _parse_frontmatter(p.read_text(encoding="utf-8"))
        out.append({"name": meta["name"] or p.stem, "description": meta["description"],
                    "type": meta["type"], "path": str(p), "body": body})
    return out


def _rebuild_index() -> str:
    """Regenerate MEMORY.md from the on-disk memory files (deterministic — no fragile line edits)."""
    mems = list_memories()
    lines = [_INDEX_HEADER,
             "\n> One fact per file. Apply these without being asked; Read a file for the full detail.\n"]
    if not mems:
        lines.append("\n_(no memories yet — use the `remember` tool to add the candidate's preferences)_\n")
    else:
        # group by type for readability
        for t in _VALID_TYPES:
            group = [m for m in mems if m["type"] == t]
            if not group:
                continue
            lines.append(f"\n## {t}\n")
            for m in group:
                hook = m["description"] or "(no description)"
                lines.append(f"- [{m['name']}]({Path(m['path']).name}) — {hook}")
            lines.append("")
    text = "\n".join(lines).rstrip() + "\n"
    _index_path().write_text(text, encoding="utf-8")
    return text


def read_index() -> str:
    """The MEMORY.md index text (rebuilt from files so it never drifts); '' if there's no memory yet.
    Does NOT create the memory dir on a pure read (dev safety — never litter the repo when empty)."""
    try:
        d = profile_dir() / "memory"
        if not d.exists():
            return ""
        if not [p for p in d.glob("*.md") if p.name != _INDEX_NAME]:
            return ""
    except Exception:
        return ""
    return _rebuild_index()


def write_memory(name: str, description: str, body: str, type: str = "feedback") -> dict:
    """Create/overwrite a memory file + refresh the index. Returns {name, slug, path, type, action}.

    Defense-in-depth sink guard (KR2): any body that matches a stored-credential
    pattern (password/secret/token/api_key/bearer-token form) is REJECTED here,
    independent of the PreToolUse-hook layer in run_json.py.  Normal preference
    notes are not affected.
    """
    # --- credential-pattern guard -------------------------------------------
    body_text = (body or "").strip()
    if _CREDENTIAL_PATTERN.search(body_text):
        return {
            "action": "refused",
            "refused": True,
            "reason": (
                "write_memory sink guard: body matches a stored-credential pattern "
                "(password/secret/token/api_key/bearer). "
                "ATS credentials must not be persisted in agent memory."
            ),
        }
    # ------------------------------------------------------------------------
    mtype = type if type in _VALID_TYPES else "feedback"
    slug = _slugify(name)
    path = _memory_dir() / f"{slug}.md"
    action = "updated" if path.exists() else "created"
    fm = (f"---\nname: {slug}\ndescription: {(description or '').strip()}\n"
          f"metadata:\n  type: {mtype}\n---\n\n{body_text}\n")
    path.write_text(fm, encoding="utf-8")
    _rebuild_index()
    return {"name": name, "slug": slug, "path": str(path), "type": mtype, "action": action}


def delete_memory(name: str) -> dict:
    """Remove a memory by name/slug + refresh the index."""
    slug = _slugify(name)
    path = _memory_dir() / f"{slug}.md"
    existed = path.exists()
    if existed:
        path.unlink()
        _rebuild_index()
    return {"slug": slug, "deleted": existed}


def recall(query: str = "") -> "list[dict]":
    """Memories (with bodies), optionally filtered by a case-insensitive substring match on
    name/description/body. Empty query → all."""
    mems = list_memories()
    if not query.strip():
        return mems
    q = query.lower()
    return [m for m in mems
            if q in m["name"].lower() or q in m["description"].lower() or q in m["body"].lower()]


if __name__ == "__main__":  # manual smoke
    import json
    print(json.dumps({"index": read_index(), "memories": list_memories()}, indent=2))
