"""Real TLS on loopback only. No machine/user certificate store changes."""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ssl
from threading import Thread

import pytest
import requests
import trustme
import truststore

from inventree_sync.api import APIError, InvenTreeClient
from inventree_sync.config import InvenTreeSettings

_request = requests.Session.request


@contextmanager
def tls_server(host="localhost"):
    ca = trustme.CA()
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ca.issue_cert(host).configure_cert(context)
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            calls.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"[]")

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.socket = context.wrap_socket(server.socket, server_side=True)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"https://localhost:{server.server_port}", ca, calls
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.parametrize("trusted,host", [(True, "localhost"), (False, "localhost"), (True, "wrong.invalid")])
def test_private_ca_loopback(runtime_auth, monkeypatch, trusted, host):
    original = ssl.SSLContext
    with tls_server(host) as (url, ca, calls):
        with InvenTreeClient(InvenTreeSettings(url), runtime_auth) as client:
            session = client._session
            # Re-enable Requests only on this loopback session.
            monkeypatch.setattr(session, "request", _request.__get__(session))
            context = session.get_adapter(url).poolmanager.connection_pool_kw["ssl_context"]
            assert isinstance(context, truststore.SSLContext)
            assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
            if trusted:
                ca.configure_trust(context)
            if trusted and host == "localhost":
                assert list(client.iter_categories()) == []
                assert calls == ["/api/part/category/"]
            else:
                with pytest.raises(APIError, match="TLS certificate verification"):
                    list(client.iter_categories())
                assert calls == []
            assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
            assert not session.trust_env
    assert ssl.SSLContext is original and original is not truststore.SSLContext
