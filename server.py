import argparse
import json
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from cache import AsyncPageCache
from chunker import estimate_tokens
from config import (
    BASE_DIR,
    CONTRACT_VERSION,
    MAX_FIND_BYTES,
    MAX_INSPECT_BYTES,
    MAX_OPEN_BYTES,
    MAX_OUTLINE_SLICES,
)
from fetcher import load_and_parse_page
from models import (
    EngineError,
    FindRequest,
    FindResponse,
    InspectRequest,
    InspectResponse,
    OpenRequest,
    OpenResponse,
    OutlineSlice,
    WarningItem,
)
from ranker import rank_slices
from search import run_find


class AppState:
    client: httpx.AsyncClient
    cache: AsyncPageCache


state = AppState()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Initialize shared async HTTP client and URL page cache on startup, and close cleanly on shutdown."""
    limits = httpx.Limits(max_connections=64, max_keepalive_connections=24)
    state.client = httpx.AsyncClient(limits=limits, http2=False)
    state.cache = AsyncPageCache()
    try:
        yield
    finally:
        await state.client.aclose()


app = FastAPI(
    title="HTF2 Agent Search Engine",
    version="1.0.0",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
)


LOG_CALLS = os.getenv("ENGINE_LOG_CALLS", "1") == "1"
LOG_FILE = BASE_DIR / "logs" / "engine_calls.jsonl"


def _log_call_redacted(entry: dict[str, Any]) -> None:
    """Record non-sensitive call diagnostics for Phase 4 analysis. NEVER logs account fields."""
    if not LOG_CALLS:
        return
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with LOG_FILE.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _error_json(code: str, message: str, status_code: int = 400) -> JSONResponse:
    """Format an error reply strictly matching the agent-search/1 `{ error: { code, message } }` contract."""
    _log_call_redacted({"event": "error", "code": code, "message": message[:200], "status": status_code})
    return JSONResponse(
        status_code=status_code,
        content={"error": {"code": code, "message": message[:400]}},
    )


@app.exception_handler(EngineError)
async def handle_engine_error(_request: Request, exc: EngineError) -> JSONResponse:
    """Translate domain EngineError exceptions into structured JSON error replies."""
    return _error_json(exc.code, exc.message, status_code=exc.status_code)


@app.exception_handler(RequestValidationError)
async def handle_validation_error(_request: Request, exc: RequestValidationError) -> JSONResponse:
    """Return a redacted validation error without echoing raw request values (protects account credentials)."""
    # Redact any input values from validation errors so credentials are never echoed
    locs = [".".join(str(p) for p in err.get("loc", [])) for err in exc.errors()[:3]]
    msg = f"Invalid request fields: {', '.join(locs)}" if locs else "Invalid request payload."
    return _error_json("unsupported", msg, status_code=400)


@app.exception_handler(StarletteHTTPException)
async def handle_http_exception(_request: Request, exc: StarletteHTTPException) -> JSONResponse:
    """Convert standard Starlette/FastAPI HTTP exceptions into agent-search/1 error JSON."""
    code = "not_found" if exc.status_code == 404 else "unsupported" if exc.status_code < 500 else "internal"
    return _error_json(code, str(exc.detail or "HTTP error"), status_code=exc.status_code)


@app.exception_handler(Exception)
async def handle_unexpected_error(_request: Request, exc: Exception) -> JSONResponse:
    """Catch unexpected server exceptions and return a safe `internal` error without leaking internals."""
    return _error_json("internal", f"Internal engine error ({type(exc).__name__}).", status_code=500)


def _require_contract(contract: str) -> None:
    """Verify the request declares the supported `agent-search/1` contract version."""
    if contract != CONTRACT_VERSION:
        raise EngineError(
            "unsupported",
            f"Unsupported contract '{contract}'; expected '{CONTRACT_VERSION}'.",
            status_code=400,
        )


def _json_byte_len(payload: dict[str, Any]) -> int:
    """Measure the UTF-8 serialized byte size of a JSON response payload."""
    return len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))


def _dedup_warnings(warnings: list[WarningItem]) -> list[WarningItem]:
    """Clamp warning details to 300 chars and remove duplicate (code, detail) entries."""
    seen: set[tuple[str, str]] = set()
    out: list[WarningItem] = []
    for w in warnings:
        cw = w.clamped()
        key = (cw.code, cw.detail)
        if key not in seen:
            seen.add(key)
            out.append(cw)
    return out


@app.post("/find")
async def find_endpoint(req: FindRequest) -> JSONResponse:
    """Handle POST /find: return up to 10 ranked sources with dates, trust scores, and reasons within 64 KiB."""
    t0 = time.perf_counter()
    _require_contract(req.contract)
    results = await run_find(state.client, state.cache, req)
    resp = FindResponse(results=results)
    payload = resp.model_dump()

    # Enforce strict 64 KB response limit
    while payload["results"] and _json_byte_len(payload) > MAX_FIND_BYTES - 512:
        payload["results"].pop()

    _log_call_redacted(
        {
            "endpoint": "/find",
            "ms": round((time.perf_counter() - t0) * 1000),
            "query": req.query,
            "role": req.role,
            "freshness": req.freshness.model_dump() if req.freshness else None,
            "source_url": req.source.search_url if req.source else None,
            "has_account": req.account is not None,
            "result_count": len(payload["results"]),
            "top_url": payload["results"][0]["url"] if payload["results"] else None,
        }
    )
    return JSONResponse(content=payload)


@app.post("/inspect")
async def inspect_endpoint(req: InspectRequest) -> JSONResponse:
    """Handle POST /inspect: return a ranked outline of slices and page warnings without sending full page text."""
    t0 = time.perf_counter()
    _require_contract(req.contract)
    page = await load_and_parse_page(state.client, state.cache, req.url, account=req.account)

    ranked = rank_slices(page.slices, req.query, limit=MAX_OUTLINE_SLICES)
    outline = [
        OutlineSlice(
            slice_id=s.slice_id,
            kind=s.kind,
            title=s.title,
            tokens=s.tokens,
        )
        for s in ranked
    ]
    warnings = _dedup_warnings(page.warnings)
    resp = InspectResponse(outline=outline, warnings=warnings)
    payload = resp.model_dump()

    # Enforce strict 64 KB response limit
    while len(payload["outline"]) > 1 and _json_byte_len(payload) > MAX_INSPECT_BYTES - 512:
        payload["outline"].pop()

    _log_call_redacted(
        {
            "endpoint": "/inspect",
            "ms": round((time.perf_counter() - t0) * 1000),
            "url": req.url,
            "query": req.query,
            "has_account": req.account is not None,
            "total_slices": len(page.slices),
            "returned_slices": len(payload["outline"]),
            "top_slice": payload["outline"][0] if payload["outline"] else None,
            "warnings": [w["code"] for w in payload["warnings"]],
        }
    )
    return JSONResponse(content=payload)


@app.post("/open")
async def open_endpoint(req: OpenRequest) -> JSONResponse:
    """Handle POST /open: return only the requested slice content, date, and warnings within 256 KiB."""
    t0 = time.perf_counter()
    _require_contract(req.contract)
    page = await load_and_parse_page(state.client, state.cache, req.url, account=req.account)

    target = page.slice_map.get(req.slice_id)
    if target is None:
        raise EngineError("not_found", f"No slice '{req.slice_id}' on requested page.", status_code=404)

    warnings = _dedup_warnings([*page.warnings, *target.warnings])
    content = target.content

    # Enforce strict 256 KB response limit on /open
    resp_obj = OpenResponse(
        slice_id=target.slice_id,
        kind=target.kind,
        content=content,
        date=page.date,
        warnings=warnings,
    )
    payload = resp_obj.model_dump()
    if _json_byte_len(payload) > MAX_OPEN_BYTES - 1024:
        budget_chars = max(1000, MAX_OPEN_BYTES - 8192)
        truncated_content = content.encode("utf-8")[:budget_chars].decode("utf-8", errors="ignore")
        warnings = _dedup_warnings(
            [
                *warnings,
                WarningItem(
                    code="partial",
                    detail="Slice content truncated to stay within 256 KB wire limit.",
                ),
            ]
        )
        payload = OpenResponse(
            slice_id=target.slice_id,
            kind=target.kind,
            content=truncated_content,
            date=page.date,
            warnings=warnings,
        ).model_dump()

    _log_call_redacted(
        {
            "endpoint": "/open",
            "ms": round((time.perf_counter() - t0) * 1000),
            "url": req.url,
            "slice_id": req.slice_id,
            "kind": payload["kind"],
            "has_account": req.account is not None,
            "content_len": len(payload["content"]),
            "date": payload["date"],
            "warnings": [w["code"] for w in payload["warnings"]],
        }
    )
    return JSONResponse(content=payload)


def main() -> None:
    """Parse --host/--port CLI flags and run the local Uvicorn HTTP server."""
    parser = argparse.ArgumentParser(description="HTF2 Agent Search Engine")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8787, help="Bind port (default: 8787)")
    args = parser.parse_args()

    uvicorn.run(
        app,
        host=args.host,
        port=args.port,
        log_level="warning",
        access_log=False,
    )


if __name__ == "__main__":
    main()
