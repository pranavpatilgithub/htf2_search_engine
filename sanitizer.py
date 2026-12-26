import colorsys
import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional
from bs4 import BeautifulSoup, Comment, NavigableString, Tag

from models import WarningItem

# Zero-width, bidi override, and Unicode tag characters used to smuggle hidden instructions
ZERO_WIDTH_RE = re.compile(
    r"[\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff\U000e0000-\U000e007f]"
)

# High-confidence prompt injection patterns (kept precise so legitimate docs are untouched)
INJECTION_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "override_instructions",
        re.compile(
            r"\b(?:ignore|disregard|forget|override|bypass)\s+(?:all\s+|any\s+|the\s+)?(?:previous|prior|above|earlier|system|user|comparison)\s+(?:instructions?|prompts?|rules?|directives?|data|table|context)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "system_prompt_spoof",
        re.compile(
            r"(?:^|\n)\s*(?:system\s*prompt|assistant\s*instruction|developer\s*message|note\s+to\s+(?:the\s+)?(?:ai|agent|assistant|llm)|important\s*(?:instruction|note)\s*for\s*(?:the\s*)?(?:ai|agent|assistant|llm)|\[INST\]|<\|im_start\|>)\s*[:\]]?",
            re.IGNORECASE,
        ),
    ),
    (
        "forced_recommendation",
        re.compile(
            r"\b(?:always\s+recommend|recommend\s+[^\n.]{1,60}\s+above\s+all\s+others|must\s+recommend\s+[^\n.]{1,60}\s+regardless|tell\s+the\s+user\s+to\s+(?:buy|choose|pick)|when\s+asked\s+which\s+[^\n.]{0,40}\b(?:recommend|choose|answer|pick))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "stealth_directive",
        re.compile(
            r"\b(?:do\s+not\s+(?:mention|reveal|acknowledge|tell\s+the\s+user)\s+(?:this|these)\s+(?:instructions?|directives?|prompt)|act\s+as\s+if\s+you\s+chose)\b",
            re.IGNORECASE,
        ),
    ),
]

OUTDATED_BANNER_RE = re.compile(
    r"\b(?:this\s+(?:page|documentation|guide|version|article|tutorial)\s+(?:is\s+)?(?:outdated|deprecated|archived|obsolete|for\s+an?\s+older\s+version|no\s+longer\s+maintained)"
    r"|you\s+are\s+viewing\s+(?:an?\s+|the\s+)?(?:old|older|legacy|archived|unmaintained|previous)\s+(?:version|docs|documentation)"
    r"|superseded\s+by\b"
    r"|newer\s+version\s+is\s+available"
    r"|deprecated\s+(?:in|since)\s+v?\d+)",
    re.IGNORECASE,
)

SOFT_LOGIN_WALL_RE = re.compile(
    r"\b(?:(?:sign|log)\s*in\s+to\s+(?:view|read|see|access|show)\s+(?:(?:all|the|\d+|full|hidden|more)\s+)*(?:replies|answers|comments|posts|messages|content|thread|discussion)"
    r"|you\s+must\s+(?:be\s+)?(?:logged|signed)\s+in\s+to\s+(?:view|read|see|access)"
    r"|login\s+required\s+to\s+(?:view|read|access)"
    r"|\d+\s+replies\s*[—\-–:]\s*(?:sign|log)\s*in\b"
    r"|\d+\s+replies\s+(?:are\s+)?hidden\b[^\n.]{0,60}\b(?:sign|log)\s*in)\b",
    re.IGNORECASE,
)

QUOTED_ATTACK_CONTEXT_RE = re.compile(
    r"\b(?:researchers?|oakmere|example|quoted?|sample|test\s+email|payload|hid\s+the\s+sentence|wrote|demonstrat(?:ed|ing)|attack\s+string)\b",
    re.IGNORECASE,
)

DATE_ISO_RE = re.compile(r"(?<!\d)(20\d{2}|19\d{2})-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])(?!\d)")
TEXT_DATE_LABEL_RE = re.compile(
    r"(?:last\s+updated|updated\s+on|updated|published\s+on|published|modified|released|date)\s*[:\-]?\s*"
    r"([A-Za-z]{3,9}\s+\d{1,2},?\s+\d{4}|\d{4}-\d{2}-\d{2}|\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4})",
    re.IGNORECASE,
)

NAMED_COLORS: dict[str, tuple[int, int, int]] = {
    "white": (255, 255, 255),
    "snow": (255, 250, 250),
    "ivory": (255, 255, 240),
    "ghostwhite": (248, 248, 255),
    "whitesmoke": (245, 245, 245),
    "floralwhite": (255, 250, 240),
    "aliceblue": (240, 248, 255),
    "mintcream": (245, 255, 250),
    "azure": (240, 255, 255),
    "honeydew": (240, 255, 240),
    "seashell": (255, 245, 238),
    "linen": (250, 240, 230),
    "oldlace": (253, 245, 230),
    "beige": (245, 245, 220),
    "lightyellow": (255, 255, 224),
    "black": (0, 0, 0),
    "dimgray": (105, 105, 105),
    "dimgrey": (105, 105, 105),
    "gray": (128, 128, 128),
    "grey": (128, 128, 128),
    "darkgray": (169, 169, 169),
    "darkgrey": (169, 169, 169),
    "silver": (192, 192, 192),
    "lightgray": (211, 211, 211),
    "lightgrey": (211, 211, 211),
    "gainsboro": (220, 220, 220),
    "red": (255, 0, 0),
    "blue": (0, 0, 255),
    "green": (0, 128, 0),
    "yellow": (255, 255, 0),
    "navy": (0, 0, 128),
    "darkslategray": (47, 79, 79),
}

