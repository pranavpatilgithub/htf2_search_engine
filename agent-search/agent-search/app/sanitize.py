"""Remove content a human visitor would not see, before Markdown conversion.

The removed text is never returned. It is replaced by private marker tokens so
that warnings can say how much was removed and in which slice.
"""
import re
import sys
from collections import Counter
from dataclasses import dataclass, field

from bs4 import BeautifulSoup, NavigableString, Tag
from bs4.element import PreformattedString

from . import css as C
from .injection import classify
from .markers import Markers

sys.setrecursionlimit(10000)

DROP_TAGS = {"script", "style", "noscript", "template", "iframe", "object", "embed",
             "svg", "canvas", "audio", "video", "map", "head", "link", "meta", "base",
             "frame", "frameset", "param", "source", "track"}
BLOCK_TAGS = {"address", "article", "aside", "blockquote", "details", "dialog", "dd", "div",
              "dl", "dt", "fieldset", "figcaption", "figure", "footer", "form", "h1", "h2",
              "h3", "h4", "h5", "h6", "header", "hr", "li", "main", "nav", "ol", "p", "pre",
              "section", "table", "ul", "summary", "caption", "tr", "td", "th", "thead",
              "tbody", "tfoot", "legend", "body", "html"}
COMMENT_MIN_CHARS = 20  # shorter comments ("<!-- nav -->") are removed silently
WHITE = (255, 255, 255)
MIN_CONTRAST = 1.2


@dataclass
class Report:
    hidden: Counter = field(default_factory=Counter)  # reason -> items removed (with text)
    hidden_injection: int = 0  # hidden items whose text tried to instruct an AI
    visible_strong: int = 0
    visible_weak: int = 0

    @property
    def hidden_total(self) -> int:
        return sum(self.hidden.values())


@dataclass
class Ctx:
    visible: bool = True
    color: tuple | None = (0, 0, 0, 1.0)  # None = unknown
    bg: tuple | None = WHITE  # None = unknown (image, gradient)
    font_px: float = 16.0
    env: dict = field(default_factory=dict)  # CSS custom properties


