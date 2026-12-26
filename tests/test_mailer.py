"""用一个假的 SMTP 服务，把连接、登录、发送真正走一遍：smtplib 是真的，另一头在同一进程里，不联网。"""
from __future__ import annotations

import base64
import email
import errno
import socket
import sqlite3
import threading
import time
from email import policy

import pytest

from app import config, mailer
from app.mailer import Outcome


class Server:
    """记下连到哪里、核对的是谁的证书、收到了什么；refuse 里的收件人一律拒收。"""

    def __init__(self) -> None:
        self.dialled: list[tuple[str, int]] = []
        self.names: list[str] = []
        self.heard: list[str] = []
        self.mails: list[email.message.EmailMessage] = []
        self.refuse: list[str] = []
        self.no_ipv6 = False
        self.greeting = "220 ready"
        self.verdict = "250 taken"              # 收下全文之后的回话
        self.leaves = ""                        # DATA：收到这个命令就断开；body：收下全文之后断开
        self.patience: dict[str, float | None] = {}     # 每一步最多等对方几秒

    def connect(self, address, timeout, *args) -> socket.socket:
        self.dialled.append(address)
        self.patience["connect"] = timeout
        if self.no_ipv6 and address[0] == "smtp.example.org":
            raise OSError(errno.ENETUNREACH, "Network is unreachable")
        near, far = socket.socketpair()
        near.settimeout(5)
        self.near = near
        threading.Thread(target=self._talk, args=(far,), daemon=True).start()
        return near

    def wrap_socket(self, sock, server_hostname=None, **kwargs) -> socket.socket:
        self.names.append(server_hostname)
        return sock

    def _talk(self, sock: socket.socket) -> None:
        with sock, sock.makefile("rb") as lines:
            say = lambda text: sock.sendall(text.encode() + b"\r\n")  # noqa: E731
            say(self.greeting)
            for raw in lines:
                line = raw.decode().strip()
                self.heard.append(line)
                word = line.split()[0].upper()
                if word == "EHLO":
                    say("250-hello\r\n250-STARTTLS\r\n250 AUTH PLAIN")
                elif word == "AUTH":
                    known = base64.b64decode(line.split()[-1]).endswith(b"\0secret")
                    say("235 welcome" if known else "535 5.7.8 wrong password")
                elif word == "RCPT":
                    say("550 unknown" if any(name in line for name in self.refuse) else "250 ok")
                elif word == "DATA":
                    if self.leaves == word:
                        return
                    say("354 go on")
                    body = b""
                    while (line := lines.readline()) != b".\r\n":
                        if not line:
                            return                  # 没等到结尾的句点就断了，这封信不算
                        body += line
                    self.patience["body"] = self.near.gettimeout()
                    self.mails.append(email.message_from_bytes(body, policy=policy.default))
                    if self.leaves == "body":
                        return
                    say(self.verdict)
                else:
                    if word == "QUIT":
                        self.patience["QUIT"] = self.near.gettimeout()
                    say({"QUIT": "221 bye", "STARTTLS": "220 go on"}.get(word, "250 ok"))


@pytest.fixture
def smtp(monkeypatch: pytest.MonkeyPatch) -> Server:
    server = Server()
    monkeypatch.setattr(mailer.smtplib.socket, "create_connection", server.connect)
    monkeypatch.setattr(mailer.ssl, "create_default_context", lambda: server)
    monkeypatch.setattr(mailer, "_ipv4_for", lambda host: "192.0.2.7")
    for name, value in {
        "EMAIL_ENABLED": True, "SMTP_HOST": "smtp.example.org", "SMTP_USER": "login@example.org", "SMTP_PASSWORD": "secret",
        "MAIL_FROM": "BIS Digest <digest@example.org>", "MAIL_TO": ["Ann <ann@example.org>", "bob@example.org"],
    }.items():
        monkeypatch.setattr(config, name, value)
    return server


@pytest.mark.parametrize("no_ipv6", [False, True])
@pytest.mark.parametrize("port", [465, 587])
def test_a_digest_reaches_the_server(smtp, monkeypatch, port, no_ipv6) -> None:
    """换成 IPv4 地址去连时，证书仍然要按服务器的名字核对，按 IP 核对必然对不上。"""
    monkeypatch.setattr(config, "SMTP_PORT", port)
    smtp.no_ipv6 = no_ipv6
    assert mailer.send_empty_notice() == Outcome(True, "sent to 2 recipients")
    assert smtp.dialled == [("smtp.example.org", port)] + [("192.0.2.7", port)] * no_ipv6
    assert smtp.names == ["smtp.example.org"] and ("STARTTLS" in smtp.heard) is (port == 587), "465 从一开始就加密"
    envelope = [line.lower().split("<")[1].split(">")[0] for line in smtp.heard if line[:4].upper() in ("MAIL", "RCPT")]
    assert envelope == ["digest@example.org", "ann@example.org", "bob@example.org"]
    [mail] = smtp.mails
    assert mail["From"] == "BIS Digest <digest@example.org>" and mail["To"] == "Ann <ann@example.org>, bob@example.org"
    assert mail.get_body(("plain",)) and mail.get_body(("html",))
    assert smtp.patience == {"connect": 45, "body": 600, "QUIT": 10}, "查毒可能要几分钟，至少等十分钟；其他时候不能干等"