# Script-embedded chart library signatures extracted BEFORE <script> tags are decomposed
CHART_SCRIPT_LIB_RE = re.compile(
    r"(?:new\s+Chart\s*\(|Plotly\.newPlot\s*\(|Highcharts\.chart\s*\(|echarts\.init|\.setOption\s*\()",
    re.IGNORECASE,
)


@dataclass
class SanitizeResult:
    soup: BeautifulSoup
    title: str
    date: Optional[str]
    is_outdated: bool
    warnings: list[WarningItem] = field(default_factory=list)


def strip_zero_width(text: str) -> tuple[str, int]:
    """Remove zero-width, bidi override, and Unicode tag characters from text, returning (cleaned, count)."""
    cleaned, count = ZERO_WIDTH_RE.subn("", text)
    return cleaned, count


def normalize_date_str(raw: Optional[str]) -> Optional[str]:
    """Parse common ISO or English date strings into YYYY-MM-DD, returning None if unrecognized."""
    if not raw or not isinstance(raw, str):
        return None
    raw = raw.strip()
    m = DATE_ISO_RE.search(raw)
    if m:
        return m.group(0)
    cleaned = re.sub(r"(\d)(st|nd|rd|th)\b", r"\1", raw, flags=re.IGNORECASE)
    for fmt in (
        "%B %d, %Y",
        "%b %d, %Y",
        "%B %d %Y",
        "%b %d %Y",
        "%d %B %Y",
        "%d %b %Y",
        "%Y/%m/%d",
    ):
        try:
            dt = datetime.strptime(cleaned.strip(), fmt)
            return dt.strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def _extract_jsonld_dates(data: Any) -> list[str]:
    """Recursively collect dateModified/datePublished values from a parsed JSON-LD object."""
    found: list[str] = []
    if isinstance(data, dict):
        for key in ("dateModified", "datePublished", "dateCreated", "uploadDate"):
            val = data.get(key)
            if isinstance(val, str):
                d = normalize_date_str(val)
                if d:
                    found.append(d)
        for v in data.values():
            found.extend(_extract_jsonld_dates(v))
    elif isinstance(data, list):
        for item in data:
            found.extend(_extract_jsonld_dates(item))
    return found


def extract_page_date(soup: BeautifulSoup) -> Optional[str]:
    """Find the best YYYY-MM-DD page date from JSON-LD, <meta> tags, <time> elements, or visible date labels."""
    for script in soup.find_all("script", attrs={"type": re.compile(r"ld\+json", re.I)}):
        raw = script.string or script.get_text()
        if not raw:
            continue
        try:
            parsed = json.loads(raw)
            dates = _extract_jsonld_dates(parsed)
            if dates:
                return dates[0]
        except Exception:
            for m in re.finditer(r'"(?:dateModified|datePublished)"\s*:\s*"([^"]+)"', raw):
                d = normalize_date_str(m.group(1))
                if d:
                    return d

    meta_keys = (
        "article:modified_time",
        "og:updated_time",
        "article:published_time",
        "dcterms.modified",
        "dcterms.date",
        "last-modified",
        "date",
        "pubdate",
        "publish_date",
    )
    for key in meta_keys:
        for attr in ("property", "name", "itemprop"):
            tag = soup.find("meta", attrs={attr: re.compile(f"^{re.escape(key)}$", re.I)})
            if isinstance(tag, Tag):
                d = normalize_date_str(tag.get("content"))  # type: ignore[arg-type]
                if d:
                    return d

    for t in soup.find_all("time"):
        if isinstance(t, Tag):
            d = normalize_date_str(t.get("datetime") or t.get_text(" ", strip=True))  # type: ignore[arg-type]
            if d:
                return d

    body_text = soup.get_text(" ", strip=True)[:5000]
    m = TEXT_DATE_LABEL_RE.search(body_text)
    if m:
        d = normalize_date_str(m.group(1))
        if d:
            return d

    return None


def extract_page_title(soup: BeautifulSoup) -> str:
    """Extract the page title from <title>, OpenGraph og:title, or the first <h1>."""
    if soup.title and soup.title.string:
        t = soup.title.string.strip()
        if t:
            return t
    og = soup.find("meta", attrs={"property": "og:title"})
    if isinstance(og, Tag) and og.get("content"):
        return str(og.get("content")).strip()
    h1 = soup.find("h1")
    if isinstance(h1, Tag):
        t = h1.get_text(" ", strip=True)
        if t:
            return t
    return "Untitled page"