class Sanitizer:
    def __init__(self, soup: BeautifulSoup, markers: Markers, report: Report):
        self.soup = soup
        self.m = markers
        self.report = report
        self.decls: dict[int, tuple[Tag, list]] = {}

    # ------------------------------------------------------------ public
    def run(self) -> None:
        css_text = "\n".join(s.get_text() for s in self.soup.find_all("style"))
        self._remove_comments()
        for t in self.soup.find_all(DROP_TAGS):
            if not t.decomposed:
                t.decompose()
        self._collect(C.parse_stylesheet(css_text))
        root = self.soup.find("html") or self.soup
        self._walk(root, Ctx())

    # ------------------------------------------------------------ helpers
    def _record(self, reason: str, text: str) -> str:
        """Count a removal and return the marker token for it ('' if no text)."""
        text = text.strip()
        if not text:
            return ""
        inj = classify(text) is not None
        self.report.hidden[reason] += 1
        if inj:
            self.report.hidden_injection += 1
        return self.m.hidden(reason, inj)

    def _remove_comments(self) -> None:
        for node in list(self.soup.descendants):
            if isinstance(node, PreformattedString):  # comments, CDATA, doctype, PIs
                text = str(node)
                token = ""
                if len(text.strip()) >= COMMENT_MIN_CHARS or classify(text):
                    token = self._record("cm", text)
                if token and node.parent is not None and node.parent.name not in DROP_TAGS:
                    node.replace_with(NavigableString(" " + token + " "))
                else:
                    node.extract()

    def _collect(self, rules) -> None:
        order = 0
        for sel, decls in rules:
            order += 1
            if C.SKIP_SELECTOR.search(sel):
                continue
            try:
                matched = self.soup.select(sel)
            except Exception:
                continue
            spec = (0,) + C.specificity(sel)
            for el in matched:
                lst = self.decls.setdefault(id(el), (el, []))[1]
                for prop, val, imp in decls:
                    lst.append((imp, spec, order, prop, val))
        big = order + 1
        for el in self.soup.find_all(style=True):
            lst = self.decls.setdefault(id(el), (el, []))[1]
            for prop, val, imp in C.parse_declarations(el.get("style", "")):
                lst.append((imp, (1, 0, 0, 0), big, prop, val))

    def _style(self, el: Tag) -> dict:
        entry = self.decls.get(id(el))
        if not entry or entry[0] is not el:
            return {}
        win = {}
        for imp, spec, order, prop, val in sorted(entry[1], key=lambda d: (d[0], d[1], d[2])):
            win[prop] = val
        return win

    # ------------------------------------------------------------ walk
    def _walk(self, el: Tag, ctx: Ctx) -> None:
        raw = self._style(el)
        env = ctx.env
        custom = {k: v for k, v in raw.items() if k.startswith("--")}
        if custom:
            env = {**env, **custom}
        st = {}
        for k, v in raw.items():
            if k.startswith("--"):
                continue
            r = C.resolve_vars(v, env)
            if r is not None:
                st[k] = r.strip().lower()
            else:
                st[k] = "\x00unknown"

        reason = self._subtree_hidden(el, st, ctx)
        if reason:
            token = self._record(reason, el.get_text(" ", strip=True))
            pad = " " if el.name not in BLOCK_TAGS else "\n\n"
            el.replace_with(NavigableString(pad + token + pad if token else pad))
            return

        nctx = self._derive(el, st, ctx, env)
        for child in list(el.children):
            if isinstance(child, Tag):
                self._walk(child, nctx)
            elif isinstance(child, NavigableString) and not isinstance(child, PreformattedString):
                text = str(child)
                if text.strip() and not self.m.re.fullmatch(text.strip()):
                    r = self._text_hidden(nctx)
                    if r:
                        child.replace_with(NavigableString(self._record(r, text)))

    def _subtree_hidden(self, el: Tag, st: dict, ctx: Ctx) -> str | None:
        if el.name == "input" and el.get("type", "").lower() == "hidden":
            return "dn"
        display = st.get("display")
        if display == "none" or st.get("content-visibility") == "hidden":
            return "dn"
        if display is None and (el.has_attr("hidden") or (el.name == "dialog" and not el.has_attr("open"))):
            return "dn"
        op = C.parse_opacity(st.get("opacity"))
        if op is not None and op <= 0.01:
            return "op"
        if re.search(r"opacity\(\s*0*(\.0+)?%?\s*\)", st.get("filter", "")):
            return "op"
        fp = ctx.font_px
        pos = st.get("position", "static")
        if pos not in ("static", "\x00unknown"):
            for side in ("left", "top", "right", "bottom"):
                px = C.parse_length(st.get(side), fp)
                if px is not None and px <= -500:
                    return "off"
                if side == "left" and px is not None and px >= 5000:
                    return "off"
            inset = st.get("inset")
            if inset and any((C.parse_length(t, fp) or 0) <= -500 for t in inset.split()):
                return "off"
        ti = C.parse_length(st.get("text-indent"), fp)
        if ti is not None and ti <= -500:
            return "off"
        for prop in ("margin-left", "margin-top"):
            px = C.parse_length(st.get(prop), fp)
            if px is not None and px <= -2000:
                return "off"
        tf = st.get("transform", "")
        if tf:
            for num, unit in re.findall(r"translate(?:x|y|3d)?\(\s*(-?\d*\.?\d+)(px|vw|vh|%)", tf):
                v = float(num)
                if (unit == "px" and v <= -1000) or (unit in ("vw", "vh", "%") and v <= -100):
                    return "off"
            if re.search(r"scale[xy]?\(\s*0*(\.0+)?\s*[,)]", tf):
                return "size"
        clip = st.get("clip", "")
        if pos in ("absolute", "fixed") and clip.startswith("rect"):
            nums = [float(x) for x in re.findall(r"-?\d*\.?\d+", clip)]
            if nums and all(abs(n) <= 1 for n in nums):
                return "clip"
        cp = st.get("clip-path", "")
        if re.search(r"inset\(\s*(50|[6-9]\d|100)%", cp) or re.search(r"(circle|ellipse)\(\s*0", cp):
            return "clip"
        overflow = " ".join(st.get(k, "") for k in ("overflow", "overflow-x", "overflow-y"))
        if "hidden" in overflow or "clip" in overflow:
            for prop in ("width", "height", "max-width", "max-height"):
                px = C.parse_length(st.get(prop), fp)
                if px is not None and px <= 1:
                    return "size"
        return None

    def _derive(self, el: Tag, st: dict, ctx: Ctx, env: dict) -> Ctx:
        n = Ctx(ctx.visible, ctx.color, ctx.bg, ctx.font_px, env)
        vis = st.get("visibility")
        if vis in ("hidden", "collapse"):
            n.visible = False
        elif vis == "visible":
            n.visible = True

        # font size
        fs = st.get("font-size")
        if fs is None and "font" in st:
            fs = C.font_shorthand_size(st["font"])
        if fs is not None and fs != "\x00unknown":
            n.font_px = C.font_size_px(fs, ctx.font_px)

        # background (only a solid, mostly opaque colour is "known")
        bg_val = st.get("background-color") or (el.get("bgcolor") if el.has_attr("bgcolor") else None)
        shorthand = st.get("background")
        if shorthand:
            if re.search(r"url\(|gradient|image-set|\x00unknown", shorthand):
                n.bg = None
            else:
                c = C.color_in_shorthand(shorthand)
                if c and c[3] >= 0.5:
                    n.bg = c[:3]
        if st.get("background-image") not in (None, "none"):
            n.bg = None
        if bg_val:
            c = C.parse_color(bg_val)
            if c is None:
                n.bg = None
            elif c[3] >= 0.5:
                n.bg = c[:3]
        if el.name in ("button", "input", "select", "textarea") and not bg_val and not shorthand:
            n.bg = (240, 240, 240)

        # text colour
        cval = st.get("color")
        if cval is None and el.name == "font" and el.has_attr("color"):
            cval = el["color"].lower()
        if cval is None and el.name == "body" and el.has_attr("text"):
            cval = el["text"].lower()
        if cval is None and el.name == "a" and el.has_attr("href"):
            n.color = (0, 0, 238, 1.0)
        if el.name in ("button", "input", "select", "textarea") and cval is None:
            n.color = (0, 0, 0, 1.0)
        if cval is not None and cval not in ("inherit", "currentcolor", "unset"):
            n.color = C.parse_color(cval)
        fill = st.get("-webkit-text-fill-color")
        clip = st.get("background-clip", "") + st.get("-webkit-background-clip", "")
        if "text" in clip:
            n.color = None  # gradient text: cannot judge, assume visible
        elif fill and fill not in ("currentcolor", "inherit"):
            n.color = C.parse_color(fill)
        return n

    def _text_hidden(self, ctx: Ctx) -> str | None:
        if not ctx.visible:
            return "vh"
        if ctx.font_px < 1:
            return "fs"
        if ctx.color is not None:
            if ctx.color[3] < 0.1:
                return "tr"
            if ctx.bg is not None and C.contrast(ctx.color, ctx.bg) < MIN_CONTRAST:
                return "color"
        return None


