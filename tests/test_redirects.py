import http.server
import socket
import threading

import pytest

from savebox import media
from savebox.media import resolve_url, validate_url

ROUTES = {
    "/short": "/hop2",                       # short link -> 2 hops -> media page
    "/hop2": "/watch?v=1",
    "/evil": "http://169.254.169.254/latest/meta-data/",  # cloud metadata address
    "/evil-local": "http://localhost:8080/admin",
    "/loop": "/loop",
    "/wall": "/accounts/login?next=/watch",
    "/nohead": "/watch?v=2",
}


class Handler(http.server.BaseHTTPRequestHandler):
    def _answer(self, head):
        path = self.path.split("?")[0]
        if path == "/nohead" and head:
            self.send_response(405)
        elif path in ROUTES:
            self.send_response(302)
            self.send_header("Location", ROUTES[path])
        else:
            self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_HEAD(self):
        self._answer(True)

    def do_GET(self):
        self._answer(False)

    def log_message(self, *args):
        pass


@pytest.fixture(scope="module")
def base():
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()


def local_ok(url):
    """Test validator: our own test server is allowed, everything else goes through the real check."""
    if url.startswith("http://127.0.0.1:"):
        return url
    return validate_url(url, lambda host, port: [(socket.AF_INET, 0, 0, "", (host, 0))])


def test_short_link_is_followed_hop_by_hop(base):
    assert resolve_url(f"{base}/short", local_ok) == f"{base}/watch?v=1"


def test_plain_link_is_returned_unchanged(base):
    assert resolve_url(f"{base}/watch?v=9", local_ok) == f"{base}/watch?v=9"


@pytest.mark.parametrize("path", ["/evil", "/evil-local"])
def test_redirect_into_a_private_network_is_refused(base, path):
    with pytest.raises(ValueError):
        resolve_url(f"{base}{path}", local_ok)


def test_redirect_loop_is_cut_off(base):
    with pytest.raises(ValueError, match="too many redirects"):
        resolve_url(f"{base}/loop", local_ok)


def test_login_wall_keeps_the_original_link(base):
    assert resolve_url(f"{base}/wall", local_ok) == f"{base}/wall"


def test_site_that_rejects_head_is_asked_with_get(base):
    assert resolve_url(f"{base}/nohead", local_ok) == f"{base}/watch?v=2"


def test_network_failure_does_not_break_the_link():
    def down(url, timeout):
        raise OSError("connection refused")
    assert resolve_url("https://example.com/v", lambda u: u, hop=down) == "https://example.com/v"


def test_first_url_is_validated_before_any_request():
    called = []
    with pytest.raises(ValueError):
        resolve_url("http://10.0.0.1/x", hop=lambda u, t: called.append(u),
                    validator=lambda u: validate_url(u, lambda h, p: [(socket.AF_INET, 0, 0, "", ("10.0.0.1", 0))]))
    assert called == []
    assert media.MAX_REDIRECTS == 5
