# SPDX-License-Identifier: AGPL-3.0-only
"""The page server's safety rules, one test (or more) per rule in ``uiserver``'s docstring."""

from __future__ import annotations

import http.client
import json
import re
from pathlib import Path

import pytest

from ahoy_launcher import control, uiserver
from conftest import TOKEN, wait_until
from voice_gateway import pair, qr


class FakeController:
    def __init__(self):
        self.calls: list[tuple] = []

    def status(self):
        return {"phase": "running"}

    def log(self, text=""):
        self.calls.append(("log", text))

    def __getattr__(self, name):
        def call(*args):
            self.calls.append((name, *args))
            return {"result": "ok"}

        return call


@pytest.fixture
def fake():
    return FakeController()


@pytest.fixture
def server(fake):
    found = uiserver.UiServer(fake)
    found.start()
    yield found
    found.stop()


def request(server, method, path, *, key=True, host=None, origin="same", body=None, headers=None,
            content_type="application/json"):
    """One request with exactly the headers given. Returns (status, headers, body text)."""
    connection = http.client.HTTPConnection("127.0.0.1", server.port, timeout=10)
    connection.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
    connection.putheader("Host", host if host is not None else f"127.0.0.1:{server.port}")
    if key:
        connection.putheader(uiserver.KEY_HEADER, server.key if key is True else key)
    if origin is not None:
        connection.putheader("Origin", server.origin if origin == "same" else origin)
    for name, value in (headers or {}).items():
        connection.putheader(name, value)
    data = b""
    if body is not None:
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        connection.putheader("Content-Type", content_type)
    if method == "POST":
        connection.putheader("Content-Length", str(len(data)))
    connection.endheaders(data if data else None)
    response = connection.getresponse()
    text = response.read().decode("utf-8", "replace")
    found = (response.status, {name.lower(): value for name, value in response.getheaders()}, text)
    connection.close()
    return found


def page(server, ticket=None):
    return request(server, "GET", f"/?t={ticket or server.new_ticket()}", key=False, origin=None)


# ── loopback only, a port of its own ──────────────────


def test_listens_on_loopback_only_on_a_port_chosen_at_launch(server, fake):
    assert server._httpd.server_address[0] == "127.0.0.1"
    assert server.port > 0
    other = uiserver.UiServer(fake)
    try:
        assert other.port != server.port
        assert other.key != server.key
    finally:
        other.stop()
    assert uiserver._Server.allow_reuse_address is False


# ── the secret ────────────────────────────────────────


def test_the_page_needs_a_ticket_and_a_ticket_works_once(server):
    assert request(server, "GET", "/", key=False, origin=None)[0] == 403
    assert page(server, "wrong-ticket")[0] == 403
    ticket = server.new_ticket()
    status, headers, text = page(server, ticket)
    assert status == 200 and headers["content-type"].startswith("text/html")
    assert page(server, ticket)[0] == 403  # used up


def test_a_ticket_expires(fake):
    now = [1000.0]
    server = uiserver.UiServer(fake, clock=lambda: now[0])
    server.start()
    try:
        ticket = server.new_ticket()
        now[0] += uiserver.TICKET_SECONDS + 1
        assert page(server, ticket)[0] == 403
    finally:
        server.stop()


def test_the_key_of_the_launch_does_not_open_the_page_and_a_ticket_does_not_open_the_api(server):
    assert request(server, "GET", f"/?t={server.key}", key=False, origin=None)[0] == 403
    assert request(server, "GET", "/api/status", key=server.new_ticket())[0] == 403


def test_every_api_call_needs_the_key(server, fake):
    assert request(server, "GET", "/api/status", key=False)[0] == 403
    assert request(server, "GET", "/api/status", key="x" * 43)[0] == 403
    assert request(server, "GET", "/api/status", key=server.key[:-1])[0] == 403
    status, _, text = request(server, "GET", "/api/status")
    assert status == 200 and json.loads(text) == {"phase": "running"}
    for path in ("/api/sessions", "/api/session?id=s1&after=0"):
        assert request(server, "GET", path, key=False)[0] == 403, path
        assert request(server, "GET", path, key="wrong")[0] == 403, path
        assert request(server, "GET", path, key=server.new_ticket())[0] == 403, path
    for path in uiserver.ACTIONS:
        assert request(server, "POST", path, key=False, body={})[0] == 403, path
        assert request(server, "POST", path, key="wrong", body={})[0] == 403, path
    assert [call for call in fake.calls if call[0] != "log"] == []


