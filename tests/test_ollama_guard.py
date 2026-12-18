"""tests/conftest.py guard: a test of this process must not connect to the live Ollama port 11434."""
import socket
import urllib.error
import urllib.request

import pytest
from conftest import _OLLAMA_HITS, OLLAMA_PORT, _check_ollama_hits


def test_guard_refuses_and_records_a_connection_to_the_ollama_port():
    with pytest.raises(urllib.error.URLError):
        urllib.request.urlopen(f"http://127.0.0.1:{OLLAMA_PORT}/api/tags", timeout=2)
    s = socket.socket()
    try:
        assert s.connect_ex(("localhost", OLLAMA_PORT)) != 0
    finally:
        s.close()
    assert _OLLAMA_HITS == [f"127.0.0.1:{OLLAMA_PORT}", f"localhost:{OLLAMA_PORT}"]
    with pytest.raises(pytest.fail.Exception, match="live Ollama port 11434"):
        _check_ollama_hits(_OLLAMA_HITS)
    assert _OLLAMA_HITS == []  # cleared: this test itself passes at teardown


def test_guard_lets_other_ports_through():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    try:
        c = socket.create_connection(srv.getsockname(), timeout=2)
        c.close()
    finally:
        srv.close()
    assert _OLLAMA_HITS == []
    _check_ollama_hits(_OLLAMA_HITS)  # no hits: no failure
