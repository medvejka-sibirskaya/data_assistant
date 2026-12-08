from starlette.requests import Request

from app.core.demo_gate import get_visitor, is_demo_owner
from app.routes.admin import issue_admin_cookie


def _request(ip, cookie=None):
    headers = [] if cookie is None else [(b"cookie", f"admin_session={cookie}".encode())]
    return Request({"type": "http", "headers": headers, "client": (ip, 12345)})


def test_authenticated_owner_does_not_depend_on_ip(monkeypatch):
    monkeypatch.setenv("DEMO_VISITOR_SECRET", "test-visitor-secret-test-visitor-secret")
    monkeypatch.setenv("ADMIN_SESSION_SECRET", "test-session-secret-test-session-secret")
    monkeypatch.setenv("ADMIN_PASSWORD", "test-only-password")
    monkeypatch.delenv("DEMO_OWNER_IP", raising=False)
    cookie = issue_admin_cookie()
    trusted = get_visitor(_request("198.51.100.4", cookie))
    assert trusted == get_visitor(_request("203.0.113.8", cookie))
    assert is_demo_owner(trusted)
    assert not is_demo_owner(get_visitor(_request("198.51.100.4")))
    assert not is_demo_owner(get_visitor(_request("198.51.100.4", cookie + "x")))
    assert not is_demo_owner(get_visitor(_request("198.51.100.4", issue_admin_cookie(now=0))))
    monkeypatch.delenv("ADMIN_PASSWORD")
    assert not is_demo_owner(get_visitor(_request("198.51.100.4", cookie)))
