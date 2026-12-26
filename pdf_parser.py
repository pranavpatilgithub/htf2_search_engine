import re
import statistics
from typing import Any, Optional

from cache import ParsedSlice
from chunker import (
    estimate_tokens,
    matrix_to_markdown_chunks,
    slugify,
    split_oversized_prose,
)
from config import (
    MAX_PARSED_SLICES,
    MAX_SLICE_TOKENS,
    MAX_TABLE_SLICE_TOKENS,
    TARGET_SLICE_TOKENS,
)
from models import SliceKind, WarningItem
from safety import clean_text, is_visible_injection
from sanitizer import (
    INJECTION_PATTERNS,
    looks_like_instruction,
    normalize_date_str,
    strip_zero_width,
)

PDF_CHART_CAPTION_RE = re.compile(
    r"^(?:figure|fig\.?|chart|graph)\s*\d*\s*[:.\-–—]\s*(.+)$",
    re.IGNORECASE,
)


def _parse_pdf_date(raw: Optional[str]) -> Optional[str]:
    if not raw:
        return None
    m = re.search(r"D:(\d{4})(\d{2})(\d{2})", raw)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    return normalize_date_str(raw)


def _boxes_overlap(
    b1: tuple[float, float, float, float], b2: tuple[float, float, float, float]
) -> bool:
    x0 = max(b1[0], b2[0])
    y0 = max(b1[1], b2[1])
    x1 = min(b1[2], b2[2])
    y1 = min(b1[3], b2[3])
    if x1 <= x0 or y1 <= y0:
        return False
    inter = (x1 - x0) * (y1 - y0)
    area1 = max(1.0, (b1[2] - b1[0]) * (b1[3] - b1[1]))
    return (inter / area1) > 0.45


def _int_color_to_rgb(color_int: Any) -> tuple[int, int, int]:
    if not isinstance(color_int, int):
        return (0, 0, 0)
    r = (color_int >> 16) & 0xFF
    g = (color_int >> 8) & 0xFF
    b = color_int & 0xFF
    return (r, g, b)


def _is_hidden_pdf_span(span: dict[str, Any]) -> Optional[str]:
    size = float(span.get("size") or 10.0)
    if size <= 1.5:
        return f"microscopic PDF font size ({size:.1f}pt)"
    r, g, b = _int_color_to_rgb(span.get("color", 0))
    # Near-white text on standard white PDF canvas
    if r >= 246 and g >= 246 and b >= 246:
        return f"white/near-white PDF text rgb({r},{g},{b})"
    return None


def _order_multicolumn_blocks(
    blocks: list[tuple[float, float, float, float, str, float]], page_width: float
) -> list[tuple[str, float]]:
    """
    Order PDF text blocks preserving 2-column reading order when columns are present.
    Each block is (x0, y0, x1, y1, text, max_font_size).
    """
    if len(blocks) <= 2 or page_width <= 0:
        return [(b[4], b[5]) for b in sorted(blocks, key=lambda b: (round(b[1] / 8.0), b[0]))]

    mid = page_width * 0.5
    spanning: list[tuple[float, float, float, float, str, float]] = []
    left_col: list[tuple[float, float, float, float, str, float]] = []
    right_col: list[tuple[float, float, float, float, str, float]] = []

    for b in blocks:
        x0, y0, x1, y1, txt, fsize = b
        width = x1 - x0
        if width > page_width * 0.62 or (x0 < mid - 25 and x1 > mid + 25):
            spanning.append(b)
        elif x1 <= mid + 20:
            left_col.append(b)
        elif x0 >= mid - 20:
            right_col.append(b)
        else:
            spanning.append(b)

    if len(left_col) >= 2 and len(right_col) >= 2:
        ordered: list[tuple[str, float]] = []
        first_col_y = min(
            min(b[1] for b in left_col),
            min(b[1] for b in right_col),
        )
        top_span = [b for b in spanning if b[3] <= first_col_y + 15]
        bottom_span = [b for b in spanning if b[3] > first_col_y + 15]

        for b in sorted(top_span, key=lambda x: (x[1], x[0])):
            ordered.append((b[4], b[5]))
        for b in sorted(left_col, key=lambda x: (x[1], x[0])):
            ordered.append((b[4], b[5]))
        for b in sorted(right_col, key=lambda x: (x[1], x[0])):
            ordered.append((b[4], b[5]))
        for b in sorted(bottom_span, key=lambda x: (x[1], x[0])):
            ordered.append((b[4], b[5]))
        return ordered

    return [(b[4], b[5]) for b in sorted(blocks, key=lambda b: (round(b[1] / 8.0), b[0]))]


