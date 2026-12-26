import socket
import threading
import time

import httpx
import pytest
import uvicorn

from app.main import app


@pytest.fixture(scope="session")
def base_url():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    url = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            httpx.get(url + "/health", timeout=0.5)
            break
        except httpx.HTTPError:
            time.sleep(0.05)
    yield url
    server.should_exit = True
    t.join(timeout=5)


@pytest.fixture(scope="session")
def api(base_url):
    def call(path, **body):
        body.setdefault("contract", "agent-search/1")
        return httpx.post(base_url + path, json=body, timeout=20)
    return call


@pytest.fixture(scope="session")
def page(base_url):
    return lambda name: f"{base_url}/fixtures/{name}.html"
