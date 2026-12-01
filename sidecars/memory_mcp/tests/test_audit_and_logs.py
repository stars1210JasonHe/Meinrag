"""Audit lines carry sizes, ids and a token fingerprint -- never the token, text, query
or display_name. Nothing logged anywhere (any logger, stdout, stderr) carries them
either. Each negative check has a positive control proving the capture can see a
marker when one IS emitted."""
import hashlib
import json
import logging

import pytest

from conftest import AUTH, CID, SID, TOKEN
from meinrag_memory_mcp.audit import AuditLog

TEXT_MARK = "TEXTMARK_session_words_5521"
QUERY_MARK = "QUERYMARK_recall_words_8812"
NAME_MARK = "NAMEMARK_display_name_3390"
MARKS = (TOKEN, TEXT_MARK, QUERY_MARK, NAME_MARK)


def _exercise(h, fake):
    """Every tool, success and failure paths, all carrying markers."""
    client = {"client_id": CID, "display_name": NAME_MARK}
    fake.routes.update({
        ("GET", "/memory/clients"): (200, [client]),
        ("POST", "/memory/clients"): (201, client),
        ("GET", f"/memory/clients/{CID}"): (200, client),
        ("POST", f"/memory/clients/{CID}/sessions"): (201, {"session_id": SID}),
        ("GET", f"/memory/clients/{CID}/sessions"): (200, []),
        ("GET", f"/memory/clients/{CID}/sessions/{SID}"): (200, {"text": TEXT_MARK}),
        ("GET", f"/memory/clients/{CID}/full_text"): (200, {"text": TEXT_MARK}),
        ("POST", f"/memory/clients/{CID}/recall"): (500, {"detail": QUERY_MARK}),
        ("DELETE", f"/memory/clients/{CID}"): (200, {"client_id": CID}),
    })
    h.call("memory_list_clients")
    h.call("memory_create_client", {"display_name": NAME_MARK})
    h.call("memory_add_session", {"client_id": CID, "text": TEXT_MARK,
                                  "source_type": "client_conversation",
                                  "source": TEXT_MARK})
    h.call("memory_list_sessions", {"client_id": CID})
    h.call("memory_get_session", {"client_id": CID, "session_id": SID})
    h.call("memory_full_text", {"client_id": CID})
    h.call("memory_recall", {"client_id": CID, "query": QUERY_MARK})
    h.call("memory_delete_client", {"client_id": CID, "confirm_display_name": "wrong"})
    h.call("memory_delete_client", {"client_id": CID, "confirm_display_name": NAME_MARK})
    # bad id + a 401-at-sidecar request with a marker in a non-Bearer header
    h.call("memory_full_text", {"client_id": "../" + TEXT_MARK})
    h.rpc("tools/call", {"name": "memory_list_clients", "arguments": {}},
          headers={"authorization": f"Basic {TOKEN}"})


def test_audit_one_line_per_call_with_exact_fields(h, fake):
    _exercise(h, fake)
    lines = h.audit_lines()
    assert [x["tool"] for x in lines] == [
        "memory_list_clients", "memory_create_client", "memory_add_session",
        "memory_list_sessions", "memory_get_session", "memory_full_text", "memory_recall",
        "memory_delete_client", "memory_delete_client", "-"]
    for x in lines:
        assert tuple(x) == AuditLog.FIELDS
    fp = hashlib.sha256(TOKEN.encode()).hexdigest()[:8]
    assert {x["token_fp"] for x in lines[:-1]} == {fp}
    assert lines[-1]["token_fp"] == "-"
    by_tool = {x["tool"]: x for x in lines}
    assert by_tool["memory_create_client"]["client_id"] == CID       # from the response
    assert by_tool["memory_create_client"]["chars_in"] == len(NAME_MARK)
    assert by_tool["memory_add_session"]["chars_in"] == 2 * len(TEXT_MARK)
    assert by_tool["memory_recall"]["status"] == 500
    assert [x["status"] for x in lines if x["tool"] == "memory_delete_client"] == [
        "confirm_mismatch", 200]
    assert lines[-1]["status"] == "sidecar_401"
    assert by_tool["memory_full_text"]["chars_out"] > 0


def test_bad_id_call_not_audited_as_backend_call(h, fake):
    h.call("memory_full_text", {"client_id": "../x"})
    assert fake.calls == []


def test_audit_file_contains_no_marker(h, fake):
    _exercise(h, fake)
    raw = h.audit_path.read_text(encoding="utf-8")
    assert raw.strip()
    for m in MARKS:
        assert m not in raw, m
    assert "Bearer" not in raw and "authorization" not in raw.lower()


def test_audit_positive_control_sees_what_is_written(tmp_path):
    log = AuditLog(str(tmp_path / "a.log"))
    log.write(tool=TEXT_MARK, client_id=None, status=200, chars_in=0, chars_out=0,
              duration_ms=0, token_fp="-")
    log.close()
    assert TEXT_MARK in (tmp_path / "a.log").read_text(encoding="utf-8")


@pytest.fixture
def all_logs():
    """Capture EVERY logger at DEBUG via the root logger, including ones that do not
    propagate by default being forced to (uvicorn/mcp/httpx all propagate)."""
    records: list[str] = []

    class Grab(logging.Handler):
        def emit(self, record):
            try:
                records.append(self.format(record))
            except Exception:  # noqa: BLE001
                records.append(repr(record.__dict__))
            if record.exc_info:
                records.append(logging.Formatter().formatException(record.exc_info))

    root = logging.getLogger()
    grab = Grab(level=logging.DEBUG)
    old = root.level
    root.addHandler(grab)
    root.setLevel(logging.DEBUG)
    yield records
    root.removeHandler(grab)
    root.setLevel(old)


def test_no_marker_in_any_log_or_console(h, fake, all_logs, capfd):
    _exercise(h, fake)
    out, err = capfd.readouterr()
    blob = "\n".join(all_logs) + out + err
    assert all_logs, "capture saw no log records at all -- instrument is blind"
    for m in MARKS:
        assert m not in blob, m


def test_log_capture_positive_control(all_logs, capfd):
    logging.getLogger("mcp.server.streamable_http").debug("ctl %s", TEXT_MARK)
    logging.getLogger("httpx").info("ctl %s", TOKEN)
    print(QUERY_MARK)
    out, _ = capfd.readouterr()
    blob = "\n".join(all_logs) + out
    assert TEXT_MARK in blob and TOKEN in blob and QUERY_MARK in blob


def test_auth_header_value_is_the_token_marker():
    # Guard on the test itself: the markers above are only meaningful if the header the
    # harness sends really contains TOKEN.
    assert TOKEN in AUTH
    assert json.dumps(AUTH)