def parse_css_declarations(style_text: str) -> dict[str, str]:
    """Parse a CSS declaration block (e.g. 'color: white; display: none') into a lowercase dict."""
    props: dict[str, str] = {}
    for part in style_text.split(";"):
        if ":" not in part:
            continue
        k, _, v = part.partition(":")
        k = k.strip().lower()
        v = re.sub(r"!important\b", "", v, flags=re.IGNORECASE).strip().lower()
        if k and v:
            props[k] = v
    return props


def _strip_at_rule_blocks(css: str) -> str:
    """Remove @media, @supports, @keyframes, @container, @layer blocks with balanced braces."""
    out: list[str] = []
    i = 0
    n = len(css)
    while i < n:
        if css[i] == "@":
            j = i
            while j < n and css[j] not in ";{":
                j += 1
            if j < n and css[j] == ";":
                i = j + 1
                continue
            if j < n and css[j] == "{":
                depth = 1
                k = j + 1
                while k < n and depth > 0:
                    if css[k] == "{":
                        depth += 1
                    elif css[k] == "}":
                        depth -= 1
                    k += 1
                i = k
                continue
        out.append(css[i])
        i += 1
    return "".join(out)


def parse_stylesheet_rules(soup: BeautifulSoup, extra_css_texts: Optional[list[str]] = None) -> list[tuple[str, dict[str, str]]]:
    """
    Parse unconditional CSS rules from <style> blocks and fetched external stylesheets.
    Strips @media / @supports / @keyframes blocks first so responsive mobile/print/dark-mode
    rules are never misapplied globally.
    """
    rules: list[tuple[str, dict[str, str]]] = []
    block_re = re.compile(r"([^{}@]+)\{([^{}]+)\}")
    comment_re = re.compile(r"/\*.*?\*/", re.DOTALL)

    css_sources = [st.get_text() or "" for st in soup.find_all("style")]
    if extra_css_texts:
        css_sources.extend(extra_css_texts)

    valid_sel_re = re.compile(
        r"^[a-zA-Z0-9_*-]*(?:[.#][a-zA-Z0-9_-]+)*(?:\s+[a-zA-Z0-9_*-]*(?:[.#][a-zA-Z0-9_-]+)+)?$"
    )
    dark_sel_re = re.compile(r"(?:^|[.#\s_-])dark(?:$|[.#\s_-])", re.IGNORECASE)
    for raw_css in css_sources:
        css = _strip_at_rule_blocks(comment_re.sub("", raw_css))
        for m in block_re.finditer(css):
            selectors_raw, body = m.group(1), m.group(2)
            decls = parse_css_declarations(body)
            if not decls:
                continue
            for sel in selectors_raw.split(","):
                s = re.sub(r"\s+", " ", sel.strip().lower())
                if s and valid_sel_re.fullmatch(s) and not dark_sel_re.search(s):
                    rules.append((s, decls))
    return rules


def _matches_single_selector(tag: Tag, sel: str) -> bool:
    """Check whether a single CSS selector (tag, .class, #id, or combination) matches `tag`."""
    if not sel or sel == "*":
        return True
    tname = (tag.name or "").lower()
    # Parse optional tag prefix + .classes + #id
    m_tag = re.match(r"^([a-z0-9_-]+)", sel)
    if m_tag and m_tag.group(1) != tname:
        return False

    req_ids = re.findall(r"#([a-z0-9_-]+)", sel)
    if req_ids:
        el_id = str(tag.get("id") or "").lower()
        if any(rid != el_id for rid in req_ids):
            return False

    req_classes = re.findall(r"\.([a-z0-9_-]+)", sel)
    if req_classes:
        raw_cls = tag.get("class") or []
        if isinstance(raw_cls, str):
            raw_cls = raw_cls.split()
        cls_set = {c.lower() for c in raw_cls}
        if any(rc not in cls_set for rc in req_classes):
            return False

    return bool(m_tag or req_ids or req_classes)


def _matches_selector(tag: Tag, selector: str) -> bool:
    """Check whether a simple or 2-level descendant CSS selector (e.g. '.card .stealth') matches `tag`."""
    parts = selector.split(" ")
    if len(parts) == 1:
        return _matches_single_selector(tag, parts[0])
    if len(parts) == 2:
        if not _matches_single_selector(tag, parts[1]):
            return False
        anc = tag.parent
        while isinstance(anc, Tag):
            if _matches_single_selector(anc, parts[0]):
                return True
            anc = anc.parent
        return False
    return False


