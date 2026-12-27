"""SMTP 发信。未配置凭据时整体降级为 no-op，不影响抓取与仪表盘。

关于 IPv6
---------
Railway 的容器解析 smtp.gmail.com 会拿到 AAAA 记录，但容器本身没有 IPv6
出口路由，于是 connect 直接抛 `[Errno 101] Network is unreachable`。
表现上很容易被误判成"密码错了"，实际上连 TCP 都没建起来。
因此这里在遇到 ENETUNREACH 时会强制解析 A 记录、按 IPv4 重连一次。
"""
from __future__ import annotations

import errno
import logging
import re
import smtplib
import socket
import ssl
from email.message import EmailMessage
from email.utils import formataddr, formatdate
from typing import Any, Callable, NamedTuple, Sequence

from . import config, render
from .i18n import _, _n

log = logging.getLogger(__name__)


# 引号里的用户名（"a b"@x.org）和 IP 域名（a@[192.0.2.5]）也是合法写法
_ADDRESS_RE = re.compile(
    r"""(?:"[^"@]*"|[^\s@<>,;:'"(){}\[\]\\]+)@(?:\[[^\]\s]*\]|[^\s@<>,;:'"(){}\[\]\\]+)"""
)


def mask_email(address: str) -> str:
    """alice@example.org -> a***e@example.org"""
    name, _at, domain = address.partition("@")
    if not domain:
        return "***"
    tail = name[-1:] if len(name) > 2 else ""
    return f"{name[:1]}***{tail}@{domain}"


def mask_addresses(text: str) -> str:
    """遮住一段文字里的所有邮箱。发信状态会显示在公开的 /runs 页面上，SMTP 报错里也常带着收件人。"""
    return _ADDRESS_RE.sub(lambda m: mask_email(m.group()), text or "")


class Outcome(NamedTuple):
    """一次发信的结果。ok 为假时什么都没有寄出去。"""

    ok: bool
    status: str                         # 给人看的说法，会显示在 /runs 上
    refused: tuple[str, ...] = ()       # 服务器不收的地址；其他人已经收到了
    confirmed: bool = True              # False：整封信都交出去了，只是没等到回话

    @property
    def state(self) -> str:
        """记进投递账本的状态。"""
        if not self.ok:
            return "failed"
        return "partly_sent" if self.refused else "sent" if self.confirmed else "assumed_sent"


def _sent(count: int) -> str:
    return _n("sent to {count} recipient", "sent to {count} recipients", count)


def public_status(text: str) -> str:
    """runs 表里的发信状态 -> 可以放上公开页面的说法。

    旧版本的记录里存着全部收件地址（sent -> a@x.org, b@y.org）和 SMTP 的原始回应
    （带着服务器名、IP 和登录信息），这里只留人数和错误类别。
    """
    if text.startswith("sent -> "):
        return _sent(text.count(",") + 1)          # 收件人存进去之前就是按逗号拆开的
    if failed := re.match(r"failed: \w+(?: \d{3})?(?=$|:)", text):
        return failed.group()
    return mask_addresses(text)


def _ipv4_for(host: str) -> str | None:
    try:
        infos = socket.getaddrinfo(host, None, socket.AF_INET, socket.SOCK_STREAM)
    except socket.gaierror:
        return None
    return infos[0][4][0] if infos else None


class _Session:
    """给 smtplib 的连接多管两件事：交出正文之前先登记，并记下整封信是不是已经交给服务器了。"""

    before_body: Callable[[], Any] | None = None
    handed_over = False

    def send(self, data: str | bytes) -> None:
        body = isinstance(data, bytes)                  # 命令都是 str，只有信的正文是 bytes
        if body and self.before_body:
            try:
                self.before_body()
            except BaseException:
                self.close()                            # type: ignore[attr-defined]  # 对方正等着正文，说再见也没用
                raise
        super().send(data)                              # type: ignore[misc]
        if body:
            self.handed_over = True


class _Smtp(_Session, smtplib.SMTP):
    pass


class _SmtpOverTls(_Session, smtplib.SMTP_SSL):
    pass


def _connect(force_ipv4: bool = False) -> smtplib.SMTP:
    """建立并完成 TLS + 登录的 SMTP 连接，调用方负责关闭。"""
    host = config.SMTP_HOST
    target = host
    if force_ipv4:
        address = _ipv4_for(host)
        if not address:
            raise OSError(errno.ENETUNREACH, _("{host} has no A record").format(host=host))
        target = address
        log.info(_("Reconnecting to SMTP over IPv4: %s -> %s"), host, address)

    context = ssl.create_default_context()
    direct_tls = config.SMTP_PORT == 465
    server = _SmtpOverTls(context=context, timeout=45) if direct_tls else _Smtp(timeout=45)
    # SNI 和证书校验都用 _host，直连 IP 时也要用服务器的名字。必须在连接之前设好：
    # 465 端口一连上就开始 TLS 握手
    server._host = host        # type: ignore[attr-defined]
    code, answer = server.connect(target, config.SMTP_PORT)
    if code != 220:
        server.close()
        raise smtplib.SMTPConnectError(code, answer)
    if not direct_tls:
        server.ehlo(host)
        server.starttls(context=context)
        server.ehlo(host)
    server.login(config.SMTP_USER, config.SMTP_PASSWORD)
    return server


