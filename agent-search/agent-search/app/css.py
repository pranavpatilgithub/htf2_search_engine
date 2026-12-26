"""Just enough CSS to decide whether text is visible.

Parses <style> blocks and inline styles, applies the cascade (importance,
specificity, order), resolves var(), and parses colours and lengths.
"""
import colorsys
import re

_COMMENT = re.compile(r"/\*.*?\*/", re.S)
_IMPORTANT = re.compile(r"!\s*important\s*$", re.I)
# Rules that only apply in some interaction state (or style pseudo-elements)
# never hide content permanently, so they are skipped.
SKIP_SELECTOR = re.compile(
    r":(?::)?(?:hover|focus|focus-within|focus-visible|active|visited|target|checked|"
    r"before|after|placeholder|selection|first-line|first-letter|marker|backdrop|"
    r"-webkit-[\w-]+|-moz-[\w-]+)\b",
    re.I,
)
VIEWPORTS = (375, 1440)  # a rule in a width media query applies only if it applies on both


def parse_declarations(text: str) -> list[tuple[str, str, bool]]:
    out = []
    for part in text.split(";"):
        if ":" not in part:
            continue
        prop, val = part.split(":", 1)
        prop, val = prop.strip().lower(), val.strip()
        imp = bool(_IMPORTANT.search(val))
        if imp:
            val = _IMPORTANT.sub("", val).strip()
        if prop and val:
            out.append((prop, val if prop.startswith("--") else val.lower(), imp))
    return out


def _split_selectors(prelude: str) -> list[str]:
    out, depth, cur = [], 0, ""
    for ch in prelude:
        if ch in "([":
            depth += 1
        elif ch in ")]":
            depth -= 1
        if ch == "," and depth == 0:
            out.append(cur.strip())
            cur = ""
        else:
            cur += ch
    if cur.strip():
        out.append(cur.strip())
    return out


def _media_applies(query: str) -> bool:
    q = query.strip().lower()
    if not q or q in ("all", "screen"):
        return True
    if re.search(r"\b(print|speech)\b", q) and not re.search(r"\b(screen|all)\b", q):
        return False
    if re.search(r"\bnot\b", q):
        return False
    conds = re.findall(r"\((min|max)-width\s*:\s*([\d.]+)(px|em|rem)\)", q)
    if re.search(r"\((?!min-width|max-width)[\w-]+\s*:", q):
        return False  # orientation, hover, prefers-*, height...: not certain to apply
    for vw in VIEWPORTS:
        for kind, num, unit in conds:
            px = float(num) * (16 if unit in ("em", "rem") else 1)
            if (kind == "min" and vw < px) or (kind == "max" and vw > px):
                return False
    return True


def parse_stylesheet(css: str, limit: int = 5000) -> list[tuple[str, list]]:
    rules: list[tuple[str, list]] = []
    _parse_block(_COMMENT.sub("", css), rules, limit)
    return rules


def _parse_block(css: str, rules: list, limit: int) -> None:
    i, n = 0, len(css)
    while i < n and len(rules) < limit:
        j = css.find("{", i)
        if j < 0:
            return
        prelude = css[i:j]
        if ";" in prelude:  # drop statements such as @import ...;
            prelude = prelude.rsplit(";", 1)[1]
        prelude = prelude.strip()
        depth, k = 1, j + 1
        while k < n and depth:
            if css[k] == "{":
                depth += 1
            elif css[k] == "}":
                depth -= 1
            k += 1
        body = css[j + 1 : k - 1]
        i = k
        low = prelude.lower()
        if low.startswith("@"):
            if low.startswith("@media"):
                if _media_applies(low[6:]):
                    _parse_block(body, rules, limit)
            elif low.startswith(("@supports", "@layer", "@container", "@scope", "@document")):
                _parse_block(body, rules, limit)
            continue
        decls = parse_declarations(body)
        if decls:
            for sel in _split_selectors(prelude):
                rules.append((sel, decls))


