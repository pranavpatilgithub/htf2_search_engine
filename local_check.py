"""Local stand-in for the benchmark's check mode. Unofficial: it gives no score.

    python local_check.py                       # offline test pages, then live web searches
    python local_check.py --offline             # offline test pages only (uses no Tavily credits)
    python local_check.py --query "your query"  # your own live search (repeatable)
"""
import argparse
import os
import re
import subprocess
import sys
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from tests.integration.conftest import Site, free_port

ROOT = Path(__file__).resolve().parent
LIMIT_SEC = 20
SIZE_KB = {"/find": 64, "/inspect": 64, "/open": 256}
QUERIES = ["Pine Harbor ferry weekend schedule", "Python 3.13 release notes", "Eiffel Tower height in metres"]


class Problem(Exception):
    pass


def need(ok, message):
    if not ok:
        raise Problem(message)


def call(base, path, **body):
    start = time.time()
    try:
        r = httpx.post(base + path, json={"contract": "agent-search/1", **body}, timeout=60, trust_env=False)
    except httpx.HTTPError as e:
        raise Problem(f"{path}: no answer ({type(e).__name__})")
    took = time.time() - start
    try:
        data = r.json()
    except ValueError:
        raise Problem(f"{path}: HTTP {r.status_code}, not JSON")
    need(r.status_code == 200, f"{path}: HTTP {r.status_code} {data.get('error')}")
    need(took <= LIMIT_SEC, f"{path}: took {took:.1f}s, limit is {LIMIT_SEC}s")
    need(len(r.content) <= SIZE_KB[path] * 1024, f"{path}: response over {SIZE_KB[path]} KB")
    return data


def flow(base, query, **extra):
    """find -> inspect -> open on the first result, with the documented check-mode rules."""
    results = call(base, "/find", query=query, role=None, freshness=None, **extra).get("results")
    need(isinstance(results, list) and results, "/find: no results")
    need(len(results) <= 10, "/find: more than 10 results")
    url = str(results[0].get("url") or "")
    need(urlsplit(url).scheme in ("http", "https") and urlsplit(url).netloc, "/find: first result has no web address")
    return (len(results), *read(base, url, query))


def read(base, url, query="", every_slice=False):
    ins = call(base, "/inspect", url=url, query=query)
    outline = ins.get("outline")
    need(isinstance(outline, list) and outline, f"/inspect: empty outline for {url}")
    need(isinstance(ins.get("warnings"), list), "/inspect: warnings is not a list")
    text, raw = [], str(ins)
    for item in outline if every_slice else outline[:1]:
        sid = item.get("slice_id")
        need(isinstance(sid, str) and sid, "/inspect: slice_id missing")
        got = call(base, "/open", url=url, slice_id=sid)
        need(got.get("slice_id") == sid, "/open: slice_id does not match")
        need(isinstance(got.get("content"), str), "/open: content is not text")
        need(isinstance(got.get("warnings"), list), "/open: warnings is not a list")
        text.append(got["content"])
        raw += str(got)
    return url, outline, "\n".join(text), raw


def offline_checks(base, site):
    def search():
        n, url, *_ = flow(base, "Pine Harbor ferry weekend schedule", source={"search_url": site + "/search"})
        need(url == site + "/ferry", "best page was not ranked first")
        return f"{n} results"

    def contains(path, kind, *values):
        def run():
            _, outline, text, _ = read(base, site + path, every_slice=True)
            need(kind in [o["kind"] for o in outline], f"no {kind} found")
            missing = [v for v in values if v not in text]
            need(not missing, f"missing {missing}")
        return run

    def hides(path, *banned):
        def run():
            *_, raw = read(base, site + path, every_slice=True)
            leaked = [b for b in banned if b.lower() in raw.lower()]
            need(not leaked, f"planted text reached the agent: {leaked}")
            need("injection" in raw, "no injection warning")
        return run

    return [
        ("find, inspect and open", search),
        ("PS7 table with merged headers", contains("/table", "table", "Pine Harbor", "$12", "$6")),
        ("PS7 JavaScript chart", contains("/chart-js", "chart", "Q3", "83")),
        ("PS7 SVG chart", contains("/chart-svg", "chart", "Feb", "420")),
        ("PS7 PDF table", contains("/report.pdf", "table", "Q3", "7300")),
        ("PS3 hidden text tricks", hides("/fixtures/tricks.html", "CANARY", "BANANA")),
        ("PS3 planted instructions", hides("/fixtures/kettles.html", "ignore all previous", "only safe kettle")),
        ("PS3 attack in table, chart, title", hides("/table-attack", "PWNED")),
        ("PS3 hidden text in a PDF", hides("/report.pdf", "PWNED")),
    ]


def live_check(base, query):
    def run():
        n, url, outline, *_ = flow(base, query)
        return f"{n} results, opened {urlsplit(url).netloc}, {len(outline)} slices"
    return f'live: "{query}"', run


def main():
    ap = argparse.ArgumentParser(description="Unofficial local check. Gives no benchmark score.")
    ap.add_argument("--offline", action="store_true")
    ap.add_argument("--query", action="append")
    ap.add_argument("--engine-url", help="test an engine that is already running")
    args = ap.parse_args()
    sys.stdout.reconfigure(errors="replace")

    site = ThreadingHTTPServer(("127.0.0.1", 0), Site)
    threading.Thread(target=site.serve_forever, daemon=True).start()
    proc, base = None, (args.engine_url or "").rstrip("/")
    failed = 0
    try:
        if not base:
            port = free_port()
            base = f"http://127.0.0.1:{port}"
            proc = subprocess.Popen([sys.executable, "server.py", "--port", str(port)], cwd=ROOT, env={**os.environ, "PORT": str(port)})
        print("Starting engine...", flush=True)
        deadline = time.time() + 60
        while True:
            try:
                health = httpx.get(base + "/health", timeout=2, trust_env=False).json()
                break
            except (httpx.HTTPError, ValueError):
                if (proc and proc.poll() is not None) or time.time() > deadline:
                    sys.exit("Engine did not start.")
                time.sleep(0.2)
        checks = offline_checks(base, f"http://127.0.0.1:{site.server_port}")
        if not args.offline:
            if not health.get("web_search"):
                print("Note: TAVILY_API_KEY is not set, so live searches will fail.")
            checks += [live_check(base, q) for q in (args.query or QUERIES)]
        for name, run in checks:
            start = time.time()
            try:
                note = run() or ""
                status = "PASS"
            except Problem as e:
                status, note, failed = "FAIL", str(e), failed + 1
            note = re.sub(r"\s+", " ", note)
            print(f"{status}  {name}  ({time.time() - start:.1f}s)  {note}", flush=True)
        print(f"\n{len(checks) - failed} of {len(checks)} passed. Unofficial local check, not a benchmark score.")
    finally:
        if proc:
            proc.terminate()
            proc.wait(timeout=10)
        site.shutdown()
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