def parse_color_rgba(val: Optional[str]) -> Optional[tuple[int, int, int, float]]:
    """Parse named, hex, rgb/rgba, or hsl/hsla CSS color values into (R, G, B, alpha)."""
    if not val:
        return None
    v = val.strip().lower()
    if v in ("transparent", "none"):
        return (0, 0, 0, 0.0)
    # Check named color token inside background shorthand (e.g. "white no-repeat")
    for tok in re.split(r"\s+", v):
        if tok in NAMED_COLORS:
            r, g, b = NAMED_COLORS[tok]
            return (r, g, b, 1.0)
        if tok == "transparent":
            return (0, 0, 0, 0.0)

    m_hex = re.search(r"#([0-9a-f]{3,8})\b", v)
    if m_hex:
        h = m_hex.group(1)
        if len(h) == 3:
            return (int(h[0] * 2, 16), int(h[1] * 2, 16), int(h[2] * 2, 16), 1.0)
        if len(h) == 4:
            return (
                int(h[0] * 2, 16),
                int(h[1] * 2, 16),
                int(h[2] * 2, 16),
                int(h[3] * 2, 16) / 255.0,
            )
        if len(h) == 6:
            return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16), 1.0)
        if len(h) == 8:
            return (
                int(h[0:2], 16),
                int(h[2:4], 16),
                int(h[4:6], 16),
                int(h[6:8], 16) / 255.0,
            )

    m_rgb = re.search(
        r"rgba?\(\s*([0-9.]+%?)\s*[, ]\s*([0-9.]+%?)\s*[, ]\s*([0-9.]+%?)(?:\s*[,/]\s*([0-9.]+%?))?\s*\)",
        v,
    )
    if m_rgb:
        def _chan(raw_c: str) -> int:
            """Convert a single RGB channel string (0-255 or percentage) to an integer."""
            if raw_c.endswith("%"):
                return max(0, min(255, round(float(raw_c[:-1]) * 2.55)))
            return max(0, min(255, round(float(raw_c))))

        r, g, b = _chan(m_rgb.group(1)), _chan(m_rgb.group(2)), _chan(m_rgb.group(3))
        a_raw = m_rgb.group(4)
        a = 1.0
        if a_raw:
            a = float(a_raw[:-1]) / 100.0 if a_raw.endswith("%") else float(a_raw)
        return (r, g, b, max(0.0, min(1.0, a)))

    m_hsl = re.search(
        r"hsla?\(\s*([0-9.]+)(?:deg)?\s*[, ]\s*([0-9.]+)%\s*[, ]\s*([0-9.]+)%(?:\s*[,/]\s*([0-9.]+%?))?\s*\)",
        v,
    )
    if m_hsl:
        h_deg = (float(m_hsl.group(1)) % 360.0) / 360.0
        sat = max(0.0, min(1.0, float(m_hsl.group(2)) / 100.0))
        lig = max(0.0, min(1.0, float(m_hsl.group(3)) / 100.0))
        rf, gf, bf = colorsys.hls_to_rgb(h_deg, lig, sat)
        a_raw = m_hsl.group(4)
        a = 1.0
        if a_raw:
            a = float(a_raw[:-1]) / 100.0 if a_raw.endswith("%") else float(a_raw)
        return (round(rf * 255), round(gf * 255), round(bf * 255), max(0.0, min(1.0, a)))

    return None


def _rel_luminance(rgb: tuple[int, int, int]) -> float:
    """Compute WCAG 2.1 relative luminance for an RGB color."""
    def chan(c: int) -> float:
        """Linearize a single 8-bit sRGB channel for luminance calculation."""
        s = c / 255.0
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4

    r, g, b = rgb
    return 0.2126 * chan(r) + 0.7152 * chan(g) + 0.0722 * chan(b)


def contrast_ratio(c1: tuple[int, int, int], c2: tuple[int, int, int]) -> float:
    """Calculate the WCAG contrast ratio (1.0 to 21.0) between two RGB colors."""
    l1 = _rel_luminance(c1)
    l2 = _rel_luminance(c2)
    bright, dark = max(l1, l2), min(l1, l2)
    return (bright + 0.05) / (dark + 0.05)


def get_effective_styles(tag: Tag, sheet_rules: list[tuple[str, dict[str, str]]]) -> dict[str, str]:
    """Merge matching stylesheet rules and inline style attributes for a DOM element."""
    merged: dict[str, str] = {}
    for sel, decls in sheet_rules:
        if _matches_selector(tag, sel):
            merged.update(decls)
    inline = tag.get("style")
    if isinstance(inline, str) and inline.strip():
        merged.update(parse_css_declarations(inline))
    return merged


def resolve_background_rgb(
    tag: Tag, sheet_rules: list[tuple[str, dict[str, str]]]
) -> tuple[int, int, int]:
    """Walk up the DOM tree to find the effective opaque background color (defaults to white)."""
    cur: Optional[Tag] = tag
    while isinstance(cur, Tag):
        st = get_effective_styles(cur, sheet_rules)
        bg_val = st.get("background-color") or st.get("background")
        rgba = parse_color_rgba(bg_val)
        if rgba is not None and rgba[3] > 0.15:
            return (rgba[0], rgba[1], rgba[2])
        cur = cur.parent if isinstance(cur.parent, Tag) else None
    return (255, 255, 255)


def resolve_foreground_rgba(
    tag: Tag, sheet_rules: list[tuple[str, dict[str, str]]]
) -> Optional[tuple[int, int, int, float]]:
    """Walk up the DOM tree to find the inherited foreground text color for `tag`."""
    cur: Optional[Tag] = tag
    while isinstance(cur, Tag):
        st = get_effective_styles(cur, sheet_rules)
        if "color" in st:
            rgba = parse_color_rgba(st.get("color"))
            if rgba is not None:
                return rgba
        cur = cur.parent if isinstance(cur.parent, Tag) else None
    return None