def parse_pdf_bytes(
    data: bytes, fallback_title: str = "PDF Document"
) -> tuple[str, Optional[str], list[ParsedSlice], list[WarningItem]]:
    warnings: list[WarningItem] = []
    try:
        try:
            import pymupdf as fitz  # type: ignore
        except ImportError:
            import fitz  # type: ignore
    except ImportError:
        warnings.append(
            WarningItem(
                code="partial",
                detail="PDF parser library (PyMuPDF) not installed; unable to extract structured PDF content.",
            )
        )
        return fallback_title, None, [], warnings

    doc = fitz.open(stream=data, filetype="pdf")
    meta = doc.metadata or {}
    title = (meta.get("title") or "").strip() or fallback_title
    date = _parse_pdf_date(meta.get("modDate") or meta.get("creationDate"))

    raw_items: list[tuple[SliceKind, str, str, str]] = []
    injection_details: list[str] = []

    for page_idx in range(len(doc)):
        if len(raw_items) >= MAX_PARSED_SLICES:
            warnings.append(
                WarningItem(
                    code="partial",
                    detail=f"PDF exceeded {MAX_PARSED_SLICES} slices; remaining pages omitted.",
                )
            )
            break

        page = doc[page_idx]
        page_label = f"Page {page_idx + 1}"
        table_bboxes: list[tuple[float, float, float, float]] = []

        # 1. Extract structured tables on this PDF page
        try:
            tabs = page.find_tables()
            for t_idx, tab in enumerate(getattr(tabs, "tables", []), start=1):
                bbox = tuple(tab.bbox)  # type: ignore[arg-type]
                extracted = tab.extract()
                if not extracted:
                    continue
                matrix: list[list[str]] = []
                for row in extracted:
                    clean_row = [
                        re.sub(r"\s+", " ", (cell or "").strip()).replace("|", "\\|")
                        for cell in row
                    ]
                    for c_idx, cell in enumerate(clean_row):
                        clean_row[c_idx], n_cut = clean_text(cell, [p for _, p in INJECTION_PATTERNS])
                        if n_cut:
                            injection_details.append("Stripped planted instruction from PDF table")
                    if any(clean_row):
                        matrix.append(clean_row)
                # Ruled PDFs often yield columns that are blank in every row
                used = [c for c in range(max(map(len, matrix), default=0)) if any(c < len(r) and r[c] for r in matrix)]
                matrix = [[r[c] if c < len(r) else "" for c in used] for r in matrix]
                if len(matrix) >= 2:
                    table_bboxes.append(bbox)  # type: ignore[arg-type]
                    t_title = f"{page_label} Table {t_idx}"
                    for md_tbl in matrix_to_markdown_chunks(matrix, MAX_TABLE_SLICE_TOKENS):
                        raw_items.append(("table", t_title, f"{title} > {t_title}", md_tbl))
        except Exception:
            pass

        # 2. Extract span-aware blocks (catching white-on-white / microscopic PDF text + headings!)
        page_dict = page.get_text("dict")
        text_blocks: list[tuple[float, float, float, float, str, float]] = []
        visible_font_sizes: list[float] = []

        for blk in page_dict.get("blocks", []):
            if blk.get("type") != 0:
                continue
            bbox_raw = blk.get("bbox", (0, 0, 0, 0))
            bbox4 = (
                float(bbox_raw[0]),
                float(bbox_raw[1]),
                float(bbox_raw[2]),
                float(bbox_raw[3]),
            )
            if any(_boxes_overlap(bbox4, tb) for tb in table_bboxes):
                continue

            kept_lines: list[str] = []
            max_blk_size = 0.0
            for line in blk.get("lines", []):
                line_parts: list[str] = []
                hidden_parts: list[str] = []
                for sp in line.get("spans", []):
                    sp_txt, _ = strip_zero_width(str(sp.get("text") or ""))
                    if not sp_txt.strip():
                        continue
                    hide_reason = _is_hidden_pdf_span(sp)
                    if hide_reason is not None:
                        hidden_parts.append((hide_reason, sp_txt.strip()))
                        continue
                    fsize = float(sp.get("size") or 10.0)
                    visible_font_sizes.append(fsize)
                    max_blk_size = max(max_blk_size, fsize)
                    line_parts.append(sp_txt)

                if hidden_parts:
                    joined_hidden = " ".join(p for _, p in hidden_parts)
                    if looks_like_instruction(joined_hidden) or len(joined_hidden.split()) >= 4:
                        injection_details.append(
                            f"Stripped hidden PDF text ({hidden_parts[0][0]})"
                        )

                full_line = re.sub(r"[ \t]+", " ", "".join(line_parts)).strip()
                if not full_line:
                    continue
                if is_visible_injection(full_line) or any(
                    pat.search(full_line) for _, pat in INJECTION_PATTERNS
                ):
                    injection_details.append(
                        "Stripped planted PDF instruction"
                    )
                    continue
                kept_lines.append(full_line)

            cleaned_txt = "\n".join(kept_lines).strip()
            if cleaned_txt:
                text_blocks.append(
                    (bbox4[0], bbox4[1], bbox4[2], bbox4[3], cleaned_txt, max_blk_size)
                )

        body_median = (
            statistics.median(visible_font_sizes) if visible_font_sizes else 10.5
        )
        ordered_paras = _order_multicolumn_blocks(text_blocks, float(page.rect.width))

        cur_heading = page_label
        buf: list[str] = []

        def flush_pdf_buf() -> None:
            if not buf:
                return
            crumb = (
                f"{title} > {page_label} > {cur_heading}"
                if cur_heading != page_label
                else f"{title} > {page_label}"
            )
            raw_items.append(("section", cur_heading, crumb, "\n\n".join(buf)))
            buf.clear()

        for para, fsize in ordered_paras:
            single_line = " ".join(para.splitlines()).strip()
            # Detect PDF chart/figure caption blocks containing numbers or nearby data
            m_chart = PDF_CHART_CAPTION_RE.match(single_line)
            if m_chart and any(ch.isdigit() for ch in single_line):
                flush_pdf_buf()
                c_title = m_chart.group(1).strip()[:80] or f"{page_label} Chart"
                raw_items.append(
                    ("chart", c_title, f"{title} > {page_label} > {c_title}", para)
                )
                continue

            # Detect PDF section heading by noticeably larger font size and concise length
            if (
                fsize >= body_median * 1.22
                and len(single_line) <= 90
                and not single_line.endswith(".")
            ):
                flush_pdf_buf()
                cur_heading = single_line
                continue

            for sub in split_oversized_prose(para, MAX_SLICE_TOKENS):
                cand = "\n\n".join(buf + [sub]) if buf else sub
                if buf and estimate_tokens(cand) > TARGET_SLICE_TOKENS:
                    flush_pdf_buf()
                buf.append(sub)
        flush_pdf_buf()

    doc.close()

    if injection_details:
        summary = injection_details[0]
        if len(injection_details) > 1:
            summary += f" (+{len(injection_details) - 1} more hidden/injected PDF spans removed)"
        warnings.append(WarningItem(code="injection", detail=summary).clamped())

    slices: list[ParsedSlice] = []
    for idx, (kind, s_title, breadcrumb, content) in enumerate(
        raw_items[:MAX_PARSED_SLICES], start=1
    ):
        slice_id = f"s{idx:03d}-{slugify(s_title, 36)}"
        full_content = f"## {breadcrumb}\n\n{content}" if not content.startswith("#") else content
        slices.append(
            ParsedSlice(
                slice_id=slice_id,
                kind=kind,
                title=breadcrumb[:160],
                breadcrumb=breadcrumb,
                tokens=estimate_tokens(full_content),
                content=full_content,
            )
        )

    return title, date, slices, warnings