def test_the_server_refuses_one_or_all(smtp, monkeypatch, caplog) -> None:
    smtp.refuse = ["bob@"]
    partly = mailer.send_empty_notice()
    assert partly == Outcome(True, "sent to 1 recipient (1 refused)", ("bob@example.org",)) and partly.state == "partly_sent"
    assert len(smtp.mails) == 1
    smtp.refuse = ["@example.org"]
    assert mailer.send_empty_notice() == Outcome(False, "failed: SMTPRecipientsRefused") and len(smtp.mails) == 1
    monkeypatch.setattr(config, "SMTP_PASSWORD", "wrong")
    assert mailer.send_empty_notice() == Outcome(False, "failed: SMTPAuthenticationError 535")
    assert mailer.check_login()[1].startswith("Login failed: 535")
    assert "ann@" not in caplog.text and "bob@" not in caplog.text


def test_a_server_that_takes_the_mail_but_does_not_answer(smtp, caplog) -> None:
    """收下全文之后才断开的，多半已经送达。当成失败的话，每次重试都再寄一封：模拟里四周寄了 16 封同样的。"""
    smtp.leaves = "body"
    probably = mailer.send_digest([], lambda: None)
    assert probably == Outcome(True, "probably sent (the mail server did not confirm it)", confirmed=False)
    assert probably.state == "assumed_sent" and len(smtp.mails) == 1 and "did not confirm" in caplog.text


def test_a_mail_that_is_turned_down_after_its_text_was_not_sent(smtp) -> None:
    """看过正文才拒收（多半当成垃圾邮件）的，谁也没收到：论文要留到下一期。"""
    smtp.verdict = "554 5.7.1 looks like spam"
    turned_down = mailer.send_digest([], lambda: None)
    assert turned_down == Outcome(False, "failed: SMTPDataError 554") and len(smtp.mails) == 1


def test_a_delivery_is_registered_right_before_the_body_goes_out(smtp, monkeypatch) -> None:
    """登记之后被杀掉的，重启时按「可能已送达」处理。所以登记早了会丢论文，晚了会重发。"""
    seen: list[tuple[str, int]] = []
    register = lambda: seen.append((smtp.heard[-1].upper(), len(smtp.mails)))  # noqa: E731
    assert mailer.send_digest([], register)[0] and seen == [("DATA", 0)] and len(smtp.mails) == 1
    smtp.leaves = "DATA"
    assert mailer.send_digest([], register) == Outcome(False, "failed: SMTPServerDisconnected") and len(seen) == 1, "对方没让交正文"
    smtp.refuse = ["@example.org"]
    assert mailer.send_digest([], register) == Outcome(False, "failed: SMTPRecipientsRefused") and len(seen) == 1
    monkeypatch.setattr(config, "SMTP_PASSWORD", "wrong")
    assert mailer.send_digest([], register)[0] is False and len(seen) == 1, "没登录上"


def test_no_registration_no_body(smtp) -> None:
    """登记写不进库时信不能发出去，不然下次还会再发一封；也不必等对方道别。"""
    def register() -> None:
        raise sqlite3.OperationalError("database is locked")

    started = time.monotonic()
    assert mailer.send_digest([], register) == Outcome(False, "failed: OperationalError")
    assert smtp.mails == [] and time.monotonic() - started < 5


def test_a_server_that_is_not_ready_is_an_error(smtp, monkeypatch) -> None:
    smtp.greeting = "554 no service here"
    for port in (465, 587):
        monkeypatch.setattr(config, "SMTP_PORT", port)
        assert mailer.send_empty_notice() == Outcome(False, "failed: SMTPConnectError 554")
        assert "554" in mailer.check_login()[1]


def test_the_port_check_tells_a_blocked_port_from_no_network(monkeypatch) -> None:
    """登录失败时附上的诊断：25、465、587 连不上而 443 连得上，就是主机商封了发信端口。"""
    class Socket:
        def __init__(self, *_args): ...
        def settimeout(self, seconds): ...
        def close(self): ...

        def connect(self, address):
            host, port = address
            if port in (25, 587):
                raise socket.timeout("timed out")
            if port == 465:
                raise ConnectionRefusedError(61, "refused")

    monkeypatch.setattr(mailer, "_ipv4_for", lambda host: "192.0.2.1")
    monkeypatch.setattr(mailer.socket, "socket", Socket)
    found = mailer.probe_egress()
    answers = {key.split(" ")[0]: value for key, value in found.items()}
    assert answers["smtp.gmail.com:587"] == answers["smtp.gmail.com:25"] == "❌ timed out (probably blocked)"
    assert answers["smtp.gmail.com:465"].startswith("❌ ConnectionRefusedError") and answers["www.google.com:443"] == "✅ reachable"
    monkeypatch.setattr(mailer, "_ipv4_for", lambda host: None)
    assert set(mailer.probe_egress().values()) == {"DNS lookup failed"}


def test_the_address_for_ipv4_comes_from_dns(monkeypatch) -> None:
    asked: list[tuple] = []
    answer = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.7", 0))]
    monkeypatch.setattr(mailer.socket, "getaddrinfo", lambda *args: asked.append(args) or answer)
    assert mailer._ipv4_for("smtp.example.org") == "192.0.2.7" and asked[0][2] == socket.AF_INET

    def unknown(*_args):
        raise socket.gaierror(8, "not known")

    monkeypatch.setattr(mailer.socket, "getaddrinfo", unknown)
    assert mailer._ipv4_for("smtp.example.org") is None


def test_checking_the_login_sends_nothing(smtp) -> None:
    ok, says = mailer.check_login()
    assert ok and says.startswith("Login works") and any(line.startswith("AUTH") for line in smtp.heard)
    assert smtp.mails == [] and not any(line[:4].upper() in ("MAIL", "RCPT", "DATA") for line in smtp.heard)
