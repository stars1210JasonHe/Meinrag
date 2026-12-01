from conftest import CID, structured


def test_tools_listed(h):
    r = h.rpc("tools/list")
    assert r.status_code == 200, r.text
    names = {t["name"] for t in r.json()["result"]["tools"]}
    assert names == {"memory_list_clients", "memory_create_client", "memory_add_session",
                     "memory_list_sessions", "memory_get_session", "memory_full_text",
                     "memory_recall", "memory_delete_client"}
    assert h.backend.calls == []


def test_list_clients_roundtrip(h, fake):
    fake.routes[("GET", "/memory/clients")] = (200, [{"client_id": CID}])
    out = structured(h.call("memory_list_clients"))
    assert out == {"clients": [{"client_id": CID}]}
