"""Split a sanitized page into sections (by h1-h4) and tables."""
import hashlib
import math
import re
from collections import Counter
from dataclasses import dataclass, field

from bs4 import NavigableString, Tag
from markdownify import markdownify

from .markers import STRONG_PLACEHOLDER, Markers

HEADINGS = ["h1", "h2", "h3", "h4"]
ALL_HEADINGS = ["h1", "h2", "h3", "h4", "h5", "h6"]
TABLE_PARTS = {"table", "thead", "tbody", "tfoot", "tr", "td", "th", "caption", "colgroup", "col"}
KEEP_ATTRS = {"a": {"href"}, "td": {"rowspan", "colspan"}, "th": {"rowspan", "colspan"}}


@dataclass
class SliceStats:
    hidden: Counter = field(default_factory=Counter)
    hidden_injection: int = 0
    strong: int = 0
    weak: int = 0


@dataclass
class Slice:
    slice_id: str
    kind: str  # "section" | "table"
    title: str
    path: list[str]
    content: str
    stats: SliceStats

    @property
    def tokens(self) -> int:
        return max(1, math.ceil(len(self.content) / 4))


def _md(html: str) -> str:
    return markdownify(html, heading_style="ATX", bullets="-", strip=["form", "button"])


def _clean_attrs(root: Tag) -> None:
    for el in root.find_all(True):
        keep = KEEP_ATTRS.get(el.name, set())
        el.attrs = {k: v for k, v in el.attrs.items() if k in keep}
        if el.name == "a" and re.match(r"\s*(javascript|data|vbscript):", el.get("href", ""), re.I):
            del el["href"]
    for img in root.find_all("img"):
        alt = (img.get("alt") or "").strip()
        img.replace_with(NavigableString(f"[Image: {alt}]" if alt else ""))


def _is_layout_table(t: Tag) -> bool:
    """A table that wraps page structure (headings inside) is layout, not data."""
    return t.find(ALL_HEADINGS) is not None