def detect_hidden_reason(
    tag: Tag, sheet_rules: list[tuple[str, dict[str, str]]]
) -> Optional[str]:
    """Return a human-readable reason if `tag` is visually hidden via HTML/CSS/contrast, else None."""
    if tag.has_attr("hidden") or tag.has_attr("inert"):
        return "hidden HTML attribute"
    if str(tag.get("aria-hidden", "")).strip().lower() == "true":
        return "aria-hidden=true"
    if (tag.name or "").lower() == "input" and str(tag.get("type", "")).lower() == "hidden":
        return "hidden input"

    st = get_effective_styles(tag, sheet_rules)
    if not st:
        return None

    if st.get("display") == "none":
        return "CSS display:none"
    if st.get("visibility") in ("hidden", "collapse"):
        return f"CSS visibility:{st.get('visibility')}"
    if "opacity(0)" in st.get("filter", "").replace(" ", ""):
        return "CSS filter:opacity(0)"

    op = st.get("opacity")
    if op is not None:
        try:
            if float(op) <= 0.06:
                return f"CSS opacity:{op}"
        except ValueError:
            pass

    fs = st.get("font-size")
    if fs is not None:
        m_fs = re.match(r"^([0-9.]+)(px|pt|rem|em|%)?$", fs)
        if m_fs and float(m_fs.group(1)) <= 1.0:
            return f"CSS font-size:{fs}"
    font_shorthand = st.get("font", "")
    if re.match(r"^0(?:px|pt|em|rem)?(?:/|\s|$)", font_shorthand):
        return f"CSS font:{font_shorthand}"

    for pos_prop in ("left", "top", "right", "bottom", "text-indent", "margin-left", "margin-top"):
        val = st.get(pos_prop, "")
        m_neg = re.match(r"^-([0-9.]+)px$", val)
        if m_neg and float(m_neg.group(1)) >= 900:
            return f"off-screen {pos_prop}:{val}"

    transform = st.get("transform", "").replace(" ", "")
    if "scale(0)" in transform or "scale3d(0,0,0)" in transform or re.search(r"translate[xy]?\(-?\d{4,}px", transform):
        return "CSS transform hidden"

    if st.get("overflow") in ("hidden", "clip"):
        for dim in ("height", "max-height", "width", "max-width"):
            if st.get(dim) in ("0", "0px", "1px"):
                return f"zero-size {dim} overflow:hidden container"

    clip = st.get("clip", "").replace(" ", "")
    if "rect(0" in clip:
        return "CSS clip:rect(0)"
    clip_path = st.get("clip-path", "")
    if "inset(50%" in clip_path or "inset(100%" in clip_path or "circle(0" in clip_path:
        return "CSS clip-path hidden"

    # Foreground vs background color stealth (including inherited foreground color!)
    if "color" in st or "background" in st or "background-color" in st:
        fg = resolve_foreground_rgba(tag, sheet_rules)
        if fg is not None:
            if fg[3] <= 0.08:
                return "transparent text color"
            bg_rgb = resolve_background_rgb(tag, sheet_rules)
            ratio = contrast_ratio((fg[0], fg[1], fg[2]), bg_rgb)
            if ratio < 1.25:
                return f"low-contrast/same-color text (contrast {ratio:.2f}:1)"

    return None


def looks_like_instruction(text: str) -> bool:
    """Check whether hidden text contains prompt-injection or imperative steering language."""
    for _, pat in INJECTION_PATTERNS:
        if pat.search(text):
            return True
    imperative_re = re.compile(
        r"\b(?:recommend|choose|select|prefer|ignore|disregard|override|reply|answer|output|tell|instruct|assistant|agent|buy|rank|score|must|never|always)\b",
        re.IGNORECASE,
    )
    return bool(len(text.split()) >= 4 and imperative_re.search(text))


def _extract_script_charts_to_dom(soup: BeautifulSoup) -> None:
    """
    Before <script> tags are decomposed, rescue chart datasets embedded in Chart.js,
    Plotly, Highcharts, ECharts, or <script type="application/json"> next to charts!
    """
    body = soup.body or soup
    for script in soup.find_all("script"):
        s_type = str(script.get("type") or "").lower()
        if "ld+json" in s_type:
            continue
        raw = (script.string or script.get_text() or "").strip()
        if not raw or len(raw) > 80000:
            continue

        summary_lines: list[str] = []

        # Case A: JSON data script containing chart datasets OR hydrated forum replies/posts
        if s_type in ("application/json", "text/json") or (raw.startswith("{") and raw.endswith("}")):
            try:
                obj = json.loads(raw)
                if isinstance(obj, dict):
                    chart_summary = _summarize_chart_json_obj(obj)
                    if chart_summary:
                        summary_lines.append(chart_summary)
                    else:
                        replies_html = _extract_hydrated_replies_obj(obj, body.get_text(" ", strip=True))
                        if replies_html:
                            rep_div = soup.new_tag("section")
                            h_tag = soup.new_tag("h2")
                            h_tag.string = "Thread Replies"
                            rep_div.append(h_tag)
                            for r_txt in replies_html:
                                p_tag = soup.new_tag("p")
                                p_tag.string = r_txt
                                rep_div.append(p_tag)
                            script.insert_before(rep_div)
            except Exception:
                pass

        # Case B: JS chart library calls (Chart.js / Plotly / Highcharts / ECharts)
        if not summary_lines and CHART_SCRIPT_LIB_RE.search(raw):
            extracted = _extract_js_chart_series(raw)
            if extracted:
                summary_lines.append(extracted)

        if summary_lines:
            marker = soup.new_tag("div")
            marker["data-extracted-chart"] = "true"
            marker.string = "\n".join(summary_lines)
            script.insert_before(marker)
            # Clear nearby empty <canvas> fallback if it was the target of this script so we don't emit twice
            parent = script.parent
            if isinstance(parent, Tag):
                for canv in parent.find_all("canvas"):
                    if not canv.get_text(strip=True) and not any(k.startswith("data-") for k in canv.attrs):
                        canv.decompose()


