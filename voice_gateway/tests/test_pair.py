# SPDX-License-Identifier: AGPL-3.0-only
"""终端里出配对码（2026-12-09，``python -m voice_gateway.pair``）。

链接的格式必须和 App 出的一字不差：例子逐条照着 Swift 那边的单测写
（``apps/Speech2Agent/Tests/ConsolePairingTests.swift`` 的 ``PairingLinkTests``、
``RemoteConnectionTests.swift``）。这里的 token 全是假的。
"""

from __future__ import annotations

import io
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from voice_gateway import pair, qr
from voice_gateway.pair import PairingError, PairingLink, build_link, host_kind, pick_lan_ipv4

HOST = "your-mac.your-tailnet.ts.net"
DUMMY = "dummy-token-for-tests"


class TestLinkFormatMatchesTheApp:
    def test_round_trip_example(self):
        """PairingLinkTests.testRoundTrip。"""
        link = PairingLink(HOST, 8092, "abc-DEF_123")
        assert link.url == "speech2agent://pair?v=1&host=your-mac.your-tailnet.ts.net&port=8092&token=abc-DEF_123"

    def test_old_codes_example(self):
        """PairingLinkIrohTests.testOldCodesStillParse 里那条不带 iroh 的码。"""
        assert PairingLink("your-mac.local", 8092, "t").url == "speech2agent://pair?v=1&host=your-mac.local&port=8092&token=t"

    def test_awkward_tokens_survive(self):
        """testAwkwardTokensSurviveTheRoundTrip：``+``、``&``、``=``、空格、``%`` 都得原样回来。"""
        token = "a+b/c=d&e f%g"
        url = PairingLink(HOST, 8092, token).url
        assert url.endswith("&token=a%2Bb%2Fc%3Dd%26e%20f%25g")
        # 按 App 的解析方式读回来（URLComponents：不把 + 当空格）。
        query = urlsplit(url).query
        fields = dict(part.split("=", 1) for part in query.split("&"))
        from urllib.parse import unquote

        assert unquote(fields["token"]) == token
        assert list(fields) == ["v", "host", "port", "token"], "键的顺序和 App 一样"

    def test_unreserved_characters_are_left_alone(self):
        token = "AZaz09-._~"
        assert PairingLink("192.168.1.20", 8092, token).url.endswith("&token=" + token)

    def test_trailing_dot_and_case_are_normalised(self):
        """testTheTrailingDotFromTailscaleIsDropped。"""
        link = PairingLink(HOST.upper() + ".", 8092, "t")
        assert link.host == HOST and link.gateway_url == "ws://your-mac.your-tailnet.ts.net:8092"

    def test_lan_code_examples(self):
        """testTheLANCodeRoundTrips。"""
        for host in ("your-mac.local", "192.168.1.20"):
            link = PairingLink(host, 8092, "a+b/c=")
            assert link.gateway_url == f"ws://{host}:8092"
            assert parse_qs(urlsplit(link.url.replace("+", "%2B")).query)["host"] == [host]

    def test_host_whitelist(self):
        """testHostWhitelist，逐条。"""
        assert host_kind(HOST) == "tailnet"
        assert host_kind("Your-Mac.Your-Tailnet.TS.NET.") == "tailnet"
        for lan in ("mac.local", "192.168.1.20", "10.0.0.3", "172.16.0.1", "172.31.255.255"):
            assert host_kind(lan) == "lan", lan
        for refused in ("evil.example.com", "ts.net", "evil-ts.net", "ts.net.evil.com", "172.32.0.1", "8.8.8.8",
                        "100.101.102.103", "192.168.1.256", "mac.local:80", "", "a/b.ts.net", "-x.local",
                        "169.254.10.20", "127.0.0.1", "0x7f.0.0.1", "１９２.168.1.20"):
            assert host_kind(refused) is None, refused

    def test_redacted(self):
        url = PairingLink(HOST, 8092, "SECRET123").url
        assert "SECRET123" not in pair.redacted(url) and pair.redacted(url).endswith("token=***")


