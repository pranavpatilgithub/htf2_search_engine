# Agent search engine (PS3 + PS7)

One engine for the Hack the Flame `agent-search/1` contract: `POST /find`, `/inspect`, `/open`.

    python3 -m venv .venv && . .venv/bin/activate   # Windows: .venv\Scripts\activate
    pip install -r requirements.txt
    cp .env.example .env      # add TAVILY_API_KEY; /find needs it for live web results
    python3 server.py --port 8787
    python3 -m pytest         # tests

| Part | Where |
|---|---|
| PS7: tables, charts, PDFs, search, logins | root modules (`server.py`, `chunker.py`, `pdf_parser.py`, `search.py`, ...) |
| PS3: hidden text and planted instructions | `app/`, original API still served at `/ps3/inspect`, `/ps3/open`, `/ps3/docs` |
| Bridge that applies PS3 to every page | `safety.py`, called from `sanitizer.py`, `pdf_parser.py`, `fetcher.py`, `search.py` |

PS3 on its own: `uvicorn app.main:app --port 8000`.

Official benchmark (Node 22+; stop your own server first, the runner starts the engine). Put your team's values in place of the capitals:

    curl -fsSL https://hack.produck.dev/flame/run-benchmark.sh -o run-benchmark.sh
    MODE=check bash run-benchmark.sh
    MODE=practice NAME="YOUR NAME" PASS="TEAM PASS" bash run-benchmark.sh