class Slicer:
    def __init__(self, root: Tag, markers: Markers, page_title: str):
        self.root = root
        self.m = markers
        self.page_title = page_title
        self.ids: Counter = Counter()

    def _title_text(self, text: str) -> str:
        """Heading/caption text with markers removed; a cut instruction shows as [removed]."""
        out = []
        last = 0
        for mt in self.m.re.finditer(text):
            out.append(text[last:mt.start()])
            if mt.group(1) == "s":
                out.append("[removed]")
            last = mt.end()
        out.append(text[last:])
        return re.sub(r"\s+", " ", "".join(out)).strip()

    def _id(self, kind: str, path: list[str]) -> str:
        key = kind + "|" + " > ".join(path)
        n = self.ids[key]
        self.ids[key] += 1
        h = hashlib.sha1(f"{key}|{n}".encode()).hexdigest()[:8]
        return ("s-" if kind == "section" else "t-") + h

    def _finish(self, text: str, stats: SliceStats) -> str:
        def rep(mt):
            kind = mt.group(1)
            if kind == "h":
                stats.hidden[mt.group(2)] += 1
                if mt.group(3) == "1":
                    stats.hidden_injection += 1
                return ""
            if kind == "s":
                stats.strong += 1
                return STRONG_PLACEHOLDER
            if kind == "x":
                stats.strong += 1
                return ""
            if kind == "w":
                stats.weak += 1
                return ""
            return ""
        text = self.m.re.sub(rep, text)
        text = re.sub(r"[ \t]+\]\(", "](", text)
        text = re.sub(r"\[[ \t]+", "[", text)
        text = re.sub(r"[ \t]+\n", "\n", text)
        text = re.sub(r"\n{3,}", "\n\n", text)
        return text.strip()

    def _table_markdown(self, t: Tag) -> str:
        cap = t.find("caption")
        if cap:
            cap.extract()
        complex_table = t.find("table") is not None or any(
            str(c.get("rowspan", "1")).strip() not in ("", "1") or str(c.get("colspan", "1")).strip() not in ("", "1")
            for c in t.find_all(["td", "th"])
        )
        if complex_table:
            # Merged cells cannot be expressed in Markdown: keep clean HTML.
            html = str(t)
            html = re.sub(r">\s+<", "><", html)
            return html
        if not t.find("th"):
            first = t.find("tr")
            if first:
                for td in first.find_all("td", recursive=False):
                    td.name = "th"
        for s in list(t.find_all(string=True)):
            if "|" in s:
                s.replace_with(NavigableString(s.replace("|", "\\|")))
        return _md(str(t))

    def run(self) -> list[Slice]:
        root = self.root
        _clean_attrs(root)

        # 1. layout tables are not data: unwrap them into blocks
        for t in root.find_all("table"):
            if not t.decomposed and _is_layout_table(t):
                for part in [t] + t.find_all(TABLE_PARTS):
                    part.name = "div"

        # 2. data tables -> their own slices, replaced by a pointer token
        tables: list[dict] = []
        per_heading: Counter = Counter()
        for t in root.find_all("table"):
            if t.find_parent("table"):
                continue
            cap = t.find("caption")
            title = self._title_text(cap.get_text(" ", strip=True)) if cap else ""
            if not title:
                prev = t.find_previous(ALL_HEADINGS)
                if prev:
                    base = self._title_text(prev.get_text(" ", strip=True))
                    per_heading[base] += 1
                    n = per_heading[base]
                    title = f"{base} (table)" if n == 1 else f"{base} (table {n})"
            if not title:
                heads = [self._title_text(c.get_text(" ", strip=True)) for c in t.find("tr").find_all(["th", "td"])] if t.find("tr") else []
                title = "Table: " + ", ".join(h for h in heads if h)[:80] if any(heads) else f"Table {len(tables) + 1}"
            content = self._table_markdown(t)
            idx = len(tables)
            tables.append({"title": title, "content": content})
            token = NavigableString("\n\n" + self.m.table(idx) + "\n\n")
            t.replace_with(token)

        # 3. headings -> boundary tokens
        heads: list[tuple[int, str]] = []
        for h in root.find_all(HEADINGS):
            raw = h.get_text(" ")
            title = self._title_text(raw)
            keep = "".join(
                (self.m.strong_count() if mt.group(1) == "s" else mt.group(0))
                for mt in self.m.re.finditer(raw)
            )
            if not title or title == "[removed]" and not self.m.strip(raw).strip():
                h.replace_with(NavigableString(" " + keep + " "))
                continue
            idx = len(heads)
            heads.append((int(h.name[1]), title))
            h.replace_with(NavigableString("\n\n" + self.m.heading(idx) + keep + "\n\n"))

        md = _md(str(root))

        # 4. split into sections
        slices: list[Slice] = []
        seen_tables: set[int] = set()
        bounds = [mt for mt in self.m.re.finditer(md) if mt.group(1) == "g"]
        segments = [(None, md[: bounds[0].start()] if bounds else md)]
        for i, mt in enumerate(bounds):
            end = bounds[i + 1].start() if i + 1 < len(bounds) else len(md)
            segments.append((int(mt.group(2)), md[mt.end():end]))

        stack: list[tuple[int, str]] = []
        head_titles = {t for _, t in heads}
        intro_title = self.page_title if self.page_title and self.page_title not in head_titles else "Top of page"
        for head_idx, body in segments:
            if head_idx is None:
                level, title, path = 1, intro_title, [intro_title]
            else:
                level, title = heads[head_idx]
                while stack and stack[-1][0] >= level:
                    stack.pop()
                stack.append((level, title))
                path = [t for _, t in stack]

            table_slices: list[Slice] = []

            def table_pointer(mt):
                if mt.group(1) != "t":
                    return mt.group(0)
                idx = int(mt.group(2))
                if idx in seen_tables:
                    return ""
                seen_tables.add(idx)
                tb = tables[idx]
                tpath = path + [tb["title"]]
                stats = SliceStats()
                sid = self._id("table", tpath)
                content = self._finish(tb["content"], stats)
                table_slices.append(Slice(sid, "table", tb["title"], tpath, content, stats))
                return f"\n\n[Table: {tb['title']} \u2192 slice_id {sid}]\n\n"

            body = self.m.re.sub(table_pointer, body)
            stats = SliceStats()
            text = self._finish(body, stats)
            if text:
                heading = "#" * level + " " + title
                sid = self._id("section", path)
                slices.append(Slice(sid, "section", title, path, heading + "\n\n" + text, stats))
            elif table_slices or sum(stats.hidden.values()) or stats.strong or stats.weak:
                # no visible body of its own: attach marker counts to the first table, if any
                if table_slices:
                    t0 = table_slices[0].stats
                    t0.hidden.update(stats.hidden)
                    t0.hidden_injection += stats.hidden_injection
                    t0.strong += stats.strong
                    t0.weak += stats.weak
            slices.extend(table_slices)

        for idx, tb in enumerate(tables):  # tokens lost by the converter (should not happen)
            if idx not in seen_tables:
                stats = SliceStats()
                path = [intro_title, tb["title"]]
                slices.append(Slice(self._id("table", path), "table", tb["title"], path,
                                    self._finish(tb["content"], stats), stats))
        return slices


def build_slices(root: Tag, markers: Markers, page_title: str) -> list[Slice]:
    return Slicer(root, markers, page_title).run()