def specificity(sel: str) -> tuple[int, int, int]:
    s = re.sub(r"\[[^\]]*\]", " .attr ", sel)
    s = re.sub(r":where\([^)]*\)", "", s)
    a = len(re.findall(r"#[\w-]+", s))
    b = len(re.findall(r"\.[\w-]+", s)) + len(re.findall(r"(?<!:):(?!not|is|where|has)[\w-]+", s))
    c = len(re.findall(r"(?:^|[\s>+~(])([a-zA-Z][\w-]*)", s))
    return (a, b, c)


# ---------------------------------------------------------------- values

_VAR = re.compile(r"var\(\s*(--[\w-]+)\s*(?:,\s*([^()]*(?:\([^()]*\)[^()]*)*))?\)")


def resolve_vars(val: str, env: dict) -> str | None:
    for _ in range(8):
        if "var(" not in val:
            return val
        def rep(m):
            v = env.get(m.group(1))
            if v is None:
                v = m.group(2)
            if v is None:
                raise KeyError
            return v.strip()
        try:
            val = _VAR.sub(rep, val)
        except KeyError:
            return None
    return None if "var(" in val else val


_LEN = re.compile(r"^(-?\d*\.?\d+)(px|em|rem|%|pt|pc|cm|mm|in|vw|vh|vmin|vmax|ex|ch)?$")


def parse_length(val: str | None, font_px: float = 16.0) -> float | None:
    """Length in px. Percentages return None except 0% (we do not know the box)."""
    if val is None:
        return None
    v = val.strip()
    m = _LEN.match(v)
    if not m:
        m2 = re.match(r"^calc\(\s*(-?\d*\.?\d+)(px|em|rem|vw|vh)?\s*\)$", v)
        if not m2:
            return None
        m = m2
    num, unit = float(m.group(1)), m.group(2)
    if unit is None:
        return num if num == 0 else None
    return {
        "px": num, "em": num * font_px, "rem": num * 16, "ex": num * font_px / 2,
        "ch": num * font_px / 2, "pt": num * 4 / 3, "pc": num * 16, "cm": num * 37.8,
        "mm": num * 3.78, "in": num * 96, "vw": num * 12.8, "vh": num * 8,
        "vmin": num * 8, "vmax": num * 12.8, "%": (0.0 if num == 0 else None),
    }[unit]


_FONT_KEYWORDS = {"xx-small": 9, "x-small": 10, "small": 13, "medium": 16, "large": 18,
                  "x-large": 24, "xx-large": 32, "xxx-large": 48}


def font_size_px(val: str | None, parent_px: float) -> float:
    if not val or val in ("inherit", "unset", "initial", "revert"):
        return parent_px if val != "initial" else 16.0
    if val in _FONT_KEYWORDS:
        return float(_FONT_KEYWORDS[val])
    if val == "smaller":
        return parent_px / 1.2
    if val == "larger":
        return parent_px * 1.2
    m = re.match(r"^(-?\d*\.?\d+)%$", val)
    if m:
        return parent_px * float(m.group(1)) / 100
    px = parse_length(val, parent_px)
    return parent_px if px is None else max(px, 0.0)


def font_shorthand_size(val: str) -> str | None:
    for tok in val.replace(",", " ").split():
        tok = tok.split("/")[0]
        if tok in _FONT_KEYWORDS or re.match(r"^(\d*\.?\d+(px|em|rem|%|pt|vw|vh)|0)$", tok):
            return tok
    return None


def parse_opacity(val: str | None) -> float | None:
    if val is None:
        return None
    m = re.match(r"^(-?\d*\.?\d+)(%)?$", val.strip())
    if not m:
        return None
    x = float(m.group(1))
    return x / 100 if m.group(2) else x


# ---------------------------------------------------------------- colours

