"""
PageElementRegistry — Brick B of the Visionless PageMap System.

Session-scoped stable-ID tracker for DOM elements across snapshots.
Works purely on element dicts produced by the JS scanner in page_awareness.py.

This file has NO imports from applicator.page_awareness — intentional,
to avoid circular imports. It works purely on dict inputs.

Signature format (from _JS_SCANNER in page_awareness.py):
  text | kind | tag | role | aria | testid | slot | bucket | ancestry
  e.g. "Submit Application|button|BUTTON|||||30,32|FORM:::: > BODY:::: > HTML::::"

  Split with str.split("|", 8) (maxsplit=8) so that any pipe characters that
  might appear inside the text field (first field) are consumed into it — the
  scanner truncates text to 80 chars and whitespace-normalises it, making a
  raw split("|") with maxsplit=8 safe for all practical inputs.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

# SignatureFields: (text, kind, tag, role, aria, testid, slot, bucket_xy, ancestry)
SignatureFields = tuple[str, str, str, str, str, str, str, tuple[int, int], str]

KIND_PREFIX: dict[str, str] = {
    "button": "b",
    "link": "b",            # treat links as clickable, share the "b" namespace
    "input": "i",
    "select": "i",
    "textarea": "i",
    "modal": "m",
    "dialog": "d",
    "dropdown": "dd",
    "iframe_boundary": "f",
}


def _parse_signature(sig: str) -> Optional[SignatureFields]:
    """Parse a pipe-delimited signature string into typed fields.

    Uses maxsplit=8 so any pipe characters in the text field (which is always
    the first field, capped at 80 chars by the scanner) are safely absorbed.

    Returns None if the signature has fewer than 9 fields (malformed).
    """
    parts = sig.split("|", 8)
    if len(parts) < 9:
        return None
    text, kind, tag, role, aria, testid, slot, bucket_str, ancestry = parts
    try:
        bx, by = bucket_str.split(",", 1)
        bucket: tuple[int, int] = (int(bx), int(by))
    except (ValueError, AttributeError):
        bucket = (0, 0)
    return (text, kind, tag, role, aria, testid, slot, bucket, ancestry)


class PageElementRegistry:
    """Session-scoped stable-ID tracker for DOM elements across snapshots.

    Maps element signatures to short stable IDs (b1, i1, m1, d1, ...).
    Tolerates bbox jitter (<50px), signature partial match (text+kind+ancestry
    match but bucket differs), and major DOM reshuffle (>50% churn → flush).
    """

    BUCKET_NEAR_TOLERANCE = 5  # 5 bucket-units == 50px at 10px/bucket
    RESHUFFLE_CHURN_THRESHOLD = 0.5  # 50% of prior IDs missing → full rescan

    def __init__(self) -> None:
        self._sig_to_id: dict[str, str] = {}          # signature → stable_id
        self._id_to_entry: dict[str, dict] = {}       # stable_id → last-seen entry
        self._kind_counters: dict[str, int] = {}      # "b" → last number used
        self._last_snap_ids: set[str] = set()         # IDs in most-recent reconcile

    # ── Public API ────────────────────────────────────────────────────────────

    def reconcile(self, elements: list[dict]) -> tuple[list[dict], dict]:
        """Assign stable IDs to a fresh list of element dicts.

        Each input element MUST have:
          - ``signature`` (str): the pipe-delimited signature from the JS scanner
          - ``kind`` (str): button / input / modal / dialog / dropdown /
            iframe_boundary / ...
          - Other A1/A2 fields (bbox, is_topmost, etc.) — carried through unchanged.

        Returns: (annotated_elements, meta)
          annotated_elements: same list with each dict augmented with
            ``id`` (str) and ``moved`` (bool).
          meta: dict with keys:
            - ``full_rescan`` (bool): True if registry was flushed+reissued due
              to major churn.
            - ``removed_ids`` (list[str]): IDs present in last snapshot but
              absent now.
            - ``new_ids`` (list[str]): IDs newly assigned this call.
        """
        # Edge case: empty input
        if not elements:
            removed = list(self._last_snap_ids)
            self._last_snap_ids = set()
            return [], {
                "full_rescan": False,
                "removed_ids": removed,
                "new_ids": [],
            }

        # Work on copies so we do not mutate caller's dicts until we commit
        annotated = [dict(el) for el in elements]

        # -- Pass 1 + 2 + 3 --------------------------------------------------
        assigned_ids = self._assign_ids(annotated)

        # -- Churn check (reshuffle detection) --------------------------------
        prior_ids = self._last_snap_ids
        if len(prior_ids) >= 4:
            carryover = prior_ids & assigned_ids
            carryover_fraction = len(carryover) / len(prior_ids)
            if carryover_fraction < (1.0 - self.RESHUFFLE_CHURN_THRESHOLD):
                # Major reshuffle — flush and re-issue fresh IDs
                self._sig_to_id.clear()
                self._id_to_entry.clear()
                self._kind_counters.clear()
                # Reset all assigned IDs and re-annotate from scratch
                for el in annotated:
                    el.pop("id", None)
                    el.pop("moved", None)
                assigned_ids = self._assign_ids_fresh(annotated)
                full_rescan = True
            else:
                full_rescan = False
        else:
            full_rescan = False

        # -- Commit state -----------------------------------------------------
        for el in annotated:
            stable_id = el["id"]
            self._sig_to_id[el.get("signature", "")] = stable_id
            self._id_to_entry[stable_id] = {
                "signature": el.get("signature", ""),
                "kind": el.get("kind", ""),
                "bbox": el.get("bbox"),
                "selector": el.get("selector", ""),
            }

        removed_ids = list(prior_ids - assigned_ids)
        new_ids = list(assigned_ids - prior_ids)
        self._last_snap_ids = assigned_ids

        return annotated, {
            "full_rescan": full_rescan,
            "removed_ids": removed_ids,
            "new_ids": new_ids,
        }

    def clear(self) -> None:
        """Wipe registry. Called on tab switch / navigation / explicit reset."""
        self._sig_to_id.clear()
        self._id_to_entry.clear()
        self._kind_counters.clear()
        self._last_snap_ids.clear()

    def get_current_selector(self, stable_id: str) -> str | None:
        """Return the last-seen selector for a stable ID, or None."""
        entry = self._id_to_entry.get(stable_id)
        if not entry:
            return None
        return entry.get("selector") or None

    # ── Private helpers ───────────────────────────────────────────────────────

    def _next_id(self, kind: str) -> str:
        """Allocate the next sequential ID for a given kind prefix."""
        prefix = KIND_PREFIX.get(kind, "x")
        self._kind_counters[prefix] = self._kind_counters.get(prefix, 0) + 1
        return prefix + str(self._kind_counters[prefix])

    def _assign_ids(self, annotated: list[dict]) -> set[str]:
        """Run passes 1, 2, 3 against current registry state.

        Mutates each dict in `annotated` to add ``id`` and ``moved``.
        Returns the set of all assigned stable IDs.
        """
        # Track which prior IDs have been claimed in this reconcile call
        unclaimed_prior: dict[str, str] = dict(self._sig_to_id)  # sig → id
        # Also build reverse: id → parsed fields (for near-match in pass 2)
        prior_id_to_fields: dict[str, Optional[SignatureFields]] = {
            vid: _parse_signature(vsig)
            for vsig, vid in self._sig_to_id.items()
        }

        assigned_ids: set[str] = set()
        # Signatures claimed this call (to handle duplicate sigs in one call)
        claimed_sigs: set[str] = set()
        # IDs claimed this call
        claimed_ids: set[str] = set()

        # -- Pass 1: exact match --
        for el in annotated:
            sig = el.get("signature", "")
            if sig and sig in unclaimed_prior and sig not in claimed_sigs:
                stable_id = unclaimed_prior[sig]
                if stable_id not in claimed_ids:
                    el["id"] = stable_id
                    el["moved"] = False
                    claimed_sigs.add(sig)
                    claimed_ids.add(stable_id)
                    assigned_ids.add(stable_id)
            # else: leave for pass 2 or 3

        # Build set of unclaimed prior IDs for pass 2
        unclaimed_prior_ids = set(self._sig_to_id.values()) - claimed_ids

        # -- Pass 2: near-match for still-unassigned elements --
        for el in annotated:
            if "id" in el:
                continue  # already assigned in pass 1

            sig = el.get("signature", "")
            parsed = _parse_signature(sig)
            if parsed is None:
                continue  # malformed — pass 3 handles it

            el_text, el_kind, el_tag, el_role, el_aria, el_testid, el_slot, el_bucket, el_ancestry = parsed

            candidates: list[str] = []
            for pid in unclaimed_prior_ids:
                # Look up last-seen signature for this prior ID
                # We need to find the sig for pid from _sig_to_id reverse
                prior_fields = prior_id_to_fields.get(pid)
                if prior_fields is None:
                    continue
                (p_text, p_kind, p_tag, p_role, p_aria, p_testid,
                 p_slot, p_bucket, p_ancestry) = prior_fields

                # All identity fields must match exactly (text is identity-load-bearing)
                if (p_text == el_text and p_kind == el_kind and p_tag == el_tag
                        and p_role == el_role and p_aria == el_aria
                        and p_testid == el_testid and p_slot == el_slot
                        and p_ancestry == el_ancestry):
                    # Bucket within tolerance on both axes
                    dx = abs(p_bucket[0] - el_bucket[0])
                    dy = abs(p_bucket[1] - el_bucket[1])
                    if dx <= self.BUCKET_NEAR_TOLERANCE and dy <= self.BUCKET_NEAR_TOLERANCE:
                        candidates.append(pid)

            if len(candidates) == 1:
                stable_id = candidates[0]
                if stable_id not in claimed_ids:
                    el["id"] = stable_id
                    el["moved"] = True
                    claimed_ids.add(stable_id)
                    unclaimed_prior_ids.discard(stable_id)
                    assigned_ids.add(stable_id)
            # If 0 or 2+ candidates → pass 3

        # -- Pass 3: assign fresh IDs --
        for el in annotated:
            if "id" in el:
                continue
            kind = el.get("kind", "")
            new_id = self._next_id(kind)
            el["id"] = new_id
            el["moved"] = False
            assigned_ids.add(new_id)

        return assigned_ids

    def _assign_ids_fresh(self, annotated: list[dict]) -> set[str]:
        """Assign brand-new IDs to all elements (used after a full flush).

        Does NOT consult _sig_to_id (which was just cleared). All elements
        get fresh IDs from _next_id().
        """
        assigned_ids: set[str] = set()
        for el in annotated:
            kind = el.get("kind", "")
            new_id = self._next_id(kind)
            el["id"] = new_id
            el["moved"] = False
            assigned_ids.add(new_id)
        return assigned_ids


# ── Brick C: Region dataclass + RegionDetector ────────────────────────────────


@dataclass
class Region:
    """A stable region entity (form, modal, nav, footer, sidebar, overlay, fieldset)."""

    id: str                           # "f1", "m1", "n1", "ft1", "sb1", "o1", "fs1"
    kind: str                         # "form" | "modal" | "nav" | "footer" | "sidebar" | "overlay" | "fieldset"
    selector: str                     # CSS selector from the scanner
    bbox: list                        # [x, y, w, h]
    z_index: int                      # 0 if auto
    frame_path: str                   # "main" or iframe chain
    shadow_host: Optional[str]
    element_ids: list = field(default_factory=list)  # stable element IDs in this region
    is_active: bool = False           # topmost modal > topmost overlay > largest form > none
    name: Optional[str] = None        # label for named regions (fieldset legend, etc.)


REGION_PREFIX: dict[str, str] = {
    "form": "f",
    "modal": "m",
    "nav": "n",
    "footer": "ft",
    "sidebar": "sb",
    "overlay": "o",
    "fieldset": "fs",
}


def _region_signature(kind: str, selector: str, bbox: list,
                      member_ids: tuple = ()) -> str:
    """Compute a scroll-invariant region signature for match-across-snapshots.

    Fix-6b: signature is content-based — (kind, selector, sorted member IDs or
    empty marker). Does NOT include bbox, so viewport scroll cannot change the
    signature.

    For non-empty regions: "<kind>|<selector>|<member_hash>"
    For empty regions:     "<kind>|<selector>|__empty__"

    Since selectors are already locally unique (Fix-2), empty-region collision
    across unrelated wrappers with the same kind is prevented by the selector.
    """
    if member_ids:
        members_str = ",".join(sorted(member_ids))
    else:
        members_str = "__empty__"
    return f"{kind}|{selector}|{members_str}"


def _bbox_area(bbox: list) -> float:
    if not bbox or len(bbox) < 4:
        return 0.0
    return float(bbox[2]) * float(bbox[3])


class RegionDetector:
    """Session-scoped stable-region-ID tracker + active-region resolver.

    Fix-6b: region identity is content-based — (kind, selector, sorted member IDs).
    Bbox is NOT part of the signature, so viewport scroll does not change region IDs.
    Matching strategy:
      Pass 1: exact content signature match (same kind, selector, same members)
      Pass 2: (kind, selector) match — same region, member set changed
      Pass 3: fresh ID
    Reshuffle: 50% carryover threshold, same full_rescan semantics as Brick B.
    """

    RESHUFFLE_CHURN_THRESHOLD = 0.5  # 50% of prior IDs missing → full rescan

    def __init__(self) -> None:
        self._sig_to_id: dict[str, str] = {}        # signature → stable_id
        self._kind_counters: dict[str, int] = {}    # "f" → last number used
        self._last_snap_ids: set[str] = set()       # IDs in most-recent reconcile

    # ── Public API ─────────────────────────────────────────────────────────────

    def reconcile(
        self,
        region_candidates: list[dict],
        annotated_elements: list[dict],
    ) -> tuple[list[Region], list[dict], dict]:
        """Assign stable IDs to regions and annotate elements with parent_region.

        Parameters
        ----------
        region_candidates:
            Raw region dicts from the JS scanner (each has kind, selector, bbox,
            z_index, frame_path, shadow_host).
        annotated_elements:
            Element dicts already annotated with 'id' by PageElementRegistry.
            Each dict may have 'region_selector' (str | None) from the scanner.

        Returns
        -------
        regions:
            list[Region] with element_ids populated and is_active set.
        annotated_elements:
            Same list (mutated in-place copies), each augmented with
            'parent_region' (str | None).
        meta:
            dict with keys 'full_rescan' (bool) and 'active_region_id' (str | None).
        """
        # Edge case: no candidates
        if not region_candidates:
            # Clear parent_region on all elements
            elements_out = [dict(el) for el in annotated_elements]
            for el in elements_out:
                el["parent_region"] = None
            self._last_snap_ids = set()
            return [], elements_out, {"full_rescan": False, "active_region_id": None}

        # Step 1: pre-compute selector → element IDs membership from annotated_elements
        # so that content-based signatures can be built before ID assignment.
        # This uses region_selector on each element (set by the JS scanner, Fix-5).
        sel_to_member_ids: dict[str, list[str]] = {}
        for el in annotated_elements:
            rsel = el.get("region_selector")
            eid = el.get("id")
            if rsel and eid:
                sel_to_member_ids.setdefault(rsel, []).append(eid)

        # Step 2: build content-based signatures for each candidate
        # Signature = (kind, selector, sorted member IDs or __empty__)
        # Scroll cannot change kind/selector/member element IDs → scroll-invariant.
        parsed: list[tuple[str, dict]] = []  # (signature, raw_candidate)
        for cand in region_candidates:
            kind = cand.get("kind", "")
            sel = cand.get("selector", "")
            members = tuple(sel_to_member_ids.get(sel, []))
            sig = _region_signature(kind, sel, cand.get("bbox", []), members)
            parsed.append((sig, cand))

        # Step 3: match against prior registry → assign stable IDs
        # Primary key is (kind, selector) — Pass 1 exact sig match, Pass 2 kind+sel
        # match (handles member-set change in same region), Pass 3 fresh ID.

        # Build reverse map: (kind, selector) → stable_id from prior registry
        prior_kindsel_to_id: dict[tuple[str, str], str] = {}
        for psig, pid in self._sig_to_id.items():
            parts = psig.split("|", 2)
            if len(parts) >= 2:
                prior_kindsel_to_id[(parts[0], parts[1])] = pid

        claimed_ids: set[str] = set()
        claimed_kindsel: set[tuple[str, str]] = set()
        final_assigned: list[tuple[str, dict]] = []

        # Pass 1: exact signature match (same kind, selector, same member IDs)
        for sig, cand in parsed:
            if sig in self._sig_to_id:
                stable_id = self._sig_to_id[sig]
                if stable_id not in claimed_ids:
                    final_assigned.append((stable_id, cand))
                    claimed_ids.add(stable_id)
                    ks = (cand.get("kind", ""), cand.get("selector", ""))
                    claimed_kindsel.add(ks)
                    continue
            final_assigned.append((None, cand))  # placeholder for pass 2/3

        # Pass 2: (kind, selector) match — same region, different member set
        # (e.g. element added/removed from region, or first snapshot after scroll
        # when member IDs are not yet in registry)
        unclaimed_prior_ids = set(self._sig_to_id.values()) - claimed_ids
        result_list: list[tuple[str, dict]] = []
        for existing_id, cand in final_assigned:
            if existing_id is not None:
                result_list.append((existing_id, cand))
                continue
            ks = (cand.get("kind", ""), cand.get("selector", ""))
            if ks not in claimed_kindsel:
                prior_id = prior_kindsel_to_id.get(ks)
                if prior_id is not None and prior_id not in claimed_ids:
                    result_list.append((prior_id, cand))
                    claimed_ids.add(prior_id)
                    claimed_kindsel.add(ks)
                    unclaimed_prior_ids.discard(prior_id)
                    continue
            # Pass 3: assign fresh ID
            new_id = self._next_id(cand.get("kind", ""))
            result_list.append((new_id, cand))

        final_assigned = result_list
        assigned_ids = {rid for rid, _ in final_assigned}

        # Churn check
        prior_ids = self._last_snap_ids
        full_rescan = False
        if len(prior_ids) >= 4:
            carryover = prior_ids & assigned_ids
            carryover_fraction = len(carryover) / len(prior_ids)
            if carryover_fraction < (1.0 - self.RESHUFFLE_CHURN_THRESHOLD):
                # Major reshuffle — flush and re-issue
                self._sig_to_id.clear()
                self._kind_counters.clear()
                fresh_assigned: list[tuple[str, dict]] = []
                for _, cand in final_assigned:
                    new_id = self._next_id(cand.get("kind", ""))
                    fresh_assigned.append((new_id, cand))
                final_assigned = fresh_assigned
                assigned_ids = {rid for rid, _ in final_assigned}
                full_rescan = True

        # Commit registry: store content-based signature → stable_id
        for sig, cand in parsed:
            for rid, c in final_assigned:
                if c is cand:
                    self._sig_to_id[sig] = rid
                    break
        self._last_snap_ids = assigned_ids

        # Step 4: build Region objects
        regions: list[Region] = []
        for stable_id, cand in final_assigned:
            r = Region(
                id=stable_id,
                kind=cand.get("kind", ""),
                selector=cand.get("selector", ""),
                bbox=cand.get("bbox", []),
                z_index=cand.get("z_index", 0),
                frame_path=cand.get("frame_path", "main"),
                shadow_host=cand.get("shadow_host"),
                element_ids=[],
                is_active=False,
            )
            regions.append(r)

        # Step 5: build selector → region map for fast lookup
        sel_to_region: dict[str, Region] = {r.selector: r for r in regions}

        # Step 6: annotate elements + populate element_ids
        elements_out = [dict(el) for el in annotated_elements]
        for el in elements_out:
            region_sel = el.get("region_selector")
            matched_region: Optional[Region] = None
            if region_sel:
                matched_region = sel_to_region.get(region_sel)
            if matched_region is not None:
                el["parent_region"] = matched_region.id
                if el.get("id"):
                    matched_region.element_ids.append(el["id"])
            else:
                el["parent_region"] = None

        # Step 7: active region resolution
        # Candidates: modals (highest z_index) > overlays > forms (largest area)
        active_region_id: Optional[str] = None
        modals = [r for r in regions if r.kind == "modal"]
        overlays = [r for r in regions if r.kind == "overlay"]
        forms = [r for r in regions if r.kind == "form"]

        winner: Optional[Region] = None
        if modals:
            winner = max(modals, key=lambda r: (r.z_index, _bbox_area(r.bbox)))
        elif overlays:
            winner = max(overlays, key=lambda r: (r.z_index, _bbox_area(r.bbox)))
        elif forms:
            winner = max(forms, key=lambda r: _bbox_area(r.bbox))

        if winner is not None:
            winner.is_active = True
            active_region_id = winner.id

        return regions, elements_out, {"full_rescan": full_rescan, "active_region_id": active_region_id}

    def detect(self, elements_with_attrs: list[dict]) -> list[Region]:
        """Detect regions (including fieldsets) from a flat list of element dicts.

        Each element dict may carry any of: tag, tagName, bbox, id, stable_id,
        legend_text, name, region_selector, signature, kind, selector, z_index,
        frame_path, shadow_host.

        Currently detects:
          - "fieldset" regions from elements with tag=="fieldset"

        Returns a list[Region] with stable IDs assigned via _next_id().
        Elements inside a fieldset have their parent_region set in-place on the
        input dicts (this mirrors the reconcile() pattern for forms/modals).

        NOTE (Phase 4.1 gap): legend_text must be populated by the page_awareness
        JS scanner on fieldset element entries for r.name to be non-None. If
        legend_text is absent, name falls back to el.get("name") or None.
        """
        fieldset_regions = self._detect_fieldsets(elements_with_attrs)
        # Assign stable IDs
        for r in fieldset_regions:
            r.id = self._next_id(r.kind)
        # Annotate member elements with parent_region
        for r in fieldset_regions:
            for el in elements_with_attrs:
                el_id = el.get("id") or el.get("stable_id")
                if el_id and el_id in r.element_ids:
                    el["parent_region"] = r.id
        return fieldset_regions

    def _bbox_contained(self, inner: Optional[list], outer: Optional[list]) -> bool:
        """Return True if inner bbox is fully contained within outer bbox.

        Both bboxes are [x, y, w, h]. Returns False if either is None or malformed.
        """
        if not inner or not outer or len(inner) < 4 or len(outer) < 4:
            return False
        ix, iy, iw, ih = float(inner[0]), float(inner[1]), float(inner[2]), float(inner[3])
        ox, oy, ow, oh = float(outer[0]), float(outer[1]), float(outer[2]), float(outer[3])
        return (ix >= ox and iy >= oy and
                ix + iw <= ox + ow and iy + ih <= oy + oh)

    def _detect_fieldsets(self, elements_with_attrs: list[dict]) -> list[Region]:
        """Detect <fieldset> elements and build Region objects for them.

        Member elements: any element whose bbox is fully contained in the
        fieldset's bbox (excluding the fieldset element itself).

        legend_text resolution order:
          1. el.get("legend_text")  — emitted by page_awareness scanner (Phase 4.1)
          2. el.get("name")         — fallback generic name field
          3. None                   — graceful fallback per architectural invariant
        """
        regions: list[Region] = []
        for el in elements_with_attrs:
            tag = (el.get("tag") or el.get("tagName") or "").lower()
            if tag != "fieldset":
                continue

            legend_text: Optional[str] = el.get("legend_text") or el.get("name") or None

            el_bbox = el.get("bbox")
            member_ids: list[str] = []
            for other in elements_with_attrs:
                if other is el:
                    continue
                other_id = other.get("id") or other.get("stable_id")
                if other_id and self._bbox_contained(other.get("bbox"), el_bbox):
                    member_ids.append(other_id)

            # selector: prefer el's own selector field, else build a fallback
            selector = el.get("selector") or el.get("region_selector") or ""

            regions.append(Region(
                id="",  # assigned by detect() after this method returns
                kind="fieldset",
                selector=selector,
                bbox=el_bbox or [],
                z_index=0,
                frame_path=el.get("frame_path", "main"),
                shadow_host=el.get("shadow_host"),
                element_ids=member_ids,
                is_active=False,
                name=legend_text,
            ))
        return regions

    def clear(self) -> None:
        """Wipe registry. Called on tab switch / navigation / explicit reset."""
        self._sig_to_id.clear()
        self._kind_counters.clear()
        self._last_snap_ids.clear()

    # ── Private helpers ────────────────────────────────────────────────────────

    def _next_id(self, kind: str) -> str:
        """Allocate the next sequential ID for a given kind prefix."""
        prefix = REGION_PREFIX.get(kind, "r")
        self._kind_counters[prefix] = self._kind_counters.get(prefix, 0) + 1
        return prefix + str(self._kind_counters[prefix])


# ── Brick D: Delta + confidence engine ───────────────────────────────────────

import math as _math


@dataclass
class ElementStateChange:
    """A single field-level state change on an element."""
    id: str
    field: str    # "is_clickable" | "is_topmost" | "value" | "text"
    old: object   # prior value
    new: object   # current value


@dataclass
class ElementMove:
    """A geometric move: bbox center moved >= 1.0px between snapshots."""
    id: str
    old_bbox: list   # [x, y, w, h]
    new_bbox: list   # [x, y, w, h]
    delta_px: float  # Euclidean distance of bbox centers


@dataclass
class DiffResult:
    """Complete diff output between two reconciled snapshots."""
    # Structural
    added_ids: list = field(default_factory=list)
    removed_ids: list = field(default_factory=list)
    state_changed: list = field(default_factory=list)
    # Geometric
    moved: list = field(default_factory=list)
    # Visual hints
    low_confidence_region_ids: list = field(default_factory=list)
    # Region-level
    added_region_ids: list = field(default_factory=list)
    removed_region_ids: list = field(default_factory=list)
    active_region_change: object = None  # tuple[str|None, str|None] | None
    # Confidence scoring
    per_element_confidence: dict = field(default_factory=dict)  # id -> score
    per_region_confidence: dict = field(default_factory=dict)   # id -> score
    snapshot_confidence: float = 1.0
    # Full-rescan flag
    full_rescan: bool = False
    # Debug counters (observational only — not used in confidence math)
    reparenting_count: int = 0       # elements that moved between regions (same ID, different parent_region)
    registry_reissue_count: int = 0  # elements that got a new ID but same signature (registry missed the match)


def _bbox_center(bbox: list) -> tuple:
    """Return (cx, cy) center of [x, y, w, h] bbox."""
    if not bbox or len(bbox) < 4:
        return (0.0, 0.0)
    return (float(bbox[0]) + float(bbox[2]) / 2.0,
            float(bbox[1]) + float(bbox[3]) / 2.0)


def _bbox_delta(bbox_a: list, bbox_b: list) -> float:
    """Euclidean distance between centers of two bboxes."""
    ca = _bbox_center(bbox_a)
    cb = _bbox_center(bbox_b)
    return _math.sqrt((cb[0] - ca[0]) ** 2 + (cb[1] - ca[1]) ** 2)


class PageMapDiff:
    """Computes a DiffResult between two reconciled snapshots.

    Input snapshots must have been processed by PageElementRegistry.reconcile()
    and RegionDetector.reconcile() — i.e., each element has 'id', 'parent_region',
    'moved', 'bbox', 'signature', 'is_clickable', 'is_topmost', 'value' (for inputs),
    'text' (for buttons); and each region has 'id', 'element_ids', 'is_active'.
    """

    # Confidence thresholds (match plan's rubric exactly)
    MOVED_NEAR_PX = 50.0             # <50px movement -> score 0.9
    LOW_CONFIDENCE_THRESHOLD = 0.7   # per-region: below this -> flag as visual hint

    @staticmethod
    def compute(
        prev_elements: list,
        prev_regions: list,
        curr_elements: list,
        curr_regions: list,
        full_rescan: bool = False,
    ) -> "DiffResult":
        """Pure function. No side effects. Returns DiffResult."""

        # ── Build lookup maps (no mutation of inputs) ─────────────────────────
        prev_by_id: dict = {el["id"]: el for el in prev_elements if "id" in el}
        curr_by_id: dict = {el["id"]: el for el in curr_elements if "id" in el}

        prev_region_by_id: dict = {r.id: r for r in prev_regions}
        curr_region_by_id: dict = {r.id: r for r in curr_regions}

        # ── Structural: added / removed element IDs ───────────────────────────
        prev_ids = set(prev_by_id.keys())
        curr_ids = set(curr_by_id.keys())

        added_ids = sorted(curr_ids - prev_ids)
        removed_ids = sorted(prev_ids - curr_ids)

        # ── Per-element confidence scoring ────────────────────────────────────
        per_element_confidence: dict = {}

        if full_rescan:
            # All elements get 0.0 — identity matching can't be trusted
            for eid in curr_ids:
                per_element_confidence[eid] = 0.0
            for eid in removed_ids:
                per_element_confidence[eid] = 0.0
        else:
            # Score elements present in curr
            for eid in curr_ids:
                curr_el = curr_by_id[eid]
                if eid not in prev_by_id:
                    # New element
                    per_element_confidence[eid] = 0.0
                else:
                    prev_el = prev_by_id[eid]
                    curr_sig = curr_el.get("signature", "")
                    prev_sig = prev_el.get("signature", "")
                    curr_bbox = curr_el.get("bbox") or []
                    prev_bbox = prev_el.get("bbox") or []

                    if curr_sig == prev_sig:
                        delta = _bbox_delta(prev_bbox, curr_bbox)
                        if delta < 1.0:
                            per_element_confidence[eid] = 1.0
                        elif delta < PageMapDiff.MOVED_NEAR_PX:
                            per_element_confidence[eid] = 0.9
                        else:
                            per_element_confidence[eid] = 0.7
                    else:
                        # Signature differs (partial match)
                        per_element_confidence[eid] = 0.5

            # Score removed elements at 0.0
            for eid in removed_ids:
                per_element_confidence[eid] = 0.0

        # ── State change detection ────────────────────────────────────────────
        state_changed: list = []
        both_ids = prev_ids & curr_ids

        for eid in both_ids:
            prev_el = prev_by_id[eid]
            curr_el = curr_by_id[eid]
            for field_name in ("is_clickable", "is_topmost", "value", "text"):
                # Use sentinel to distinguish missing from None
                _MISSING = object()
                prev_val = prev_el.get(field_name, _MISSING)
                curr_val = curr_el.get(field_name, _MISSING)
                # Treat both missing as equal; treat None != False distinctly
                if prev_val is _MISSING:
                    prev_val = None
                if curr_val is _MISSING:
                    curr_val = None
                if prev_val != curr_val:
                    state_changed.append(ElementStateChange(
                        id=eid,
                        field=field_name,
                        old=prev_val,
                        new=curr_val,
                    ))

        # ── Geometric move detection ──────────────────────────────────────────
        moved: list = []

        for eid in both_ids:
            prev_el = prev_by_id[eid]
            curr_el = curr_by_id[eid]
            prev_bbox = prev_el.get("bbox") or []
            curr_bbox = curr_el.get("bbox") or []
            if prev_bbox and curr_bbox:
                delta = _bbox_delta(prev_bbox, curr_bbox)
                if delta >= 1.0:
                    moved.append(ElementMove(
                        id=eid,
                        old_bbox=list(prev_bbox),
                        new_bbox=list(curr_bbox),
                        delta_px=delta,
                    ))

        # ── Region-level changes ──────────────────────────────────────────────
        prev_region_ids = set(prev_region_by_id.keys())
        curr_region_ids = set(curr_region_by_id.keys())

        added_region_ids = sorted(curr_region_ids - prev_region_ids)
        removed_region_ids = sorted(prev_region_ids - curr_region_ids)

        # Active region change
        prev_active_id: object = None
        for r in prev_regions:
            if getattr(r, "is_active", False):
                prev_active_id = r.id
                break

        curr_active_id: object = None
        for r in curr_regions:
            if getattr(r, "is_active", False):
                curr_active_id = r.id
                break

        active_region_change: object = None
        if prev_active_id != curr_active_id:
            active_region_change = (prev_active_id, curr_active_id)

        # ── Per-region confidence ─────────────────────────────────────────────
        per_region_confidence: dict = {}

        # Build curr_sigs once for O(1) signature lookups during churn calc.
        # Used to detect registry reissue: same signature but new ID (not churn).
        curr_sigs: set = {
            (el.get("signature") or "")
            for el in curr_elements
            if (el.get("signature") or "")
        }

        for rid, region in curr_region_by_id.items():
            member_ids = list(getattr(region, "element_ids", []))
            if not member_ids:
                member_avg = 1.0
            else:
                scores = [per_element_confidence.get(mid, 0.0) for mid in member_ids]
                member_avg = sum(scores) / len(scores)

            # Churn fraction: fraction of PRIOR region's element_ids truly absent now.
            # An element is NOT absent if:
            #   1. Its ID still exists in curr_ids (possibly re-parented to a different region)
            #   2. Its signature still exists in curr_sigs (registry reissue — new ID, same element)
            if rid in prev_region_by_id:
                prior_region = prev_region_by_id[rid]
                prior_member_ids = list(getattr(prior_region, "element_ids", []))
                if prior_member_ids:
                    absent = 0
                    for mid in prior_member_ids:
                        if mid in curr_ids:
                            continue  # ID still present — not churn (may be re-parented)
                        # ID missing — check signature fallback (registry may have reissued ID)
                        prior_el = prev_by_id.get(mid, {})
                        prior_sig = prior_el.get("signature") or ""
                        if prior_sig and prior_sig in curr_sigs:
                            continue  # signature still present — registry reissue, not churn
                        absent += 1
                    churn_fraction = absent / len(prior_member_ids)
                else:
                    churn_fraction = 0.0
            else:
                # Brand-new region
                churn_fraction = 0.0

            region_conf = member_avg * (1.0 - churn_fraction)
            # Clamp to [0.0, 1.0]
            region_conf = max(0.0, min(1.0, region_conf))
            per_region_confidence[rid] = region_conf

        if full_rescan:
            for rid in per_region_confidence:
                per_region_confidence[rid] = 0.0

        # ── Snapshot-level confidence ─────────────────────────────────────────
        if full_rescan:
            snapshot_confidence = 0.0
        else:
            # Collect all elements in regions (curr side)
            in_region_ids: set = set()
            weighted_sum = 0.0
            total_weight = 0.0

            for rid, region in curr_region_by_id.items():
                member_ids = list(getattr(region, "element_ids", []))
                in_region_ids.update(member_ids)
                if not member_ids:
                    # Empty wrapper — excluded from snapshot aggregation so it can't
                    # inflate or dilute confidence. Per-region entry still exists for debugging.
                    continue
                weight = float(len(member_ids))
                conf = per_region_confidence.get(rid, 1.0)
                weighted_sum += conf * weight
                total_weight += weight

            # Elements not in any region: pseudo-region weight=1 each
            orphan_ids = curr_ids - in_region_ids
            for eid in orphan_ids:
                conf = per_element_confidence.get(eid, 0.0)
                weighted_sum += conf * 1.0
                total_weight += 1.0

            if total_weight > 0:
                snapshot_confidence = weighted_sum / total_weight
            else:
                # No current elements at all
                snapshot_confidence = 0.0

        # ── Low-confidence region hints ───────────────────────────────────────
        low_confidence_region_ids = [
            rid for rid, conf in per_region_confidence.items()
            if conf < PageMapDiff.LOW_CONFIDENCE_THRESHOLD
        ]

        # ── Debug counters (observational — not used in confidence math) ──────
        # reparenting_count: prior ID still in curr_ids but parent_region differs
        reparenting_count = 0
        for eid in both_ids:
            prev_el = prev_by_id[eid]
            curr_el = curr_by_id[eid]
            prev_pr = prev_el.get("parent_region")
            curr_pr = curr_el.get("parent_region")
            if prev_pr != curr_pr:
                reparenting_count += 1

        # registry_reissue_count: prior signature present in curr_sigs but prior ID NOT in curr_ids
        registry_reissue_count = 0
        for eid in removed_ids:
            prior_el = prev_by_id.get(eid, {})
            prior_sig = prior_el.get("signature") or ""
            if prior_sig and prior_sig in curr_sigs:
                registry_reissue_count += 1

        return DiffResult(
            added_ids=added_ids,
            removed_ids=removed_ids,
            state_changed=state_changed,
            moved=moved,
            low_confidence_region_ids=low_confidence_region_ids,
            added_region_ids=added_region_ids,
            removed_region_ids=removed_region_ids,
            active_region_change=active_region_change,
            per_element_confidence=per_element_confidence,
            per_region_confidence=per_region_confidence,
            snapshot_confidence=snapshot_confidence,
            full_rescan=full_rescan,
            reparenting_count=reparenting_count,
            registry_reissue_count=registry_reissue_count,
        )
