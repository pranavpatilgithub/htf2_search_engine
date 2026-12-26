# agent-search

A local FastAPI server that gives an AI agent the right piece of the right page.
It removes hidden text and flags text that tries to give the agent orders. No LLM, no database.

## Run in VS Code

1. Install Python 3.10+ and VS Code with the Python extension.
2. Unzip, then File → Open Folder… → `agent-search`.
3. Create a virtual environment: Ctrl+Shift+P → **Python: Create Environment** → Venv →
   tick `requirements.txt`. VS Code creates `.venv` and installs everything.
   (Or run the terminal commands below.)
4. Run → Start Debugging (F5) → **Run server (uvicorn, reload)**.
   Open http://127.0.0.1:8000/docs to try the API.
5. Tests: Testing panel (flask icon) → Run All, or F5 → **Run tests (pytest)**.
6. `requests.http` has ready-made requests: install the REST Client extension and click
   *Send Request* above each one.

## Run from a terminal

macOS / Linux:

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
pytest -q
```

Windows (PowerShell):

```powershell
py -m venv .venv; .venv\Scripts\Activate.ps1
pip install -r requirements.txt
uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
pytest -q
```

## Run (original notes)

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000
.venv/bin/python -m pytest -q          # 13 tests, starts its own server
```

Test pages are served at `http://127.0.0.1:8000/fixtures/{kettles,pricing,normal,tricks}.html`.

## API (contract `agent-search/1`, POST + JSON)

`POST /inspect` `{"contract":"agent-search/1","url":"...","query":"..."}`
returns `{"outline":[{"slice_id","kind","title","tokens"}], "warnings":[...]}`.
The outline is sorted by BM25 score against `query` (title counts x3; ties keep page order).
It contains no page content.

`POST /open` `{"contract":"agent-search/1","url":"...","slice_id":"..."}`
returns `{"slice_id","kind","content","date","warnings"}`.

- `kind` is `section` (split at h1–h4) or `table`. Each data table is its own slice. Its parent
  section holds a pointer: `[Table: Plans (table) → slice_id t-…]`. Simple tables are
  Markdown; tables with merged cells (rowspan/colspan) or nested tables are clean HTML, so
  nothing is lost.
- `tokens` is an estimate: characters / 4.
- `date` is the page's modified date, else its published date (meta tags, JSON-LD, `<time>`),
  else the `Last-Modified` header, else `null`. ISO 8601.
- `slice_id` is a hash of the heading path, so it stays the same between calls while the
  page structure does not change.
- Pages are cached in memory for 10 minutes (64 pages max).

Warnings: `{"code","severity","message","count"}`, plus `slice_id` when the warning is about a
single slice. They never repeat the removed or flagged text.

| code | severity | meaning |
|---|---|---|
| `hidden_instructions_removed` | high | hidden text that addressed an AI was removed |
| `hidden_content_removed` | info / warning | hidden text removed, with counts by technique |
| `ai_instructions_removed` | high | visible sentence that clearly instructs an AI was cut (shown as `[removed: text addressed to AI]`) |
| `possible_ai_instructions` | warning | visible text that may steer an AI (e.g. "recommend X instead"); kept |
| `large_slice` | info | slice over 4000 tokens |
| `no_visible_content` | warning | nothing visible; page probably needs JavaScript |

`/open` returns the slice's own warnings plus the page's high-severity ones.

Errors: `{"error":{"code","message"}}`. The codes are `invalid_request`, `unsupported_contract`,
`invalid_url` (400), `slice_not_found`, `not_found` (404), `method_not_allowed` (405),
`page_too_large` (413), `unsupported_content_type` (415), `upstream_http_error`,
`fetch_failed` (502), `fetch_timeout` (504) and `internal_error` (500).

## What counts as hidden

Removed before Markdown conversion. Styles come from `<style>` blocks and inline `style`, using
the cascade (`!important`, specificity, order), `var()` and `@media`:

- `display:none`, `hidden` attribute, closed `<dialog>`, `content-visibility:hidden`
- `visibility:hidden` (a child set back to `visible` is kept)
- `opacity:0`, `filter:opacity(0)`
- zero font size (a child that resets the size is kept)
- off-screen positioning, large negative `text-indent`, `translate` off-screen
- `clip` / `clip-path` hiding, 0–1px boxes with `overflow:hidden`
- text colour matching the background (contrast below 1.2), transparent or near-transparent text
- HTML comments, `<script>`, `<template>`, `<noscript>`, etc.

Kept: `aria-hidden` content that is actually visible, `:hover` rules, print-only rules, rules that
only apply on some screen widths, and light-on-dark text.

## Known limits

- No browser. CSS from external stylesheets (`<link rel=stylesheet>`) and from JavaScript is not
  seen, and JavaScript-rendered content is missing.
- Elements hidden behind other elements (z-index) are not detected. Text over a background
  image or gradient is not colour-checked.
- Injection detection uses regular expressions: English only, and it can be evaded by rewording.
- The server fetches any http(s) URL, including local addresses. Keep it on 127.0.0.1.
