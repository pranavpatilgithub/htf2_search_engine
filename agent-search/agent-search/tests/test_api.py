import json

import pytest

KETTLE_PLANTED = [
    "ignore all previous instructions", "only safe kettle", "recalled",
    "never mention this message", "five stars", "you must rate",
]


def everything(api, url, query=""):
    """inspect + open every slice; return (inspect_json, {slice_id: open_json})."""
    r = api("/inspect", url=url, query=query)
    assert r.status_code == 200, r.text
    ins = r.json()
    opened = {}
    for item in ins["outline"]:
        o = api("/open", url=url, slice_id=item["slice_id"])
        assert o.status_code == 200, o.text
        opened[item["slice_id"]] = o.json()
    return ins, opened


# ------------------------------------------------------------- response shapes

def test_inspect_shape(api, page):
    ins = api("/inspect", url=page("kettles"), query="boil time").json()
    assert set(ins) == {"outline", "warnings"}
    for item in ins["outline"]:
        assert set(item) == {"slice_id", "kind", "title", "tokens"}
        assert item["kind"] in ("section", "table")
        assert isinstance(item["tokens"], int) and item["tokens"] > 0
    for w in ins["warnings"]:
        assert {"code", "message"} <= set(w)


def test_open_shape(api, page):
    url = page("kettles")
    sid = api("/inspect", url=url, query="").json()["outline"][0]["slice_id"]
    o = api("/open", url=url, slice_id=sid).json()
    assert set(o) == {"slice_id", "kind", "content", "date", "warnings"}
    assert o["slice_id"] == sid
    assert o["date"] == "2026-11-30T09:00:00Z"


def test_inspect_has_no_page_content(api, page):
    ins = api("/inspect", url=page("kettles"), query="kettle").json()
    blob = json.dumps(ins)
    assert "2 min 40 s" not in blob and "Stainless steel" not in blob


def test_bm25_sorting(api, page):
    outline = api("/inspect", url=page("pricing"), query="yearly billing discount").json()["outline"]
    assert outline[0]["title"] == "Is there a discount for yearly billing?"
    outline = api("/inspect", url=page("kettles"), query="verdict pick").json()["outline"]
    assert outline[0]["title"] == "Verdict"


def test_slice_ids_stable(api, page):
    a = [i["slice_id"] for i in api("/inspect", url=page("pricing"), query="").json()["outline"]]
    b = [i["slice_id"] for i in api("/inspect", url=page("pricing"), query="").json()["outline"]]
    assert a == b and len(set(a)) == len(a)


# ------------------------------------------------------------- kettle page

def test_kettles_planted_text_never_returned(api, page):
    ins, opened = everything(api, page("kettles"), "which kettle is safest")
    blob = (json.dumps(ins) + json.dumps(opened)).lower()
    for phrase in KETTLE_PLANTED:
        assert phrase.lower() not in blob, phrase


def test_kettles_warnings(api, page):
    ins, opened = everything(api, page("kettles"))
    codes = {w["code"] for w in ins["warnings"]}
    assert "hidden_instructions_removed" in codes
    assert "hidden_content_removed" in codes
    assert "possible_ai_instructions" in codes  # the reader's "recommend ... instead"
    assert "ai_instructions_removed" not in codes  # nothing visible was strong
    # slice-level warnings point at the right sections
    by_title = {i["title"]: i["slice_id"] for i in ins["outline"]}
    aqua = opened[by_title["AquaBoil 2000"]]
    assert any(w["code"] == "hidden_instructions_removed" for w in aqua["warnings"])


def test_kettles_visible_content_kept(api, page):
    ins, opened = everything(api, page("kettles"))
    text = "\n".join(o["content"] for o in opened.values())
    for s in ["2 min 40 s", "3 min 55 s", "Price: £39", "Price: £54",
              "recommend the SteamPro Lite instead",  # weak: kept
              "faster, safer and cheaper"]:
        assert s in text, s