def sanitize(soup: BeautifulSoup, markers: Markers, report: Report) -> None:
    Sanitizer(soup, markers, report).run()


# ---------------------------------------------------------------- visible text

def scan_visible(root: Tag, markers: Markers, report: Report) -> None:
    """Cut visible sentences that clearly instruct an AI; tag weak ones."""
    from .injection import sentences

    def is_block(t) -> bool:
        return isinstance(t, Tag) and (t.name in BLOCK_TAGS or t.find(BLOCK_TAGS) is not None)

    def flush(run: list) -> None:
        if not run:
            return
        text = "".join(n.get_text() if isinstance(n, Tag) else str(n) for n in run)
        clean = markers.strip(text)
        if not clean.strip():
            return
        tokens = "".join(m.group(0) for m in markers.re.finditer(text))
        sents = sentences(clean)
        kinds = [classify(s) for s in sents]
        n_strong = kinds.count("strong")
        n_weak = kinds.count("weak")
        if n_strong:
            report.visible_strong += n_strong
            report.visible_weak += n_weak
            kept = " ".join(s.strip() for s, k in zip(sents, kinds) if k != "strong")
            new = (kept + " " if kept else "") + markers.strong() + (markers.weak() if n_weak else "") + tokens
            lead = " " if text[:1].isspace() else ""
            run[0].insert_before(NavigableString(lead + new + " "))
            for node in run:
                node.extract()
        elif n_weak:
            report.visible_weak += n_weak
            run[-1].insert_after(NavigableString(markers.weak()))

    def scan(el: Tag) -> None:
        run: list = []
        for child in list(el.children):
            if is_block(child):
                flush(run)
                run = []
                scan(child)
            elif isinstance(child, (Tag, NavigableString)):
                run.append(child)
        flush(run)

    scan(root)
    for img in root.find_all("img"):
        alt = (img.get("alt") or "").strip()
        k = classify(alt)
        if k == "strong":
            report.visible_strong += 1
            img.replace_with(NavigableString(markers.strong()))
        elif k == "weak":
            report.visible_weak += 1
            img.insert_after(NavigableString(markers.weak()))