def test_the_key_is_not_a_cookie_and_not_in_any_address(server):
    status, headers, text = page(server)
    assert "set-cookie" not in headers
    assert request(server, "GET", "/api/status", key=False, headers={"Cookie": f"key={server.key}"})[0] == 403
    assert request(server, "GET", f"/api/status?key={server.key}", key=False)[0] == 403
    script = (Path(uiserver.__file__).parent / "ui" / "app.js").read_text(encoding="utf-8")
    assert "document.cookie" not in script and "localStorage" not in script and "sessionStorage" not in script
    assert 'history.replaceState(null, "", "/")' in script  # the ticket leaves the address at once


def test_secrets_are_compared_in_constant_time(server, monkeypatch):
    seen = []
    real = uiserver.hmac.compare_digest

    def spy(a, b):
        seen.append((a, b))
        return real(a, b)

    monkeypatch.setattr(uiserver.hmac, "compare_digest", spy)
    request(server, "GET", "/api/status", key="guess")
    page(server, "guess-ticket")
    server.new_ticket()
    page(server, "another-guess")
    assert (server.key.encode(), b"guess") in seen
    assert any(b == b"another-guess" for a, b in seen)
    source = Path(uiserver.__file__).read_text(encoding="utf-8")
    assert not re.search(r"(==|!=)\s*(ui|self)\.key\b|\b(ui|self)\.key\s*(==|!=)", source)
    # no dictionary lookup by the offered value
    assert not re.search(r"_tickets\.get\(|_tickets\[offered|offered in |_tickets\.pop\(offered", source)


# ── Host, Origin, no CORS ─────────────────────────────


@pytest.mark.parametrize("host", [
    "evil.example", "evil.example:{port}", "localhost:{port}", "127.0.0.1", "127.0.0.1:1", "127.0.0.1.evil.example:{port}",
    "[::1]:{port}", "",
])
def test_a_wrong_host_is_refused_even_with_the_key(server, host):
    host = host.format(port=server.port)
    assert request(server, "GET", "/api/status", host=host)[0] == 403
    assert request(server, "POST", "/api/stop", host=host, body={})[0] == 403
    ticket = server.new_ticket()
    assert request(server, "GET", f"/?t={ticket}", key=False, origin=None, host=host)[0] == 403
    assert page(server, ticket)[0] == 200  # the refused attempt did not use the ticket up


@pytest.mark.parametrize("origin", [None, "null", "https://evil.example", "http://localhost:{port}",
                                    "http://127.0.0.1", "http://127.0.0.1:{port}.evil.example", "https://127.0.0.1:{port}"])
def test_changing_requests_need_our_own_origin(server, fake, origin):
    if origin is not None:
        origin = origin.format(port=server.port)
    for path in uiserver.ACTIONS:
        assert request(server, "POST", path, origin=origin, body={})[0] == 403, path
    assert [call for call in fake.calls if call[0] != "log"] == []
    if origin is not None:  # a foreign Origin is refused for reading too
        assert request(server, "GET", "/api/status", origin=origin)[0] == 403


def test_requests_from_another_site_are_refused(server):
    for site in ("cross-site", "same-site"):
        assert request(server, "GET", "/api/status", headers={"Sec-Fetch-Site": site})[0] == 403
        ticket = server.new_ticket()
        assert request(server, "GET", f"/?t={ticket}", key=False, origin=None, headers={"Sec-Fetch-Site": site})[0] == 403
    assert request(server, "GET", "/api/status", headers={"Sec-Fetch-Site": "same-origin"})[0] == 200
    assert request(server, "GET", f"/?t={server.new_ticket()}", key=False, origin=None,
                   headers={"Sec-Fetch-Site": "none"})[0] == 200