NAMED = {
    "black": (0, 0, 0), "white": (255, 255, 255), "red": (255, 0, 0), "green": (0, 128, 0),
    "blue": (0, 0, 255), "yellow": (255, 255, 0), "gray": (128, 128, 128),
    "grey": (128, 128, 128), "silver": (192, 192, 192), "maroon": (128, 0, 0),
    "navy": (0, 0, 128), "purple": (128, 0, 128), "teal": (0, 128, 128),
    "olive": (128, 128, 0), "lime": (0, 255, 0), "aqua": (0, 255, 255),
    "cyan": (0, 255, 255), "fuchsia": (255, 0, 255), "magenta": (255, 0, 255),
    "orange": (255, 165, 0), "snow": (255, 250, 250), "ivory": (255, 255, 240),
    "whitesmoke": (245, 245, 245), "ghostwhite": (248, 248, 255),
    "floralwhite": (255, 250, 240), "mintcream": (245, 255, 250), "azure": (240, 255, 255),
    "aliceblue": (240, 248, 255), "seashell": (255, 245, 238), "linen": (250, 240, 230),
    "honeydew": (240, 255, 240), "lavenderblush": (255, 240, 245),
    "lightgray": (211, 211, 211), "lightgrey": (211, 211, 211),
    "gainsboro": (220, 220, 220), "darkgray": (169, 169, 169), "darkgrey": (169, 169, 169),
    "dimgray": (105, 105, 105), "dimgrey": (105, 105, 105), "beige": (245, 245, 220),
    "cornsilk": (255, 248, 220), "oldlace": (253, 245, 230),
}
_COLOR_TOKEN = re.compile(
    r"#[0-9a-f]{3,8}\b|(?:rgba?|hsla?)\([^)]*\)|\btransparent\b|\b(?:" + "|".join(NAMED) + r")\b",
    re.I,
)

RGBA = tuple[float, float, float, float]


def _num(s: str, scale: float) -> float:
    s = s.strip()
    if s.endswith("%"):
        return float(s[:-1]) * scale / 100
    return float(s)


def parse_color(val: str | None) -> RGBA | None:
    """Return (r, g, b, alpha) or None if unknown."""
    if not val:
        return None
    v = val.strip().lower()
    if v == "transparent":
        return (0, 0, 0, 0.0)
    if v in NAMED:
        return (*NAMED[v], 1.0)
    if v.startswith("#"):
        h = v[1:]
        if len(h) in (3, 4):
            h = "".join(c * 2 for c in h)
        if len(h) in (6, 8) and re.fullmatch(r"[0-9a-f]+", h):
            r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
            a = int(h[6:8], 16) / 255 if len(h) == 8 else 1.0
            return (r, g, b, a)
        return None
    m = re.match(r"^(rgba?|hsla?)\((.*)\)$", v)
    if not m:
        return None
    parts = [p for p in re.split(r"[\s,/]+", m.group(2).strip()) if p]
    try:
        if m.group(1).startswith("rgb") and len(parts) >= 3:
            r, g, b = (_num(p, 255) for p in parts[:3])
            a = _num(parts[3], 1) if len(parts) > 3 else 1.0
            return (r, g, b, a)
        if m.group(1).startswith("hsl") and len(parts) >= 3:
            hue = float(parts[0].replace("deg", "")) / 360
            s, l = _num(parts[1], 1), _num(parts[2], 1)
            r, g, b = colorsys.hls_to_rgb(hue % 1, l, s)
            a = _num(parts[3], 1) if len(parts) > 3 else 1.0
            return (r * 255, g * 255, b * 255, a)
    except ValueError:
        return None
    return None


def color_in_shorthand(val: str) -> RGBA | None:
    m = _COLOR_TOKEN.search(val)
    return parse_color(m.group(0)) if m else None


def _lum(c) -> float:
    def ch(x):
        x = x / 255
        return x / 12.92 if x <= 0.03928 else ((x + 0.055) / 1.055) ** 2.4
    return 0.2126 * ch(c[0]) + 0.7152 * ch(c[1]) + 0.0722 * ch(c[2])


def contrast(fg: RGBA, bg: tuple) -> float:
    a = fg[3]
    eff = tuple(a * fg[i] + (1 - a) * bg[i] for i in range(3))
    l1, l2 = sorted((_lum(eff), _lum(bg)), reverse=True)
    return (l1 + 0.05) / (l2 + 0.05)