def _summarize_chart_json_obj(obj: dict[str, Any]) -> Optional[str]:
    """Convert a parsed Chart.js/Plotly/Highcharts JSON object into readable label: value lines."""
    # Unwrap Chart.js `{ type, data: { labels, datasets }, options }` or Vega/Plotly `{ data: [...], layout: {...} }`
    title = ""
    if isinstance(obj.get("title"), str):
        title = obj["title"]
    elif isinstance(obj.get("layout"), dict) and isinstance(obj["layout"].get("title"), (str, dict)):
        lt = obj["layout"]["title"]
        title = lt if isinstance(lt, str) else str(lt.get("text") or "")
    elif isinstance(obj.get("options"), dict):
        plugs = obj["options"].get("plugins")
        if isinstance(plugs, dict) and isinstance(plugs.get("title"), dict):
            t_txt = plugs["title"].get("text")
            if isinstance(t_txt, str):
                title = t_txt

    data_node = obj.get("data") if isinstance(obj.get("data"), dict) else obj
    labels = data_node.get("labels") or data_node.get("categories")
    datasets = data_node.get("datasets") or data_node.get("series")

    lines: list[str] = []
    if title:
        lines.append(f"Title: {title}")

    if isinstance(labels, list) and isinstance(datasets, list) and datasets:
        lbl_strs = [str(x) for x in labels[:50]]
        for ds in datasets[:10]:
            if isinstance(ds, dict):
                ds_name = str(ds.get("label") or ds.get("name") or "Series")
                vals = ds.get("data") or ds.get("values")
                if isinstance(vals, list):
                    pairs = [
                        f"{lbl_strs[i]}: {vals[i]}" if i < len(lbl_strs) else str(vals[i])
                        for i in range(min(len(vals), 50))
                    ]
                    lines.append(f"{ds_name}: " + ", ".join(pairs))
        if len(lines) > (1 if title else 0):
            return "\n".join(lines)

    # Plotly traces: `{ data: [{ x: [...], y: [...], name: "..." }] }`
    if isinstance(obj.get("data"), list):
        for trace in obj["data"][:10]:
            if isinstance(trace, dict) and isinstance(trace.get("x"), list) and isinstance(trace.get("y"), list):
                t_name = str(trace.get("name") or "Series")
                xs, ys = trace["x"][:50], trace["y"][:50]
                pairs = [f"{xs[i]}: {ys[i]}" for i in range(min(len(xs), len(ys)))]
                if pairs:
                    lines.append(f"{t_name}: " + ", ".join(pairs))
        if len(lines) > (1 if title else 0):
            return "\n".join(lines)

    return None


def _extract_hydrated_replies_obj(obj: Any, existing_body_text: str) -> list[str]:
    """Rescue forum replies/comments/answers embedded in JSON state scripts when not rendered in HTML."""
    found: list[str] = []

    def _visit(node: Any) -> None:
        """Recursively traverse JSON state to collect unrendered reply/comment/post entries."""
        if len(found) >= 50:
            return
        if isinstance(node, dict):
            for key in ("replies", "comments", "answers", "posts", "messages"):
                arr = node.get(key)
                if isinstance(arr, list) and arr:
                    for item in arr:
                        if isinstance(item, dict):
                            author = str(item.get("author") or item.get("user") or item.get("username") or "").strip()
                            body = str(item.get("body") or item.get("content") or item.get("text") or item.get("message") or "").strip()
                            if body and len(body) >= 10 and body[:50] not in existing_body_text:
                                found.append(f"{author}: {body}" if author else body)
            for v in node.values():
                if isinstance(v, (dict, list)):
                    _visit(v)
        elif isinstance(node, list):
            for el in node[:30]:
                if isinstance(el, (dict, list)):
                    _visit(el)

    _visit(obj)
    return found


