"""
PageAwareness — lightweight perception layer for the auto-apply bot.

Instead of following a rigid script that breaks on unexpected DOM states,
this module snapshots the page before and after every action and lets
callers decide based on what's actually there.

Two classes:
  - PageSnapshot: frozen dataclass of what's on the page right now
  - PageAwareness: stateful helper that takes snapshots, finds apply buttons,
    verifies clicks, and detects autocomplete dropdowns

Does NOT do form filling — the existing adapters handle that.
"""

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Optional

logger = logging.getLogger(__name__)

# Maximum snapshots kept in history (prevent unbounded memory growth)
MAX_HISTORY = 20


@dataclass
class PageSnapshot:
    """Frozen snapshot of what's visible on a page right now."""

    url: str = ""
    title: str = ""
    page_type: str = "unknown"  # job_posting | listing | form | auth | error | unknown
    buttons: list = field(default_factory=list)    # [{text, x, y, in_nav, href, tag}]
    inputs: list = field(default_factory=list)     # [{label, type, selector, value, required}]
    modals: list = field(default_factory=list)     # [{has_form, title, input_count}]
    dropdowns: list = field(default_factory=list)  # [{option_count, options, y}]
    fieldsets: list = field(default_factory=list)  # [{tag, bbox, legend_text, selector, frame_path, shadow_host}]
    captcha: Optional[dict] = None                 # {type: "hcaptcha"|"turnstile"} or None
    region_candidates: list = field(default_factory=list)  # [{kind, selector, bbox, z_index, frame_path, shadow_host}]
    canvas_info: Optional[dict] = None             # Fix-9: {has_large: bool, area_pct: float} or None
    multi_step: Optional[dict] = None              # Fix-13: {current, total, label} or None
    timestamp: float = 0.0


# ── JS scanner — ONE page.evaluate() call ────────────────────────────────
# Returns a dict matching PageSnapshot fields.
# Filters offsetParent !== null and getBoundingClientRect().width > 0
# to skip invisible elements.