def _connect_with_fallback() -> tuple[smtplib.SMTP, bool]:
    """先按默认方式连；遇到"网络不可达"再强制 IPv4 重试一次。"""
    try:
        return _connect(), False
    except OSError as exc:
        if getattr(exc, "errno", None) != errno.ENETUNREACH:
            raise
        log.warning(_("SMTP is unreachable, probably because IPv6 has no route; retrying over IPv4"))
        return _connect(force_ipv4=True), True


def _sender() -> tuple[str, str]:
    """MAIL_FROM -> (名字, 地址)。可以只写地址，写成「BIS Digest <monitor@example.org>」，也可以只写名字。

    标准库的 parseaddr 会把只写了名字的「BIS简报」当成地址，名字里有逗号时又什么都认不出来。
    """
    if match := re.fullmatch(r"(.*)<([^<>]*)>", config.MAIL_FROM):
        name, address = match[1].strip(' "'), match[2].strip()
    elif "@" in config.MAIL_FROM:
        name, address = "", config.MAIL_FROM
    else:
        name, address = config.MAIL_FROM, ""
    return name or config.SITE_TITLE, address or config.SMTP_USER


def _build(subject: str, text_body: str, html_body: str) -> EmailMessage:
    msg = EmailMessage()
    msg["Subject"] = f"{config.MAIL_SUBJECT_PREFIX} {subject}".strip()
    msg["From"] = formataddr(_sender())
    msg["To"] = ", ".join(config.MAIL_TO)
    msg["Date"] = formatdate(localtime=True)
    msg.set_content(text_body)
    msg.add_alternative(html_body, subtype="html")
    return msg


def _failed(exc: Exception) -> Outcome:
    """状态会存进 runs 表、显示在公开页面上，所以只写错误类别；完整的回应只进日志，也不带堆栈。"""
    code = getattr(exc, "smtp_code", None)
    log.error(_("Could not send the email: %s"), mask_addresses(f"{type(exc).__name__}: {exc}"))
    return Outcome(False, f"failed: {type(exc).__name__}" + (f" {code}" if isinstance(code, int) else ""))


def _build_and_send(build: Callable[[], EmailMessage], before_sending: Callable[[], Any] | None = None) -> Outcome:
    """邮件在生成这一步就会出错（发件人写错、标题前缀里有换行），后果和发不出去一样，见 _send。"""
    try:
        msg = build()
    except Exception as exc:
        return _failed(exc)
    return _send(msg, before_sending)


def _send(msg: EmailMessage, before_sending: Callable[[], Any] | None = None) -> Outcome:
    """before_sending 在服务器说可以交正文了、正文还没交出去的时候调用。

    调用方必须依据 ok 决定要不要把论文标记为已报告 ——
    把失败藏在字符串里，是"发信失败却标记成功、论文永久消失"的根源。
    任何异常都算没发出去：漏掉一种，投递记录就会停在 sending，下次启动会当成
    「可能已送达」把论文标记掉（密码里混进不换行空格时抛的就是 UnicodeEncodeError）。
    """
    server = None
    try:
        server, _used_ipv4 = _connect_with_fallback()
        try:
            server.before_body = before_sending       # type: ignore[attr-defined]
            # 服务器收下全文之后可能还要查毒，RFC 5321 要求至少等它十分钟
            _wait_at_most(server, 600)
            refused = server.send_message(msg) or {}        # 全部被拒才会抛异常
        finally:
            _wait_at_most(server, 10)
            try:
                server.quit()
            except Exception:
                pass
    except Exception as exc:
        if getattr(server, "handed_over", False) and not isinstance(exc, smtplib.SMTPResponseException):
            # 整封信都交出去了，只是没等到回话：多半已经送达。当成失败的话，每次重试都会再寄一封
            log.error(_("The mail server took the email but did not confirm it: %s"), mask_addresses(f"{type(exc).__name__}: {exc}"))
            return Outcome(True, _("probably sent (the mail server did not confirm it)"), confirmed=False)
        return _failed(exc)

    status = _sent(len(config.MAIL_TO) - len(refused))
    if refused:
        # 其他人已经收到，不能为这几位整封重发，所以仍算送达
        status += _n(" ({count} refused)", " ({count} refused)", len(refused))
        log.error(_("The mail server refused some recipients: %s"), mask_addresses(str(refused)))
    log.info(_("Email %s"), status)
    return Outcome(True, status, tuple(refused))


def _wait_at_most(server: smtplib.SMTP, seconds: int) -> None:
    if sock := getattr(server, "sock", None):
        sock.settimeout(seconds)


def build_digest(papers: Sequence[dict[str, Any]], *, checked: str = "") -> EmailMessage:
    """一封完整的简报邮件，只生成、不发送。"""
    return _build(
        render.digest_title(len(papers)),
        render.to_text(papers, checked=checked), render.to_html(papers, checked=checked),
    )


