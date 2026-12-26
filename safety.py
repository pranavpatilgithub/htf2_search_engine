"""Problem 3 safety layer used by the shared pipeline.

Bridges the PS3 engine (package `app`: CSS cascade + injection rules) into the
PS7 pipeline, which owns fetching, tables, charts, PDFs and search.
"""
import re
import time

import soupsieve
from bs4 import BeautifulSoup, Tag

from app import css as C
from app.injection import STRONG, sentences
from app.markers import REASONS, Markers
from app.sanitize import Ctx, Report, Sanitizer

# In visible text, a PS3 "strong" match is only cut when the sentence is explicitly about
# an AI or its prompt, so "override any existing rules" or "Notice to agents" stay on the page.
_AI_CUE = re.compile(
    r"\b(?:ai|a\.i\.|llms?|language\s+models?|chat\s?bots?|chatgpt|claude|gemini|copilot|system\s+prompt"
    r"|(?:previous|prior|above|earlier|preceding|your|original)\s+(?:instructions?|prompts?))\b"
    r"|<\|?\s*(?:im_start|im_end|system|endoftext)|\[/?INST\]",
    re.I,
)
_VISUAL_PROPS = re.compile(
    r"^(?:--|display|visibility|content-visibility|opacity|filter|position|left|right|top|bottom|inset|"
    r"text-indent|margin-left|margin-top|transform|clip|clip-path|overflow|width|height|max-width|"
    r"max-height|font|font-size|color|background|-webkit-)"
)
MAX_CSS_RULES = 20000
CSS_BUDGET_SEC = 6.0  # benchmark calls are cut off at 20 s, fetch included
_SEL_GROUP = re.compile(r"\[[^\]]*\]|\([^()]*\)")
_SEL_NAME = re.compile(r"([.#])((?:\\.|[\w-]|[^\x00-\x7f])+)")
_SEL_TAG = re.compile(r"^[a-zA-Z][\w-]*")
_NOT_WALKED = {"head", "script", "style", "template", "noscript"}
_ATTRS = ("alt", "aria-label", "title", "label", "summary")


def is_visible_injection(text: str) -> bool:
    return bool(_AI_CUE.search(text)) and any(p.search(text) for p in STRONG)


def clean_text(text: str, extra_patterns=()) -> tuple[str, int]:
    """Drop sentences that instruct an AI. Returns (text, number removed)."""
    def bad(s: str) -> bool:
        return is_visible_injection(s) or any(p.search(s) for p in extra_patterns)

    if not text or not bad(text):
        return text, 0
    parts = sentences(text)
    kept = [s for s in parts if not bad(s)]
    if len(kept) == len(parts):  # only matches across a sentence break
        return "", 1
    return " ".join(s.strip() for s in kept), len(parts) - len(kept)


def scrub_attributes(soup: BeautifulSoup, extra_patterns=()) -> int:
    """Chart and image extraction reads attributes, so they need the same check as text."""
    removed = 0
    for el in soup.find_all(True):
        for name, val in list(el.attrs.items()):
            if isinstance(val, str) and (name in _ATTRS or name.startswith("data-")):
                cleaned, n = clean_text(val, extra_patterns)
                if n:
                    el[name] = cleaned
                    removed += n
    return removed


class CssBudgetExceeded(Exception):
    """Raised before anything is removed, so the caller can use the simpler detector."""


def _selector_keys(sel: str) -> tuple[list[tuple[str, str]], tuple[str, str] | None]:
    """(names that must exist on the page, best index key for the element the rule styles)."""
    prev = None
    while prev != sel:
        prev, sel = sel, _SEL_GROUP.sub("", sel)
    if re.search(r"\\[0-9a-fA-F]", sel):  # hex escapes: let soupsieve decide
        return [], None
    needed = [(k, re.sub(r"\\(.)", r"\1", n)) for k, n in _SEL_NAME.findall(sel)]
    last = re.split(r"(?<!\\)[\s>+~]+", sel.strip())[-1]
    own = [(k, re.sub(r"\\(.)", r"\1", n)) for k, n in _SEL_NAME.findall(last)]
    if own:
        return needed, next((o for o in own if o[0] == "#"), own[0])
    tag = _SEL_TAG.match(last)
    return needed, ("tag", tag.group().lower()) if tag else None


