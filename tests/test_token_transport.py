"""The token has to reach the server from a request the browser will actually send.

The header alone stopped working the day the edge in front of the engine answered the
CORS preflight with a fixed header list that did not name x-df-token: the browser then
blocked the request and the page could only report "Failed to fetch". These tests cover
the query-string route the page now uses, the header it keeps for a fixed edge, and the
refusal that must not change either way."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("API_KEY", "")

from fastapi.testclient import TestClient  # noqa: E402
import app as engine  # noqa: E402

client = TestClient(engine.app)
JOB = "job-under-test"
TOKEN = "a" * 48
DENIED = {"ok": False, "error": "private"}


def fresh_job():
    engine.JOBS[JOB] = {"token": TOKEN, "stage": "queued", "created": 1.0, "progress": 0}
    return JOB


def test_poll_with_the_token_in_the_query_is_accepted():
    fresh_job()
    r = client.get("/api/job/" + JOB + "?tok=" + TOKEN)
    assert r.status_code == 200, (r.status_code, r.text)
    assert r.json().get("token") is None, "the token must never come back in the body"


def test_poll_with_a_wrong_token_in_the_query_is_refused():
    fresh_job()
    r = client.get("/api/job/" + JOB + "?tok=" + "b" * 48)
    assert r.status_code == 403
    assert r.json() == DENIED


def test_poll_with_no_token_at_all_is_refused_the_same_way():
    fresh_job()
    r = client.get("/api/job/" + JOB)
    assert r.status_code == 403
    assert r.json() == DENIED


def test_poll_with_the_header_still_works():
    fresh_job()
    r = client.get("/api/job/" + JOB, headers={"x-df-token": TOKEN})
    assert r.status_code == 200, (r.status_code, r.text)


def test_ticket_accepts_the_query_token_and_refuses_a_wrong_one():
    fresh_job()
    ok = client.post("/api/ticket/" + JOB + "?tok=" + TOKEN)
    assert ok.status_code == 404, (ok.status_code, ok.text)  # token accepted, job not ready
    bad = client.post("/api/ticket/" + JOB + "?tok=" + "c" * 48)
    assert bad.status_code == 403
    assert bad.json() == DENIED


def test_file_route_accepts_the_query_token():
    fresh_job()
    r = client.get("/api/file/" + JOB + "?tok=" + TOKEN)
    assert r.status_code == 404, (r.status_code, r.text)  # accepted, file not ready
    bad = client.get("/api/file/" + JOB + "?tok=" + "d" * 48)
    assert bad.status_code == 403
