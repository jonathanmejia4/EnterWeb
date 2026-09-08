#!/usr/bin/env python3
"""`doctor` — read the preflight instruments and print what this box will do.

    python web-agent/mcp_server/doctor.py        # from the project root
    python -m mcp_server.doctor                  # from web-agent/
    python web-agent/mcp_server/doctor.py --json # the same answers as JSON

Exit code 0 when nothing is red, 1 when anything is — so it works as a gate in a
shell script or an installer, exactly like `python -m cadmcp doctor`.

It prints three blocks:

  1. the eleven instruments (state, reason, observed, remedy) from
     `mcp_server/preflight.py` — the same objects the launch-path refusal reads,
     so what the doctor says and what a tool refuses with can never drift;
  2. the engine x channel MATRIX from `engines.matrix()` — every row, viable or
     not, with the install hint for the ones that are not;
  3. the resolved HOST from `hosts.resolve().describe()`.

IT LAUNCHES NOTHING AND CREATES NOTHING.  The path pinning comes from
`_pins.apply_pins(create=False)`: the doctor diagnoses the same pinned state the
server would use, but a diagnostic that created `<web-agent>/.session_cache/`
would silently change its own `state_dir` verdict between run 1 and run 2 (an
existing cache dir flips `app_paths.data_dir()` away from the machine-wide
app-data dir).  So it reports `state_dir_unpinned` instead of quietly fixing it.
"""

import json
import os
import sys
import textwrap

_WEB_AGENT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _WEB_AGENT_DIR not in sys.path:
    sys.path.insert(0, _WEB_AGENT_DIR)

import engines as _engines            # noqa: E402
import hosts as _hosts                # noqa: E402

try:                                   # imported as mcp_server.doctor
    from . import _pins
    from . import preflight
except ImportError:                    # run as a script
    import _pins                       # type: ignore[no-redef]
    import preflight                   # type: ignore[no-redef]

_WIDTH = 96


def _emit(stream, text=""):
    stream.write(text + "\n")


def _wrap(label, text, indent=4, width=_WIDTH):
    """`label: text`, wrapped and hanging-indented — never truncated."""
    body = f"{label}: {text}"
    return textwrap.wrap(body, width=width,
                         initial_indent=" " * indent,
                         subsequent_indent=" " * (indent + 2)) or [" " * indent + body]


def render(results, matrix_rows, host_info, stream) -> None:
    """Print the three blocks. Pure formatting — it senses nothing itself."""
    _emit(stream, "=" * _WIDTH)
    _emit(stream, "PREFLIGHT")
    _emit(stream, "=" * _WIDTH)
    _emit(stream, f"  {'STATE':<7} {'INSTRUMENT':<24} REASON")
    for result in results:
        _emit(stream, f"  {result['state']:<7} {result['instrument']:<24} "
                      f"{result['reason'] or '-'}")
        for line in _wrap("observed", result["observed"], indent=6):
            _emit(stream, line)
        if result["remedy"]:
            for line in _wrap("fix", result["remedy"], indent=6):
                _emit(stream, line)
    _emit(stream)

    _emit(stream, "=" * _WIDTH)
    _emit(stream, "ENGINE MATRIX  (engines.matrix() -- every engine x channel row)")
    _emit(stream, "=" * _WIDTH)
    _emit(stream, f"  {'ENGINE':<12} {'CHANNEL':<10} {'VIABLE':<7} {'REASON':<26} EXECUTABLE / HINT")
    for row in matrix_rows:
        detail = row["executable"] or ("" if row["viable"] else row["install_hint"])
        _emit(stream, f"  {row['engine']:<12} {row['channel']:<10} "
                      f"{('yes' if row['viable'] else 'no'):<7} {row['reason'] or '-':<26} "
                      f"{detail}")
    _emit(stream)

    _emit(stream, "=" * _WIDTH)
    _emit(stream, "HOST  (hosts.resolve().describe() -- the one place an OS is named)")
    _emit(stream, "=" * _WIDTH)
    for key in sorted(host_info):
        _emit(stream, f"  {key:<22} {host_info[key]}")
    _emit(stream)


def main(argv=None, results=None, stream=None) -> int:
    """Run (or accept injected) instruments, print, and return the exit code.

    `results` is the injection seam the tests use: passing a list of instrument
    results — including a forced red — exercises the printing and the exit code
    without an environment hook that fakes a failure in production.
    """
    argv = list(sys.argv[1:] if argv is None else argv)
    stream = stream if stream is not None else sys.stdout
    try:                       # a cp1252 console must not crash on an em dash
        stream.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass

    _pins.apply_pins(create=False)

    if results is None:
        results = preflight.run_all(fresh=True)
    host = _hosts.resolve()
    matrix_rows = _engines.matrix(host)
    host_info = host.describe()
    red = [r for r in results if r["state"] == "red"]

    if "--json" in argv:
        json.dump({"preflight": results, "matrix": matrix_rows, "host": host_info,
                   "summary": preflight.summary(results), "exit_code": 1 if red else 0},
                  stream, indent=2, default=str)
        _emit(stream)
        return 1 if red else 0

    render(results, matrix_rows, host_info, stream)
    _emit(stream, preflight.summary(results))
    if red:
        envelope = preflight.refusal_for(results)
        if envelope:
            _emit(stream, f"REFUSING: a browser launch would return the refusal envelope "
                          f"{{refused: True, instrument: {envelope['instrument']!r}, "
                          f"reason: {envelope['reason']!r}}}")
        else:
            _emit(stream, "RED instruments are present, but none of them refuses a launch "
                          f"(the refusal set is {', '.join(preflight.REFUSAL_INSTRUMENTS)})")
    return 1 if red else 0


if __name__ == "__main__":
    raise SystemExit(main())
