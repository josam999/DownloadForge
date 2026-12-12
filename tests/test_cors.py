"""The browser will not send a poll that carries x-df-token unless the preflight
names the header. TestClient answers OPTIONS through the same middleware the
browser talks to, so this test fails when the list is short - which is how the
token binding broke every poll in production while every other test passed.

Read this before changing how the token is sent, or before deleting anything here.

The page does NOT send x-df-token. It sends the token as ?tok= on the poll, the file
fetch and the ticket request, and the engine accepts either the query parameter or the
header. That is deliberate, and it is not tidying left undone:

  * A request carrying x-df-token is not a simple request, so the browser asks the edge
    with an OPTIONS preflight before it will send the real one.
  * The edge worker in front of the engine answers that preflight itself, with a fixed
    access-control-allow-headers list of "Content-Type,Range". It does not name
    x-df-token, and the worker is deployed outside this repo, so it cannot be fixed from
    here.
  * With the header, the browser therefore blocks every poll and the page can only
    report "Failed to fetch" / "Lost contact" while the server is perfectly healthy.
    That happened, on the deployed build, for real users.

So the header path only works if the edge is ever changed to allow the header. This
test exists so that the server side is ready for that day: if someone fixes the edge,
the header keeps working and nothing here has to change. But moving the page back to the
header BEFORE the edge allows it will break every poll again, silently, and no TestClient
test will notice - TestClient does not do CORS. The browser-level check that does notice
is a stub API answering OPTIONS exactly like the deployed edge; it showed six preflights
and zero polls with the header, and zero preflights and five polls with ?tok=."""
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
