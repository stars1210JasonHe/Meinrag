"""Backend failures become short fixed ToolError messages: never the backend body, never
the caller's text."""
import httpx
import pytest

from conftest import CID, text_of

BODY_MARK = "BODYMARK_backend_detail_7731"
TEXT_MARK = "TEXTMARK_client_words_4409"


def _add(h):
    return h.call("memory_add_session", {"client_id": CID, "text": TEXT_MARK,
                                         "source_type": "client_conversation"})


@pytest.mark.parametrize("status,expect", [
    (401, "Unauthorized"),
    (404, "Not found"),
    (409, "Conflict"),
    (413, "Too large"),
    (422, "rejected the input"),
    (500, "Backend error (500)"),
    (502, "embedding provider"),
    (503, "unavailable"),
    (504, "Backend error (504)"),
    (418, "Unexpected backend response (418)"),
])
def test_status_mapping(h, fake, status, expect):
    fake.routes[("POST", f"/memory/clients/{CID}/sessions")] = (
        status, {"detail": BODY_MARK, "echo": TEXT_MARK})
    res = _add(h)
    assert res["isError"] is True
    msg = text_of(res)
    assert expect in msg
    assert BODY_MARK not in msg and TEXT_MARK not in msg
    assert h.audit_lines()[-1]["status"] == status


def test_positive_control_fake_backend_body_does_carry_markers(h, fake):
    # Control: on success the backend JSON IS returned, so the absence of BODY_MARK in
    # the error tests above is the mapping, not a fake that never sends the body.
    fake.routes[("POST", f"/memory/clients/{CID}/sessions")] = (201, {"detail": BODY_MARK})
    assert BODY_MARK in text_of(_add(h))


def _raiser(exc):
    def route(request):
        raise exc
    return route


@pytest.mark.parametrize("exc,status,expect", [
    (httpx.ConnectTimeout("t"), "timeout", "timed out"),
    (httpx.ReadTimeout("t"), "timeout", "timed out"),
    (httpx.ConnectError(f"refused {TEXT_MARK}"), "unreachable", "unreachable"),
])
def test_transport_errors(h, fake, exc, status, expect):
    fake.routes[("POST", f"/memory/clients/{CID}/sessions")] = _raiser(exc)
    res = _add(h)
    assert res["isError"] is True
    assert expect in text_of(res) and TEXT_MARK not in text_of(res)
    assert h.audit_lines()[-1]["status"] == status


def test_non_json_body(h, fake):
    fake.routes[("POST", f"/memory/clients/{CID}/sessions")] = (200, f"<html>{BODY_MARK}")
    res = _add(h)
    assert res["isError"] is True
    assert "non-JSON" in text_of(res) and BODY_MARK not in text_of(res)
    assert h.audit_lines()[-1]["status"] == "bad_response"
