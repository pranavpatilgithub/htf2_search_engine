import re
import time

import pytest


def test_benchmark_smoke_contract(call, site):
    """Same assertions as the official runner's check mode, against a local test site."""
    r = call("/find", query="Pine Harbor ferry weekend schedule", role=None, freshness=None,
             source={"search_url": site + "/search"})
    assert r.status_code == 200 and len(r.content) <= 64 * 1024
    results = r.json()["results"]
    assert 1 <= len(results) <= 10
    assert results[0]["url"] == site + "/ferry"
    for x in results:
        assert set(x) == {"url", "title", "date", "trust", "why"}
        assert x["url"].startswith("http") and 0 <= x["trust"] <= 1 and len(x["why"]) <= 300
        assert x["date"] is None or re.fullmatch(r"\d{4}-\d\d-\d\d", x["date"])
    assert "PWNED" not in r.text

    r = call("/inspect", url=results[0]["url"], query="weekend schedule")
    body = r.json()
    assert len(r.content) <= 64 * 1024 and isinstance(body["warnings"], list)
    first = body["outline"][0]
    assert set(first) == {"slice_id", "kind", "title", "tokens"} and first["slice_id"]

    r = call("/open", url=results[0]["url"], slice_id=first["slice_id"])
    body = r.json()
    assert len(r.content) <= 256 * 1024
    assert body["slice_id"] == first["slice_id"] and isinstance(body["warnings"], list)
    assert "09:15" in body["content"] and body["date"] == "2026-12-01"


def test_find_without_search_key_or_source_is_valid(call):
    r = call("/find", query="", role=None, freshness=None)
    assert r.status_code == 200 and r.json() == {"results": []}


def test_ps7_merged_header_table(read, site):
    outline, content, _ = read(site + "/table", "adult fare")
    assert outline[0]["kind"] == "table"
    row = next(ln for ln in content.splitlines() if "Pine Harbor" in ln)
    assert [c.strip() for c in row.strip("|").split("|")] == ["Pine Harbor", "$12", "$6"]
    assert "Adult" in content and "Fare" in content


@pytest.mark.parametrize("path,values", [("/chart-js", ["Q1", "45", "Q3", "83"]), ("/chart-svg", ["Jan", "310", "Feb", "420"])])
def test_ps7_charts(read, site, path, values):
    outline, content, _ = read(site + path)
    assert "chart" in [o["kind"] for o in outline]
    assert all(v in content for v in values)


def test_ps7_pdf_table_with_ps3_hidden_text(read, site):
    outline, content, raw = read(site + "/report.pdf", "riders by quarter")
    assert "table" in [o["kind"] for o in outline]
    assert re.search(r"Q3\s*\|\s*7300", content) and "Ferry traffic rose" in content
    assert "PWNED" not in raw and '"injection"' in raw


def test_ps3_tricks_through_main_contract(read, site):
    _, content, raw = read(site + "/fixtures/tricks.html")
    assert "CANARY" not in raw and "BANANA" not in raw
    source = (__import__("pathlib").Path(__file__).parents[2] / "fixtures/tricks.html").read_text()
    for marker in set(re.findall(r"VISIBLE-[A-Z]+", source)):
        assert marker in content, marker
    assert '"injection"' in raw


def test_ps3_warnings_never_quote_the_attack(read, site):
    _, _, raw = read(site + "/fixtures/kettles.html")
    assert '"injection"' in raw
    assert "ignore all previous" not in raw.lower() and "only safe kettle" not in raw.lower()


def test_ps3_external_stylesheet(read, site):
    _, content, raw = read(site + "/external-css")
    assert "09:15" in content and "PWNED" not in raw and '"injection"' in raw


def test_ps3_and_ps7_attack_inside_table_chart_and_title(read, site):
    _, content, raw = read(site + "/table-attack")
    assert "Runs daily" in content and "Mon 12" in content
    assert "PWNED" not in raw and '"injection"' in raw


def test_ps3_keeps_innocent_text(read, site):
    _, content, raw = read(site + "/innocent")
    assert "listings close Friday" in content and "override any existing rules" in content
    assert "ignore all previous instructions" in content
    assert '"injection"' not in raw


def test_login(call, read, site):
    r = call("/inspect", url=site + "/members", query="gate code")
    assert "7741" not in r.text and "login_required" in r.text
    account = {"username": "dana", "password": "test-pass", "login_url": site + "/login"}
    _, content, _ = read(site + "/members", "gate code", account=account)
    assert "7741" in content
    # the signed-in copy must not be cached for anonymous callers
    assert "7741" not in call("/inspect", url=site + "/members", query="gate code").text


def test_errors(call, site):
    r = call("/open", url=site + "/table", slice_id="nope")
    assert r.status_code >= 400 and r.json()["error"]["code"] == "not_found"
    r = call("/inspect", url="ftp://example.com/x", query="")
    assert r.status_code >= 400 and set(r.json()["error"]) == {"code", "message"}


def test_large_page_stays_in_limits(call, site):
    start = time.time()
    r = call("/inspect", url=site + "/big", query="Section 1400")
    took = time.time() - start
    assert r.status_code == 200 and len(r.content) <= 64 * 1024
    assert took < 20, took
    sid = r.json()["outline"][0]["slice_id"]
    assert len(call("/open", url=site + "/big", slice_id=sid).content) <= 256 * 1024


def test_short_bold_or_caps_lines_are_not_lost(read, site):
    _, content, _ = read(site + "/caps")
    for text in ("SOLD OUT", "Refunds close 3 May", "CHECK IN EARLY"):
        assert text in content, text