_JS_SCANNER = """() => {
    const result = {
        url: location.href,
        title: document.title || '',
        page_type: 'unknown',
        buttons: [],
        inputs: [],
        modals: [],
        dropdowns: [],
        captcha: null,
        region_candidates: [],
        canvas_info: {has_large: false, area_pct: 0.0},
        fieldsets: [],
    };

    function isVisible(el) {
        if (!el) return false;
        const cs = window.getComputedStyle(el);
        if (cs.position === 'fixed' || cs.position === 'sticky') {
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
        }
        if (el.offsetParent === null && el.tagName !== 'BODY' && el.tagName !== 'HTML') {
            // offsetParent is null for elements inside position:fixed ancestors too.
            // Walk up to check — if a fixed ancestor exists, use rect instead.
            let anc = el.parentElement;
            let hasFixedAnc = false;
            while (anc && anc !== document.documentElement) {
                const ancCs = window.getComputedStyle(anc);
                if (ancCs.position === 'fixed' || ancCs.position === 'sticky') {
                    hasFixedAnc = true;
                    break;
                }
                anc = anc.parentElement;
            }
            if (!hasFixedAnc) return false;
        }
        const r = el.getBoundingClientRect();
        return r.width > 0 && r.height > 0;
    }

    // ── Shared helpers for A1 fields ──

    function computeBbox(el) {
        const r = el.getBoundingClientRect();
        return [r.left, r.top, r.width, r.height];
    }

    function computeIsTopmost(el, rect, ownerDoc) {
        const doc = ownerDoc || document;
        const cx = rect.left + rect.width / 2;
        const cy = rect.top + rect.height / 2;
        if (cx >= 0 && cy >= 0 && cx < window.innerWidth && cy < window.innerHeight) {
            try {
                const hit = doc.elementFromPoint(cx, cy);
                const topmost = (hit === el || el.contains(hit));
                return { is_topmost: topmost, hit: hit };
            } catch (e) {
                return { is_topmost: null, hit: null, reason: 'elementFromPoint_error' };
            }
        }
        return { is_topmost: null, hit: null, reason: 'off_viewport' };
    }

    function blockerSelector(hitEl) {
        return elementSelector(hitEl) || null;
    }

    function computeIsClickable(el) {
        const cs = window.getComputedStyle(el);
        if (cs.pointerEvents === 'none') return false;
        const hasOffsetParent = el.offsetParent !== null;
        const isFixed = cs.position === 'fixed';
        if (!hasOffsetParent && !isFixed) {
            // Check for fixed ancestor (elements inside fixed containers also have offsetParent null)
            let anc = el.parentElement;
            let hasFixedAnc = false;
            while (anc && anc !== document.documentElement) {
                const ancCs = window.getComputedStyle(anc);
                if (ancCs.position === 'fixed' || ancCs.position === 'sticky') {
                    hasFixedAnc = true;
                    break;
                }
                anc = anc.parentElement;
            }
            if (!hasFixedAnc) return false;
        }
        if (el.disabled) return false;
        return true;
    }

    function computeSignature(el, rect) {
        const text = (el.textContent || '').slice(0, 80).replace(/\\s+/g, ' ').trim();
        const tagMap = {
            'BUTTON': 'button', 'A': 'link', 'INPUT': 'input',
            'SELECT': 'select', 'TEXTAREA': 'input', 'DIALOG': 'modal'
        };
        const kind = tagMap[el.tagName] || el.tagName.toLowerCase();
        const tag = el.tagName;
        const role = el.getAttribute('role') || '';
        const aria = el.getAttribute('aria-label') || '';
        const testid = el.getAttribute('data-testid') || '';
        const slot = el.getAttribute('data-slot') || '';
        // Fix-6c: use document-relative position so bucket is scroll-invariant.
        // Shadow-DOM elements share the same window; iframe elements use their
        // ownerDocument's defaultView so the correct scroll offset is applied.
        const _win = (el.ownerDocument && el.ownerDocument.defaultView) || window;
        const docX = rect.left + (_win.scrollX !== undefined ? _win.scrollX : (_win.pageXOffset || 0));
        const docY = rect.top  + (_win.scrollY !== undefined ? _win.scrollY : (_win.pageYOffset || 0));
        const bucket = Math.round(docX / 10) + ',' + Math.round(docY / 10);

        const ancestryParts = [];
        let p = el.parentElement;
        let depth = 0;
        while (p && depth < 5) {
            const pRole = p.getAttribute('role') || '';
            const pAria = p.getAttribute('aria-label') || '';
            const pTestid = p.getAttribute('data-testid') || '';
            const pSlot = p.getAttribute('data-slot') || '';
            ancestryParts.push(p.tagName + ':' + pRole + ':' + pAria + ':' + pTestid + ':' + pSlot);
            p = p.parentElement;
            depth++;
        }
        const ancestry = ancestryParts.join(' > ');
        return [text, kind, tag, role, aria, testid, slot, bucket, ancestry].join('|');
    }

    // ── A2 helpers: frame_path, shadow_host, scroll_container ──

    // Compute a stable, unique selector for an element.
    // 7-step priority ladder:
    //   1. id  2. data-testid  3. name  4. aria-label
    //   5. tag + first stable class (unique)  6. nearest id-bearing ancestor
    //   7. tag:nth-of-type (last resort)
    // Fix-2b post-check: if the ladder produces a globally-ambiguous selector
    //   (querySelectorAll returns > 1), try two structured fallbacks before
    //   surrendering the ambiguous selector as a last resort.
    function elementSelector(el) {
        if (!el || !el.tagName) return "";
        const tag = el.tagName.toLowerCase();

        // 1. id
        if (el.id) return tag + "#" + CSS.escape(el.id);

        // 2. data-testid
        const testid = el.getAttribute && el.getAttribute("data-testid");
        if (testid) return tag + '[data-testid="' + CSS.escape(testid) + '"]';

        // 3. name
        const name = el.getAttribute && el.getAttribute("name");
        if (name) return tag + '[name="' + CSS.escape(name) + '"]';

        // 4. aria-label
        const aria = el.getAttribute && el.getAttribute("aria-label");
        if (aria) return tag + '[aria-label="' + CSS.escape(aria) + '"]';

        // 5. tag + first stable class (skip utility/dynamic prefixes)
        if (el.classList && el.classList.length > 0) {
            const DYNAMIC_RE = /^(?:css-|sc-|jsx-|tw-|_|hover:|focus:|active:|disabled:|md:|lg:|sm:|xl:)/;
            for (const cls of el.classList) {
                if (!DYNAMIC_RE.test(cls) && cls.length > 1 && cls.length < 40) {
                    const candidate = tag + "." + CSS.escape(cls);
                    try {
                        if (document.querySelectorAll(candidate).length === 1) return candidate;
                    } catch (e) {}
                    // Non-unique — fall through to structural
                    break;
                }
            }
        }

        // 6. Structural: nearest id-bearing ancestor within 5 levels
        // Fix-2b: verify uniqueness of the generated selector before returning.
        // ancestor.querySelectorAll(tag) gives document order, but CSS
        // :nth-of-type(N) counts within each IMMEDIATE parent — so using the
        // querySelectorAll index as an nth-of-type argument produces wrong selectors
        // for elements nested inside intermediate wrappers (e.g. three "Remove"
        // buttons each in their own .entry div, all at querySelectorAll index 1/2/3
        // but all matching :nth-of-type(1) because they're each the first button in
        // their own parent div).  We check uniqueness before returning.
        let ancestor = el.parentElement;
        let depth = 0;
        while (ancestor && depth < 5) {
            if (ancestor.id) {
                const siblings = ancestor.querySelectorAll(tag);
                for (let i = 0; i < siblings.length; i++) {
                    if (siblings[i] === el) {
                        const candidateSel = "#" + CSS.escape(ancestor.id) + " " + tag + ":nth-of-type(" + (i + 1) + ")";
                        try {
                            if (document.querySelectorAll(candidateSel).length === 1) {
                                return candidateSel;
                            }
                            // Non-unique (nth-of-type counts per-parent, not per-ancestor)
                            // Fall through to step 7 + Fix-2b fallbacks
                        } catch (e) {
                            return candidateSel;  // CSS error unlikely — return anyway
                        }
                        break;
                    }
                }
                // Found the id-bearing ancestor but selector not unique — stop climbing
                // (wider ancestors will only produce broader, less specific selectors)
                break;
            }
            ancestor = ancestor.parentElement;
            depth++;
        }

        // 7. Last resort: tag + :nth-of-type from document
        const all = document.querySelectorAll(tag);
        for (let i = 0; i < all.length; i++) {
            if (all[i] === el) {
                const selector = tag + ":nth-of-type(" + (i + 1) + ")";

                // Fix-2b post-check: step 7 generates "tag:nth-of-type(i+1)" using
                // the document-order index from querySelectorAll("tag") as the N
                // argument.  BUT CSS :nth-of-type(N) counts within each IMMEDIATE
                // parent — it is NOT a document-order index.  This means the
                // generated selector is often wrong:
                //   • count > 1  → globally ambiguous (first button in every parent)
                //   • count == 0 → no parent has N buttons of this type
                //   • count == 1 but wrong element → accidentally unique match elsewhere
                // We verify: (a) count == 1, AND (b) the matched element IS el.
                // Any other outcome triggers the fallbacks.
                let needsFallback = true;
                try {
                    const matched = document.querySelectorAll(selector);
                    if (matched.length === 1 && matched[0] === el) needsFallback = false;
                } catch (e) { needsFallback = false; }  // CSS error: return as-is
                const isAmbiguous = needsFallback;

                if (isAmbiguous) {
                    // Fix-2b v2 Fallback A: attribute-based disambiguation.
                    // Covers the case where step 5 (first-stable-class) resolved
                    // but the class selector is globally non-unique (e.g. six
                    // button.btn.btn--pill on a Greenhouse form).  Re-attempt with
                    // ARIA / test-id / title attributes before falling to parent-chain.
                    // Note: aria-label is in step 4 of the main ladder, but step 4
                    // exits early WITHOUT a uniqueness check — so an element with
                    // aria-label would already have returned from step 4 before reaching
                    // here.  This fallback covers elements that lack aria-label (step 4
                    // skipped) but DO have data-testid / data-qa / data-test / title.
                    // data-testid is in step 2 (exits early), so it also would not reach
                    // here if set — but data-qa and data-test are NEW candidates the
                    // main ladder never checks.  title is the final catch-all.
                    // For completeness we re-check all candidates: if the element
                    // somehow reached step 7 despite having these attributes (e.g. an
                    // unusual execution path or future refactor), the fallback still
                    // produces the best possible selector.
                    const ATTR_CANDIDATES = ['aria-label', 'data-testid', 'data-qa', 'data-test', 'title'];
                    for (const attr of ATTR_CANDIDATES) {
                        const val = el.getAttribute && el.getAttribute(attr);
                        if (val && val.length >= 2 && val.length <= 80) {
                            // Escape the value for a CSS attribute selector:
                            // replace backslashes first, then double-quotes.
                            const escaped = val.replace(/\\\\/g, '\\\\\\\\').replace(/"/g, '\\"');
                            const candidate = tag + '[' + attr + '="' + escaped + '"]';
                            try {
                                const attrMatches = document.querySelectorAll(candidate);
                                if (attrMatches.length === 1 && attrMatches[0] === el) {
                                    return candidate;
                                }
                            } catch (e) { /* skip invalid CSS */ }
                        }
                    }

                    // Fix-2b Fallback B: parent-chain scoping.
                    //
                    // Key CSS reality: :nth-of-type(N) counts within the IMMEDIATE
                    // parent, not within a distant ancestor.  So to uniquely address
                    // "the button in .entry div number 2" we need to nth-qualify the
                    // PARENT (.entry) not the button itself.
                    //
                    // Strategy: walk up the ancestor chain, building a selector prefix
                    // bottom-up.  At each level we:
                    //   (i)  try anchoring the target element with a direct-child
                    //        combinator: prefix " > " tag (unique if there's exactly 1)
                    //   (ii) if the current ancestor is a repeating element (same class
                    //        as siblings), add :nth-of-type(N) on the ancestor token to
                    //        distinguish which instance — then suffix with " " tag
                    //   (iii) compound the prefix upward and retry
                    //
                    // Token rules (for each ancestor):
                    //   #id            → maximally specific, stop after
                    //   tag.class      → stable-class token, may repeat → add nth
                    //   tag[role=...]  → role-bearing semantic anchor
                    //   form/dialog/main/section/aside → semantic tag alone
                    //   otherwise      → bare tag (non-distinctive; keep climbing)

                    const STABLE_CLASS_RE2 = /^(?:css-|sc-|jsx-|tw-|_|hover:|focus:|active:|disabled:|md:|lg:|sm:|xl:)/;
                    const SEMANTIC_TAGS2 = new Set(["FORM","DIALOG","MAIN","SECTION","ASIDE","NAV","HEADER","FOOTER"]);

                    // Build a base token for an ancestor element (without nth qualifier)
                    function ancToken(anc) {
                        if (anc.id) return "#" + CSS.escape(anc.id);
                        const aRole = (anc.getAttribute && anc.getAttribute("role")) || "";
                        const aTag  = anc.tagName.toLowerCase();
                        if (anc.classList && anc.classList.length > 0) {
                            for (const cls of anc.classList) {
                                if (!STABLE_CLASS_RE2.test(cls) && cls.length > 1 && cls.length < 40) {
                                    return aTag + "." + CSS.escape(cls);
                                }
                            }
                        }
                        if (aRole === "dialog" || aRole === "form") return aTag + '[role="' + aRole + '"]';
                        if (SEMANTIC_TAGS2.has(anc.tagName)) return aTag;
                        return aTag;  // bare tag; non-distinctive but needed for compound
                    }

                    // Position of ancestor among its own same-tag+class siblings
                    // (what :nth-of-type counts for it)
                    function ancNthOfType(anc) {
                        if (!anc.parentElement) return 0;
                        const ancTag = anc.tagName.toLowerCase();
                        // :nth-of-type counts same-tag siblings under the same parent
                        const sibs = anc.parentElement.querySelectorAll(":scope > " + ancTag);
                        for (let k = 0; k < sibs.length; k++) {
                            if (sibs[k] === anc) return k + 1;
                        }
                        return 0;
                    }

                    // Position of el among its DIRECT same-tag siblings under immediateParent
                    const immediateParent2 = el.parentElement;
                    let elSibPos = 0;
                    if (immediateParent2) {
                        const iSibs = immediateParent2.querySelectorAll(":scope > " + tag);
                        for (let j = 0; j < iSibs.length; j++) {
                            if (iSibs[j] === el) { elSibPos = j + 1; break; }
                        }
                    }

                    // Walk up and try progressively wider prefixes
                    let prefixParts = [];
                    let anc2 = el.parentElement;
                    let ancDepth2 = 0;
                    while (anc2 && ancDepth2 < 10) {
                        const baseToken = ancToken(anc2);
                        const nth = ancNthOfType(anc2);
                        const nthToken = (nth > 0) ? baseToken + ":nth-of-type(" + nth + ")" : baseToken;
                        // Try both: base token and nth-qualified token as the leading part
                        const tokensToTry = [];
                        if (nthToken !== baseToken) tokensToTry.push(nthToken);
                        tokensToTry.push(baseToken);

                        for (const tok of tokensToTry) {
                            const prefixWithTok = [tok, ...prefixParts].join(" ");

                            // (i) Direct-child combinator: prefix " > " tag  (if el is direct child of anc2)
                            if (anc2 === el.parentElement && elSibPos > 0) {
                                const directSel = prefixWithTok + " > " + tag + ":nth-of-type(" + elSibPos + ")";
                                try {
                                    if (document.querySelectorAll(directSel).length === 1) return directSel;
                                } catch (e) {}
                            }

                            // (ii) Descendant: prefix " " tag ":nth-of-type(elSibPos)"
                            if (elSibPos > 0) {
                                const descNthSel = prefixWithTok + " " + tag + ":nth-of-type(" + elSibPos + ")";
                                try {
                                    if (document.querySelectorAll(descNthSel).length === 1) return descNthSel;
                                } catch (e) {}
                            }

                            // (iii) Plain descendant: prefix " " tag
                            const plainSel = prefixWithTok + " " + tag;
                            try {
                                if (document.querySelectorAll(plainSel).length === 1) return plainSel;
                            } catch (e) {}
                        }

                        // Promote nth-qualified token into the prefix chain and keep climbing
                        prefixParts.unshift(nthToken);

                        // If this ancestor has an id the prefix is already maximally
                        // specific — further climbing can only introduce ambiguity.
                        if (anc2.id) break;

                        anc2 = anc2.parentElement;
                        ancDepth2++;
                    }
                    // Both fallbacks exhausted — return the ambiguous selector as an
                    // absolute last resort.  Callers should fall back to stable_id.
                }
                return selector;
            }
        }
        return tag;
    }

    // Compute iframe selector for building frame_path strings
    function iframeSelector(iframeEl, parentDoc) {
        if (iframeEl.id) return 'iframe#' + CSS.escape(iframeEl.id);
        const title = iframeEl.getAttribute('title');
        if (title) return "iframe[title='" + title.replace(/'/g, "\\'") + "']";
        // Compute 1-indexed position among sibling iframes in parent doc
        const allIframes = Array.from((parentDoc || document).querySelectorAll('iframe'));
        const idx = allIframes.indexOf(iframeEl);
        return 'iframe:nth-of-type(' + (idx + 1) + ')';
    }

    // Compute scroll_container: nearest scrollable ancestor selector, or "page"
    function computeScrollContainer(el) {
        let p = el.parentElement;
        while (p && p !== document.body && p !== document.documentElement) {
            const cs = window.getComputedStyle(p);
            const ofy = cs.overflowY;
            const ofx = cs.overflowX;
            const scrollable = (ofy === 'auto' || ofy === 'scroll' || ofx === 'auto' || ofx === 'scroll');
            if (scrollable && (p.scrollHeight > p.clientHeight || p.scrollWidth > p.clientWidth)) {
                return elementSelector(p);
            }
            p = p.parentElement;
        }
        return 'page';
    }

    // ── Brick C helpers: region detection ──

    // Fix-5b: helper — does el have >=1 input/button/textarea descendant?
    function hasFormContent(el) {
        return el.querySelector('input:not([type="hidden"]), button, textarea, select') !== null;
    }

    // Fix-5b: helper — walk up to 8 ancestors; return true if any has aria-modal="true" or role="dialog"
    function hasDialogAncestor(el) {
        let anc = el.parentElement;
        let depth = 0;
        while (anc && depth < 8) {
            const ancRole = (anc.getAttribute('role') || '').toLowerCase();
            const ancAriaModal = anc.getAttribute('aria-modal');
            if (ancRole === 'dialog' || ancAriaModal === 'true') return true;
            anc = anc.parentElement;
            depth++;
        }
        return false;
    }

    // Check if an element qualifies as a region candidate; returns kind string or null.
    // ownerDoc is the document that owns this root (for getComputedStyle scope).
    function regionKind(el) {
        const tag = el.tagName;
        const role = (el.getAttribute('role') || '').toLowerCase();
        const ariaModal = el.getAttribute('aria-modal');
        const cs = window.getComputedStyle(el);
        const pos = cs.position;
        const zi = parseInt(cs.zIndex) || 0;

        // modal: role=dialog, aria-modal=true, [class*=modal][class*=open], or fixed+z>500
        if (role === 'dialog' || ariaModal === 'true') return 'modal';
        const cls = el.className || '';
        const clsLower = typeof cls === 'string' ? cls.toLowerCase() : '';
        // Exclude backdrop/overlay elements that are not actual modals
        const isBackdrop = clsLower.includes('backdrop') || clsLower.includes('overlay-bg') ||
                           clsLower.includes('scrim') || clsLower.includes('mask');
        if (!isBackdrop && clsLower.includes('modal') &&
            (clsLower.includes('open') || el.hasAttribute('open'))) return 'modal';
        if (!isBackdrop && pos === 'fixed' && zi > 500) return 'modal';

        // Fix-5b Rule 5 — Headless UI / dialog-panel class patterns
        // Matches: headlessui-dialog-panel, modal-panel, modal-container, modal-content, etc.
        if (!isBackdrop && /dialog-panel|headlessui.*dialog|modal-panel|modal-container|modal-content/i.test(clsLower)) return 'modal';

        // Fix-5b v2 — Match modal panel by ID prefix pattern (real YC production uses
        // Tailwind-only classNames; the only distinguishing feature is the element ID).
        // Anchored with ^ or hyphen-prefix to avoid false positives on arbitrary IDs.
        const elId = el.id || '';
        if (!isBackdrop && elId && /^headlessui-dialog|^headlessui-panel|^radix-dialog|^radix-modal|^portal-|-dialog-panel-|-modal-panel-/.test(elId)) return 'modal';

        // Fix-5b Rule 7 — Portal roots (headlessui-portal, radix-portal, react-aria-portal, etc.)
        const hasPortalAttr = el.hasAttribute('data-headlessui-portal') ||
            /^headlessui-portal|^radix-portal|^react-aria-portal|^portal-root/i.test(elId);
        if (!hasPortalAttr) {
            // Check data-*-portal attributes (any attribute ending in -portal)
            for (const attr of el.attributes) {
                if (attr.name.startsWith('data-') && attr.name.endsWith('-portal')) {
                    return 'modal';
                }
            }
        }
        if (hasPortalAttr && hasFormContent(el)) return 'modal';

        // Fix-5b Rule 6 — aria-modal in ancestry chain (element is a container div with form content)
        // Only applies to plain div/section/article containers (not already-typed elements)
        if (tag === 'DIV' || tag === 'SECTION' || tag === 'ARTICLE') {
            if (!isBackdrop && hasFormContent(el) && hasDialogAncestor(el)) return 'modal';
        }

        // Fix-5b Rule 8 — Fixed-positioned overlay with form content (lowered z-index threshold)
        // Catches CSS-only modals with z-index > 0 (headless-ui portals often use z-10 to z-50)
        if (!isBackdrop && pos === 'fixed' && zi > 0 && hasFormContent(el)) return 'modal';

        // form: <FORM> with >= 2 descendant inputs
        if (tag === 'FORM') {
            const inps = el.querySelectorAll('input:not([type="hidden"]), textarea, select');
            if (inps.length >= 2) return 'form';
            return null;
        }

        // nav
        if (tag === 'NAV' || role === 'navigation') return 'nav';

        // footer
        if (tag === 'FOOTER' || role === 'contentinfo') return 'footer';

        // sidebar
        if (tag === 'ASIDE' || clsLower.includes('sidebar')) return 'sidebar';

        // overlay: fixed or absolute, z-index strictly greater than parent's effective z-index
        // "parent's effective z-index": the z-index of the nearest positioned ancestor.
        // If no positioned ancestor or parent z-index is auto/0, any z-index > 0 qualifies.
        if (pos === 'fixed' || pos === 'absolute') {
            if (zi > 0) {
                let parentZi = 0;
                let anc = el.parentElement;
                while (anc && anc !== document.documentElement) {
                    const ancCs = window.getComputedStyle(anc);
                    const ancPos = ancCs.position;
                    if (ancPos === 'relative' || ancPos === 'absolute' ||
                        ancPos === 'fixed' || ancPos === 'sticky') {
                        const ancZi = parseInt(ancCs.zIndex) || 0;
                        parentZi = ancZi;
                        break;
                    }
                    anc = anc.parentElement;
                }
                if (zi > parentZi) return 'overlay';
            }
        }

        return null;
    }

    // Walk ancestors of el (up to frame/shadow root boundary) and return the
    // selector of the first ancestor that matches a region kind. Returns null if none.
    // frameRoot is the Document or ShadowRoot that bounds the walk.
    function computeRegionSelector(el, frameRoot) {
        let anc = el.parentElement;
        while (anc && anc !== frameRoot && anc !== document.documentElement &&
               anc !== document.body) {
            // ShadowRoot boundary: parentElement returns null inside shadow roots
            if (anc.nodeType !== 1) break;
            const kind = regionKind(anc);
            if (kind !== null) {
                return blockerSelector(anc);
            }
            anc = anc.parentElement;
        }
        return null;
    }

    // Collect region candidates from a root (document or shadow root).
    // Appends to result.region_candidates.
    function collectRegions(root, ctx) {
        // Query all elements that could be regions.
        // Fix-5b: extended selector includes headless-ui dialog-panel patterns and portal roots.
        const regionEls = root.querySelectorAll(
            'form, nav, footer, aside, dialog, [role="dialog"], [role="navigation"], ' +
            '[role="contentinfo"], [aria-modal="true"], ' +
            '[class*="modal"]:not(button):not(a):not(input):not(span), ' +
            '[class*="sidebar"]:not(button):not(a):not(input):not(span), ' +
            '[class*="overlay"]:not(button):not(a):not(input):not(span), ' +
            '[class*="dialog-panel"]:not(button):not(a):not(input):not(span), ' +
            '[class*="Dialog"]:not(button):not(a):not(input):not(span), ' +
            '[data-headlessui-portal], [id^="headlessui-portal"], ' +
            '[id^="radix-portal"], [id^="react-aria-portal"], [id^="portal-root"], ' +
            '[id^="headlessui-dialog"], [id^="headlessui-panel"], ' +
            '[id^="radix-dialog"], [id^="radix-modal"], [id^="portal-"], ' +
            '*[style*="position"]'
        );

        // Fix-5b: track detected element references to prevent identical-element duplicates.
        // Note: we intentionally allow BOTH an outer dialog wrapper AND an inner panel
        // to be detected as separate modal regions. The Fix-5 transitive gather in
        // stealth_browser._gather_transitive_element_ids then collects elements from
        // panel sub-regions when scope="active_modal" is requested. This is the correct
        // architecture: outer dialog wins active-region resolution (largest bbox), panel
        // holds the direct element_ids, transitive gather bridges them.
        const pushedEls = new Set();  // prevent same DOM element from being pushed twice

        for (const el of regionEls) {
            const kind = regionKind(el);
            if (kind === null) continue;

            // Dedup: skip if this exact element was already pushed (querySelectorAll
            // shouldn't return duplicates, but guard anyway due to multi-selector union)
            if (pushedEls.has(el)) continue;

            // For forms: skip isVisible check on the form container itself since
            // forms may have 0x0 bbox when using absolute child positioning.
            // Instead check that they have >= 2 visible descendant inputs.
            if (kind === 'form') {
                const inps = el.querySelectorAll('input:not([type="hidden"]), textarea, select');
                let visCount = 0;
                for (const inp of inps) {
                    if (isVisible(inp)) { visCount++; if (visCount >= 2) break; }
                }
                if (visCount < 2) continue;
                // Use a union bbox of visible children as the region bbox
                let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
                const allDescendants = el.querySelectorAll('input:not([type="hidden"]), textarea, select, button');
                for (const desc of allDescendants) {
                    if (!isVisible(desc)) continue;
                    const dr = desc.getBoundingClientRect();
                    if (dr.left < minX) minX = dr.left;
                    if (dr.top < minY) minY = dr.top;
                    if (dr.right > maxX) maxX = dr.right;
                    if (dr.bottom > maxY) maxY = dr.bottom;
                }
                const bbox = (minX === Infinity) ? [0, 0, 0, 0] : [minX, minY, maxX - minX, maxY - minY];
                const cs = window.getComputedStyle(el);
                const zi = parseInt(cs.zIndex) || 0;
                const selector = blockerSelector(el);
                result.region_candidates.push({
                    kind: kind,
                    selector: selector,
                    bbox: bbox,
                    z_index: zi,
                    frame_path: ctx.frame_path,
                    shadow_host: ctx.shadow_host,
                });
                pushedEls.add(el);
                continue;
            }

            if (!isVisible(el)) continue;
            const bbox = computeBbox(el);
            const cs = window.getComputedStyle(el);
            const zi = parseInt(cs.zIndex) || 0;
            const selector = blockerSelector(el);
            result.region_candidates.push({
                kind: kind,
                selector: selector,
                bbox: bbox,
                z_index: zi,
                frame_path: ctx.frame_path,
                shadow_host: ctx.shadow_host,
            });
            pushedEls.add(el);
        }
    }

    // ── Fix-14: tab-order key helper ──
    // Returns [bucket, tiebreak] where bucket: 0=positive-tabindex, 1=natural-tabbable, 2=tabindex -1, 3=disabled
    function tabOrderKey(el) {
        const isDisabled = el.disabled || el.getAttribute('aria-disabled') === 'true';
        if (isDisabled) return [3, 0];
        const ti = el.getAttribute('tabindex');
        if (ti !== null) {
            const n = parseInt(ti, 10);
            if (n > 0) return [0, n];
            if (n === 0) return [1, 0];
            return [2, 0];
        }
        const tag = el.tagName.toLowerCase();
        if (['input', 'button', 'select', 'textarea'].includes(tag)) return [1, 0];
        if (tag === 'a' && el.hasAttribute('href')) return [1, 0];
        return [2, 0];
    }

    // Recursively scan a document root (main doc, iframe doc, or shadow root)
    // ctx = { frame_path: str, shadow_host: str|null }
    // depth = iframe recursion depth (max 3)
    // ownerDoc = the document that owns this root (for elementFromPoint)
    function scanRoot(root, ctx, depth, ownerDoc) {
        const doc = ownerDoc || document;

        // ── Brick C: collect region candidates for this root ──
        collectRegions(root, ctx);

        // ── Buttons ──
        const btnEls = root.querySelectorAll('a, button, [role="button"]');
        for (const el of btnEls) {
            if (!isVisible(el)) continue;
            const text = (el.textContent || '').trim().substring(0, 80);
            if (!text) continue;
            const r = el.getBoundingClientRect();
            // closest() only works within same tree; in shadow roots parentElement chain is within shadow
            const nav = el.closest('nav') || el.closest('header');

            const bbox = computeBbox(el);
            const topmostResult = computeIsTopmost(el, r, doc);
            const isTopmost = topmostResult.is_topmost;
            let blockedBy = null;
            let isTopmostReason = null;
            if (isTopmost === false) {
                blockedBy = blockerSelector(topmostResult.hit);
                isTopmostReason = 'covered';
            } else if (isTopmost === null) {
                isTopmostReason = topmostResult.reason || 'off_viewport';
            }
            const isClickable = computeIsClickable(el);
            const signature = computeSignature(el, r);
            const scrollContainer = computeScrollContainer(el);

            const regionSel = computeRegionSelector(el, root);
            const entry = {
                text: text,
                x: r.x + r.width / 2,
                y: r.y + r.height / 2,
                in_nav: !!(nav && r.top < 100),
                href: el.getAttribute('href') || '',
                tag: el.tagName.toLowerCase(),
                bbox: bbox,
                is_topmost: isTopmost,
                blocked_by: blockedBy,
                is_clickable: isClickable,
                selector: elementSelector(el),
                signature: signature,
                frame_path: ctx.frame_path,
                shadow_host: ctx.shadow_host,
                scroll_container: scrollContainer,
                region_selector: regionSel,
                _tab_key: tabOrderKey(el),
            };
            if (isTopmostReason !== null) {
                entry.is_topmost_reason = isTopmostReason;
            }
            result.buttons.push(entry);
        }

        // ── Fix-10: Validation state helper ──
        function computeValidation(el) {
            const ariaInvalid = el.getAttribute('aria-invalid');
            let state = 'unknown';
            if (ariaInvalid === 'true') state = 'invalid';
            else if (ariaInvalid === 'false') state = 'valid';

            let message = null;
            const errId = el.getAttribute('aria-errormessage');
            if (errId) {
                const errEl = document.getElementById(errId);
                if (errEl) message = (errEl.textContent || '').trim().slice(0, 200);
            }
            if (!message && state === 'invalid') {
                const parent = el.closest('label, div, fieldset') || el.parentElement;
                if (parent) {
                    const alert = parent.querySelector('[role="alert"]');
                    if (alert) message = (alert.textContent || '').trim().slice(0, 200);
                }
            }

            if (state === 'unknown' && !message) return null;
            return { state: state, message: message };
        }

        // ── Fix-11: aria-describedby helper text ──
        function computeHelperText(el) {
            const ids = (el.getAttribute('aria-describedby') || '').trim();
            if (!ids) return null;
            const parts = [];
            ids.split(/\s+/).forEach(id => {
                const target = document.getElementById(id);
                if (target) {
                    const t = (target.textContent || '').trim();
                    if (t) parts.push(t);
                }
            });
            if (!parts.length) return null;
            return parts.join(' ').slice(0, 200);
        }

        // ── Inputs ──
        const inputEls = root.querySelectorAll('input, textarea, select');
        for (const el of inputEls) {
            if (!isVisible(el)) continue;
            if (el.type === 'hidden') continue;
            let label = '';
            label = el.getAttribute('aria-label') || '';
            if (!label && el.id) {
                const lbl = root.querySelector('label[for="' + CSS.escape(el.id) + '"]');
                if (lbl) label = (lbl.textContent || '').trim();
            }
            if (!label) label = el.getAttribute('placeholder') || '';
            if (!label) label = el.getAttribute('name') || '';

            const selector = elementSelector(el);

            const inpRect = el.getBoundingClientRect();
            const inpBbox = computeBbox(el);
            const inpTopmostResult = computeIsTopmost(el, inpRect, doc);
            const inpIsTopmost = inpTopmostResult.is_topmost;
            let inpBlockedBy = null;
            let inpIsTopmostReason = null;
            if (inpIsTopmost === false) {
                inpBlockedBy = blockerSelector(inpTopmostResult.hit);
                inpIsTopmostReason = 'covered';
            } else if (inpIsTopmost === null) {
                inpIsTopmostReason = inpTopmostResult.reason || 'off_viewport';
            }
            const inpIsClickable = computeIsClickable(el);
            const inpSignature = computeSignature(el, inpRect);
            const inpScrollContainer = computeScrollContainer(el);

            const inpRegionSel = computeRegionSelector(el, root);
            const inpValidation = computeValidation(el);
            const inpHelperText = computeHelperText(el);
            const inpTabKey = tabOrderKey(el);
            const inpEntry = {
                label: label.substring(0, 120),
                type: el.type || el.tagName.toLowerCase(),
                selector: selector,
                value: el.value || '',
                required: el.required || el.getAttribute('aria-required') === 'true',
                bbox: inpBbox,
                is_topmost: inpIsTopmost,
                blocked_by: inpBlockedBy,
                is_clickable: inpIsClickable,
                signature: inpSignature,
                frame_path: ctx.frame_path,
                shadow_host: ctx.shadow_host,
                scroll_container: inpScrollContainer,
                region_selector: inpRegionSel,
            };
            if (inpValidation !== null) inpEntry.validation = inpValidation;
            if (inpHelperText !== null) inpEntry.helper_text = inpHelperText;
            inpEntry._tab_key = inpTabKey;
            if (inpIsTopmostReason !== null) {
                inpEntry.is_topmost_reason = inpIsTopmostReason;
            }
            result.inputs.push(inpEntry);
        }

        // ── Modals / Dialogs ──
        const modalEls = root.querySelectorAll(
            'dialog[open], [role="dialog"], ' +
            '[class*="modal"]:not([class*="modal-backdrop"]):not(button):not(a):not(input):not(span), ' +
            '[class*="Modal"]:not([class*="ModalBackdrop"]):not(button):not(a):not(input):not(span), ' +
            '[data-testid*="modal"]'
        );
        for (const el of modalEls) {
            if (!isVisible(el)) continue;
            const inputs_inside = el.querySelectorAll('input:not([type="hidden"]), textarea, select');
            let visible_inputs = 0;
            for (const inp of inputs_inside) {
                if (isVisible(inp)) visible_inputs++;
            }
            const title_el = el.querySelector('h1, h2, h3, [class*="title"], [class*="Title"]');

            const modalRect = el.getBoundingClientRect();
            const modalBbox = computeBbox(el);
            const modalTopmostResult = computeIsTopmost(el, modalRect, doc);
            const modalIsTopmost = modalTopmostResult.is_topmost;
            let modalBlockedBy = null;
            let modalIsTopmostReason = null;
            if (modalIsTopmost === false) {
                modalBlockedBy = blockerSelector(modalTopmostResult.hit);
                modalIsTopmostReason = 'covered';
            } else if (modalIsTopmost === null) {
                modalIsTopmostReason = modalTopmostResult.reason || 'off_viewport';
            }
            const modalIsClickable = computeIsClickable(el);
            const modalSignature = computeSignature(el, modalRect);
            const modalScrollContainer = computeScrollContainer(el);

            const modalEntry = {
                has_form: visible_inputs >= 2,
                title: title_el ? (title_el.textContent || '').trim().substring(0, 100) : '',
                input_count: visible_inputs,
                bbox: modalBbox,
                is_topmost: modalIsTopmost,
                blocked_by: modalBlockedBy,
                is_clickable: modalIsClickable,
                selector: elementSelector(el),
                signature: modalSignature,
                frame_path: ctx.frame_path,
                shadow_host: ctx.shadow_host,
                scroll_container: modalScrollContainer,
                region_selector: null,
            };
            if (modalIsTopmostReason !== null) {
                modalEntry.is_topmost_reason = modalIsTopmostReason;
            }
            result.modals.push(modalEntry);
        }

        // ── Dropdowns (visible listboxes / menus) ──
        // Phase 2 widening:
        //  - cap raised 5 → 50 (consumers may walk much deeper into virtualized lists)
        //  - per-option `in_viewport` flag: option's bbox overlaps the LISTBOX's
        //    visible rect (not the page viewport — virtualized listboxes have their
        //    own scroll container; options below the fold of the listbox are NOT
        //    in_viewport even if they're inside the page viewport).
        //  - `options` shape: list[{text, in_viewport}] (was list[str])
        //  - additive `option_texts: list[str]` for backwards-compat with consumers
        //    that join `options` as strings (e.g. stealth_browser.py:1134).
        const ddEls = root.querySelectorAll(
            '[role="listbox"], [role="menu"], [class*="dropdown"]:not(button):not(a), ' +
            '[class*="autocomplete"], [class*="suggestions"], .pac-container'
        );
        for (const el of ddEls) {
            if (!isVisible(el)) continue;
            const items = el.querySelectorAll('[role="option"], li, [class*="item"], [class*="option"]');
            const listboxRect = el.getBoundingClientRect();
            const options = [];
            const option_texts = [];
            for (let i = 0; i < Math.min(50, items.length); i++) {
                const t = (items[i].textContent || '').trim().substring(0, 80);
                if (!t) continue;
                const ir = items[i].getBoundingClientRect();
                // in_viewport: option bbox overlaps listbox's visible rect.
                // Tolerate zero-size listbox by treating "no overlap test possible"
                // as in_viewport=true so we don't regress non-virtualized dropdowns.
                let inViewport = true;
                if (listboxRect.width > 0 && listboxRect.height > 0) {
                    inViewport = !(
                        ir.right < listboxRect.left ||
                        ir.left > listboxRect.right ||
                        ir.bottom < listboxRect.top ||
                        ir.top > listboxRect.bottom
                    );
                }
                options.push({ text: t, in_viewport: inViewport });
                option_texts.push(t);
            }
            result.dropdowns.push({
                option_count: items.length,
                options: options,
                option_texts: option_texts,
                y: listboxRect.y,
                selector: elementSelector(el),
                frame_path: ctx.frame_path,
                shadow_host: ctx.shadow_host,
            });
        }

        // ── Phase 4.1: Fieldsets (tag + legend_text for RegionDetector) ──
        const fieldsetEls = root.querySelectorAll ? Array.from(root.querySelectorAll('fieldset')) : [];
        for (const fs of fieldsetEls) {
            if (!isVisible(fs)) continue;
            const fsRect = fs.getBoundingClientRect();
            if (fsRect.width < 10 || fsRect.height < 10) continue;
            const legend = fs.querySelector('legend');
            const legendText = legend ? (legend.textContent || '').trim().slice(0, 200) : null;
            result.fieldsets.push({
                tag: 'fieldset',
                bbox: [fsRect.left, fsRect.top, fsRect.width, fsRect.height],
                legend_text: legendText,
                selector: elementSelector(fs),
                frame_path: ctx.frame_path,
                shadow_host: ctx.shadow_host,
            });
        }

        // ── Recurse into open shadow roots found in this root ──
        // Walk all elements and find those with open shadowRoot
        const allEls = root.querySelectorAll('*');
        for (const el of allEls) {
            if (el.shadowRoot) {
                // Open shadow root — recurse with updated shadow_host context
                const hostSel = elementSelector(el);
                const shadowCtx = { frame_path: ctx.frame_path, shadow_host: hostSel };
                scanRoot(el.shadowRoot, shadowCtx, depth, doc);
            }
        }

        // ── Recurse into same-origin iframes (only from real document roots, not shadow roots) ──
        // Shadow roots don't contain iframes in practice; this guard prevents double-walking
        if (root.querySelectorAll && root !== document && typeof root.querySelector === 'function') {
            // Check if this root is a Document (has documentElement) vs ShadowRoot
            // ShadowRoot does NOT have .documentElement
            if (!root.documentElement) {
                // This is a shadow root — skip iframe walk (handled by the caller)
                return;
            }
        }
        if (depth >= 3) return;

        // Walk iframes in this document root
        const iframeEls = root.querySelectorAll('iframe');
        for (const iframe of iframeEls) {
            let iframeDoc = null;
            try {
                iframeDoc = iframe.contentDocument;
            } catch (e) {
                iframeDoc = null;
            }

            const iframeSel = iframeSelector(iframe, root);
            const childFramePath = ctx.frame_path + ' > ' + iframeSel;

            if (!iframeDoc) {
                // Cross-origin or inaccessible — emit synthetic boundary entry
                const iframeRect = iframe.getBoundingClientRect();
                result.modals.push({
                    kind: 'iframe_boundary',
                    frame_path: childFramePath,
                    accessible: false,
                    reason: 'cross_origin',
                    has_form: false,
                    title: '',
                    input_count: 0,
                    bbox: [iframeRect.left, iframeRect.top, iframeRect.width, iframeRect.height],
                    is_topmost: null,
                    blocked_by: null,
                    is_clickable: false,
                    signature: '',
                    shadow_host: ctx.shadow_host,
                    scroll_container: 'page',
                });
                continue;
            }

            // Same-origin — recurse
            const iframeCtx = { frame_path: childFramePath, shadow_host: null };
            scanRoot(iframeDoc, iframeCtx, depth + 1, iframeDoc);
        }
    }

    // ── Main scan: start from main document ──
    const mainCtx = { frame_path: 'main', shadow_host: null };
    scanRoot(document, mainCtx, 0, document);

    // ── CAPTCHA detection (main doc only) ──
    const hcaptcha = document.querySelector('[data-sitekey].h-captcha, div.h-captcha[data-sitekey]');
    if (hcaptcha) {
        result.captcha = {type: 'hcaptcha'};
    } else {
        const hframe = document.querySelector('iframe[src*="hcaptcha.com"]');
        if (hframe) result.captcha = {type: 'hcaptcha'};
    }
    if (!result.captcha) {
        const turnstile = document.querySelector('.cf-turnstile[data-sitekey]');
        if (turnstile) result.captcha = {type: 'turnstile'};
    }

    // ── Page type classification ──
    const urlLower = location.href.toLowerCase();
    const titleLower = (document.title || '').toLowerCase();
    const bodyText = (document.body ? document.body.innerText || '' : '').substring(0, 3000).toLowerCase();

    // Auth page?
    const authPatterns = ['login', 'signin', 'sign-in', 'sign in', 'log in',
                          'signup', 'sign-up', 'sign up', 'create account',
                          'register', 'forgot password', 'reset password'];
    const hasAuthUrl = authPatterns.some(p => urlLower.includes(p));
    const hasAuthTitle = authPatterns.some(p => titleLower.includes(p));
    // Check for password fields (strong auth signal)
    const passwordField = document.querySelector('input[type="password"]:not([style*="display:none"])');
    if (hasAuthUrl || (hasAuthTitle && passwordField)) {
        result.page_type = 'auth';
    }
    // Error page?
    else if (titleLower.includes('404') || titleLower.includes('not found') ||
             titleLower.includes('error') || bodyText.includes('page not found')) {
        result.page_type = 'error';
    }
    else {
        // Listing board? (many repeating "View job" / "Apply" cards outside nav).
        // Check BEFORE form classification so filter sidebars don't steal a listing.
        const listingKeywords = ['view job', 'view role', 'view position',
                                 'apply now', 'see job', 'see role', 'see details'];
        const listingButtonCount = result.buttons.filter(b => {
            if (b.in_nav) return false;
            const t = (b.text || '').toLowerCase().trim();
            return listingKeywords.some(k => t === k || t === k + ' ›' || t === k + ' >');
        }).length;
        // URL hint uses pathname-END matching so a single posting like
        // `/jobs/KMtdgpo-full-stack-...` does NOT count as a board hint.
        // Only paths that TERMINATE at a board level count: `/companies`,
        // `/companies/`, `/jobs`, `/jobs/`, etc.
        const boardPaths = ['/companies', '/jobs', '/directory',
                            '/board', '/listings', '/careers'];
        const pathname = (location.pathname || '').toLowerCase().replace(/\/+$/, '');
        const listingUrlHint = boardPaths.some(p => pathname === p || pathname.endsWith(p));
        // Strong signal: 4+ repeating "view job" buttons (board-scale card grid).
        // Or: 3+ on a URL whose path terminates at a board directory.
        // This prevents a "related roles" sidebar (2-3 buttons) on a single
        // posting at `/jobs/<slug>` from being misclassified as a listing.
        if (listingButtonCount >= 4 ||
            (listingButtonCount >= 3 && listingUrlHint)) {
            result.page_type = 'listing';
        }
        // Form page? (many visible inputs, likely already on the application form)
        else if (result.inputs.length >= 4) {
            result.page_type = 'form';
        }
        // Job posting? (has job-related keywords, few inputs)
        else if (bodyText.includes('apply') || bodyText.includes('job') ||
                 bodyText.includes('position') || bodyText.includes('role') ||
                 urlLower.includes('job') || urlLower.includes('career')) {
            result.page_type = 'job_posting';
        }
    }

    // ── Fix-9: canvas-dominance detection (runs inside the single scanner eval) ──
    {
        const canvases = document.querySelectorAll('canvas');
        if (canvases.length > 0) {
            const vw = window.innerWidth || 1280;
            const vh = window.innerHeight || 800;
            const viewportArea = vw * vh;
            let maxAreaPct = 0.0;
            for (const c of canvases) {
                const r = c.getBoundingClientRect();
                const area = Math.max(0, r.width) * Math.max(0, r.height);
                const pct = viewportArea > 0 ? area / viewportArea : 0;
                if (pct > maxAreaPct) maxAreaPct = pct;
            }
            result.canvas_info = {
                has_large: maxAreaPct > 0.5,
                area_pct: maxAreaPct,
            };
        }
    }

    // ── Fix-13: Multi-step form awareness ──
    function computeMultiStep() {
        // Pattern 1: aria-current="step"
        const ariaSteps = Array.from(document.querySelectorAll('[aria-current="step"]'));
        if (ariaSteps.length) {
            const cur = ariaSteps[0];
            const parent = cur.parentElement;
            if (parent) {
                const siblings = Array.from(parent.children).filter(c =>
                    c.hasAttribute('aria-current') || c.getAttribute('role') === 'tab' || /step/i.test(c.className || '')
                );
                const idx = siblings.indexOf(cur);
                if (idx >= 0 && siblings.length > 1) {
                    const label = (cur.textContent || '').trim().slice(0, 80);
                    return { current: idx + 1, total: siblings.length, label: label || null };
                }
            }
        }

        // Pattern 2: role="progressbar" with aria-valuenow + aria-valuemax
        const pbar = document.querySelector('[role="progressbar"][aria-valuenow][aria-valuemax]');
        if (pbar) {
            const cur = parseInt(pbar.getAttribute('aria-valuenow'), 10);
            const max = parseInt(pbar.getAttribute('aria-valuemax'), 10);
            if (!isNaN(cur) && !isNaN(max) && max > 1) {
                return { current: cur, total: max, label: pbar.getAttribute('aria-label') || null };
            }
        }

        // Pattern 3: text "Step N of M" or "N / M" near top of viewport
        const candidates = document.body ? Array.from(document.body.querySelectorAll('span, div, p, h1, h2, h3, h4')) : [];
        for (const node of candidates.slice(0, 200)) {
            const text = (node.textContent || '').trim();
            if (text.length > 80) continue;
            const m1 = text.match(/Step\s+(\d+)\s+of\s+(\d+)/i);
            if (m1) {
                const c = parseInt(m1[1], 10), t = parseInt(m1[2], 10);
                if (t > 1) return { current: c, total: t, label: text.slice(0, 80) };
            }
            const m2 = text.match(/^\s*(\d+)\s*\/\s*(\d+)\s*$/);
            if (m2) {
                const c = parseInt(m2[1], 10), t = parseInt(m2[2], 10);
                if (t > 1 && t <= 20) return { current: c, total: t, label: null };
            }
        }
        return null;
    }
    result.multi_step = computeMultiStep();

    // ── Fix-14: Sort inputs and buttons by tab order, then strip helper key ──
    function tabOrderCompare(a, b) {
        const ka = a._tab_key || [2, 0];
        const kb = b._tab_key || [2, 0];
        if (ka[0] !== kb[0]) return ka[0] - kb[0];
        return ka[1] - kb[1];
    }
    result.inputs.sort(tabOrderCompare);
    result.buttons.sort(tabOrderCompare);
    for (const e of result.inputs) delete e._tab_key;
    for (const e of result.buttons) delete e._tab_key;

    return result;
}"""


