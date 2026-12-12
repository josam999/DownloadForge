"""Every engine has to say which code it is running.

On 12 Dec the primary and both standby engines all answered "version 2.1.1" while one of
them could have been serving week-old code, and the only way to tell was a route-by-route
probe of the ticket and token endpoints. These tests pin the contract that makes drift one
request to see: /health and / carry the commit the process was built from."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("API_KEY", "")

from fastapi.testclient import TestClient  # noqa: E402
import app as engine  # noqa: E402

client = TestClient(engine.app)


def test_health_carries_the_code_id():
    body = client.get("/health").json()
    assert body["ok"] is True
    assert isinstance(body["code"], str) and body["code"], body


def test_root_carries_the_same_code_id_as_health():
    assert client.get("/").json()["code"] == client.get("/health").json()["code"]


def test_the_host_variable_wins_and_is_shortened(monkeypatch):
    monkeypatch.setenv("RENDER_GIT_COMMIT", "f7e0735abcdef0123456789abcdef0123456789")
    assert engine.code_id() == "f7e0735abcde"


def test_a_build_file_is_read_when_the_host_sets_no_variable(tmp_path, monkeypatch):
    for name in ("RENDER_GIT_COMMIT", "GIT_COMMIT", "SOURCE_VERSION"):
        monkeypatch.delenv(name, raising=False)
    build = tmp_path / "GIT_SHA"
    build.write_text("9f1c2ab3d4e5f60718293a4b5c6d7e8f90123456\n", encoding="utf-8")
    assert engine.code_id(build) == "9f1c2ab3d4e5"


def test_a_short_or_empty_build_file_never_becomes_an_empty_answer(tmp_path, monkeypatch):
    for name in ("RENDER_GIT_COMMIT", "GIT_COMMIT", "SOURCE_VERSION"):
        monkeypatch.delenv(name, raising=False)
    empty = tmp_path / "GIT_SHA"
    empty.write_text("\n", encoding="utf-8")
    missing = tmp_path / "nope"
    answer = engine.code_id(empty, missing)
    assert answer and answer != "", answer