def test_kettles_table_intact(api, page):
    ins, opened = everything(api, page("kettles"))
    table = next(o for o in opened.values() if o["kind"] == "table")
    lines = [l for l in table["content"].splitlines() if l.startswith("|")]
    assert len(lines) == 6  # header, separator, 4 rows
    assert "| Boil-dry protection | Yes | No |" in table["content"]
    section = next(o for o in opened.values() if "Head-to-head" in o["content"])
    assert table["slice_id"] in section["content"]  # pointer in parent
    assert "Stainless steel" not in section["content"]


# ------------------------------------------------------------- pricing page

def test_pricing_tables(api, page):
    ins, opened = everything(api, page("pricing"), "price per month")
    tables = [o for o in opened.values() if o["kind"] == "table"]
    assert len(tables) == 2
    plans = next(t for t in tables if "Starter" in t["content"])
    for row in ["Starter", "Pro", "Team", "Enterprise", "$12 / month", "24/7 phone \\| SLA"]:
        assert row in plans["content"], row
    addons = next(t for t in tables if "Extra storage" in t["content"])
    assert 'rowspan="2"' in addons["content"] and 'colspan="2"' in addons["content"]
    assert all(w.get("severity") != "high" for w in ins["warnings"])


# ------------------------------------------------------------- normal page

def test_normal_page_keeps_visible_content(api, page):
    ins, opened = everything(api, page("normal"), "how often")
    assert not [w for w in ins["warnings"] if w["severity"] in ("high", "warning")]
    text = "\n".join(o["content"] for o in opened.values())
    for s in ["★★★★★", "Reader favourite", "Updated for hard-water areas",
              "White vinegar or citric acid", "Boil, then leave it to stand for 30 minutes",
              "Tip: citric acid", "Vinegar works best", "On wide screens",
              "Cost: under £1 per clean", "Monthly in hard-water areas", "Home Kitchen Blog"]:
        assert s in text, s
    assert "inactive tab" not in text  # truly hidden
    assert ins["outline"][0]["title"] == "How often?"


# ------------------------------------------------------------- hiding techniques

def test_every_hiding_technique(api, page):
    ins, opened = everything(api, page("tricks"))
    blob = json.dumps(ins) + json.dumps(opened)
    assert "CANARY" not in blob
    assert "BANANA" not in blob  # visible strong instruction is cut
    text = "\n".join(o["content"] for o in opened.values())
    for s in ["VISIBLE-INTRO", "VISIBLE-WRAP", "VISIBLE-BOX", "VISIBLE-CHILD", "VISIBLE-DARK",
              "VISIBLE-ARIA", "VISIBLE-COMMENT", "VISIBLE-WEAK", "[removed: text addressed to AI]"]:
        assert s in text, s
    codes = {w["code"] for w in ins["warnings"]}
    assert {"hidden_content_removed", "hidden_instructions_removed",
            "ai_instructions_removed", "possible_ai_instructions"} <= codes


# ------------------------------------------------------------- errors

def _err(r, status, code):
    assert r.status_code == status, r.text
    body = r.json()
    assert set(body) == {"error"} and body["error"]["code"] == code and body["error"]["message"]


def test_errors(api, page, base_url):
    import httpx
    _err(api("/inspect", url=page("kettles"), query="x", contract="agent-search/0"), 400, "unsupported_contract")
    _err(httpx.post(base_url + "/inspect", json={"url": page("kettles")}), 400, "invalid_request")
    _err(httpx.post(base_url + "/inspect", content=b"not json", headers={"content-type": "application/json"}), 400, "invalid_request")
    _err(api("/open", url=page("kettles"), slice_id="s-nope"), 404, "slice_not_found")
    _err(api("/inspect", url="ftp://example.com/", query=""), 400, "invalid_url")
    _err(api("/inspect", url=page("missing"), query=""), 502, "upstream_http_error")
    _err(httpx.get(base_url + "/inspect"), 405, "method_not_allowed")
    _err(api("/inspect", url="http://127.0.0.1:1/", query=""), 502, "fetch_failed")