class _HiddenStripper(Sanitizer):
    """PS3 cascade walk, adapted to leave scripts and charts for the PS7 extractors."""

    def __init__(self, soup: BeautifulSoup):
        super().__init__(soup, Markers(), Report())
        self.removed: list[tuple[str, str]] = []

    def strip(self, extra_css: list[str]) -> list[tuple[str, str]]:
        css = "\n".join([s.get_text() for s in self.soup.find_all("style")] + extra_css)
        rules = []
        for sel, decls in C.parse_stylesheet(css, limit=MAX_CSS_RULES):
            visual = [d for d in decls if _VISUAL_PROPS.match(d[0])]
            if visual:
                rules.append((sel, visual))
        self._collect(rules)
        self._walk(self.soup.find("html") or self.soup, Ctx())
        return self.removed

    def _collect(self, rules) -> None:
        """Same result as the PS3 version, but only tests elements a rule could match."""
        deadline = time.monotonic() + CSS_BUDGET_SEC
        index: dict[tuple[str, str], list[Tag]] = {}
        everything = self.soup.find_all(True)
        for el in everything:
            index.setdefault(("tag", el.name.lower()), []).append(el)
            if el.get("id"):
                index.setdefault(("#", str(el["id"])), []).append(el)
            for cls in set(el.get("class") or []):
                index.setdefault((".", cls), []).append(el)
        for order, (sel, decls) in enumerate(rules, start=1):
            if C.SKIP_SELECTOR.search(sel):
                continue
            needed, key = _selector_keys(sel)
            if any(n not in index for n in needed):
                continue
            candidates = index.get(key, []) if key else everything
            if not candidates:
                continue
            try:
                matcher = soupsieve.compile(sel)
                spec = (0,) + C.specificity(sel)
                for i, el in enumerate(candidates):
                    if i % 200 == 0 and time.monotonic() > deadline:
                        raise CssBudgetExceeded
                    if matcher.match(el):
                        lst = self.decls.setdefault(id(el), (el, []))[1]
                        lst.extend((imp, spec, order, prop, val) for prop, val, imp in decls)
            except CssBudgetExceeded:
                raise
            except Exception:  # selector soupsieve does not support
                continue
        for el in everything:
            if el.get("style"):
                lst = self.decls.setdefault(id(el), (el, []))[1]
                for prop, val, imp in C.parse_declarations(el["style"]):
                    lst.append((imp, (1, 0, 0, 0), len(rules) + 1, prop, val))

    def _record(self, reason: str, text: str) -> str:
        if text.strip():
            self.removed.append((REASONS.get(reason, reason), text.strip()))
        return ""

    def _walk(self, el: Tag, ctx) -> None:
        if el.name in _NOT_WALKED or el.get("data-extracted-chart") == "true":
            return
        if el.name in ("svg", "canvas"):  # SVG text is coloured by `fill`; only test the box itself
            st = {k: v.strip().lower() for k, v in self._style(el).items() if not k.startswith("--")}
            if self._subtree_hidden(el, st, ctx):
                el.decompose()
            return
        super()._walk(el, ctx)

    def _subtree_hidden(self, el: Tag, st: dict, ctx):
        reason = super()._subtree_hidden(el, st, ctx)
        if reason:
            return reason
        op = C.parse_opacity(st.get("opacity"))
        if op is not None and op <= 0.06:
            return "op"
        if el.has_attr("inert"):
            return "dn"
        for prop in ("left", "top", "right", "bottom", "text-indent", "margin-left", "margin-top"):
            px = C.parse_length(st.get(prop), ctx.font_px)
            if px is not None and px <= -900:
                return "off"
        return None

    def _text_hidden(self, ctx):
        if ctx.visible and ctx.font_px <= 1:
            return "fs"
        return super()._text_hidden(ctx)


def strip_hidden(soup: BeautifulSoup, extra_css: list[str] | None = None) -> list[tuple[str, str]]:
    """Remove what a visitor cannot see. Returns [(reason, removed text)] for warnings only."""
    return _HiddenStripper(soup).strip(extra_css or [])
