"""Client memory: per-client verbatim session store with isolated recall.

Nothing outside this package, app/routers/memory.py, app/dependencies.py and
app/main.py may import it (tests/test_client_memory_isolation.py enforces that):
the per-client indexes must not be reachable from the document routes.
"""
