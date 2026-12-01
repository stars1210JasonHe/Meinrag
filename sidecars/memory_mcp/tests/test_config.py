import pytest

from meinrag_memory_mcp.backend import memory_path
from meinrag_memory_mcp.config import load_settings


def test_defaults():
    s = load_settings({})
    assert s.backend_base_url == "http://backend:8000"
    assert (s.bind_host, s.bind_port) == ("0.0.0.0", 8770)
    assert s.audit_log_path == "/data/meinrag_mcp_memory_audit.log"
    assert s.request_timeout > 0


def test_overrides():
    s = load_settings({"MEINRAG_BACKEND_URL": "http://x:1/", "MEINRAG_MCP_HOST": "127.0.0.1",
                       "MEINRAG_MCP_PORT": "9000", "MEINRAG_REQUEST_TIMEOUT": "5.5",
                       "MEINRAG_AUDIT_LOG": "/tmp/a.log"})
    assert s.url("/memory/clients") == "http://x:1/memory/clients"
    assert (s.bind_host, s.bind_port, s.request_timeout, s.audit_log_path) == (
        "127.0.0.1", 9000, 5.5, "/tmp/a.log")


@pytest.mark.parametrize("env", [
    {"MEINRAG_MCP_PORT": "x"}, {"MEINRAG_MCP_PORT": "0"}, {"MEINRAG_MCP_PORT": "70000"},
    {"MEINRAG_REQUEST_TIMEOUT": "0"}, {"MEINRAG_REQUEST_TIMEOUT": "nan-ish"},
    {"MEINRAG_BACKEND_URL": "backend:8000"},
])
def test_bad_values_fail_loudly(env):
    with pytest.raises(ValueError):
        load_settings(env)


def test_no_secret_settings_exist():
    names = set(load_settings({}).__dataclass_fields__)
    assert not {n for n in names if "token" in n or "secret" in n or "key" in n}


def test_memory_path_encodes_parts():
    assert memory_path("clients", "a/b") == "/memory/clients/a%2Fb"