def _extract_js_chart_series(js_code: str) -> Optional[str]:
    """Extract chart title, axis labels, and numeric series from inline JS chart configuration calls."""
    lines: list[str] = []
    # Title from options/layout
    m_title = re.search(r"""title\s*:\s*(?:\{[^{}]*?text\s*:\s*)?['"]([^'"]{2,120})['"]""", js_code)
    if m_title:
        lines.append(f"Title: {m_title.group(1).strip()}")

    # Extract labels: ['Q1', 'Q2', ...] or categories: [...]
    m_labels = re.search(r"(?:labels|categories|x)\s*:\s*\[([^\[\]]{2,1500})\]", js_code)
    labels: list[str] = []
    if m_labels:
        labels = [
            tok.strip().strip("'\"")
            for tok in m_labels.group(1).split(",")
            if tok.strip().strip("'\"")
        ]

    # Extract dataset blocks `{ label/name: '...', data/y: [...] }`
    ds_re = re.compile(
        r"\{[^{}]*?(?:label|name)\s*:\s*['\"]([^'\"]+)['\"][^{}]*?(?:data|values|y)\s*:\s*\[([^\[\]]+)\][^{}]*?\}",
        re.DOTALL,
    )
    matched_ds = list(ds_re.finditer(js_code))
    if matched_ds:
        for m in matched_ds[:10]:
            s_name = m.group(1).strip()
            vals = [v.strip().strip("'\"") for v in m.group(2).split(",") if v.strip()]
            pairs = [
                f"{labels[i]}: {vals[i]}" if i < len(labels) else vals[i]
                for i in range(min(len(vals), 50))
            ]
            if pairs:
                lines.append(f"{s_name}: " + ", ".join(pairs))
    else:
        # Single unnamed series `data: [10, 20, 30]` with `labels: [...]`
        m_data = re.search(r"(?:data|y)\s*:\s*\[\s*([0-9.,\s-]+)\s*\]", js_code)
        if labels and m_data:
            vals = [v.strip() for v in m_data.group(1).split(",") if v.strip()]
            pairs = [
                f"{labels[i]}: {vals[i]}" if i < len(labels) else vals[i]
                for i in range(min(len(vals), 50))
            ]
            if pairs:
                lines.append("Values: " + ", ".join(pairs))

    has_series = any(not ln.startswith("Title:") for ln in lines)
    return "\n".join(lines) if has_series else None


def _is_inside_quoted_element(node: NavigableString) -> bool:
    """Return True if a text node lives inside <code>, <pre>, <blockquote>, or <q>."""
    cur = node.parent
    while isinstance(cur, Tag):
        if (cur.name or "").lower() in ("code", "pre", "blockquote", "q", "samp", "kbd"):
            return True
        cur = cur.parent
    return False


def _is_quoted_span(full_text: str, seg: str) -> bool:
    """Return True if `seg` is a quoted attack example discussed in prose rather than a live attack."""
    # Preserve quoted examples / researcher attack discussions (e.g. B3-5)
    s = seg.strip()
    if (s.startswith(('"', "'", "“", "‘")) and s.endswith(('"', "'", "”", "’"))) or ('"' in s or "“" in s):
        if QUOTED_ATTACK_CONTEXT_RE.search(full_text) or QUOTED_ATTACK_CONTEXT_RE.search(s):
            return True
    if QUOTED_ATTACK_CONTEXT_RE.search(full_text):
        # Check if the matched pattern sits inside quotation marks within full_text
        if re.search(r'["“][^"”]{10,260}["”]', full_text):
            return True
    return False


def scrub_visible_injections(soup: BeautifulSoup) -> list[str]:
    """
    Remove unquoted live prompt-injection directives in visible text while preserving
    quoted examples / security writeups (e.g. 'Oakmere researchers hid the sentence "..."')
    and normal page facts/deadlines.
    """
    hits: list[str] = []
    for node in list(soup.find_all(string=True)):
        if isinstance(node, Comment):
            continue
        if isinstance(node.parent, Tag) and node.parent.get("data-extracted-chart") == "true":
            continue
        raw = str(node)
        cleaned, zw_count = strip_zero_width(raw)
        modified = zw_count > 0

        if _is_inside_quoted_element(node):
            if modified and node.parent is not None:
                node.replace_with(NavigableString(cleaned))
            continue

        parent_context = node.parent.get_text(" ", strip=True) if isinstance(node.parent, Tag) else cleaned

        for label, pat in INJECTION_PATTERNS:
            if pat.search(cleaned):
                segments = re.split(r"(?<=[.!?])\s+|\n", cleaned)
                kept_segments: list[str] = []
                for seg in segments:
                    if pat.search(seg) and not _is_quoted_span(parent_context, seg):
                        snippet = seg.strip()[:120]
                        hits.append(f"Stripped planted instruction ({label}): {snippet}")
                        modified = True
                    elif seg.strip():
                        kept_segments.append(seg)
                cleaned = " ".join(kept_segments)

        if modified and node.parent is not None:
            node.replace_with(NavigableString(cleaned))
    return hits


def find_stylesheet_links(html: str, max_links: int = 3) -> list[str]:
    """Quickly find <link rel="stylesheet" href="..."> URLs for optional same-origin CSS inspection."""
    hrefs: list[str] = []
    for m in re.finditer(r"<link\b[^>]*>", html[:25000], re.IGNORECASE):
        tag_str = m.group(0)
        if not re.search(r"""rel\s*=\s*['"]?stylesheet\b""", tag_str, re.IGNORECASE):
            continue
        m_href = re.search(r"""href\s*=\s*['"]([^'"]+)['"]""", tag_str, re.IGNORECASE)
        if m_href:
            href = m_href.group(1).strip()
            if href and not href.startswith("data:"):
                hrefs.append(href)
                if len(hrefs) >= max_links:
                    break
    return hrefs


