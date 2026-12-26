import hashlib
import re
from typing import Optional
from bs4 import BeautifulSoup, NavigableString, Tag

from cache import ParsedSlice
from config import (
    MAX_PARSED_SLICES,
    MAX_SLICE_TOKENS,
    MAX_TABLE_SLICE_TOKENS,
    TARGET_SLICE_TOKENS,
)
from models import SliceKind
from sanitizer import sanitize_html

HEADING_TAGS = {"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6}
CONTAINER_TAGS = {
    "html",
    "body",
    "main",
    "article",
    "section",
    "div",
    "header",
    "aside",
    "form",
    "fieldset",
    "details",
}
CHART_KEYWORD_RE = re.compile(
    r"\b(?:chart|graph|plot|histogram|benchmark|latency|throughput|trend|breakdown|distribution|comparison)\b",
    re.IGNORECASE,
)


def estimate_tokens(text: str) -> int:
    """Estimate BPE token count quickly using word and 4-char chunk heuristics."""
    if not text or not text.strip():
        return 0
    words = len(text.split())
    chars_est = (len(text) + 3) // 4
    return max(1, max(words, chars_est))


def slugify(text: str, max_len: int = 40) -> str:
    """Turn a heading or title into a clean URL-safe slug for deterministic slice IDs."""
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    if not slug:
        slug = "slice"
    return slug[:max_len].strip("-") or "slice"


def inline_to_markdown(node: Tag | NavigableString) -> str:
    """Convert inline HTML elements (bold, italic, code, links, images) into lightweight Markdown."""
    if isinstance(node, NavigableString):
        return re.sub(r"[ \t\r\n]+", " ", str(node))
    if not isinstance(node, Tag):
        return ""
    name = (node.name or "").lower()
    if name == "br":
        return "\n"
    if name == "code" and (not node.parent or (node.parent.name or "").lower() != "pre"):
        txt = node.get_text("", strip=True)
        return f"`{txt}`" if txt else ""
    inner = "".join(
        inline_to_markdown(c) for c in node.children if isinstance(c, (Tag, NavigableString))
    )
    inner_stripped = inner.strip()
    if not inner_stripped:
        if name == "img":
            alt = str(node.get("alt") or "").strip()
            return f"[Image: {alt}]" if alt else ""
        return ""
    if name in ("strong", "b"):
        return f" **{inner_stripped}** "
    if name in ("em", "i"):
        return f" *{inner_stripped}* "
    if name == "a":
        href = str(node.get("href") or "").strip()
        if href and not href.startswith(("#", "javascript:")):
            return f" [{inner_stripped}]({href}) "
        return f" {inner_stripped} "
    return inner


def clean_inline_text(tag: Tag) -> str:
    """Render an HTML element's inline Markdown and normalize extra whitespace."""
    raw = inline_to_markdown(tag)
    lines = [re.sub(r" {2,}", " ", ln).strip() for ln in raw.splitlines()]
    return "\n".join(ln for ln in lines if ln)


def _expand_tr_grid(rows_tags: list[Tag]) -> list[list[str]]:
    """Expand <tr>/<th>/<td> elements with colspan and rowspan into a rectangular 2D string grid."""
    grid: dict[tuple[int, int], str] = {}
    max_col = 0
    num_rows = len(rows_tags)

    for r_idx, tr in enumerate(rows_tags):
        c_idx = 0
        cells = tr.find_all(["th", "td"], recursive=False)
        if not cells:
            cells = tr.find_all(["th", "td"])
        for cell in cells:
            while (r_idx, c_idx) in grid:
                c_idx += 1
            text = re.sub(r"\s+", " ", cell.get_text(" ", strip=True)).replace("|", "\\|")
            try:
                colspan = max(1, min(20, int(cell.get("colspan", 1))))  # type: ignore[arg-type]
            except (ValueError, TypeError):
                colspan = 1
            try:
                rowspan = max(1, min(50, int(cell.get("rowspan", 1))))  # type: ignore[arg-type]
            except (ValueError, TypeError):
                rowspan = 1

            for dr in range(rowspan):
                for dc in range(colspan):
                    rr = r_idx + dr
                    cc = c_idx + dc
                    if rr < max(num_rows, r_idx + rowspan):
                        grid[(rr, cc)] = (
                            text if (dr == 0 and dc == 0 or colspan > 1 or rowspan > 1) else ""
                        )
                    max_col = max(max_col, cc + 1)
            c_idx += colspan

    total_rows = max((r for r, _ in grid.keys()), default=-1) + 1
    if total_rows == 0 or max_col == 0:
        return []

    matrix: list[list[str]] = []
    for r in range(total_rows):
        row = [grid.get((r, c), "") for c in range(max_col)]
        if any(cell.strip() for cell in row):
            matrix.append(row)
    return matrix


def extract_html_table_matrix(table_tag: Tag) -> list[list[str]]:
    """
    Expand colspan/rowspan into a 2D cell grid, merge multi-row <thead> headers,
    and synthesize column headers for vertical key-value tables so row 0 data is never lost.
    """
    thead_trs: list[Tag] = []
    body_trs: list[Tag] = []

    for sec in table_tag.find_all("thead", recursive=False):
        thead_trs.extend(sec.find_all("tr", recursive=False))
    for sec_name in ("tbody", "tfoot"):
        for sec in table_tag.find_all(sec_name, recursive=False):
            body_trs.extend(sec.find_all("tr", recursive=False))
    direct_trs = table_tag.find_all("tr", recursive=False)
    if direct_trs:
        body_trs.extend(direct_trs)
    if not thead_trs and not body_trs:
        body_trs = table_tag.find_all("tr")

    if thead_trs:
        head_matrix = _expand_tr_grid(thead_trs)
        body_matrix = _expand_tr_grid(body_trs)
        if head_matrix:
            col_count = max(
                max((len(r) for r in head_matrix), default=0),
                max((len(r) for r in body_matrix), default=0),
            )
            merged_header: list[str] = []
            for c in range(col_count):
                col_parts: list[str] = []
                for hr in head_matrix:
                    val = hr[c].strip() if c < len(hr) else ""
                    if val and val not in col_parts:
                        col_parts.append(val)
                merged_header.append(" - ".join(col_parts) if col_parts else f"Col {c + 1}")
            return [merged_header, *body_matrix]

    all_trs = thead_trs + body_trs
    matrix = _expand_tr_grid(all_trs)
    if not matrix:
        return []

    # Check if row 0 is actually a horizontal header row (all <th> and not a 2-col vertical key-value table)
    first_tr = all_trs[0] if all_trs else None
    has_horizontal_header = False
    if isinstance(first_tr, Tag):
        first_cells = first_tr.find_all(["th", "td"], recursive=False) or first_tr.find_all(["th", "td"])
        if first_cells and all((c.name or "").lower() == "th" for c in first_cells):
            has_horizontal_header = True

    if not has_horizontal_header:
        col_count = max(len(r) for r in matrix)
        if col_count == 2:
            matrix.insert(0, ["Field", "Value"])
        else:
            matrix.insert(0, [f"Column {i + 1}" for i in range(col_count)])

    return matrix


def extract_aria_table_matrix(role_table: Tag) -> list[list[str]]:
    """Extract rows and cells from ARIA role='table' or role='grid' containers into a 2D matrix."""
    matrix: list[list[str]] = []
    has_colheader = False
    for r_idx, row_el in enumerate(role_table.find_all(attrs={"role": re.compile(r"^row$", re.I)})):
        cells = row_el.find_all(
            attrs={"role": re.compile(r"^(columnheader|rowheader|cell|gridcell)$", re.I)}
        )
        if cells:
            if r_idx == 0 and any("columnheader" in str(c.get("role", "")).lower() for c in cells):
                has_colheader = True
            row = [
                re.sub(r"\s+", " ", c.get_text(" ", strip=True)).replace("|", "\\|")
                for c in cells
            ]
            if any(row):
                matrix.append(row)
    if matrix and not has_colheader:
        col_count = max(len(r) for r in matrix)
        synth = ["Field", "Value"] if col_count == 2 else [f"Column {i + 1}" for i in range(col_count)]
        matrix.insert(0, synth)
    return matrix


def detect_pricing_or_card_grid(container: Tag) -> Optional[list[list[str]]]:
    """
    Detect repeated sibling cards (e.g. SaaS pricing tiers Free / Team / Enterprise)
    so plan names stay paired with their prices, seats, and features instead of flattening.
    """
    if (container.name or "").lower() not in ("div", "section", "ul"):
        return None
    children = [c for c in container.find_all(recursive=False) if isinstance(c, Tag)]
    if not (2 <= len(children) <= 6):
        return None

    cards: list[tuple[str, list[str]]] = []
    has_numeric_signal = False

    for child in children:
        if child.find("table") is not None:
            return None
        heading = child.find(["h2", "h3", "h4", "h5", "strong"])
        if not isinstance(heading, Tag):
            return None
        plan_name = re.sub(r"\s+", " ", heading.get_text(" ", strip=True)).replace("|", "\\|")
        if not plan_name or len(plan_name) > 50:
            return None

        details: list[str] = []
        lis = child.find_all("li")
        if lis:
            for li in lis:
                t = re.sub(r"\s+", " ", li.get_text(" ", strip=True)).replace("|", "\\|")
                if t and t != plan_name:
                    details.append(t)
        for p in child.find_all(["p", "div", "span"], recursive=False):
            t = re.sub(r"\s+", " ", p.get_text(" ", strip=True)).replace("|", "\\|")
            if t and t != plan_name and t not in details and len(t) <= 120:
                details.append(t)
        if not details:
            full_t = re.sub(r"\s+", " ", child.get_text(" ", strip=True)).replace("|", "\\|")
            rem = full_t.replace(plan_name, "", 1).strip(" :-–—")
            if rem and len(rem) <= 200:
                details.append(rem)

        if not details:
            return None
        joined = " ".join(details)
        if re.search(
            r"(\$|\€|\£|\₹|\b\d+\b|\bfree\b|\bunlimited\b|\bmonth\b|\bseat|\buser)",
            joined,
            re.I,
        ):
            has_numeric_signal = True
        cards.append((plan_name, details[:10]))

    if not has_numeric_signal or len(cards) < 2:
        return None
    names = [c[0].lower() for c in cards]
    if len(set(names)) != len(names):
        return None

    matrix: list[list[str]] = [["Plan / Tier", "Details"]]
    for plan_name, details in cards:
        matrix.append([plan_name, "; ".join(details)])
    return matrix


def matrix_to_markdown_chunks(
    matrix: list[list[str]], max_tokens: int = MAX_TABLE_SLICE_TOKENS
) -> list[str]:
    """Render a 2D table matrix to Markdown, splitting large tables by row while repeating headers."""
    if not matrix:
        return []
    col_count = max(len(r) for r in matrix)
    norm = [r + [""] * (col_count - len(r)) for r in matrix]

    header_line = "| " + " | ".join(norm[0]) + " |"
    sep_line = "| " + " | ".join(["---"] * col_count) + " |"
    head_lines = [header_line, sep_line]
    data_rows = ["| " + " | ".join(r) + " |" for r in norm[1:]]

    if not data_rows:
        return ["\n".join(head_lines)]

    chunks: list[str] = []
    cur: list[str] = []
    for row_str in data_rows:
        candidate = "\n".join(head_lines + cur + [row_str])
        if cur and estimate_tokens(candidate) > max_tokens:
            chunks.append("\n".join(head_lines + cur))
            cur = []
        cur.append(row_str)
    if cur:
        chunks.append("\n".join(head_lines + cur))
    return chunks


def extract_chart_text(tag: Tag) -> Optional[str]:
    """Extract structured labels, tooltips, captions, and series numbers from <svg>, <canvas>, or chart <figure>."""
    name = (tag.name or "").lower()
    parts: list[str] = []

    if tag.get("data-extracted-chart") == "true":
        txt = tag.get_text("\n", strip=True)
        return txt if txt else None

    aria = str(tag.get("aria-label") or "").strip()
    if aria:
        parts.append(f"Chart label: {aria}")

    if name == "figure":
        cap = tag.find("figcaption")
        cap_txt = cap.get_text(" ", strip=True) if isinstance(cap, Tag) else ""
        if cap_txt:
            parts.append(f"Caption: {cap_txt}")
        svg = tag.find("svg")
        if isinstance(svg, Tag):
            svg_txt = extract_chart_text(svg)
            if svg_txt:
                parts.append(svg_txt)
        canv = tag.find("canvas")
        if isinstance(canv, Tag):
            canv_txt = extract_chart_text(canv)
            if canv_txt:
                parts.append(canv_txt)
        extracted_div = tag.find(attrs={"data-extracted-chart": "true"})
        if isinstance(extracted_div, Tag) and extracted_div.get_text(strip=True):
            parts.append(extracted_div.get_text("\n", strip=True))
        img = tag.find("img")
        if isinstance(img, Tag):
            alt = str(img.get("alt") or "").strip()
            if alt and (
                CHART_KEYWORD_RE.search(alt)
                or CHART_KEYWORD_RE.search(cap_txt)
                or any(ch.isdigit() for ch in alt)
            ):
                parts.append(f"Chart description: {alt}")
        for attr, val in tag.attrs.items():
            if attr.startswith("data-") and isinstance(val, str) and any(ch.isdigit() for ch in val):
                parts.append(f"{attr}: {val[:400]}")

        # Only classify a <figure> as a chart if it actually yielded chart data beyond a plain photo caption
        has_chart_body = (
            svg is not None
            or canv is not None
            or extracted_div is not None
            or any(p.startswith("Chart description:") or p.startswith("data-") for p in parts)
        )
        if not has_chart_body:
            return None
        joined = "\n".join(dict.fromkeys(p for p in parts if p))
        return joined if joined else None

    if name == "svg":
        # Direct <title> and <desc> children of <svg>
        title_el = tag.find("title", recursive=False)
        desc_el = tag.find("desc", recursive=False)
        if isinstance(title_el, Tag) and title_el.get_text(strip=True):
            parts.append(f"Title: {title_el.get_text(' ', strip=True)}")
        if isinstance(desc_el, Tag) and desc_el.get_text(strip=True):
            parts.append(f"Description: {desc_el.get_text(' ', strip=True)}")

        labels: list[str] = []
        for t_el in tag.find_all("text"):
            if isinstance(t_el, Tag):
                lbl = re.sub(r"\s+", " ", t_el.get_text(" ", strip=True))
                if lbl and lbl not in labels:
                    labels.append(lbl)

        # Also extract child shape tooltips (<rect><title>Q1: 45%</title></rect>, aria-label, data-label/data-value)
        tooltips: list[str] = []
        for shape in tag.find_all(["g", "rect", "circle", "path", "line", "polygon"]):
            if not isinstance(shape, Tag):
                continue
            s_aria = str(shape.get("aria-label") or "").strip()
            if s_aria and s_aria not in tooltips:
                tooltips.append(s_aria)
            d_lbl = str(shape.get("data-label") or shape.get("data-name") or shape.get("data-x") or "").strip()
            d_val = str(shape.get("data-value") or shape.get("data-y") or shape.get("data-count") or "").strip()
            if d_lbl and d_val:
                pair = f"{d_lbl}: {d_val}"
                if pair not in tooltips:
                    tooltips.append(pair)
            elif d_val and any(ch.isdigit() for ch in d_val) and d_val not in tooltips:
                tooltips.append(d_val)
            sub_t = shape.find("title", recursive=False)
            if isinstance(sub_t, Tag):
                st_txt = re.sub(r"\s+", " ", sub_t.get_text(" ", strip=True))
                if st_txt and st_txt not in tooltips:
                    tooltips.append(st_txt)

        all_items = labels + [t for t in tooltips if t not in labels]
        has_digits = any(any(ch.isdigit() for ch in l) for l in all_items)
        if all_items and (has_digits or len(all_items) >= 4 or parts):
            parts.append("Chart text / values: " + " | ".join(all_items[:90]))
        else:
            return None
        return "\n".join(parts)

    if name == "canvas":
        fallback = tag.get_text(" ", strip=True)
        if fallback:
            parts.append(fallback)
        for attr, val in tag.attrs.items():
            if attr.startswith("data-") and isinstance(val, str) and val.strip():
                parts.append(f"{attr}: {val[:500]}")
        return "\n".join(parts) if parts else None

    return None


def format_list(list_tag: Tag) -> str:
    """Format HTML <ul>, <ol>, or <dl> elements into readable Markdown lists."""
    name = (list_tag.name or "").lower()
    items: list[str] = []
    if name == "dl":
        cur_dt = ""
        for child in list_tag.find_all(["dt", "dd"], recursive=False):
            cname = (child.name or "").lower()
            txt = clean_inline_text(child)
            if cname == "dt":
                cur_dt = txt
            elif cname == "dd" and txt:
                if cur_dt:
                    items.append(f"- **{cur_dt}**: {txt}")
                else:
                    items.append(f"- {txt}")
        return "\n".join(items)

    ordered = name == "ol"
    for idx, li in enumerate(list_tag.find_all("li", recursive=False), start=1):
        txt = re.sub(r"\s+", " ", li.get_text(" ", strip=True))
        if txt:
            prefix = f"{idx}." if ordered else "-"
            items.append(f"{prefix} {txt}")
    return "\n".join(items)


def format_code_block(pre_tag: Tag, max_tokens: int = MAX_SLICE_TOKENS) -> list[str]:
    """Wrap <pre> code in fenced Markdown blocks, splitting only at line boundaries if oversized."""
    code_el = pre_tag.find("code")
    lang = ""
    if isinstance(code_el, Tag):
        classes = code_el.get("class") or []
        if isinstance(classes, str):
            classes = classes.split()
        for cls in classes:
            m = re.search(r"(?:language|lang)-([a-zA-Z0-9_+-]+)", cls)
            if m:
                lang = m.group(1)
                break
    raw_code = pre_tag.get_text("\n").strip("\r\n")
    if not raw_code.strip():
        return []

    lines = raw_code.splitlines()
    chunks: list[str] = []
    cur: list[str] = []
    for ln in lines:
        candidate = f"```{lang}\n" + "\n".join(cur + [ln]) + "\n```"
        if cur and estimate_tokens(candidate) > max_tokens:
            chunks.append(f"```{lang}\n" + "\n".join(cur) + "\n```")
            cur = []
        cur.append(ln)
    if cur:
        chunks.append(f"```{lang}\n" + "\n".join(cur) + "\n```")
    return chunks


def split_oversized_prose(text: str, max_tokens: int = MAX_SLICE_TOKENS) -> list[str]:
    """Split a single long prose block along sentence or word boundaries to stay under `max_tokens`."""
    if estimate_tokens(text) <= max_tokens:
        return [text]
    sentences = re.split(r"(?<=[.!?])\s+|\n+", text)
    parts: list[str] = []
    cur: list[str] = []
    for sent in sentences:
        sent = sent.strip()
        if not sent:
            continue
        if estimate_tokens(sent) > max_tokens:
            if cur:
                parts.append(" ".join(cur))
                cur = []
            words = sent.split()
            w_cur: list[str] = []
            for w in words:
                if w_cur and estimate_tokens(" ".join(w_cur + [w])) > max_tokens:
                    parts.append(" ".join(w_cur))
                    w_cur = []
                w_cur.append(w)
            if w_cur:
                parts.append(" ".join(w_cur))
            continue

        if cur and estimate_tokens(" ".join(cur + [sent])) > max_tokens:
            parts.append(" ".join(cur))
            cur = []
        cur.append(sent)
    if cur:
        parts.append(" ".join(cur))
    return parts


def _deduplicate_raw_items(
    items: list[tuple[SliceKind, str, str, str]]
) -> list[tuple[SliceKind, str, str, str]]:
    """Drop exact/near-identical duplicate slices (e.g. responsive desktop + mobile tables)."""
    seen_hashes: set[str] = set()
    unique: list[tuple[SliceKind, str, str, str]] = []
    for kind, s_title, breadcrumb, content in items:
        norm = re.sub(r"\s+", " ", content.strip().lower())
        if len(norm) >= 30:
            digest = hashlib.md5(f"{kind}::{norm}".encode("utf-8")).hexdigest()
            if digest in seen_hashes:
                continue
            seen_hashes.add(digest)
        unique.append((kind, s_title, breadcrumb, content))
    return unique


def slice_soup(soup: BeautifulSoup, page_title: str = "Document") -> list[ParsedSlice]:
    """Walk a sanitized HTML DOM in document order and emit typed slices (section, table, chart) with breadcrumbs."""
    root = soup.body if isinstance(soup.body, Tag) else soup
    headings: dict[int, str] = {}
    raw_items: list[tuple[SliceKind, str, str, str]] = []
    prose_buf: list[str] = []

    def current_breadcrumb() -> str:
        """Build the active heading hierarchy path (e.g. 'API > Uploads > Rate Limits')."""
        vals = [h for _, h in sorted(headings.items()) if h]
        return " > ".join(vals) if vals else page_title

    def current_title() -> str:
        """Return the deepest active heading, falling back to the page title."""
        if headings:
            return headings[max(headings.keys())]
        return page_title

    def flush_prose() -> None:
        """Emit accumulated prose paragraphs as one section slice and clear the buffer."""
        if not prose_buf:
            return
        combined = "\n\n".join(prose_buf).strip()
        prose_buf.clear()
        if combined:
            raw_items.append(("section", current_title(), current_breadcrumb(), combined))

    def append_prose_piece(piece: str) -> None:
        """Add a prose or code block to the current buffer, flushing once it reaches target slice size."""
        piece = piece.strip()
        if not piece:
            return
        for sub in split_oversized_prose(piece, MAX_SLICE_TOKENS):
            candidate = "\n\n".join(prose_buf + [sub]) if prose_buf else sub
            if prose_buf and estimate_tokens(candidate) > TARGET_SLICE_TOKENS:
                flush_prose()
            prose_buf.append(sub)
            if estimate_tokens("\n\n".join(prose_buf)) >= TARGET_SLICE_TOKENS:
                flush_prose()

    def walk(node: Tag | NavigableString) -> None:
        """Recursively traverse DOM nodes to extract headings, tables, charts, lists, code, and prose."""
        if isinstance(node, NavigableString):
            txt = re.sub(r"\s+", " ", str(node)).strip()
            if txt:
                append_prose_piece(txt)
            return
        if not isinstance(node, Tag):
            return

        name = (node.name or "").lower()
        if name in ("script", "style", "noscript", "template", "head", "meta", "link"):
            return

        # 0. Rescued JS/JSON chart blocks from sanitizer
        if node.get("data-extracted-chart") == "true":
            chart_txt = extract_chart_text(node)
            if chart_txt:
                flush_prose()
                c_title = current_title()
                m_t = re.search(r"^Title:\s*(.+)$", chart_txt, re.M)
                if m_t:
                    c_title = m_t.group(1).strip()
                raw_items.append(("chart", c_title, current_breadcrumb(), chart_txt))
            return

        # 1. Headings update hierarchy & flush buffered prose
        if name in HEADING_TAGS:
            h_txt = re.sub(r"\s+", " ", node.get_text(" ", strip=True))
            if h_txt:
                flush_prose()
                lvl = HEADING_TAGS[name]
                for k in list(headings.keys()):
                    if k >= lvl:
                        del headings[k]
                headings[lvl] = h_txt
            return

        # 2. HTML Tables or ARIA tables
        role_attr = str(node.get("role") or "").lower()
        if name == "table" or role_attr in ("table", "grid"):
            flush_prose()
            caption_el = node.find("caption") if name == "table" else None
            cap_txt = caption_el.get_text(" ", strip=True) if isinstance(caption_el, Tag) else ""
            t_title = cap_txt or str(node.get("aria-label") or "").strip() or current_title()
            matrix = (
                extract_html_table_matrix(node)
                if name == "table"
                else extract_aria_table_matrix(node)
            )
            for md_tbl in matrix_to_markdown_chunks(matrix, MAX_TABLE_SLICE_TOKENS):
                raw_items.append(("table", t_title, current_breadcrumb(), md_tbl))
            return

        # 3. Charts (<svg>, <canvas>, or <figure> containing chart data/images)
        if name in ("svg", "canvas"):
            chart_txt = extract_chart_text(node)
            if chart_txt:
                flush_prose()
                c_title = current_title()
                m_t = re.search(r"^Title:\s*(.+)$", chart_txt, re.M)
                if m_t:
                    c_title = m_t.group(1).strip()
                raw_items.append(("chart", c_title, current_breadcrumb(), chart_txt))
            return

        if name == "figure" and (
            node.find(["svg", "canvas", "img"]) is not None
            or node.find(attrs={"data-extracted-chart": "true"}) is not None
        ):
            chart_txt = extract_chart_text(node)
            if chart_txt:
                flush_prose()
                cap = node.find("figcaption")
                c_title = (
                    cap.get_text(" ", strip=True)
                    if isinstance(cap, Tag) and cap.get_text(strip=True)
                    else current_title()
                )
                raw_items.append(("chart", c_title, current_breadcrumb(), chart_txt))
                return

        # Standalone <img alt="Bar chart: ..."> with explicit chart label & numbers
        if name == "img":
            alt = str(node.get("alt") or "").strip()
            if alt and CHART_KEYWORD_RE.search(alt) and any(ch.isdigit() for ch in alt):
                flush_prose()
                raw_items.append(("chart", current_title(), current_breadcrumb(), f"Chart description: {alt}"))
                return

        # 4. Pricing cards / comparison grids
        card_matrix = detect_pricing_or_card_grid(node)
        if card_matrix is not None:
            flush_prose()
            for md_tbl in matrix_to_markdown_chunks(card_matrix, MAX_TABLE_SLICE_TOKENS):
                raw_items.append(("table", current_title(), current_breadcrumb(), md_tbl))
            return

        # 5. Preformatted code blocks (kept atomic; mapped to wire kind "section")
        if name == "pre":
            code_chunks = format_code_block(node, MAX_SLICE_TOKENS)
            for c_chunk in code_chunks:
                append_prose_piece(c_chunk)
            return

        # 6. Lists
        if name in ("ul", "ol", "dl"):
            if node.find(["table", "h1", "h2", "h3", "h4"]):
                for child in node.children:
                    if isinstance(child, (Tag, NavigableString)):
                        walk(child)
                return
            lst_txt = format_list(node)
            if lst_txt:
                append_prose_piece(lst_txt)
            return

        # 7. Standard paragraphs / blockquotes / summary (also detect SEC EDGAR bold/ALL-CAPS pseudo-headings!)
        if name in ("p", "blockquote", "summary", "figcaption"):
            if node.find(["table", "pre", "ul", "ol", "svg", "canvas"]):
                for child in node.children:
                    if isinstance(child, (Tag, NavigableString)):
                        walk(child)
                return
            plain_p = re.sub(r"\s+", " ", node.get_text(" ", strip=True))
            if (
                name == "p"
                and 4 <= len(plain_p) <= 95
                and not plain_p.endswith((".", ":", ";", "?"))
                and (
                    (plain_p.isupper() and any(c.isalpha() for c in plain_p))
                    or (
                        node.find(["b", "strong"]) is not None
                        and len(node.find(["b", "strong"]).get_text(" ", strip=True)) >= len(plain_p) - 4  # type: ignore[union-attr]
                    )
                )
            ):
                flush_prose()
                headings[3] = plain_p
                for k in list(headings.keys()):
                    if k > 3:
                        del headings[k]
                return
            p_txt = clean_inline_text(node)
            if p_txt:
                append_prose_piece(p_txt)
            return

        # 8. Structural containers: recurse into children
        if name in CONTAINER_TAGS or node.find(
            [
                "p",
                "div",
                "section",
                "article",
                "table",
                "ul",
                "ol",
                "dl",
                "pre",
                "h1",
                "h2",
                "h3",
                "h4",
                "h5",
                "h6",
                "svg",
                "canvas",
                "figure",
            ]
        ):
            for child in node.children:
                if isinstance(child, (Tag, NavigableString)):
                    walk(child)
            return

        # 9. Leaf element fallback
        leaf_txt = clean_inline_text(node)
        if leaf_txt:
            append_prose_piece(leaf_txt)

    walk(root)
    flush_prose()

    if not raw_items:
        fallback_txt = re.sub(r"\s+", " ", root.get_text(" ", strip=True)).strip()
        if fallback_txt:
            for part in split_oversized_prose(fallback_txt, TARGET_SLICE_TOKENS):
                raw_items.append(("section", page_title, page_title, part))

    raw_items = _deduplicate_raw_items(raw_items)

    slices: list[ParsedSlice] = []
    for idx, (kind, s_title, breadcrumb, content) in enumerate(
        raw_items[:MAX_PARSED_SLICES], start=1
    ):
        display_title = (
            f"{breadcrumb} — {s_title}"
            if (kind in ("table", "chart") and s_title and s_title not in breadcrumb)
            else (breadcrumb if breadcrumb and breadcrumb != s_title else (s_title or page_title))
        )
        if len(display_title) > 160:
            display_title = display_title[-160:]
        slice_id = f"s{idx:03d}-{slugify(s_title or page_title, 36)}"
        full_content = content
        if breadcrumb and not content.startswith("#"):
            full_content = f"## {breadcrumb}\n\n{content}"
        slices.append(
            ParsedSlice(
                slice_id=slice_id,
                kind=kind,
                title=display_title,
                breadcrumb=breadcrumb or page_title,
                tokens=estimate_tokens(full_content),
                content=full_content,
            )
        )
    return slices


def slice_plain_text(text: str, page_title: str = "Document") -> list[ParsedSlice]:
    """Structure-aware slicer for plain text / Markdown / JSON payloads."""
    lines = text.splitlines()
    headings: dict[int, str] = {}
    raw_items: list[tuple[SliceKind, str, str, str]] = []
    buf: list[str] = []
    in_fence = False
    in_table = False

    def cur_breadcrumb() -> str:
        """Return the current Markdown heading breadcrumb path."""
        vals = [h for _, h in sorted(headings.items()) if h]
        return " > ".join(vals) if vals else page_title

    def cur_title() -> str:
        """Return the deepest active Markdown heading or fallback page title."""
        return headings[max(headings.keys())] if headings else page_title

    def flush(kind: SliceKind = "section") -> None:
        """Flush buffered plain-text or Markdown table lines into slices with repeated table headers."""
        if not buf:
            return
        body = "\n".join(buf).strip()
        buf.clear()
        if not body:
            return
        if kind == "table":
            lines_t = [ln for ln in body.splitlines() if ln.strip()]
            head = lines_t[:2] if len(lines_t) >= 2 and "---" in lines_t[1] else lines_t[:1]
            rows = lines_t[len(head) :]
            if not rows:
                raw_items.append(("table", cur_title(), cur_breadcrumb(), "\n".join(head)))
            else:
                cur_r: list[str] = []
                for r in rows:
                    cand = "\n".join(head + cur_r + [r])
                    if cur_r and estimate_tokens(cand) > MAX_TABLE_SLICE_TOKENS:
                        raw_items.append(
                            ("table", cur_title(), cur_breadcrumb(), "\n".join(head + cur_r))
                        )
                        cur_r = []
                    cur_r.append(r)
                if cur_r:
                    raw_items.append(
                        ("table", cur_title(), cur_breadcrumb(), "\n".join(head + cur_r))
                    )
        else:
            for part in split_oversized_prose(body, MAX_SLICE_TOKENS):
                raw_items.append(("section", cur_title(), cur_breadcrumb(), part))

    for ln in lines:
        stripped = ln.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            buf.append(ln)
            continue

        if in_fence:
            buf.append(ln)
            continue

        m_head = re.match(r"^(#{1,6})\s+(.+)$", stripped)
        if m_head:
            flush("table" if in_table else "section")
            in_table = False
            lvl = len(m_head.group(1))
            for k in list(headings.keys()):
                if k >= lvl:
                    del headings[k]
            headings[lvl] = m_head.group(2).strip()
            continue

        is_tbl_line = stripped.startswith("|") and stripped.count("|") >= 2
        if is_tbl_line != in_table:
            flush("table" if in_table else "section")
            in_table = is_tbl_line

        if not stripped and not in_table:
            if estimate_tokens("\n".join(buf)) >= TARGET_SLICE_TOKENS:
                flush("section")
            elif buf:
                buf.append("")
            continue

        buf.append(ln)
        if not in_table and estimate_tokens("\n".join(buf)) >= MAX_SLICE_TOKENS:
            flush("section")

    flush("table" if in_table else "section")
    raw_items = _deduplicate_raw_items(raw_items)

    slices: list[ParsedSlice] = []
    for idx, (kind, s_title, breadcrumb, content) in enumerate(
        raw_items[:MAX_PARSED_SLICES], start=1
    ):
        display_title = (
            breadcrumb if breadcrumb and breadcrumb != s_title else (s_title or page_title)
        )
        slice_id = f"s{idx:03d}-{slugify(s_title or page_title, 36)}"
        full_content = (
            f"## {breadcrumb}\n\n{content}"
            if breadcrumb and not content.startswith("#")
            else content
        )
        slices.append(
            ParsedSlice(
                slice_id=slice_id,
                kind=kind,
                title=display_title[:160],
                breadcrumb=breadcrumb,
                tokens=estimate_tokens(full_content),
                content=full_content,
            )
        )
    return slices


def html_to_markdown(html: str) -> str:
    """Backward-compatible helper that sanitizes HTML and joins all extracted slices into Markdown."""
    res = sanitize_html(html)
    slices = slice_soup(res.soup, res.title)
    return "\n\n".join(s.content for s in slices)


def chunk(md: str, max_chars: int = 1500) -> list[dict[str, str]]:
    """Backward-compatible helper that slices Markdown text into structured dictionaries."""
    slices = slice_plain_text(md)
    return [
        {"title": s.title, "content": s.content, "kind": s.kind, "slice_id": s.slice_id}
        for s in slices
    ]