def send_digest(papers: Sequence[dict[str, Any]], before_sending: Callable[[], Any] | None = None) -> Outcome:
    if not config.EMAIL_ENABLED:
        return Outcome(False, _("skipped (SMTP not configured)"))
    return _build_and_send(lambda: build_digest(papers), before_sending)


def send_empty_notice() -> Outcome:
    if not config.EMAIL_ENABLED:
        return Outcome(False, _("skipped (SMTP not configured)"))
    return _build_and_send(lambda: build_digest([]))


def probe_egress() -> dict[str, str]:
    """探测容器能连出去哪些端口。

    诊断用：多数 PaaS（Railway 在内）会封禁出站 SMTP 端口来防垃圾邮件，
    表现为连接超时。这时无论密码对不对都发不出去，得换成走 443 的
    HTTP 邮件 API。把 443 也测一遍，用来区分"端口被封"和"整体没网"。
    """
    targets = [
        ("smtp.gmail.com", 587, "SMTP STARTTLS"),
        ("smtp.gmail.com", 465, "SMTP SSL"),
        ("smtp.gmail.com", 25, _("SMTP plain")),
        ("smtp.gmail.com", 2525, _("SMTP alternative port")),
        ("www.google.com", 443, _("HTTPS (control)")),
    ]
    results: dict[str, str] = {}
    for host, port, label in targets:
        key = f"{host}:{port}" + _(" ({note})").format(note=label)
        address = _ipv4_for(host)
        if not address:
            results[key] = _("DNS lookup failed")
            continue
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(8)
        try:
            sock.connect((address, port))
            results[key] = "✅ " + _("reachable")
        except socket.timeout:
            results[key] = "❌ " + _("timed out (probably blocked)")
        except OSError as exc:
            results[key] = f"❌ {exc.__class__.__name__}: {exc}"
        finally:
            sock.close()
    return results


def _not_set() -> str:
    """发信要用、却还空着的变量。收件人也算：登录没问题而没有收件人，简报一样发不出去。"""
    needed = {"SMTP_USER": config.SMTP_USER, "SMTP_PASSWORD": config.SMTP_PASSWORD, "MAIL_TO": config.MAIL_TO}
    names = [name for name, value in needed.items() if not value]
    return _("Not set: {names}").format(names=", ".join(names)) if names else ""


def odd_sender() -> str:
    """有些服务的登录名是 apikey 这样的词，不能当发件地址。"""
    return "" if "@" in _sender()[1] else _("MAIL_FROM needs an address, because SMTP_USER is not one")


def odd_recipient() -> str:
    """MAIL_TO 里第一个不像地址的收件人。服务器会拒收它，其他人照样收到，所以不说出来就没人知道。"""
    for entry in config.MAIL_TO:
        if not re.fullmatch(r"(?:.*<)?[^\s@<>\"]+@[^\s@<>\"]+>?", entry):
            return _("MAIL_TO takes one address after another, separated by commas. This is not one address: {entry}").format(entry=entry)
    return ""


def check_login() -> tuple[bool, str]:
    """只验证 SMTP 能否登录，**不发送任何邮件**。

    存在的理由：确认凭据是否可用，不该以打扰收件人为代价。
    这里连接、STARTTLS、AUTH 之后直接 QUIT，收件人不会收到任何东西。
    Gmail 最常见的失败是 535 —— 多半是把网页上分四组显示的应用专用密码
    连空格一起复制了，或者用了账号登录密码而非应用专用密码。
    """
    if missing := _not_set():
        return False, missing
    try:
        build_digest([])
    except Exception as exc:
        return False, _("The email cannot be put together, check MAIL_FROM and MAIL_TO: {error}").format(
            error=f"{type(exc).__name__}: {exc}")
    if odd := odd_sender() or odd_recipient():
        return False, odd

    used_ipv4 = False
    try:
        server, used_ipv4 = _connect_with_fallback()
        try:
            server.quit()
        except Exception:
            pass
    except smtplib.SMTPAuthenticationError as exc:
        message = _("Login failed: {code}").format(code=exc.smtp_code)
        if exc.smtp_code == 535:
            message += ". " + _(
                "Error 535 usually means that the account password was used instead of an app password, "
                "that the app password still contains spaces, or that it was revoked."
            )
        return False, message
    except Exception as exc:            # 密码里混进全角字符时，smtplib 抛的是 UnicodeEncodeError
        return False, _("Connection failed: {error}").format(error=f"{type(exc).__name__}: {exc}")

    message = (
        _("Login works over IPv4 only: {host}:{port}. No email was sent.") if used_ipv4
        else _("Login works: {host}:{port}. No email was sent.")
    )
    return True, message.format(host=config.SMTP_HOST, port=config.SMTP_PORT)


def send_test() -> Outcome:
    """/admin/test-email 用：验证 SMTP 配置是否可用。"""
    if missing := _not_set():
        return Outcome(False, missing)
    first = _("This is a test email from bis-wpapers-monitor.")
    second = _("Sent at {time}").format(time=render.stamp())
    return _build_and_send(lambda: _build(_("Test email"), f"{first}\n{second}\n", f"<p>{first}</p><p>{second}</p>"))
