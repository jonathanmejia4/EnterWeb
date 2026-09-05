"""Real-outcome correlation report (Phase 5).

The strongest validation of the coverage score isn't a synthetic oracle — it's
whether higher coverage actually correlates with better outcomes. This reads the
applications table (coverage_ratio + status) from jobsearch.db and reports mean
coverage by outcome bucket, plus a rank correlation when there's enough signal.

It is a SANITY SIGNAL, not a CI gate — the sample is small and noisy, and
coverage only populates as /go records it going forward.

Run from job-search/:
    python3.11 -m applicator.ats_outcome_report
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Outcome buckets (status string → polarity).
_POSITIVE = {"interviewing", "interview", "offer", "replied", "phone_screen", "onsite"}
_NEGATIVE = {"rejected", "declined", "closed", "ghosted"}
_PENDING = {"applied", "queued", "submitted"}


def _bucket(status: str) -> str:
    s = (status or "").strip().lower()
    if s in _POSITIVE:
        return "positive"
    if s in _NEGATIVE:
        return "negative"
    return "pending"


def main() -> int:
    try:
        from db import store
        conn = store.get_db()
    except Exception as exc:  # noqa: BLE001
        print(f"Could not open jobsearch.db: {exc}")
        return 1

    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT coverage_ratio, required_coverage, title_match, status, "
            "strength_score, visual_score, resume_layout FROM applications "
            "WHERE coverage_ratio IS NOT NULL"
        )]
    except Exception as exc:  # noqa: BLE001
        print(f"applications table missing coverage columns ({exc}). "
              "Run any DB op once to apply the migration.")
        return 1

    if len(rows) < 5:
        print(f"Insufficient data: only {len(rows)} application(s) have coverage "
              "recorded. Coverage populates as /go records it — re-run after more "
              "applications carry coverage_ratio.")
        return 0

    buckets: dict = {"positive": [], "negative": [], "pending": []}
    for r in rows:
        buckets[_bucket(r["status"])].append(r["coverage_ratio"])

    print("=" * 56)
    print("ATS COVERAGE → OUTCOME (sanity signal, not a gate)")
    print("=" * 56)
    print(f"  applications with coverage: {len(rows)}")
    for name in ("positive", "negative", "pending"):
        vals = buckets[name]
        if vals:
            print(f"  {name:9}: n={len(vals):3d}  mean coverage={sum(vals)/len(vals):.3f}")
        else:
            print(f"  {name:9}: n=  0")

    pos, neg = buckets["positive"], buckets["negative"]
    if pos and neg:
        delta = (sum(pos) / len(pos)) - (sum(neg) / len(neg))
        verdict = "✓ higher coverage tracks better outcomes" if delta > 0.02 else \
                  ("~ no clear signal yet" if abs(delta) <= 0.02 else
                   "⚠ inverse — investigate (coverage may not be the lever here)")
        print(f"\n  positive − negative mean coverage delta: {delta:+.3f}  {verdict}")
    else:
        print("\n  Need both positive and negative outcomes to compare. Keep applying.")

    # Spearman rank-corr coverage vs outcome polarity, when scipy is around.
    scored = [(r["coverage_ratio"], 1 if _bucket(r["status"]) == "positive" else
               (0 if _bucket(r["status"]) == "negative" else None)) for r in rows]
    scored = [(c, o) for c, o in scored if o is not None]
    if len(scored) >= 10:
        try:
            from scipy.stats import spearmanr
            rho, p = spearmanr([c for c, _ in scored], [o for _, o in scored])
            print(f"  Spearman ρ (coverage vs positive-outcome): {rho:+.3f} (p={p:.3f}, n={len(scored)})")
        except ImportError:
            pass

    # ── Per-layout breakdown: which resume layout actually gets callbacks ──
    by_layout: dict = {}
    for r in rows:
        lay = r.get("resume_layout")
        if not lay:
            continue
        d = by_layout.setdefault(lay, {"n": 0, "pos": 0, "neg": 0,
                                       "strength": [], "visual": [], "coverage": []})
        d["n"] += 1
        b = _bucket(r["status"])
        if b == "positive":
            d["pos"] += 1
        elif b == "negative":
            d["neg"] += 1
        if r.get("strength_score") is not None:
            d["strength"].append(r["strength_score"])
        if r.get("visual_score") is not None:
            d["visual"].append(r["visual_score"])
        d["coverage"].append(r["coverage_ratio"])

    if by_layout:
        print("\n" + "=" * 56)
        print("RESUME LAYOUT → CALLBACK (which layout wins)")
        print("=" * 56)
        # sort by callback rate among decided (pos+neg) outcomes, then n
        def _cb(d):
            decided = d["pos"] + d["neg"]
            return (d["pos"] / decided) if decided else -1.0
        for lay, d in sorted(by_layout.items(), key=lambda kv: -_cb(kv[1])):
            decided = d["pos"] + d["neg"]
            cb = f"{d['pos']}/{decided} ({d['pos']/decided:.0%})" if decided else "no decided outcomes yet"
            strength = f"{sum(d['strength'])/len(d['strength']):.1f}" if d["strength"] else "—"
            visual = f"{sum(d['visual'])/len(d['visual']):.1f}" if d["visual"] else "—"
            cov = f"{sum(d['coverage'])/len(d['coverage']):.2f}" if d["coverage"] else "—"
            print(f"  {lay:28} n={d['n']:3d}  callbacks={cb:18}  mean_strength={strength}  mean_visual={visual}  mean_cov={cov}")
        print("  (callback rate is among DECIDED outcomes — interview/offer vs reject;"
              " needs a handful per layout before it's meaningful)")
    else:
        print("\n  No resume_layout recorded yet — populates as /go records each apply's layout.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
