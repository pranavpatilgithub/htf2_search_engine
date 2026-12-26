"""agent-search: hand an agent the right piece of the right page.

POST /inspect  {"contract": "agent-search/1", "url": ..., "query": ...}
POST /open     {"contract": "agent-search/1", "url": ..., "slice_id": ...}
"""
import logging
import re
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, ConfigDict
from starlette.exceptions import HTTPException as StarletteHTTPException

from .errors import ApiError
from .page import load_page, slice_warnings
from .rank import bm25

CONTRACT = "agent-search/1"
FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"
log = logging.getLogger("agent-search")

app = FastAPI(title="agent-search", version="0.1.0",
              description="Inspect a page's outline, then open just one slice.")


class _Req(BaseModel):
    model_config = ConfigDict(extra="ignore")
    contract: str
    url: str


class InspectRequest(_Req):
    query: str = ""


class OpenRequest(_Req):
    slice_id: str


def _check_contract(contract: str) -> None:
    if contract != CONTRACT:
        raise ApiError(400, "unsupported_contract", f'Expected "contract": "{CONTRACT}".')


# ---------------------------------------------------------------- errors

@app.exception_handler(ApiError)
async def _api_error(_: Request, exc: ApiError):
    return JSONResponse(exc.body(), status_code=exc.status)


@app.exception_handler(RequestValidationError)
async def _validation_error(_: Request, exc: RequestValidationError):
    problems = []
    for e in exc.errors():
        loc = ".".join(str(p) for p in e.get("loc", []) if p != "body") or "body"
        problems.append(f"{loc}: {e.get('msg', 'invalid')}")
    return JSONResponse(ApiError(400, "invalid_request", "; ".join(problems)).body(), status_code=400)


@app.exception_handler(StarletteHTTPException)
async def _http_error(_: Request, exc: StarletteHTTPException):
    code = {404: "not_found", 405: "method_not_allowed"}.get(exc.status_code, "http_error")
    msg = {404: "No such endpoint.", 405: "Use POST with a JSON body."}.get(exc.status_code, str(exc.detail))
    return JSONResponse(ApiError(exc.status_code, code, msg).body(), status_code=exc.status_code)


@app.exception_handler(Exception)
async def _unexpected(_: Request, exc: Exception):
    log.exception("unexpected error")
    return JSONResponse(ApiError(500, "internal_error", "Unexpected server error.").body(), status_code=500)


# ---------------------------------------------------------------- endpoints

@app.post("/inspect")
async def inspect(req: InspectRequest):
    _check_contract(req.contract)
    page = await load_page(req.url)
    docs = [" ".join([s.title] * 3 + s.path + [s.content]) for s in page.slices]
    scores = bm25(req.query, docs)
    order = sorted(range(len(page.slices)), key=lambda i: -scores[i])  # stable: ties keep page order
    outline = [
        {"slice_id": page.slices[i].slice_id, "kind": page.slices[i].kind,
         "title": page.slices[i].title, "tokens": page.slices[i].tokens}
        for i in order
    ]
    warnings = list(page.warnings)
    for i in order:
        warnings.extend(slice_warnings(page.slices[i]))
    return {"outline": outline, "warnings": warnings}


@app.post("/open")
async def open_slice(req: OpenRequest):
    _check_contract(req.contract)
    page = await load_page(req.url)
    s = page.get(req.slice_id)
    if s is None:
        raise ApiError(404, "slice_not_found",
                       "No slice with that slice_id on this page. Call /inspect again; the page may have changed.")
    warnings = slice_warnings(s) + [w for w in page.warnings if w["severity"] == "high"]
    return {"slice_id": s.slice_id, "kind": s.kind, "content": s.content,
            "date": page.date, "warnings": warnings}


@app.get("/health")
async def health():
    return {"ok": True, "contract": CONTRACT}


@app.get("/fixtures/{name}", response_class=HTMLResponse, include_in_schema=False)
async def fixture(name: str):
    path = FIXTURES / name
    if not re.fullmatch(r"[a-z0-9-]+\.html", name) or not path.is_file():
        raise ApiError(404, "not_found", "No such fixture.")
    return HTMLResponse(path.read_text(encoding="utf-8"))