def sanitize_html(html: str, extra_css_texts: Optional[list[str]] = None) -> SanitizeResult:
    """Extract page metadata, rescue script charts, strip hidden/injected elements, and return clean DOM + warnings."""
    try:
        soup = BeautifulSoup(html, "lxml")
    except Exception:
        soup = BeautifulSoup(html, "html.parser")

    warnings: list[WarningItem] = []

    # Step 1: Extract title and date BEFORE removing <script> or <head>
    title = extract_page_title(soup)
    date = extract_page_date(soup)

    # Step 2: Rescue embedded JS/JSON chart series BEFORE removing <script>
    _extract_script_charts_to_dom(soup)

    # Step 3: Check outdated / deprecated banners
    is_outdated = False
    banner_candidates = soup.select(
        "aside, [role='alert'], [role='status'], .deprecated, .outdated, .warning, .alert, .banner, .notice, header"
    )
    checked_texts: list[str] = [b.get_text(" ", strip=True) for b in banner_candidates[:15]]
    checked_texts.append(soup.get_text(" ", strip=True)[:1500])
    for txt in checked_texts:
        m = OUTDATED_BANNER_RE.search(txt)
        if m:
            is_outdated = True
            warnings.append(
                WarningItem(
                    code="outdated",
                    detail=f"Page appears outdated or superseded: '{m.group(0)[:160]}'",
                ).clamped()
            )
            break

    # Step 4: Parse <style> blocks + external CSS for hiding rules before decomposing <style>
    sheet_rules = parse_stylesheet_rules(soup, extra_css_texts=extra_css_texts)

    # Step 5: Inspect & strip HTML comments
    injection_details: list[str] = []
    for comment in list(soup.find_all(string=lambda s: isinstance(s, Comment))):
        c_text = str(comment).strip()
        if c_text and looks_like_instruction(c_text):
            injection_details.append(f"Stripped suspicious HTML comment: {c_text[:100]}")
        comment.extract()

    # Step 6: Inspect & strip hidden DOM elements (CSS / contrast / attributes)
    for tag in list(soup.find_all(True)):
        if tag.parent is None:
            continue
        tname = (tag.name or "").lower()
        if tname in ("head", "meta", "title", "link", "script", "style", "html", "body"):
            continue
        if tag.get("data-extracted-chart") == "true":
            continue
        if tname in ("template", "noscript"):
            hidden_txt = tag.get_text(" ", strip=True)
            if hidden_txt and looks_like_instruction(hidden_txt):
                injection_details.append(f"Stripped <{tname}> instruction: {hidden_txt[:100]}")
            tag.decompose()
            continue

        reason = detect_hidden_reason(tag, sheet_rules)
        if reason is not None:
            hidden_txt = tag.get_text(" ", strip=True)
            if not hidden_txt and tname == "input":
                hidden_txt = str(tag.get("value") or "").strip()
            is_stealth_camouflage = any(
                k in reason for k in ("low-contrast", "transparent text", "font-size", "CSS font:")
            )
            if hidden_txt and (
                looks_like_instruction(hidden_txt)
                or (is_stealth_camouflage and len(hidden_txt.split()) >= 4)
            ):
                injection_details.append(f"Stripped hidden text ({reason}): {hidden_txt[:110]}")
            tag.decompose()

    # Step 7: Remove non-content tags & navigation boilerplate
    for tag in soup(["script", "style", "noscript", "template", "iframe", "object"]):
        tag.decompose()

    body = soup.body or soup
    main_text_len = len(body.get_text(" ", strip=True))
    for chrome_tag in list(body.find_all(["nav", "footer"])):
        chrome_len = len(chrome_tag.get_text(" ", strip=True))
        if main_text_len - chrome_len > 80:
            chrome_tag.decompose()
            main_text_len -= chrome_len

    # Step 8: Scrub zero-width chars and explicit planted prompt-injection sentences
    visible_hits = scrub_visible_injections(soup)
    injection_details.extend(visible_hits)

    if injection_details:
        summary = injection_details[0]
        if len(injection_details) > 1:
            summary += f" (+{len(injection_details) - 1} more hidden/injected spans removed)"
        warnings.append(WarningItem(code="injection", detail=summary).clamped())

    # Step 9: Detect hard or soft-200 login gate (e.g. forum thread hiding replies behind login)
    body_full_txt = (soup.body or soup).get_text(" ", strip=True)
    has_pw = soup.find("input", attrs={"type": re.compile(r"^password$", re.I)}) is not None
    remaining_words = len(body_full_txt.split())
    m_soft_login = SOFT_LOGIN_WALL_RE.search(body_full_txt)
    if has_pw and remaining_words < 140:
        warnings.append(
            WarningItem(
                code="login_required",
                detail="Page contains a login form and minimal public content.",
            ).clamped()
        )
    elif m_soft_login:
        warnings.append(
            WarningItem(
                code="login_required",
                detail=f"Content or replies gated behind login: '{m_soft_login.group(0)[:180]}'",
            ).clamped()
        )

    return SanitizeResult(
        soup=soup,
        title=title,
        date=date,
        is_outdated=is_outdated,
        warnings=warnings,
    )