def test_no_cors_headers_ever_and_preflight_is_refused(server):
    answers = [
        page(server),
        request(server, "GET", "/api/status"),
        request(server, "GET", "/api/status", origin="https://evil.example"),
        request(server, "POST", "/api/stop", body={}),
        request(server, "OPTIONS", "/api/stop", key=False, origin="https://evil.example",
                headers={"Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "x-ahoy-key"}),
    ]
    assert answers[-1][0] == 403
    for status, headers, text in answers:
        assert not [name for name in headers if name.startswith("access-control-")]
        assert headers.get("cache-control") == "no-store"


@pytest.mark.parametrize("method", ["PUT", "DELETE", "PATCH", "HEAD"])
def test_other_methods_are_refused(server, method):
    assert request(server, method, "/api/status")[0] == 403


def test_unknown_addresses(server):
    assert request(server, "GET", "/favicon.ico", key=False, origin=None)[0] == 403
    assert request(server, "GET", "/api/nothing")[0] == 404
    assert request(server, "POST", "/api/nothing", body={})[0] == 404


# ── bodies ────────────────────────────────────────────


def test_a_form_cannot_stand_in_for_json(server, fake):
    for kind in ("text/plain", "application/x-www-form-urlencoded", "multipart/form-data"):
        assert request(server, "POST", "/api/stop", body=b"{}", content_type=kind)[0] == 415
    assert request(server, "POST", "/api/stop", body=b"not json")[0] == 400
    assert request(server, "POST", "/api/stop", body=b"[]")[0] == 400
    assert request(server, "POST", "/api/stop", body=b"x" * (uiserver.MAX_BODY + 1))[0] == 413
    assert [call for call in fake.calls if call[0] != "log"] == []


def test_the_page_cannot_submit_a_folder_to_add(server, fake):
    """Adding goes through the dialog only: the two actions that add take no field at all."""
    assert uiserver.ACTIONS["/api/folders/pick"] == {}
    assert uiserver.ACTIONS["/api/folders/confirm"] == {}
    assert [path for path, fields in uiserver.ACTIONS.items() if "path" in fields] == ["/api/folders/remove"]
    for path in ("/api/folders/pick", "/api/folders/confirm"):
        for body in ({"path": "C:\\"}, {"folder": "C:\\"}, {"path": "C:\\", "confirm": True}):
            assert request(server, "POST", path, body=body)[0] == 400
    assert [call for call in fake.calls if call[0] != "log"] == []
    assert request(server, "POST", "/api/folders/pick", body={})[0] == 200
    assert fake.calls == [("pick_folder",)]


def test_fields_are_checked_by_name_and_type(server, fake):
    assert request(server, "POST", "/api/folders/remove", body={})[0] == 400
    assert request(server, "POST", "/api/folders/remove", body={"path": 7})[0] == 400
    assert request(server, "POST", "/api/autostart", body={"enabled": "yes"})[0] == 400
    assert request(server, "POST", "/api/autostart", body={"enabled": 1})[0] == 400
    assert [call for call in fake.calls if call[0] != "log"] == []
    assert request(server, "POST", "/api/folders/remove", body={"path": "D:\\code\\notes"})[0] == 200
    assert request(server, "POST", "/api/autostart", body={"enabled": True})[0] == 200
    assert fake.calls == [("remove_folder", "D:\\code\\notes"), ("set_autostart", True)]


# ── sessions ──────────────────────────────────────────


def test_sessions_are_read_with_the_key_and_the_same_host_and_origin_rules(server, fake):
    assert request(server, "GET", "/api/sessions")[0] == 200
    assert request(server, "GET", "/api/session?id=s1&after=12")[0] == 200
    assert fake.calls == [("session_list",), ("session_detail", "s1", 12)]
    for path in ("/api/sessions", "/api/session?id=s1&after=0"):
        assert request(server, "GET", path, host="evil.example")[0] == 403
        assert request(server, "GET", path, host=f"localhost:{server.port}")[0] == 403
        assert request(server, "GET", path, origin="http://evil.example")[0] == 403
        assert request(server, "GET", path, origin=None, headers={"Sec-Fetch-Site": "cross-site"})[0] == 403
    assert len(fake.calls) == 2


@pytest.mark.parametrize("query", [
    "", "id=s1", "after=0", "id=s1&after=0&x=1", "id=s1&id=s2&after=0", "id=s1&after=0&after=1",
    "id=../tasks&after=0", "id=s1%2F..%2F..%2Ftasks&after=0", "id=s%201&after=0", "id=" + "x" * 65 + "&after=0",
    "id=s1&after=-1", "id=s1&after=1e3", "id=s1&after=01", "id=s1&after=%D9%A3", "id=s1&after=" + "9" * 13,
    "id=s1&after=", "id=&after=0", "id=s1;after=0",
])
def test_a_session_is_asked_for_by_a_plain_id_and_a_number_and_nothing_else(server, fake, query):
    assert request(server, "GET", "/api/session" + ("?" + query if query else ""))[0] == 400
    assert request(server, "GET", "/api/sessions?" + (query or "x=1"))[0] == 404
    assert [call for call in fake.calls if call[0] != "log"] == []


def test_allow_and_deny_name_the_session_and_the_request(server, fake):
    path = "/api/sessions/decide"
    good = {"session": "s1", "request": "reqA", "decision": "allow"}
    for bad in ({}, {"request": "reqA", "decision": "allow"}, {**good, "extra": 1}, {**good, "request": 7},
                {**good, "decision": True}, {**good, "session": None}, {**good, "request": ["reqA"]}):
        assert request(server, "POST", path, body=bad)[0] == 400, bad
    assert request(server, "POST", path, body=good, origin=None)[0] == 403        # no Origin: not our page
    assert request(server, "POST", path, body=good, origin="http://evil.example")[0] == 403
    assert request(server, "POST", path, body=good, key=False)[0] == 403
    assert request(server, "POST", path, body="session=s1&request=reqA&decision=allow".encode(),
                   content_type="application/x-www-form-urlencoded")[0] == 415
    assert request(server, "GET", path + "?session=s1&request=reqA&decision=allow")[0] == 404  # never by address
    assert [call for call in fake.calls if call[0] != "log"] == []
    assert request(server, "POST", path, body=good)[0] == 200
    assert fake.calls == [("session_decide", "s1", "reqA", "allow")]


def test_session_text_reaches_the_page_as_data_not_markup(server):
    """What a session contains is sent as JSON with the right type, and the page has no way to turn
    text into elements, links or pictures."""
    hostile = "<script>alert(1)</script><img src=x onerror=alert(1)><a href=\"javascript:alert(1)\">x</a>"

    class Hostile:
        def session_list(self):
            return {"ok": True, "waiting": 0, "sessions": [{"id": "s1", "title": hostile, "folder": hostile}]}

        def log(self, text=""):
            pass

    other = uiserver.UiServer(Hostile())
    other.start()
    try:
        status, headers, text = request(other, "GET", "/api/sessions")
    finally:
        other.stop()
    assert status == 200 and headers["content-type"] == "application/json"
    assert headers["x-content-type-options"] == "nosniff"
    assert json.loads(text)["sessions"][0]["title"] == hostile
    script = (Path(uiserver.__file__).parent / "ui" / "app.js").read_text(encoding="utf-8")
    # No link and no way to open an address; the only picture is the launcher's own icon.
    for risky in ('h("a"', "href", "window.open", "location.href", "location.assign", "location.replace",
                  "srcdoc", 'h("iframe"', 'h("script"', 'h("object"', 'h("embed"', 'h("link"', "setAttributeNS",
                  "createContextualFragment", "DOMParser", "importScripts", "style.cssText"):
        assert risky not in script, risky
    assert re.findall(r'h\("img",[^)]*\)', script) == ['h("img", { src: boot.icon, alt: "" })']
    assert script.count("src") == 1
    # Elements are made in one place, and attributes come from the script's own literals.
    assert script.count("document.createElement(") == 1


# ── the page itself ───────────────────────────────────


def test_the_page_loads_nothing_from_anywhere(server):
    status, headers, text = page(server)
    policy = headers["content-security-policy"]
    assert "default-src 'none'" in policy and "connect-src 'self'" in policy and "frame-ancestors 'none'" in policy
    assert "unsafe-inline" not in policy and "unsafe-eval" not in policy and "http" not in policy
    nonce = re.search(r"script-src 'nonce-([^']+)'", policy).group(1)
    assert text.count(f'nonce="{nonce}"') == 2  # one style, one script
    assert headers["x-content-type-options"] == "nosniff" and headers["referrer-policy"] == "no-referrer"
    # No address of another host anywhere, apart from the name of the SVG format.
    addresses = set(re.findall(r"https?://[^\s\"'<>)]+", text))
    assert addresses <= {"http://www.w3.org/2000/svg"}, addresses
    assert not re.search(r"<(script|link|img|iframe)[^>]+(src|href)=[\"'](?!data:)", text)
    assert "@import" not in text and "url(" not in text
    assert not re.search(r"<[^>]+\sstyle=", text)  # the policy would drop inline style attributes


def test_a_new_nonce_for_every_page(server):
    first = page(server)[1]["content-security-policy"]
    second = page(server)[1]["content-security-policy"]
    assert first != second


def test_the_script_builds_no_markup_from_data():
    script = (Path(uiserver.__file__).parent / "ui" / "app.js").read_text(encoding="utf-8")
    for risky in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function"):
        assert risky not in script, risky


def test_text_that_looks_like_markup_cannot_leave_the_data_block():
    text = uiserver.render_page(key="k", lang="en", nonce="n", preview={"x": "</script><script>alert(1)</script>"})
    assert "</script><script>alert(1)" not in text
    assert text.count("</script>") == 2


def test_a_reloaded_window_is_told_how_to_come_back_and_nothing_else(server):
    status, headers, text = request(server, "GET", "/", key=False, origin=None)
    assert status == 403 and server.key not in text
    assert "Ahoy" in text and "<script" not in text


def test_requests_are_not_logged(server, capfd):
    page(server)
    request(server, "GET", "/api/status")
    request(server, "GET", "/api/status", key=False)
    out, err = capfd.readouterr()
    assert out == "" and err == ""


def test_the_page_tells_when_it_goes_away(fake):
    seen = []
    server = uiserver.UiServer(fake, on_bye=lambda: seen.append(True))
    server.start()
    try:
        assert request(server, "POST", "/api/bye", body={})[0] == 200
        assert seen == [True]
    finally:
        server.stop()


# ── the services' secrets ─────────────────────────────


@pytest.fixture
def real(paths, fake_services, make_ctx, monkeypatch):
    """The real controller with the stand-in services running, behind the real page server."""
    (paths.data / "console_token").write_text("console-token-" + "c" * 30, encoding="utf-8")
    controller = control.Controller(make_ctx())
    server = uiserver.UiServer(controller)
    server.start()
    controller.start_worker()
    controller.request("start")
    assert wait_until(lambda: controller.phase == "running", 40), controller.status()
    yield server, controller
    server.stop()
    controller.shutdown()


def test_the_connection_secret_is_not_in_the_page_or_the_status(real, paths):
    server, controller = real
    console_token = (paths.data / "console_token").read_text(encoding="utf-8")
    for text in (page(server)[2], request(server, "GET", "/api/status")[2]):
        assert TOKEN not in text and console_token not in text


def test_the_pairing_code_is_a_grid_of_squares_not_the_link(real, paths):
    server, controller = real
    status, headers, text = request(server, "POST", "/api/pairing", body={})
    assert status == 200 and TOKEN not in text and "speech2agent://" not in text
    answer = json.loads(text)
    assert answer["ok"] and answer["host"] == "192.168.1.20"
    link = pair.PairingLink(answer["host"], answer["port"], TOKEN)
    code = qr.encode(link.url, level="M")
    assert answer["size"] == code.size
    assert answer["rows"] == ["".join("1" if cell else "0" for cell in row) for row in code.modules]
    # Nothing was written to disk for it, and the launcher's log does not have the secret.
    assert not paths.pairing_page.exists()
    for log in paths.logs.glob("launcher*"):
        assert TOKEN not in log.read_text(encoding="utf-8")


def test_stop_names_the_session_and_nothing_else(server, fake):
    path = "/api/sessions/stop"
    good = {"session": "s1"}
    for bad in ({}, {"session": 7}, {"session": None}, {**good, "extra": 1}, {"request": "s1"}, {"session": ["s1"]}):
        assert request(server, "POST", path, body=bad)[0] == 400, bad
    assert request(server, "POST", path, body=good, origin=None)[0] == 403
    assert request(server, "POST", path, body=good, origin="http://evil.example")[0] == 403
    assert request(server, "POST", path, body=good, key=False)[0] == 403
    assert request(server, "POST", path, body=b"session=s1", content_type="application/x-www-form-urlencoded")[0] == 415
    assert request(server, "GET", path + "?session=s1")[0] == 404           # never by address
    assert [call for call in fake.calls if call[0] != "log"] == []
    assert request(server, "POST", path, body=good)[0] == 200
    assert fake.calls == [("session_stop", "s1")]