class PageAwareness:
    """Stateful perception layer for a single Playwright page.

    Takes snapshots, finds apply buttons, verifies clicks, detects dropdowns.
    History is bounded to the last 20 snapshots.
    """

    def __init__(self, page):
        self.page = page
        self.history: list[PageSnapshot] = []

    async def snapshot(self) -> PageSnapshot:
        """Take a snapshot of the current page state via one JS evaluate call."""
        try:
            raw = await self.page.evaluate(_JS_SCANNER)
        except Exception as e:
            logger.warning("PageAwareness snapshot failed: %s", e)
            raw = {"url": self.page.url, "title": ""}

        snap = PageSnapshot(
            url=raw.get("url", ""),
            title=raw.get("title", ""),
            page_type=raw.get("page_type", "unknown"),
            buttons=raw.get("buttons", []),
            inputs=raw.get("inputs", []),
            modals=raw.get("modals", []),
            dropdowns=raw.get("dropdowns", []),
            fieldsets=raw.get("fieldsets", []),
            captcha=raw.get("captcha"),
            region_candidates=raw.get("region_candidates", []),
            canvas_info=raw.get("canvas_info"),
            multi_step=raw.get("multi_step"),
            timestamp=time.time(),
        )

        self.history.append(snap)
        if len(self.history) > MAX_HISTORY:
            self.history = self.history[-MAX_HISTORY:]

        return snap

    async def find_apply_button(self) -> Optional[dict]:
        """Find the best 'Apply' button on the page.

        1. snapshot()
        2. Filter buttons where 'apply' in text (case-insensitive)
        3. Exclude in_nav=True
        4. Rank: 'apply to role' > 'apply for this job' > 'apply now' > 'apply'
        5. Prefer <button> over <a>, prefer non-href over href
        6. Return highest-confidence match or None
        """
        snap = await self.snapshot()

        # Rank phrases — higher index = higher priority
        rank_phrases = [
            "apply",
            "apply now",
            "apply for this job",
            "apply for this position",
            "apply to role",
            "apply to this role",
        ]

        candidates = []
        for btn in snap.buttons:
            text_lower = btn.get("text", "").lower()
            if "apply" not in text_lower:
                continue
            if btn.get("in_nav"):
                continue

            # Score based on text specificity
            score = 0
            for i, phrase in enumerate(rank_phrases):
                if phrase in text_lower:
                    score = max(score, (i + 1) * 10)

            # Prefer <button> over <a> (modal trigger vs navigation)
            if btn.get("tag") == "button":
                score += 5
            # Prefer buttons without href (more likely a modal trigger)
            if not btn.get("href") or btn["href"] == "#":
                score += 3

            candidates.append({
                "text": btn["text"],
                "x": btn["x"],
                "y": btn["y"],
                "tag": btn.get("tag", ""),
                "score": score,
            })

        if not candidates:
            return None

        candidates.sort(key=lambda c: -c["score"])
        best = candidates[0]
        logger.info(
            "find_apply_button: best='%s' score=%d (of %d candidates)",
            best["text"][:40], best["score"], len(candidates),
        )

        # Tag the chosen element with a data attribute so click_and_verify()
        # can re-locate it unambiguously after scrolling.  The tag uses the
        # button's exact text + position to avoid hitting a same-text twin
        # (e.g. nav "Apply" vs body "Apply").
        try:
            await self.page.evaluate(
                """(args) => {
                    // Clear any previous tag
                    const old = document.querySelector('[data-pa-target]');
                    if (old) old.removeAttribute('data-pa-target');

                    const els = document.querySelectorAll('a, button, [role="button"]');
                    let best = null;
                    let bestDist = Infinity;
                    for (const el of els) {
                        const t = (el.textContent || '').trim();
                        if (t !== args.text) continue;
                        const r = el.getBoundingClientRect();
                        // Match by position (closest to the snapshot coords)
                        const dx = (r.x + r.width/2) - args.x;
                        const dy = (r.y + r.height/2) - args.y;
                        const dist = dx*dx + dy*dy;
                        if (dist < bestDist) {
                            bestDist = dist;
                            best = el;
                        }
                    }
                    if (best) best.setAttribute('data-pa-target', '1');
                }""",
                {"text": best["text"], "x": best["x"], "y": best["y"]},
            )
        except Exception as e:
            logger.debug("find_apply_button: tagging failed (%s)", e)

        return best

    async def click_and_verify(
        self, target: dict, expect: str, timeout: float = 5.0
    ) -> bool:
        """Click a target and verify the expected outcome.

        target: dict with x, y coordinates (from find_apply_button)
        expect: 'modal_opens' | 'page_navigates' | 'dropdown_appears'
        timeout: max seconds to wait for expected change

        Snapshot before → scroll into view → re-locate with fresh viewport
        coords → human_click → poll snapshot every 0.5s until expected
        change or timeout.
        """
        from applicator.human_behavior import human_mouse_move, random_delay

        before = await self.snapshot()

        # Re-locate the target via the data-pa-target attribute that
        # find_apply_button() pinned to the chosen DOM element.
        # This avoids text-matching ambiguity (e.g. nav "Apply" vs body "Apply").
        click_x, click_y = target["x"], target["y"]
        try:
            # scrollIntoView on the tagged element, then read fresh viewport rect
            await self.page.evaluate(
                """() => {
                    const el = document.querySelector('[data-pa-target]');
                    if (el) el.scrollIntoView({behavior: 'smooth', block: 'center'});
                }""",
            )
            await asyncio.sleep(0.6)  # wait for smooth scroll to settle

            # Re-read rect AFTER scroll has settled
            fresh = await self.page.evaluate(
                """() => {
                    const el = document.querySelector('[data-pa-target]');
                    if (!el) return null;
                    const r = el.getBoundingClientRect();
                    return {x: r.x + r.width / 2, y: r.y + r.height / 2};
                }""",
            )
            if fresh:
                click_x, click_y = fresh["x"], fresh["y"]
                logger.debug(
                    "click_and_verify: re-located tagged element at (%.0f, %.0f)",
                    click_x, click_y,
                )
        except Exception as e:
            logger.debug("click_and_verify: scroll/re-locate failed (%s), using original coords", e)

        # Move mouse and click at the fresh coordinates
        await human_mouse_move(self.page, click_x, click_y)
        await random_delay(0.2, 0.4)
        await self.page.mouse.click(click_x, click_y)

        # Poll for expected change
        deadline = time.time() + timeout
        while time.time() < deadline:
            await asyncio.sleep(0.5)
            after = await self.snapshot()

            if expect == "modal_opens":
                if len(after.modals) > len(before.modals):
                    logger.info("click_and_verify: modal opened (before=%d, after=%d)",
                                len(before.modals), len(after.modals))
                    return True
                # Also check if input count jumped (modal rendered with form)
                if len(after.inputs) > len(before.inputs) + 2:
                    logger.info("click_and_verify: inputs jumped %d→%d (modal likely opened)",
                                len(before.inputs), len(after.inputs))
                    return True

            elif expect == "page_navigates":
                if after.url != before.url:
                    logger.info("click_and_verify: page navigated to %s", after.url[:80])
                    return True

            elif expect == "dropdown_appears":
                if len(after.dropdowns) > len(before.dropdowns):
                    logger.info("click_and_verify: dropdown appeared")
                    return True

        # Timeout — log what DID happen
        after = await self.snapshot()
        logger.warning(
            "click_and_verify: expected '%s' but timed out. "
            "modals: %d→%d, inputs: %d→%d, url: %s→%s",
            expect,
            len(before.modals), len(after.modals),
            len(before.inputs), len(after.inputs),
            before.url[:40], after.url[:40],
        )
        return False

    async def is_on_auth_page(self) -> bool:
        """Check if the current page is a login/signup/auth page."""
        snap = self.history[-1] if self.history else await self.snapshot()
        return snap.page_type == "auth"

    async def detect_autocomplete(self) -> Optional[dict]:
        """Detect a newly appeared autocomplete dropdown.

        Compares current snapshot's dropdowns against the prior snapshot.
        Uses _text_confidence() from human_behavior.py for matching.

        Phase 2: also detects cascade-dirty inputs — fields whose `value` went
        from non-empty in the prior snapshot to empty in the current snapshot
        (signature of React/Oracle ADF cross-field clears).

        Returns {option_count, options, y, cascade_dirty} when a new dropdown
        appeared, or {cascade_dirty: [...]} when only cascade wipes are
        detected (no new dropdown), or None when neither.
        """
        current = await self.snapshot()

        # ── cascade_dirty: prior non-empty values that went empty ──
        # Mirror the same prior-snapshot lookup the dropdown diff uses
        # (self.history[-2] when at least two snapshots exist). The current
        # snapshot, having just been appended by self.snapshot(), is at [-1].
        cascade_dirty: list = []
        prior_snap = None
        if len(self.history) >= 2:
            prior_snap = self.history[-2]
        if prior_snap is not None:
            prior_input_values: dict = {}
            for inp in getattr(prior_snap, "inputs", []) or []:
                sel = inp.get("selector") if isinstance(inp, dict) else None
                val = inp.get("value") if isinstance(inp, dict) else None
                if sel and val:
                    prior_input_values[sel] = val
            for inp in getattr(current, "inputs", []) or []:
                if not isinstance(inp, dict):
                    continue
                sel = inp.get("selector")
                if not sel or sel not in prior_input_values:
                    continue
                cur_val = inp.get("value") or ""
                if cur_val == "":
                    cascade_dirty.append(sel)

        if not current.dropdowns:
            if cascade_dirty:
                return {
                    "option_count": 0,
                    "options": [],
                    "y": 0,
                    "cascade_dirty": cascade_dirty,
                }
            return None

        # Find dropdowns that weren't in the prior snapshot
        prior_count = 0
        if prior_snap is not None:
            prior_count = len(prior_snap.dropdowns)

        if len(current.dropdowns) <= prior_count:
            if cascade_dirty:
                return {
                    "option_count": 0,
                    "options": [],
                    "y": 0,
                    "cascade_dirty": cascade_dirty,
                }
            return None

        # The newest dropdown is the one that just appeared
        newest = current.dropdowns[-1]

        return {
            "option_count": newest.get("option_count", 0),
            "options": newest.get("options", []),
            "y": newest.get("y", 0),
            "cascade_dirty": cascade_dirty,
        }
