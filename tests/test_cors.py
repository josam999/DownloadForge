"""The browser will not send a poll that carries x-df-token unless the preflight
names the header. TestClient answers OPTIONS through the same middleware the
browser talks to, so this test fails when the list is short - which is how the
token binding broke every poll in production while every other test passed."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("API_KEY", "")

from fastapi.testclient import TestClient  # noqa: E402
import app as engine  # noqa: E402

client = TestClient(engine.app)
ORIGIN = "https://josam999.github.io"


def preflight(path, method, header):
    return client.options(
        path,
        headers={
            "Origin": ORIGIN,
            "Access-Control-Request-Method": method,
            "Access-Control-Request-Headers": header,
        },
    )


def allowed_headers(r):
    return [h.strip().lower() for h in r.headers.get("access-control-allow-headers", "").split(",")]


def test_preflight_allows_the_job_token_on_a_poll():
    r = preflight("/api/job/abc123", "GET", "x-df-token")
    assert r.status_code in (200, 204), r.status_code
    assert "x-df-token" in allowed_headers(r), r.headers.get("access-control-allow-headers")


def test_preflight_allows_the_token_on_a_save():
    r = preflight("/api/file/abc123", "GET", "x-df-token")
    assert "x-df-token" in allowed_headers(r), r.headers.get("access-control-allow-headers")


def test_preflight_still_allows_the_start_request():
    r = preflight("/api/start", "POST", "content-type")
    assert "content-type" in allowed_headers(r)


def test_preflight_answers_the_page_origin():
    r = preflight("/api/job/abc123", "GET", "x-df-token")
    assert r.headers.get("access-control-allow-origin") in (ORIGIN, "*")