class TestLanAddress:
    def test_only_rfc1918_counts(self):
        assert pick_lan_ipv4(["100.101.102.103", "169.254.1.2", "8.8.8.8", "192.168.1.20", "10.0.0.3"]) == "192.168.1.20"
        assert pick_lan_ipv4(["127.0.0.1", "100.64.0.1", "203.0.113.5"]) is None
        assert pick_lan_ipv4([]) is None

    def test_candidates_never_raise(self, monkeypatch):
        def boom(*a, **kw):
            raise OSError("no network")

        monkeypatch.setattr(pair.socket, "socket", boom)
        monkeypatch.setattr(pair.socket, "getaddrinfo", boom)
        assert pair.local_ipv4_candidates() == []

    def test_real_probe_returns_ipv4_strings(self):
        for address in pair.local_ipv4_candidates():
            assert pair._octets(address) is not None


class TestBuildLink:
    def test_uses_the_lan_address(self):
        link = build_link(token=DUMMY, port=8092, bind_host="0.0.0.0", candidates=["100.64.0.9", "192.168.1.20"])
        assert link == PairingLink("192.168.1.20", 8092, DUMMY)

    def test_explicit_host(self):
        assert build_link(token=DUMMY, port=9000, host="My-PC.local", candidates=[]).url == (
            f"speech2agent://pair?v=1&host=my-pc.local&port=9000&token={DUMMY}"
        )

    @pytest.mark.parametrize("kwargs,needle", [
        ({"token": "", "port": 8092}, "WS_AUTH_TOKEN"),
        ({"token": DUMMY, "port": 8092, "bind_host": "127.0.0.1"}, "only listens on this computer"),
        ({"token": DUMMY, "port": 8092, "bind_host": "localhost"}, "only listens on this computer"),
        ({"token": DUMMY, "port": 0}, "WS_PORT"),
        ({"token": DUMMY, "port": 8092, "host": "8.8.8.8"}, "will not accept"),
        ({"token": DUMMY, "port": 8092, "host": "example.com"}, "will not accept"),
        ({"token": DUMMY, "port": 8092, "candidates": ["100.64.0.1"]}, "private LAN IPv4"),
    ])
    def test_refusals_never_contain_the_token(self, kwargs, needle):
        kwargs.setdefault("candidates", ["192.168.1.20"])
        with pytest.raises(PairingError) as e:
            build_link(**kwargs)
        assert needle in str(e.value) and DUMMY not in str(e.value)


class TestCommand:
    def settings(self, **kw):
        return SimpleNamespace(**{"ws_auth_token": DUMMY, "ws_port": 8092, "ws_host": "0.0.0.0", **kw})

    def run(self, argv, **kw):
        out = io.StringIO()
        code = pair.main(argv, settings=self.settings(**kw), out=out, candidates=["192.168.1.20"])
        return code, out.getvalue()

    def test_prints_link_and_code(self):
        code, text = self.run([])
        link = f"speech2agent://pair?v=1&host=192.168.1.20&port=8092&token={DUMMY}"
        assert code == 0 and link in text.splitlines()
        # StringIO 不是终端：不带颜色转义，用方块画。
        assert "█" in text and "\x1b" not in text
        drawn = qr.render(qr.encode(link, level="M"), qr.STYLE_BLOCKS)
        assert drawn in text

    def test_no_qr_and_styles(self):
        code, text = self.run(["--no-qr"])
        assert code == 0 and "█" not in text and "token=" + DUMMY in text
        code, text = self.run(["--style", "ascii"])
        assert code == 0 and "##" in text and "█" not in text
        code, text = self.run(["--style", "ansi"])
        assert code == 0 and "\x1b[30;107m" in text

    def test_explicit_host_and_port_from_settings(self):
        code, text = self.run(["--host", "your-pc.local", "--no-qr"], ws_port=9001)
        assert code == 0 and "host=your-pc.local&port=9001" in text

    def test_failure_goes_to_stderr_without_the_token(self, capsys):
        code, text = self.run([], ws_host="127.0.0.1")
        err = capsys.readouterr().err
        assert code == 1 and text == "" and "Cannot make a pairing code" in err and DUMMY not in err
        code, text = self.run([], ws_auth_token="")
        assert code == 1 and text == ""

    def test_survives_an_output_that_cannot_encode_blocks(self):
        raw = io.BytesIO()
        out = io.TextIOWrapper(raw, encoding="ascii", errors="strict")
        code = pair.main([], settings=self.settings(), out=out, candidates=["192.168.1.20"])
        out.flush()
        assert code == 0 and f"token={DUMMY}".encode() in raw.getvalue()

    def test_module_never_logs(self):
        """连接密钥只在这条命令的输出里：这个模块不拿 logger、不写文件。"""
        import inspect

        source = inspect.getsource(pair)
        assert "structlog" not in source and "logging" not in source and "open(" not in source
