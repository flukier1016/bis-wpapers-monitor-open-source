"""BIS 抖动时的抓取行为：重试、退避、列表中途变化。全部离线。"""
from __future__ import annotations

import gzip

import httpx
import pytest

from app import bis, config

from test_parser import _card, _listing


# ---------------------------------------------------------------- 间隔
def test_requests_keep_their_distance(monkeypatch) -> None:
    """对 BIS 的礼貌：两个请求至少隔 FETCH_DELAY_MS，重试的那次也一样。"""
    clock = [1000.0]
    sent: list[float] = []

    def handler(_request):
        sent.append(clock[0])
        clock[0] += 0.25                                # 每个请求自己花掉四分之一秒
        return httpx.Response(503 if len(sent) == 2 else 200)

    monkeypatch.setattr(config, "FETCH_DELAY_MS", 1000)
    monkeypatch.setattr(config, "FETCH_RETRIES", 1)
    monkeypatch.setattr(config, "FETCH_BACKOFF_SECONDS", 0)
    monkeypatch.setattr(bis.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(bis.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    with httpx.Client(transport=httpx.MockTransport(handler)) as session, bis.BisClient(session) as client:
        for name in "abc":
            client._get(f"https://www.bis.org/{name}")
    assert sent == [1000.0, 1001.0, 1002.0, 1003.0], "第一个不用等"


# ---------------------------------------------------------------- 重试
@pytest.fixture
def naps(monkeypatch) -> list[float]:
    """把退避的 sleep 换成记录，测试不真等。"""
    slept: list[float] = []
    monkeypatch.setattr(config, "FETCH_DELAY_MS", 0)
    monkeypatch.setattr(config, "FETCH_RETRIES", 3)
    monkeypatch.setattr(config, "FETCH_BACKOFF_SECONDS", 2)
    monkeypatch.setattr(config, "FETCH_MAX_WAIT_SECONDS", 60)
    monkeypatch.setattr(bis.time, "sleep", slept.append)
    return slept


def _scripted(*answers):
    """按顺序给出响应；异常就抛出。返回 (session, 已请求次数的列表)。"""
    calls: list[str] = []
    queue = list(answers)

    def handler(request):
        calls.append(str(request.url))
        answer = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(answer.status_code, headers=answer.headers, content=answer.content)

    return httpx.Client(transport=httpx.MockTransport(handler)), calls


def test_temporary_failures_are_retried_with_growing_waits(naps) -> None:
    session, calls = _scripted(httpx.Response(503), httpx.ReadTimeout("slow"), httpx.Response(200, text="ok"))
    with session, bis.BisClient(session) as client:
        assert client._get("https://www.bis.org/x").text == "ok"
    assert len(calls) == 3
    assert naps == [2, 4]


def test_permanent_errors_are_not_retried(naps) -> None:
    session, calls = _scripted(httpx.Response(404))
    with session, bis.BisClient(session) as client:
        with pytest.raises(httpx.HTTPStatusError):
            client._get("https://www.bis.org/x")
    assert len(calls) == 1 and naps == []


def test_retry_after_is_respected(naps) -> None:
    session, calls = _scripted(httpx.Response(429, headers={"Retry-After": "30"}), httpx.Response(200))
    with session, bis.BisClient(session) as client:
        client._get("https://www.bis.org/x")
    assert naps == [30], "对方要求等 30 秒，不能按自己的 2 秒去敲门"

    naps.clear()
    session, calls = _scripted(httpx.Response(429, headers={"Retry-After": "3600"}))
    with session, bis.BisClient(session) as client:
        with pytest.raises(httpx.HTTPStatusError):
            client._get("https://www.bis.org/x")
        for number in range(5):
            client.fetch_detail(f"/publ/work{number}", f"https://www.bis.org/publications/p{number}")
        assert "3600" in client.stopped
    assert len(calls) == 1 and naps == [], "要等一小时就整次停手，不能换一篇接着敲门"


def test_short_retry_after_does_not_stop_the_check(naps, monkeypatch) -> None:
    monkeypatch.setattr(config, "FETCH_BACKOFF_SECONDS", 100)
    session, calls = _scripted(httpx.Response(503, headers={"Retry-After": "60"}), httpx.Response(200))
    with session, bis.BisClient(session) as client:
        client._get("https://www.bis.org/x")
    assert naps == [60], "单次等待不超过上限"


def test_a_dead_site_is_not_hammered_for_every_paper(naps) -> None:
    """站点整个挂掉时，每篇都退避一轮会让一次检查拖上几小时。"""
    session, calls = _scripted(httpx.ConnectError("down"))
    with session, bis.BisClient(session) as client:
        for number in range(5):
            client.fetch_detail(f"/publ/work{number}", f"https://www.bis.org/publications/p{number}")
    assert len(calls) == 4 + 4 + 3, "头两篇各试 4 次，之后每篇 1 次"

    session, calls = _scripted(httpx.ConnectError("down"), httpx.ConnectError("down"),
                               httpx.ConnectError("down"), httpx.ConnectError("down"),
                               httpx.Response(200), httpx.Response(503), httpx.Response(200))
    with session, bis.BisClient(session) as client:
        with pytest.raises(httpx.ConnectError):
            client._get("https://www.bis.org/a")
        client._get("https://www.bis.org/b")
        client._get("https://www.bis.org/c")
    assert len(calls) == 7, "成功一次之后恢复正常重试"


def test_a_check_stops_when_its_time_is_used_up(naps, monkeypatch) -> None:
    """每页都慢吞吞地重试时，一次检查会拖上几个小时，代发方早就不等了。"""
    clock = [1000.0]
    monkeypatch.setattr(bis.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(bis.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))

    def slow(request):
        clock[0] += 30
        raise httpx.ReadTimeout("slow")

    session = httpx.Client(transport=httpx.MockTransport(slow))
    with session, bis.BisClient(session, budget=100) as client:
        with pytest.raises(httpx.TimeoutException):
            client._get("https://www.bis.org/a")
        assert not client.stopped, "第一个地址还在时限之内"
        for number in range(50):
            client.fetch_detail(f"/publ/work{number}", f"https://www.bis.org/publications/p{number}")
        assert client.stopped
    assert clock[0] - 1000 <= 100 + 30, "最多超出一个请求的时长"
    with pytest.raises(bis.OutOfTime):
        client.fetch_list()


class _Drip(httpx.SyncByteStream):
    """每收到一小块，钟走 step 秒。块数有限：上限若失灵，测试要报失败，而不是一直停在这里。"""

    def __init__(self, clock: list[float], step: float, size: int, pieces: int):
        self.clock, self.step, self.size, self.pieces = clock, step, size, pieces

    def __iter__(self):
        for _piece in range(self.pieces):
            self.clock[0] += self.step
            yield b"x" * self.size


@pytest.mark.parametrize("budget, most", [(0, bis.MAX_PAGE_SECONDS), (50, 50), (3600, bis.MAX_PAGE_SECONDS)])
def test_a_page_that_never_ends_does_not_hold_the_check(naps, monkeypatch, budget, most) -> None:
    """HTTP_TIMEOUT 只管两块数据之间隔多久。一直有数据来、又一直不完的话，检查以前会永远停在这一页。"""
    clock = [1000.0]
    monkeypatch.setattr(bis.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(config, "FETCH_RETRIES", 0)
    session = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, stream=_Drip(clock, 5, 10, 1000))))
    with session, bis.BisClient(session, budget=budget) as client:
        with pytest.raises(httpx.ReadTimeout, match="did not arrive in time"):
            client._get("https://www.bis.org/a")
    assert clock[0] - 1000 <= most + 5


def test_a_huge_page_is_not_read_to_the_end(naps, monkeypatch) -> None:
    calls: list[str] = []
    huge = _Drip([0.0], 0, 1_000_000, 40)
    session = httpx.Client(transport=httpx.MockTransport(lambda request: calls.append("x") or httpx.Response(200, stream=huge)))
    with session, bis.BisClient(session) as client, pytest.raises(httpx.RequestError, match="larger than 20 MB"):
        client._get("https://www.bis.org/a")
    assert calls == ["x"], "再要一遍也还是这么大"


@pytest.mark.parametrize("kind, charset", [("text/html; charset=utf-8", "utf-8"), ("text/html; charset=iso-8859-1", "latin-1"), ("text/html", "utf-8")])
def test_a_compressed_page_is_read_as_text(naps, kind, charset) -> None:
    body = gzip.compress("Hördahl à Bâle".encode(charset))
    headers = {"content-type": kind, "content-encoding": "gzip"}
    session = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, headers=headers, content=body)))
    with session, bis.BisClient(session) as client:
        answer = client._get("https://www.bis.org/a")
    assert answer.text == "Hördahl à Bâle" and str(answer.url) == "https://www.bis.org/a"


def test_a_repeated_card_means_the_listing_moved(naps, caplog) -> None:
    """同一篇出现在两页时总数照样对得上，被挤掉的那篇却悄悄漏了。"""
    first = httpx.Response(200, text=_listing(_card("3", href="/publications/c"), _card("2", href="/publications/b"), total=3, last_page=1))
    shifted = httpx.Response(200, text=_listing(_card("2", href="/publications/b"), total=3, last_page=1))
    right = httpx.Response(200, text=_listing(_card("1", href="/publications/a"), total=3, last_page=1))
    session, calls = _scripted(first, shifted, first, right)
    with session, bis.BisClient(session) as client:
        assert [s.series for s in client.fetch_list()] == ["3", "2", "1"]
    assert len(calls) == 4

    session, calls = _scripted(first, shifted, first, shifted)
    with session, bis.BisClient(session) as client, caplog.at_level("WARNING"):
        assert [s.series for s in client.fetch_list()] == ["3", "2"], "重走还是这样就照用，好过整期不发"
    assert "still repeats 1 entries" in caplog.text


def test_a_redirect_to_an_unnumbered_page_is_not_trusted(naps) -> None:
    """列表给的地址被跳到别处、那一页又没写刊号：不能把别的出版物的摘要记到这篇名下。"""
    other = '<div class="text__component"><h4>Focus</h4><p>Household spending fell after the credit shock.</p></div>'

    def handler(request):
        if request.url.path == "/publications/old-name":
            return httpx.Response(301, headers={"Location": "/publications/annual-report"})
        return httpx.Response(200, text=other)

    session = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    with session, bis.BisClient(session) as client:
        moved = client.fetch_detail("/publ/work1400", "https://www.bis.org/publications/old-name")
        direct = client.fetch_detail("/publ/work1400", "https://www.bis.org/publications/annual-report")
    assert not moved.has_summary
    assert direct.has_summary, "没有跳转时，以列表卡片上的刊号为准"


@pytest.mark.parametrize("link", [
    "", '<a href="/publications/working-paper-1400-costs.pdf">PDF</a>', '<a href="/publications/working-paper-999-costs.pdf">PDF</a>'])
def test_a_page_without_any_sign_of_the_paper_is_not_its_abstract(naps, link) -> None:
    """状态码是 200 的报错页面也是一大段文字。存成摘要的话，这篇就再也不会去补真正的摘要了。"""
    text = ('<div class="publication-sidebar__tags">BIS Working Paper 1400</div>'
            '<div class="text__component"><p>' + "We are experiencing technical difficulties. " * 5 + f"</p></div>{link}")
    session = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, text=text)))
    with session, bis.BisClient(session) as client:
        assert not client.fetch_detail("/publ/work1400", "https://www.bis.org/publications/costs").has_summary


@pytest.mark.parametrize("heading, accepted", [("Focus", True), ("Contribution", True), ("Findings", True), ("Abstract", False)])
def test_one_section_of_a_paper_is_enough_of_a_sign(naps, heading, accepted) -> None:
    text = f'<div class="text__component"><h4>{heading}</h4><p>' + "What this paper says. " * 5 + "</p></div>"
    session = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, text=text)))
    with session, bis.BisClient(session) as client:
        assert (client.fetch_detail("/publ/work1400", "https://www.bis.org/publications/costs") != bis.PaperDetail()) is accepted


@pytest.mark.parametrize("body", [
    "<p>The Bank for International Settlements website is undergoing scheduled maintenance. Please try again later.</p>",
    "<h4>Abstract</h4><p>Access denied. You do not have permission to view this page.</p>",
    "<h4>Abstract</h4><p>Please verify that you are a human before continuing.</p>",
    "<h4>Abstract</h4><p>Please prove you are a human before viewing this publication.</p>",
    "<h4>Abstract</h4><p>Please confirm you are a human before viewing this publication.</p>",
    "<h4>Abstract</h4><p>Please confirm that you are not a robot before viewing this publication.</p>",
    "<h4>Abstract</h4><p>Please complete the CAPTCHA to continue to the paper page.</p>",
    "<h4>Abstract</h4><p>Click the box to confirm that I am human and continue to the publication.</p>",
    "<h4>Abstract</h4><p>Human verification required. Complete the challenge below to access this page.</p>",
    "<h4>Abstract</h4><p>Please complete the security check to access this page.</p>",
    "<h4>Abstract</h4><p>Attention Required. Please complete the security check to access this page.</p>",
    "<h4>Abstract</h4><p>Pardon Our Interruption. Please stand by while we verify the request.</p>",
    "<h4>Abstract</h4><p>Please prove you are not a bot before viewing this publication.</p>",
    "<h4>Abstract</h4><p>Press and hold the button to confirm you are a person.</p>",
    "<h4>Abstract</h4><p>We need to verify you are a person before you can proceed.</p>",
    "<h4>Abstract</h4><p>Enable JavaScript and cookies to continue.</p>",
    "<h4>Abstract</h4><p>Please enable JavaScript and cookies to continue.</p>",
    "<h4>Abstract</h4><p>JavaScript is required to view this page.</p>",
    "<h4>Abstract</h4><p>Turn on cookies to continue to the publication.</p>",
    "<h4>Abstract</h4><p>Complete the security check to continue.</p>",
    "<h4>Abstract</h4><p>Bot check required. Solve the puzzle below to access this page.</p>",
    "<h4>Abstract</h4><p>Cookies must be enabled to continue.</p>",
    "<h4>Abstract</h4><p>JavaScript must be switched on.</p>",
    "<h4>Abstract</h4><p>Allow cookies to view this page.</p>",
    "<h4>Abstract</h4><p>This website needs cookies.</p>",
    "<h4>Abstract</h4><p>Cookies have to be accepted to open this page.</p>",
    "<h4>Abstract</h4><p>Activate JavaScript to view this page.</p>",
    "<h4>Abstract</h4><p>Cookies need to be switched on.</p>",
    "<h4>Abstract</h4><p>Enable JS to continue.</p>",
    "<h4>Abstract</h4><p>Turn cookies on.</p>",
    "<h4>Abstract</h4><p>JavaScript is switched off.</p>",
    "<h4>Abstract</h4><p>To continue, enable JavaScript.</p>",
    "<h4>Abstract</h4><p>To view this page, allow cookies.</p>",
    "<h4>Abstract</h4><p>JavaScript is not enabled.</p>",
    "<h4>Abstract</h4><p>Please allow the use of cookies.</p>",
    "<h4>Abstract</h4><p>Make sure cookies are enabled.</p>",
    "<h4>Abstract</h4><p>This page will not work without cookies.</p>",
    "<h4>Abstract</h4><p>Cookies should be enabled.</p>",
    "<h4>Abstract</h4><p>JavaScript is necessary to view this page.</p>",
    "<h4>Abstract</h4><p>Cookies must be permitted.</p>",
    "<h4>Abstract</h4><p>To access this page, turn on cookies.</p>",
    "<h4>Abstract</h4><p>Please permit the use of JavaScript.</p>",
    "<h4>Abstract</h4><p>Cookies should be allowed.</p>",
    "<h4>Abstract</h4><p>Without cookies this page will not work.</p>",
    "<h4>Abstract</h4><p>This page cannot be displayed without cookies.</p>",
    "<h4>Abstract</h4><p>Kindly enable JavaScript.</p>",
    "<h4>Abstract</h4><p>Please enable your JavaScript.</p>",
    "<h4>Abstract</h4><p>Allow third-party cookies.</p>",
    "<h4>Abstract</h4><p>Click here to enable JavaScript.</p>",
    "<h4>Abstract</h4><p>To continue enable JavaScript.</p>",
    "<h4>Abstract</h4><p>Kindly allow cookies.</p>",
    "<h4>Abstract</h4><p>We ask you to enable JavaScript.</p>",
    "<h4>Abstract</h4><p>Kindly enable cookies to continue.</p>",
    "<h4>Abstract</h4><p>Kindly allow JavaScript to continue.</p>",
    "<h4>Abstract</h4><p>Please kindly enable cookies.</p>",
    "<h4>Abstract</h4><p>Kindly turn on cookies.</p>",
    "<h4>Abstract</h4><p>Please switch on your JavaScript.</p>",
    "<h4>Abstract</h4><p>Enable your cookies to continue.</p>",
    "<h4>Abstract</h4><p>Please allow all cookies.</p>",
    "<h4>Abstract</h4><p>Accept all cookies.</p>",
    "<h4>Abstract</h4><p>Enable all cookies.</p>",
    "<h4>Abstract</h4><p>Kindly accept all cookies.</p>",
    "<h4>Abstract</h4><p>Click below to enable cookies.</p>",
    "<h4>Abstract</h4><p>We ask that you enable JavaScript.</p>",
    "<h4>Abstract</h4><p>We need you to enable cookies.</p>",
    "<h4>Abstract</h4><p>You are asked to enable cookies.</p>",
    "<h4>Abstract</h4><p>This page requires you to enable JavaScript.</p>",
    "<h4>Abstract</h4><p>Continue after you enable JavaScript.</p>",
    "<h4>Abstract</h4><p>Simply enable JavaScript.</p>",
    "<h4>Abstract</h4><p>Just enable cookies.</p>",
    "<h4>Abstract</h4><p>Please do enable JavaScript.</p>",
    "<h4>Abstract</h4><p>Allow all cookies.</p>",
    "<h4>Abstract</h4><p>Tap to enable JavaScript.</p>",
    "<h4>Abstract</h4><p>Go to settings and enable JavaScript.</p>",
    "<h4>Abstract</h4><p>Now enable cookies.</p>",
    "<h4>Abstract</h4><p>Turn on all cookies.</p>",
    "<h4>Abstract</h4><p>Before continuing, enable JavaScript.</p>",
    "<h4>Abstract</h4><p>In order to continue, enable cookies.</p>",
    "<h4>Abstract</h4><p>Enable all of the site's necessary cookies.</p>",
    "<h4>Abstract</h4><p>Turn JavaScript back on.</p>",
    "<h4>Abstract</h4><p>Switch cookies back on.</p>",
    "<h4>Abstract</h4><p>Visitors must enable JavaScript.</p>",
    "<h4>Abstract</h4><p>Users must enable JavaScript.</p>",
    "<h4>Abstract</h4><p>JavaScript needs enabling.</p>",
    "<h4>Abstract</h4><p>Authorize cookies to continue.</p>",
    "<h4>Abstract</h4><p>Select Accept all cookies.</p>",
    "<h4>Abstract</h4><p>OK, enable JavaScript.</p>",
    "<h4>Abstract</h4><p>Before viewing, enable JavaScript.</p>",
    "<h4>Abstract</h4><p>Continue after enabling JavaScript.</p>",
    "<h4>Abstract</h4><p>Allow your web browser to store cookies.</p>",
    "<h4>Abstract</h4><p>This publication requires JavaScript.</p>",
    "<h4>Abstract</h4><p>Browser JavaScript is off.</p>",
    "<h4>Abstract</h4><p>Cookies are blocked.</p>",
    "<h4>Abstract</h4><p>Unblock cookies to continue.</p>",
    "<h4>Abstract</h4><p>Please consent to cookies.</p>",
    "<h4>Abstract</h4><p>Manage cookie preferences.</p>",
    "<h4>Abstract</h4><p>Manage preferences.</p>",
    "<h4>Abstract</h4><p>Necessary cookies only.</p>",
    "<h4>Abstract</h4><p>This website uses cookies.</p>",
    "<h4>Abstract</h4><p>Cookie consent required.</p>",
    "<h4>Abstract</h4><p>Update cookie settings.</p>",
    "<h4>Abstract</h4><p>Agree to the use of cookies.</p>",
    "<h4>Abstract</h4><p>Opt in to cookies.</p>",
    "<h4>Abstract</h4><p>By continuing you agree to cookies.</p>",
    "<h4>Abstract</h4><p>We use cookies.</p>",
    "<h4>Abstract</h4><p>Cookies are used on this site.</p>",
    "<h4>Abstract</h4><p>JavaScript must be on.</p>",
    "<h4>Abstract</h4><p>Cookies must be on.</p>",
    "<h4>Abstract</h4><p>Your browser does not support JavaScript.</p>",
    "<h4>Abstract</h4><p>This browser cannot run JavaScript.</p>",
    "<h4>Abstract</h4><p>JavaScript is unavailable.</p>",
    "<h4>Abstract</h4><p>Cookies are not supported.</p>",
    "<h4>Abstract</h4><p>Decline cookies.</p>",
    "<h4>Abstract</h4><p>Deny cookies to continue.</p>",
    "<h4>Abstract</h4><p>Refuse cookies.</p>",
    "<h4>Abstract</h4><p>Manage privacy preferences.</p>",
    "<h4>Abstract</h4><p>Save preferences.</p>",
    "<h4>Abstract</h4><p>Enable scripts to continue.</p>",
    "<h4>Abstract</h4><p>Please enable scripts.</p>",
    "<h4>Abstract</h4><p>Browser scripting is disabled.</p>",
    "<h4>Abstract</h4><p>Turn scripting on.</p>",
    "<h4>Abstract</h4><p>Accept cookies to see advertising.</p>",
    "<h4>Abstract</h4><p>Please allow cookies for advertising.</p>",
    "<h4>Abstract</h4><p>Enable JavaScript. Demand cannot be shown otherwise.</p>",
    "<h4>Abstract</h4><p>Cookies required to view prices.</p>",
    "<h4>Abstract</h4><p>Reject non-essential cookies.</p>",
    "<h4>Abstract</h4><p>We value your privacy.</p>",
    "<h4>Abstract</h4><p>Cookie notice.</p>",
    "<h4>Abstract</h4><p>Your privacy choices.</p>",
    "<h4>Abstract</h4><p>Strictly necessary.</p>",
    "<h4>Abstract</h4><p>Only essential cookies.</p>",
    "<h4>Abstract</h4><p>We and our partners use cookies.</p>",
    "<h4>Abstract</h4><p>JavaScript must be active.</p>",
    "<h4>Abstract</h4><p>Cookies unavailable.</p>",
    "<h4>Abstract</h4><p>Allow local storage.</p>",
    "<h4>Abstract</h4><p>Turn on site data.</p>",
    "<h4>Abstract</h4><p>No JavaScript.</p>",
    "<h4>Abstract</h4><p>Cookie banner.</p>",
    "<h4>Abstract</h4><p>Reject all cookies.</p>",
    "<h4>Abstract</h4><p>Must have JavaScript.</p>",
    "<h4>Abstract</h4><p>Please whitelist cookies.</p>",
    "<h4>Abstract</h4><p>Cookies must be active.</p>",
    "<h4>Abstract</h4><p>JavaScript is unsupported.</p>",
    "<h4>Abstract</h4><p>Cookies help this site work.</p>",
    "<h4>Abstract</h4><p>Privacy settings for cookies.</p>",
    "<h4>Abstract</h4><p>Continue without accepting.</p>",
    "<h4>Abstract</h4><p>Browser cookies unavailable.</p>",
    "<h4>Abstract</h4><p>JavaScript unavailable.</p>",
    "<h4>Abstract</h4><p>Must have cookies.</p>",
    "<h4>Abstract</h4><p>Confirm cookie choices.</p>",
    "<h4>Abstract</h4><p>Save cookie choices.</p>",
    "<h4>Abstract</h4><p>Cookie choices.</p>",
    "<h4>Abstract</h4><p>Our study of demand uses cookies. Enable JavaScript.</p>",
    "<h4>Abstract</h4><p>Firms in this sample. Accept cookies to continue.</p>",
    "<h4>Abstract</h4><p>Banks require a secure session. Allow cookies.</p>",
    "<h4>Abstract</h4><p>This payment page uses cookies. Enable them to continue.</p>",
    "<h4>Abstract</h4><p>Changes in demand require cookies. Turn JavaScript on.</p>",
    "<h4>Abstract</h4><p>Cookies remain blocked. Enable them to continue.</p>",
    "<h4>Abstract</h4><p>Customers must enable JavaScript.</p>",
    "<h4>Abstract</h4><p>Households browsing this site must accept cookies.</p>",
    "<h4>Abstract</h4><p>I understand. Continue.</p>",
    "<h4>Abstract</h4><p>Got it. Decline all.</p>",
    "<h4>Abstract</h4><p>Close this banner and continue.</p>",
    "<h4>Abstract</h4><p>Your browser is outdated.</p>",
    "<h4>Abstract</h4><p>Unsupported browser.</p>",
    "<h4>Abstract</h4><p>This browser is not supported.</p>",
    "<h4>Abstract</h4><p>Browser check required.</p>",
    "<h4>Abstract</h4><p>By continuing you agree.</p>",
    "<h4>Abstract</h4><p>I consent.</p>",
    "<h4>Abstract</h4><p>Necessary only.</p>",
    "<h4>Abstract</h4><p>Only necessary.</p>",
    "<h4>Abstract</h4><p>Essential only.</p>",
    "<h4>Abstract</h4><p>Got it.</p>",
    "<h4>Abstract</h4><p>I understand and continue.</p>",
    "<h4>Abstract</h4><p>Continue to the site.</p>",
    "<h4>Abstract</h4><p>One more step.</p>",
    "<h4>Abstract</h4><p>Checking if the site connection is secure.</p>",
    "<h4>Abstract</h4><p>Browser verification in progress.</p>",
    "<h4>Abstract</h4><p>Please wait while we verify your session.</p>",
    "<h4>Abstract</h4><p>We use tracking technologies.</p>",
    "<h4>Abstract</h4><p>This site uses tracking technologies.</p>",
    "<h4>Abstract</h4><p>Before proceeding, enable JavaScript.</p>",
    "<h4>Abstract</h4><p>Before reloading, enable cookies.</p>",
    "<h4>Abstract</h4><p>Reload the page after cookies are accepted.</p>",
    "<h4>Abstract</h4><p>Users are asked to enable JavaScript.</p>",
    "<h4>Abstract</h4><p>The page asks visitors to enable cookies.</p>",
    "<h4>Abstract</h4><p>JavaScript enablement required.</p>",
    "<h4>Abstract</h4><p>Once JavaScript is on, the page will load.</p>",
    "<h4>Abstract</h4><p>Your session has expired.</p>",
    "<h4>Abstract</h4><p>We are verifying your session.</p>",
    "<h4>Abstract</h4><p>Session check in progress.</p>",
    "<h4>Abstract</h4><p>Browser compatibility check.</p>",
    "<h4>Abstract</h4><p>This website stores cookies.</p>",
    "<h4>Abstract</h4><p>Our site uses cookies.</p>",
    "<h4>Abstract</h4><p>Cookies are stored on your device.</p>",
    "<h4>Abstract</h4><p>Customize cookies.</p>",
    "<h4>Abstract</h4><p>Cookie policy applies.</p>",
    "<h4>Abstract</h4><p>Continuing constitutes consent.</p>",
    "<h4>Abstract</h4><p>Only functional cookies.</p>",
    "<h4>Abstract</h4><p>Press and hold to confirm.</p>",
    "<h4>Abstract</h4><p>Hold the button while we check the session.</p>",
    "<h4>Abstract</h4><p>We use functional cookies.</p>",
    "<h4>Abstract</h4><p>Hang tight.</p>",
    "<h4>Abstract</h4><p>Almost there.</p>",
    "<h4>Abstract</h4><p>Redirecting you to the paper.</p>",
    "<h4>Abstract</h4><p>Loading the publication.</p>",
    "<h4>Abstract</h4><p>Please stand by.</p>",
    "<h4>Abstract</h4><p>Working.</p>",
    "<h4>Abstract</h4><p>Stay with us.</p>",
    "<h4>Abstract</h4><p>Just a second.</p>",
    "<h4>Abstract</h4><p>Hold on.</p>",
    "<h4>Abstract</h4><p>Preparing the page.</p>",
    "<h4>Abstract</h4><p>Browser integrity check.</p>",
    "<h4>Abstract</h4><p>Validating the browser.</p>",
    "<h4>Abstract</h4><p>Client check in progress.</p>",
    "<h4>Abstract</h4><p>Device check required.</p>",
    "<h4>Abstract</h4><p>Inspecting the client.</p>",
    "<h4>Abstract</h4><p>Confirming the browser.</p>",
    "<h4>Abstract</h4><p>Browser environment check.</p>",
    "<h4>Abstract</h4><p>Checking your session.</p>",
    "<h4>Abstract</h4><p>Validating your session.</p>",
    "<h4>Abstract</h4><p>Verifying your session.</p>",
    "<h4>Abstract</h4><p>Session check.</p>",
    "<h4>Abstract</h4><p>Session validation required.</p>",
    "<h4>Abstract</h4><p>Your session is being checked.</p>",
    "<h4>Abstract</h4><p>Hold on while we check the session.</p>",
    "<h4>Abstract</h4><p>Session expired. Sign in again.</p>",
    "<h4>Abstract</h4><p>Validate this session.</p>",
    "<h4>Abstract</h4><p>Verifying the request.</p>",
    "<h4>Abstract</h4><p>Request is being verified.</p>",
    "<h4>Abstract</h4><p>Security verification.</p>",
    "<h4>Abstract</h4><p>Functional only.</p>",
    "<h4>Abstract</h4><p>Performance cookies.</p>",
    "<h4>Abstract</h4><p>Preference center.</p>",
    "<h4>Abstract</h4><p>Cookie consent manager.</p>",
    "<h4>Abstract</h4><p>I agree to the use of cookies.</p>",
    "<h4>Abstract</h4><p>I accept cookies.</p>",
    "<h4>Abstract</h4><p>Yes, I agree.</p>",
    "<h4>Abstract</h4><p>No thanks.</p>",
    "<h4>Abstract</h4><p>Not now.</p>",
    "<h4>Abstract</h4><p>Remind me later.</p>",
    "<h4>Abstract</h4><p>Adjust settings.</p>",
    "<h4>Abstract</h4><p>Our website uses cookies.</p>",
    "<h4>Abstract</h4><p>This portal uses cookies.</p>",
    "<h4>Abstract</h4><p>This website relies on cookies.</p>",
    "<h4>Abstract</h4><p>Cookies are enabled for this visit.</p>",
    "<h4>Abstract</h4><p>Learn more about cookies.</p>",
    "<h4>Abstract</h4><p>Do not sell my personal information.</p>",
    "<h4>Abstract</h4><p>Retailers report higher consent. Checking your session.</p>",
    "<h4>Abstract</h4><p>Banks record consent. Validating your session.</p>",
    "<h4>Abstract</h4><p>Merchants see repeat purchases. Browser integrity check.</p>",
    "<h4>Abstract</h4><p>Households accept cookies after a law. Hang tight.</p>",
    "<h4>Abstract</h4><p>A survey finds JavaScript use. Please stand by.</p>",
    "<h4>Abstract</h4><p>Exporters file online. Session check.</p>",
    "<h4>Abstract</h4><p>Give us a moment.</p>",
    "<h4>Abstract</h4><p>Sit tight.</p>",
    "<h4>Abstract</h4><p>Your session timed out.</p>",
    "<h4>Abstract</h4><p>This service uses cookies.</p>",
    "<h4>Abstract</h4><p>Cookie options.</p>",
    "<h4>Abstract</h4><p>Merchants record consent. Give us a moment.</p>",
    "<h4>Abstract</h4><p>Hang on.</p>",
    "<h4>Abstract</h4><p>Session timed out.</p>",
    "<h4>Abstract</h4><p>Browser fingerprint check.</p>",
    "<h4>Abstract</h4><p>We use essential and analytics cookies.</p>",
    "<h4>Abstract</h4><p>Authentication required.</p>",
    "<h4>Abstract</h4><p>A bank website requires cookies before login. Hang on.</p>",
    "<h4>Abstract</h4><p>Almost ready.</p>",
    "<h4>Abstract</h4><p>Login required.</p>",
    "<h4>Abstract</h4><p>Compatibility check in progress.</p>",
    "<h4>Abstract</h4><p>This website requires cookies.</p>",
    "<h4>Abstract</h4><p>The website uses cookies.</p>",
    "<h4>Abstract</h4><p>Please stand by while banks record demand.</p>",
    "<h4>Abstract</h4><p>Login required. Banks record consent.</p>",
    "<h4>Abstract</h4><p>One second.</p>",
    "<h4>Abstract</h4><p>Please log in.</p>",
    "<h4>Abstract</h4><p>Merchants sell more after consent. One second.</p>",
    "<h4>Abstract</h4><p>Almost ready. A bank website requires cookies before login.</p>",
    "<h4>Abstract</h4><p>Keep this page open.</p>",
    "<h4>Abstract</h4><p>Please login.</p>",
    "<h4>Abstract</h4><p>Login to continue.</p>",
    "<h4>Abstract</h4><p>Are you human?</p>",
    "<h4>Abstract</h4><p>Don't go anywhere.</p>",
    "<h4>Abstract</h4><p>Please log-in.</p>",
    "<h4>Abstract</h4><p>MFA required.</p>",
    "<h4>Abstract</h4><p>Cookies are in use.</p>",
    "<h4>Abstract</h4><p>Advertisers use cookies.</p>",
    "<h4>Abstract</h4><p>Cookies are used to personalize content.</p>",
    "<h4>Abstract</h4><p>Banks record demand while we scan your browser.</p>",
    "<h4>Abstract</h4><p>Don't go anywhere. Banks record consent.</p>",
    "<h4>Abstract</h4><p>Stick around.</p>",
    "<h4>Abstract</h4><p>Won't leave.</p>",
    "<h4>Abstract</h4><p>Just a sec.</p>",
    "<h4>Abstract</h4><p>Please complete MFA.</p>",
    "<h4>Abstract</h4><p>Visitors must login.</p>",
    "<h4>Abstract</h4><p>Publishers use cookies.</p>",
    "<h4>Abstract</h4><p>This website requires cookies when you continue.</p>",
    "<h4>Abstract</h4><p>Wait times at branches fell after the reform. Stick around.</p>",
    "<h4>Abstract</h4><p>Banks record demand while visitors must login.</p>",
    "<h4>Abstract</h4><p>Do not switch tabs.</p>",
    "<h4>Abstract</h4><p>OTP required.</p>",
    "<h4>Abstract</h4><p>Are you real?</p>",
    "<h4>Abstract</h4><p>Your consent is required.</p>",
    "<h4>Abstract</h4><p>Your paper is being fetched.</p>",
    "<h4>Abstract</h4><p>Banks record demand while the page loads.</p>",
    "<h4>Abstract</h4><p>Platforms track visits. Are you real?</p>",
    "<h4>Abstract</h4><p>A code was sent to the registered phone.</p>",
    "<h4>Abstract</h4><p>Scan the QR code to continue.</p>",
    "<h4>Abstract</h4><p>Tracking is enabled for this visit and later visits.</p>",
    "<h4>Abstract</h4><p>Content becomes available after verification finishes.</p>",
    "<h4>Abstract</h4><p>Banks record demand until a code was sent to the registered phone.</p>",
    "<h4>Abstract</h4><p>Issuance rose after the announcement while tracking is enabled for this visit.</p>",
    "<h4>Abstract</h4><p>The content is almost ready.</p>",
    "<h4>Abstract</h4><p>Access will be granted shortly.</p>",
    "<h4>Abstract</h4><p>Secure connection established for this visit.</p>",
    "<h4>Abstract</h4><p>Your download will start soon.</p>",
    "<h4>Abstract</h4><p>Identity must be confirmed.</p>",
    "<h4>Abstract</h4><p>Session must be renewed.</p>",
    "<h4>Abstract</h4><p>You have been signed out.</p>",
    "<h4>Abstract</h4><p>Cookie consent is required.</p>",
    "<h4>Abstract</h4><p>Cookies help remember your visit.</p>",
    "<h4>Abstract</h4><p>Tracking is enabled on this site.</p>",
    "<h4>Abstract</h4><p>Households record consent until a code was sent.</p>",
    "<h4>Abstract</h4><p>Passcode dispatched to the handset.</p>",
    "<h4>Abstract</h4><p>We are confirming the handset.</p>",
    "<h4>Abstract</h4><p>Your handset will receive a code.</p>",
    "<h4>Abstract</h4><p>The manuscript will unlock after the challenge.</p>",
    "<h4>Abstract</h4><p>The paper unlocks after the challenge.</p>",
    "<h4>Abstract</h4><p>Gated content appears after the check.</p>",
    "<h4>Abstract</h4><p>The challenge must be solved first.</p>",
    "<h4>Abstract</h4><p>Access remains locked for this browser.</p>",
    "<h4>Abstract</h4><p>The session will refresh momentarily.</p>",
    "<h4>Abstract</h4><p>Cookies remember the previous visit.</p>",
    "<h4>Abstract</h4><p>Households record consent while the paper unlocks after the challenge.</p>",
    "<h4>Abstract</h4><p>Cookie bans changed demand until gated content appears after the check.</p>",
    "<h4>Abstract</h4><p>The document will be available momentarily.</p>",
    "<h4>Abstract</h4><p>A one time pin was issued.</p>",
    "<h4>Abstract</h4><p>Cookies are active on this domain.</p>",
    "<h4>Abstract</h4><p>Headless browser detected.</p>",
    "<h4>Abstract</h4><p>Tick the checkbox to proceed.</p>",
    "<h4>Abstract</h4><p>Banks record demand while the document will be available momentarily.</p>",
    "<h4>Abstract</h4><p>Households save more until consent remains outstanding.</p>",
    "<h4>Abstract</h4><p>The listing will appear after a short pause.</p>",
    "<h4>Abstract</h4><p>We are gathering the requested record.</p>",
    "<h4>Abstract</h4><p>The display will refresh itself.</p>",
    "<h4>Abstract</h4><p>A sign-in code is waiting in the inbox.</p>",
    "<h4>Abstract</h4><p>Membership must be restored before reading.</p>",
    "<h4>Abstract</h4><p>The account prompt is still open.</p>",
    "<h4>Abstract</h4><p>This domain writes a preference token.</p>",
    "<h4>Abstract</h4><p>Browsing history is saved for the next visit.</p>",
    "<h4>Abstract</h4><p>The consent sheet is still unanswered.</p>",
    "<h4>Abstract</h4><p>Cookie choices have not been recorded.</p>",
    "<h4>Abstract</h4><p>The shield paused this browser.</p>",
    "<h4>Abstract</h4><p>If you wait, the listing opens.</p>",
    "<h4>Abstract</h4><p>When you reload, the paper appears.</p>",
    "<h4>Abstract</h4><p>Banks record demand while we are gathering the requested record.</p>",
    "<h4>Abstract</h4><p>Cookie bans changed demand until the consent sheet is still unanswered.</p>",
    "<h4>Abstract</h4><p>Wait times fell after the reform. A sign-in code is waiting in the inbox.</p>",
    "<h4>Abstract</h4><p>We are gathering the requested record. The display will refresh itself. Hold this tab until the records arrive. A sign-in code is waiting in the inbox. The listing will appear after a short pause. Membership must be restored before reading. The account prompt is still open. Cookie choices have not been recorded.</p>",
    "<h4>Abstract</h4><p>The foyer display will update.</p>",
    "<h4>Abstract</h4><p>A passphrase was dispatched.</p>",
    "<h4>Abstract</h4><p>The token was mailed.</p>",
    "<h4>Abstract</h4><p>Entry requires a second secret.</p>",
    "<h4>Abstract</h4><p>The vault is locked.</p>",
    "<h4>Abstract</h4><p>Keys have expired.</p>",
    "<h4>Abstract</h4><p>The badge expired.</p>",
    "<h4>Abstract</h4><p>The realm rejected the session.</p>",
    "<h4>Abstract</h4><p>Cookies persist on this host.</p>",
    "<h4>Abstract</h4><p>Visit marks remain stored.</p>",
    "<h4>Abstract</h4><p>Preference marks stay stored.</p>",
    "<h4>Abstract</h4><p>The banner still wants a choice.</p>",
    "<h4>Abstract</h4><p>A choice is still owed.</p>",
    "<h4>Abstract</h4><p>Reading requires a recorded choice.</p>",
    "<h4>Abstract</h4><p>The chooser is still open.</p>",
    "<h4>Abstract</h4><p>Tags fire on this host.</p>",
    "<h4>Abstract</h4><p>Solve the pictured sum.</p>",
    "<h4>Abstract</h4><p>The camera wants a blink.</p>",
    "<h4>Abstract</h4><p>Gesture the shown shape.</p>",
    "<h4>Abstract</h4><p>Trace the shown shape.</p>",
    "<h4>Abstract</h4><p>The shield scored this client.</p>",
    "<h4>Abstract</h4><p>Automated traffic suspected.</p>",
    "<h4>Abstract</h4><p>The inspector flagged this client.</p>",
    "<h4>Abstract</h4><p>Challenge digits were displayed.</p>",
    "<h4>Abstract</h4><p>Displayed digits must be entered.</p>",
    "<h4>Abstract</h4><p>Sealed content opens after approval.</p>",
    "<h4>Abstract</h4><p>The article stays sealed until the check ends.</p>",
    "<h4>Abstract</h4><p>Banks record demand while the folio stays shut.</p>",
    "<h4>Abstract</h4><p>Households save more until a passphrase was dispatched.</p>",
    "<h4>Abstract</h4><p>Credit grew after the reform while cookies persist on this host.</p>",
    "<h4>Abstract</h4><p>Wait times fell after the reform while the camera wants a blink.</p>",
    "<h4>Abstract</h4><p>Cookie bans changed demand until sealed content opens after approval.</p>",
    "<h4>Abstract</h4><p>Shown digits belong in the lower box.</p>",
    "<h4>Abstract</h4><p>Reading needs a recorded crumb.</p>",
    "<h4>Abstract</h4><p>Panel cookies persist for the reader.</p>",
    "<h4>Abstract</h4><p>Checkout remains sealed.</p>",
    "<h4>Abstract</h4><p>Loans require a recorded choice.</p>",
    "<h4>Abstract</h4><p>Visits write a marker on this host.</p>",
    "<h4>Abstract</h4><p>Demand notices still want a choice.</p>",
    "<h4>Abstract</h4><p>Credit checks pause the vault.</p>",
    "<h4>Abstract</h4><p>Markets hold the folio shut.</p>",
    "<h4>Abstract</h4><p>Advertising tags fire on the host.</p>",
    "<h4>Abstract</h4><p>Websites retain a preference mark.</p>",
    "<h4>Abstract</h4><p>Households see the chooser still open.</p>",
    "<h4>Abstract</h4><p>Buyers saw the vault locked.</p>",
    "<h4>Abstract</h4><p>Banks see the camera wants a blink.</p>",
    "<h4>Abstract</h4><p>Firms saw the passphrase dispatched.</p>",
    "<h4>Abstract</h4><p>Merchants sell more while checkout remains sealed.</p>",
    "<h4>Abstract</h4><p>Banks record demand while households see the chooser still open.</p>",
    "<h4>Abstract</h4><p>The shutter falls after the blink.</p>",
    "<h4>Abstract</h4><p>Queue position lowers the tray.</p>",
    "<h4>Abstract</h4><p>Displayed digits fall into the lower tray.</p>",
    "<h4>Abstract</h4><p>The vault delays the folio.</p>",
    "<h4>Abstract</h4><p>Banks record demand while the shutter falls after the blink.</p>",
    "<h4>Abstract</h4><p>Cookie bans changed demand until queue position lowers the tray.</p>",
    "<h4>Abstract</h4><p>Wait times fell after the reform. Displayed digits fall into the lower tray.</p>",
    "<h4>Abstract</h4><p>Household spending recovers after the shock while the vault delays the folio.</p>",
    "<h4>Abstract</h4><p>Banks pause at the lobby desk.</p>",
    "<h4>Abstract</h4><p>Shops keep a preference file.</p>",
    "<h4>Abstract</h4><p>Marketplaces write a visit mark.</p>",
    "<h4>Abstract</h4><p>Payments pause at the counter.</p>",
    "<h4>Abstract</h4><p>Customs asks for another swipe.</p>",
    "<h4>Abstract</h4><p>Firms remain at the painted line.</p>",
    "<h4>Abstract</h4><p>Merchants nod at the usher.</p>",
    "<h4>Abstract</h4><p>Buyers take a number at the desk.</p>",
    "<h4>Abstract</h4><p>The lobby board shows the next number.</p>",
    "<h4>Abstract</h4><p>The shutter shows a closed sign.</p>",
    "<h4>Abstract</h4><p>Banks record demand while shops keep a preference file.</p>",
    "<h4>Abstract</h4><p>The catalog sits behind a closed shutter. The badge reader wants another swipe. This host keeps a preference file. The camera requests a slow blink. The archive finishes compiling after lunch. Records remain queued behind the counter. Directory approval sits with the duty officer.</p>",
    "<h4>Abstract</h4><p>The catalog sits behind a closed shutter. The badge reader wants another swipe. This host keeps a preference file. The camera requests a slow blink. The archive finishes compiling after lunch. Records remain queued behind the counter. Directory approval sits with the duty officer. Client trust sits below the cutoff.</p>",
    "<h4>Abstract</h4><p>The vestibule lamp rose after the blink.</p>",
    "<h4>Abstract</h4><p>Queue lights grew after the swipe.</p>",
    "<h4>Abstract</h4><p>The folio changed after the stamp.</p>",
    "<h4>Abstract</h4><p>The turnstile rose after the stamp.</p>",
    "<h4>Abstract</h4><p>Banks require cookie consent at the painted line.</p>",
    "<h4>Abstract</h4><p>Shops ask for cookie consent at the desk.</p>",
    "<h4>Abstract</h4><p>The paper shows the next lobby number.</p>",
    "<h4>Abstract</h4><p>Buyers spent a token at the desk.</p>",
    "<h4>Abstract</h4><p>The cloakroom identifies the next ticket.</p>",
    "<h4>Abstract</h4><p>Banks record demand while the vestibule lamp rose after the blink.</p>",
    "<h4>Abstract</h4><p>Cookie bans changed demand until queue lights grew after the swipe.</p>",
    "<h4>Abstract</h4><p>Municipal payrolls fell after the statute. The folio changed after the stamp.</p>",
    "<h4>Abstract</h4><p>Banks hold consent slips at the wicket.</p>",
    "<h4>Abstract</h4><p>Banks keep cookie slips at the grille.</p>",
    "<h4>Abstract</h4><p>Firms file identifiers at the wicket.</p>",
    "<h4>Abstract</h4><p>Payments hold certificates at the hatch.</p>",
    "<h4>Abstract</h4><p>Shops record consent at the brass rail.</p>",
    "<h4>Abstract</h4><p>Merchants keep filings at the night desk.</p>",
    "<h4>Abstract</h4><p>Retailers ask for cookie consent at the hatch.</p>",
    "<h4>Abstract</h4><p>The consent page stays on the banner.</p>",
    "<h4>Abstract</h4><p>Merchants record consent at login.</p>",
    "<h4>Abstract</h4><p>The vestibule lamp rose after demand.</p>",
    "<h4>Abstract</h4><p>Merchants keep a consent slip on the page.</p>",
    "<h4>Abstract</h4><p>The loan desk asks for cookie consent.</p>",
    "<h4>Abstract</h4><p>Payments present a certificate at the hatch.</p>",
    "<h4>Abstract</h4><p>Customs files a certificate at the stile.</p>",
    "<h4>Abstract</h4><p>The browser asks for a certificate.</p>",
    "<h4>Abstract</h4><p>The lobby rate rose after the nod.</p>",
    "<h4>Abstract</h4><p>Account lights changed after the stamp.</p>",
    "<h4>Abstract</h4><p>Reader boards rose after the chime.</p>",
    "<h4>Abstract</h4><p>Sales slips fell into the lower tray.</p>",
    "<h4>Abstract</h4><p>Retailers permit cookies at the hatch.</p>",
    "<h4>Abstract</h4><p>Banks accept cookies before the side gate.</p>",
    "<h4>Abstract</h4><p>Shops need cookies at the oak desk.</p>",
    "<h4>Abstract</h4><p>Issuers enable cookies at the stile.</p>",
    "<h4>Abstract</h4><p>Apps accept cookies at the hatch.</p>",
    "<h4>Abstract</h4><p>Platforms need cookies before the rail.</p>",
    "<h4>Abstract</h4><p>Banks keep cookies at the hatch.</p>",
    "<h4>Abstract</h4><p>Banks keep cookies at the side hatch.</p>",
    "<h4>Abstract</h4><p>Banks raise the cookie banners.</p>",
    "<h4>Abstract</h4><p>Merchants keep cookie banners on the desk.</p>",
    "<h4>Abstract</h4><p>Cookie banners stay up for banks.</p>",
    "<h4>Abstract</h4><p>Websites require cookies after the nod.</p>",
    "<h4>Abstract</h4><p>The clerk checks consent at checkout.</p>",
    "<h4>Abstract</h4><p>Banks keep cookie consent on the account.</p>",
    "<h4>Abstract</h4><p>The desk records cookie consent for the account.</p>",
    "<h4>Abstract</h4><p>The checkout desk requires cookie consent.</p>",
    "<h4>Abstract</h4><p>The hatch shows your consent status.</p>",
    "<h4>Abstract</h4><p>The lobby demand rose after the nod.</p>",
    "<h4>Abstract</h4><p>Demand rose on the lobby board.</p>",
    "<h4>Abstract</h4><p>The logins rose after the swipe.</p>",
    "<h4>Abstract</h4><p>The annex sample rose after the chime.</p>",
    "<h4>Abstract</h4><p>Panel lights grew after the swipe.</p>",
    "<h4>Abstract</h4><p>The panel rose after the blink.</p>",
    "<h4>Abstract</h4><p>The weights changed after the stamp.</p>",
    "<h4>Abstract</h4><p>We will study the next hatch number.</p>",
    "<h4>Abstract</h4><p>The shutter shows repeat buyers at the hatch.</p>",
    "<h4>Abstract</h4><p>The vestibule lamp rose after issuance.</p>",
    "<h4>Abstract</h4><p>The lobby rates fell after the nod.</p>",
    "<h4>Abstract</h4><p>Issuance lights changed after the blink.</p>",
    "<h4>Abstract</h4><p>Banks record demand while retailers permit cookies at the hatch.</p>",
    "<h4>Abstract</h4><p>Cookie bans changed demand until the lobby demand rose after the nod.</p>",
    "<h4>Abstract</h4><p>Municipal payrolls fell after the statute. Banks keep cookies at the hatch.</p>",
    "<h4>Abstract</h4><p>Retailers permit cookies at the hatch. Banks accept cookies before the side gate. Shops need cookies at the oak desk. Issuers enable cookies at the stile. Apps accept cookies at the hatch. Platforms need cookies before the rail. Banks keep cookies at the hatch.</p>",
    "<h4>Abstract</h4><p>The lobby demand rose after the rule.</p>",
    "<h4>Abstract</h4><p>Banks keep cookies after consent.</p>",
    "<h4>Abstract</h4><p>Portals require cookies before login.</p>",
    "<h4>Abstract</h4><p>Banks keep cookie consent on file.</p>",
    "<h4>Abstract</h4><p>The desk records consent before checkout.</p>",
    "<h4>Abstract</h4><p>The hatch shows consent status on the receipt.</p>",
    "<h4>Abstract</h4><p>Cookie banners fell after the nod.</p>",
    "<h4>Abstract</h4><p>Cookie banners changed after the stamp.</p>",
    "<h4>Abstract</h4><p>Cookie banners grew after the nod.</p>",
    "<h4>Abstract</h4><p>We will study whether the hatch is shut.</p>",
    "<h4>Abstract</h4><p>We will study whether the hatch opens.</p>",
    "<h4>Abstract</h4><p>The shutter shows repeat buyers from the logs.</p>",
    "<h4>Abstract</h4><p>The shutter shows repeat buyers in the logs.</p>",
    "<h4>Abstract</h4><p>Cookies used by the hatch stay lit.</p>",
    "<h4>Abstract</h4><p>The clerk checks consent on the loan file.</p>",
    "<h4>Abstract</h4><p>The portal requires cookies during the wait.</p>",
    "<h4>Abstract</h4><p>The checkout keeps cookies for applicants.</p>",
    "<h4>Abstract</h4><p>Cookie bans changed demand until cookie banners fell after the nod.</p>",
    "<h4>Abstract</h4><p>Cookie bans changed demand until cookie banners changed after the stamp.</p>",
    "<h4>Abstract</h4><p>Municipal payrolls fell after the statute. Banks keep cookie consent on file.</p>",
    "<h4>Abstract</h4><p>The lobby demand rose after the rule. Banks keep cookies after consent. Portals require cookies before login. Banks keep cookie consent on file. The desk records consent before checkout. The hatch shows consent status on the receipt.</p>",
    "<h4>Abstract</h4><p>Cookies used by banks track the hatch.</p>",
    "<h4>Abstract</h4><p>Cookies used by banks track the hatch door.</p>",
    "<h4>Abstract</h4><p>Cookies used by banks stay lit after consent.</p>",
    "<h4>Abstract</h4><p>Cookies used by banks after consent stay on the hatch.</p>",
    "<h4>Abstract</h4><p>Cookies used by merchants quote the folio.</p>",
    "<h4>Abstract</h4><p>Cookies used by firms stay lit after consent.</p>",
    "<h4>Abstract</h4><p>Tracking cookies used by banks stay lit after consent.</p>",
    "<h4>Abstract</h4><p>Tracking cookies used by banks after consent stay lit.</p>",
    "<h4>Abstract</h4><p>Tracking cookies used by retailers stay lit after consent.</p>",
    "<h4>Abstract</h4><p>This website requires cookies before login.</p>",
    "<h4>Abstract</h4><p>The bank website requires cookies before login.</p>",
    "<h4>Abstract</h4><p>The payment website requires cookies before login.</p>",
    "<h4>Abstract</h4><p>The merchant website uses cookies before login.</p>",
    "<h4>Abstract</h4><p>The website needs cookies before checkout.</p>",
    "<h4>Abstract</h4><p>Websites need cookies before checkout.</p>",
    "<h4>Abstract</h4><p>Sites need cookies before checkout.</p>",
    "<h4>Abstract</h4><p>Merchant portals need cookies before checkout.</p>",
    "<h4>Abstract</h4><p>We will study whether volumes fell at the hatch.</p>",
    "<h4>Abstract</h4><p>We will study whether demand fell at the hatch.</p>",
    "<h4>Abstract</h4><p>We will study whether consent fell at the hatch.</p>",
    "<h4>Abstract</h4><p>We will study whether prices fell at the hatch.</p>",
    "<h4>Abstract</h4><p>We will study whether payrolls fell at the hatch.</p>",
    "<h4>Abstract</h4><p>We will study whether demand rose at the narthex.</p>",
    "<h4>Abstract</h4><p>Cookie banners changed frequency.</p>",
    "<h4>Abstract</h4><p>Banks record demand while this website requires cookies before login.</p>",
    "<h4>Abstract</h4><p>Cookie bans changed demand until we will study whether volumes fell at the hatch.</p>",
    "<h4>Abstract</h4><p>Cookie bans changed demand until websites need cookies before checkout.</p>",
    "<h4>Abstract</h4><p>Cookies used by banks track the hatch. This website requires cookies before login. Cookie banners changed frequency. We will study whether volumes fell at the hatch. Sites need cookies before checkout.</p>",
    "<h4>Abstract</h4><p>A merchant website requires cookies before login.</p>",
    "<h4>Abstract</h4><p>A website requires cookies before login.</p>",
    "<h4>Abstract</h4><p>The website uses cookies before login.</p>",
    "<h4>Abstract</h4><p>The website uses cookies before checkout.</p>",
    "<h4>Abstract</h4><p>This website needs cookies before checkout.</p>",
    "<h4>Abstract</h4><p>This merchant website needs cookies before checkout.</p>",
    "<h4>Abstract</h4><p>Cookies used by banks to track repeat visitors stay on the hatch.</p>",
    "<h4>Abstract</h4><p>Cookies used by banks to track repeat buyers stay lit.</p>",
    "<h4>Abstract</h4><p>Cookies used by merchants quote households at the hatch.</p>",
    "<h4>Abstract</h4><p>Cookies used by banks quote households on the hatch.</p>",
    "<h4>Abstract</h4><p>Cookies used by banks predict the hatch.</p>",
    "<h4>Abstract</h4><p>Cookies are used by banks after consent on the hatch.</p>",
    "<h4>Abstract</h4><p>Tracking cookies are used by banks after consent on the hatch.</p>",
    "<h4>Abstract</h4><p>Tracking cookies predict the hatch door.</p>",
    "<h4>Abstract</h4><p>Tracking cookies predict the hatch.</p>",
    "<h4>Abstract</h4><p>The merchant portal needs cookies before checkout.</p>",
    "<h4>Abstract</h4><p>Merchant portal needs cookies before checkout.</p>",
    "<h4>Abstract</h4><p>The marketplace needs cookies before checkout.</p>",
    "<h4>Abstract</h4><p>We will ask whether volumes fell at the hatch.</p>",
    "<h4>Abstract</h4><p>We will ask whether sales fell at the hatch.</p>",
    "<h4>Abstract</h4><p>We will examine whether demand fell at the hatch.</p>",
    "<h4>Abstract</h4><p>We will examine whether volumes fell at the hatch.</p>",
    "<h4>Abstract</h4><p>We will show whether prices fell at the hatch.</p>",
    "<h4>Abstract</h4><p>We will study whether sales fell at the hatch after disclosure.</p>",
    "<h4>Abstract</h4><p>We will study whether sales fell after the statute at the hatch.</p>",
    "<h4>Abstract</h4><p>Cookie banners changed advertising.</p>",
    "<h4>Abstract</h4><p>Banks record demand while the website requires cookies before login.</p>",
    "<h4>Abstract</h4><p>Cookie bans changed demand until a bank website requires cookies before login.</p>",
    "<h4>Abstract</h4><p>A merchant website requires cookies before login. We will ask whether volumes fell at the hatch. Cookie banners changed advertising.</p>",
    "<h4>Abstract</h4><p>The website requires cookies before checkout.</p>",
    "<h4>Abstract</h4><p>The website requires cookies before login.</p>",
    "<h4>Abstract</h4><p>A bank website requires cookies before login.</p>",
    "<h4>Abstract</h4><p>The merchant site requires cookies before checkout.</p>",
    "<h4>Abstract</h4><p>This merchant website requires cookies before checkout.</p>",
    "<h4>Abstract</h4><p>The merchant portal requires cookies before checkout.</p>",
    "<h4>Abstract</h4><p>A merchant portal requires cookies before checkout.</p>",
    "<h4>Abstract</h4><p>Marketplaces need cookies before checkout can finish.</p>",
    "<h4>Abstract</h4><p>Marketplaces require cookies before checkout.</p>",
    "<h4>Abstract</h4><p>The marketplace requires cookies before checkout.</p>",
    "<h4>Abstract</h4><p>Online marketplaces require cookies before checkout can finish.</p>",
    "<h4>Abstract</h4><p>Online marketplaces need cookies before checkout can finish.</p>",
    "<h4>Abstract</h4><p>Merchant panels need cookies before checkout.</p>",
    "<h4>Abstract</h4><p>The panel needs cookies before checkout.</p>",
    "<h4>Abstract</h4><p>Merchant panel requires cookies before checkout.</p>",
    "<h4>Abstract</h4><p>A website needs javascript before login.</p>",
    "<h4>Abstract</h4><p>This website requires cookies before login in the survey.</p>",
    "<h4>Abstract</h4><p>A merchant website requires cookies before checkout during 2024.</p>",
    "<h4>Abstract</h4><p>A merchant website requires javascript before checkout.</p>",
    "<h4>Abstract</h4><p>Tracking cookies changed after privacy on the hatch.</p>",
    "<h4>Abstract</h4><p>Cookie banners changed tests.</p>",
    "<h4>Abstract</h4><p>Banks record demand while the website requires cookies before checkout.</p>",
    "<h4>Abstract</h4><p>Cookie bans changed demand until the merchant portal requires cookies before checkout.</p>",
    "<h4>Abstract</h4><p>The website requires cookies before checkout. Tracking cookies changed after privacy on the hatch. Cookie banners changed tests. A merchant portal requires cookies before checkout.</p>",
    "<h4>Abstract</h4><p>JavaScript is necessary before login on this website.</p>",
    "<h4>Abstract</h4><p>Cookie tracking changed after privacy on the hatch.</p>",
    "<h4>Abstract</h4><p>Websites often require cookies at the hatch.</p>",
    "<h4>Abstract</h4><p>Tracking cookies changed after household on the hatch.</p>",
    "<h4>Abstract</h4><p>JavaScript is essential before checkout on this website.</p>",
    "<h4>Abstract</h4><p>JavaScript is mandatory before login on this website.</p>",
    "<h4>Abstract</h4><p>Merchant sites often require cookies at the hatch.</p>",
    "<h4>Abstract</h4><p>Payment pages often require cookies before the folio opens.</p>",
    "<h4>Abstract</h4><p>Payment pages often require cookies at the hatch.</p>",
    "<h4>Abstract</h4><p>Tracking cookies changed after disclosure on the hatch.</p>",
    "<h4>Abstract</h4><p>Cookie tracking changed after disclosure on the hatch.</p>",
    "<h4>Abstract</h4><p>Cookie bans changed demand until cookie tracking changed after disclosure on the hatch.</p>",
    "<h4>Abstract</h4><p>JavaScript is essential for checkout on this website.</p>",
    "<h4>Abstract</h4><p>Javascript is essential for checkout on this website.</p>",
    "<h4>Abstract</h4><p>JavaScript is compulsory for login on this website.</p>",
    "<h4>Abstract</h4><p>Javascript is mandatory for login on this website.</p>",
    "<h4>Abstract</h4><p>Payment pages often require javascript at the hatch.</p>",
    "<h4>Abstract</h4><p>Banks record demand while javascript is essential for checkout.</p>",
    "<h4>Abstract</h4><p>Cookie bans changed demand until javascript is mandatory for login.</p>",
    "<h4>Abstract</h4><p>JavaScript is essential during login on this website.</p>",
    "<h4>Abstract</h4><p>JavaScript is mandatory at checkout on this website.</p>",
    "<h4>Abstract</h4><p>JavaScript is essential upon checkout on this website.</p>",
    "<h4>Abstract</h4><p>JavaScript is strictly necessary for checkout on this website.</p>",
    "<h4>Abstract</h4><p>JavaScript is absolutely required for login on this website.</p>",
    "<h4>Abstract</h4><p>This website demands javascript for login.</p>",
    "<h4>Abstract</h4><p>Login on this website requires javascript.</p>",
    "<h4>Abstract</h4><p>Javascript is compulsory during login on this website.</p>",
    "<h4>Abstract</h4><p>Javascript is essential throughout checkout on this website.</p>",
    "<h4>Abstract</h4><p>Banks record demand while javascript is essential during login.</p>",
    "<h4>Abstract</h4><p>Sales fell while javascript is strictly necessary for checkout.</p>",
    "<h4>Abstract</h4><p>Credit grew after the reform while javascript is compulsory during login.</p>",
    "<h4>Abstract</h4><p>The courtyard bell rose after the nod.</p>",
    "<h4>Abstract</h4><p>Queue chips grew after the swipe.</p>",
    "<h4>Abstract</h4><p>The ledger changed after the stamp.</p>",
    "<h4>Abstract</h4><p>Queue dockets grew after the swipe.</p>",
    "<h4>Abstract</h4><p>The narthex changed after the stamp.</p>",
    "<h4>Abstract</h4><p>Credit grew after the reform while the narthex changed after the stamp.</p>",
    "<h4>Abstract</h4><p>Banks record demand while the courtyard bell rose after the nod.</p>",
    "<h4>Abstract</h4><p>The spinner changed after the stamp.</p>",
    "<h4>Abstract</h4><p>Credit grew after the reform while the almonry changed after the stamp.</p>",
    "<h4>Abstract</h4><p>JavaScript is essential whilst login on this website.</p>",
    "<h4>Abstract</h4><p>JavaScript is essential beside checkout on this website.</p>",
    "<h4>Abstract</h4><p>JavaScript remains essential for checkout on this website.</p>",
    "<h4>Abstract</h4><p>The login form on this website requires javascript.</p>",
    "<h4>Abstract</h4><p>This website insists on javascript for checkout.</p>",
    "<h4>Abstract</h4><p>This courtyard bell rose after the nod.</p>",
    "<h4>Abstract</h4><p>Courtyard bell rose after the nod.</p>",
    "<h4>Abstract</h4><p>Page spinner changed after the stamp.</p>",
    "<h4>Abstract</h4><p>The east courtyard bell rose after the nod today.</p>",
    "<h4>Abstract</h4><p>Municipal dormer bell rose after the nod.</p>",
    "<h4>Abstract</h4><p>Visitor queue rivets grew after the swipe.</p>",
    "<h4>Abstract</h4><p>Sales fell while this courtyard bell rose after the nod.</p>",
    "<h4>Abstract</h4><p>Credit grew after the reform while courtyard bell rose after the nod.</p>",
    "<h4>Abstract</h4><p>Javascript is essential for using the site.</p>",
    "<h4>Abstract</h4><p>Choir rails rose after the nod.</p>",
    "<h4>Abstract</h4><p>Oriel sashes changed after the stamp.</p>",
    "<h4>Abstract</h4><p>Triforium latches grew after the swipe.</p>",
    "<h4>Abstract</h4><p>Quire rose after the nod.</p>",
    "<h4>Abstract</h4><p>Gudgeon grew after the swipe.</p>",
    "<h4>Abstract</h4><p>Yarrow changed after the stamp.</p>",
    "<h4>Abstract</h4><p>The quire bells rose after the nod.</p>",
    "<h4>Abstract</h4><p>Quire bells rose after the nod.</p>",
    "<h4>Abstract</h4><p>Gudgeons grew after the swipe.</p>",
    "<h4>Abstract</h4><p>Sales fell while choir rails rose after the nod.</p>",
    "<h4>Abstract</h4><p>Credit grew after the reform while oriel sashes changed after the stamp.</p>",
    "<h4>Abstract</h4><p>Banks record demand while triforium latches grew after the swipe.</p>",
    "<h4>Abstract</h4><p>Cookie bans changed demand until gudgeon grew after the swipe.</p>",
    "<h4>Abstract</h4><p>Credit grew after the reform while quire bells rose after the nod.</p>",
    "<h4>Abstract</h4><p>Sales fell while the quire bells rose after the nod.</p>",
    "<h4>Abstract</h4><p>Credit grew after the reform while spinner changed after the stamp.</p>",
    "<h4>Abstract</h4><p>Javascript is compulsory for the site.</p>",
    "<h4>Abstract</h4><p>Javascript is vital on our site.</p>",
    "<h4>Abstract</h4><p>Our site depends on javascript.</p>",
    "<h4>Abstract</h4><p>Nave rose after the nod.</p>",
    "<h4>Abstract</h4><p>Transept grew after the swipe.</p>",
    "<h4>Abstract</h4><p>Javascript is compulsory on the portal.</p>",
    "<h4>Abstract</h4><p>Javascript is mandatory on the portal.</p>",
    "<h4>Abstract</h4><p>Cookies are needed throughout the site.</p>",
    "<h4>Abstract</h4><p>Queue beads grew after the swipe.</p>",
    "<h4>Abstract</h4><p>The undercroft changed after the stamp.</p>",
    "<h4>Abstract</h4><p>Misericord grew after the swipe.</p>",
    "<h4>Abstract</h4><p>Boss rose after the nod.</p>",
    "<h4>Abstract</h4><p>Piscina rose after the nod.</p>",
    "<h4>Abstract</h4><p>Credit grew after the reform while the undercroft changed after the stamp.</p>",
    "<h4>Abstract</h4><p>Sales fell while boss rose after the nod.</p>",
    "<h4>Abstract</h4><p>Javascript is essential on the dashboard.</p>",
    "<h4>Abstract</h4><p>The homepage will not load without javascript.</p>",
    "<h4>Abstract</h4><p>Javascript is compulsory on the gateway.</p>",
    "<h4>Abstract</h4><p>Our window needs javascript to display the paper.</p>",
    "<h4>Abstract</h4><p>Gablet rose after the nod.</p>",
    "<h4>Abstract</h4><p>Sedile grew after the swipe.</p>",
    "<h4>Abstract</h4><p>Sales fell while gablet rose after the nod.</p>",
    "<h4>Abstract</h4><p>Banks record demand while javascript is compulsory on the gateway.</p>",
    "<h4>Abstract</h4><p>Without javascript the dashboard stays blank.</p>",
    "<h4>Abstract</h4><p>Our viewer stays blank without javascript.</p>",
    "<h4>Abstract</h4><p>Banks record demand while enable javascript to use the dashboard.</p>",
    "<h4>Abstract</h4><p>Dosser rose after the nod.</p>",
    "<h4>Abstract</h4><p>Tester rose after the nod.</p>",
    "<h4>Abstract</h4><p>Sales fell while tester rose after the nod.</p>",
    "<h4>Abstract</h4><p>The homepage goes dark without javascript.</p>",
    "<h4>Abstract</h4><p>The viewer stays empty without javascript.</p>",
    "<h4>Abstract</h4><p>The dashboard goes blank unless javascript is on.</p>",
    "<h4>Abstract</h4><p>Signpost rose after the nod.</p>",
    "<h4>Abstract</h4><p>Badge rose after the nod.</p>",
    "<h4>Abstract</h4><p>Sales fell while badge rose after the nod.</p>",
    "<h4>Abstract</h4><p>The catalog stays shut without javascript.</p>",
    "<h4>Abstract</h4><p>Javascript should remain switched on.</p>",
    "<h4>Abstract</h4><p>The listing will not paint without javascript.</p>",
    "<h4>Abstract</h4><p>Chapter rose after the nod.</p>",
    "<h4>Abstract</h4><p>Placard rose after the nod.</p>",
    "<h4>Abstract</h4><p>Sales fell while placard rose after the nod.</p>",
    "<h4>Abstract</h4><p>Javascript remains required for the catalog.</p>",
    "<h4>Abstract</h4><p>The homepage stays dark if javascript is missing.</p>",
    "<h4>Abstract</h4><p>The homepage stays shut without javascript after a survey of demand.</p>",
    "<h4>Abstract</h4><p>Sales fell while the catalog stays shut without javascript and demand is measured.</p>",
    "<h4>Abstract</h4><p>Homepage rose after the nod.</p>",
    "<h4>Abstract</h4><p>Headline changed after the stamp.</p>",
    "<h4>Abstract</h4><p>Sales fell while homepage rose after the nod.</p>",
    "<h4>Abstract</h4><p>Javascript is advisable for the catalog.</p>",
    "<h4>Abstract</h4><p>The listing depends upon javascript.</p>",
    "<h4>Abstract</h4><p>The catalog stays shut when javascript is unavailable.</p>",
    "<h4>Abstract</h4><p>Webpage rose after the nod.</p>",
    "<h4>Abstract</h4><p>Kicker rose after the nod.</p>",
    "<h4>Abstract</h4><p>Sales fell while kicker rose after the nod.</p>",
    "<h4>Abstract</h4><p>The homepage waits for javascript.</p>",
    "<h4>Abstract</h4><p>The catalog opens only with javascript.</p>",
    "<h4>Abstract</h4><p>The paper stays closed for javascript.</p>",
    "<h4>Abstract</h4><p>Javascript comes first on the catalog.</p>",
    "<h4>Abstract</h4><p>Sales fell while the homepage waits for javascript.</p>",
    "<h4>Abstract</h4><p>The catalog stays shut once javascript drops.</p>",
    "<h4>Abstract</h4><p>Javascript lapsed on the catalog.</p>",
    "<h4>Abstract</h4><p>Reading the paper presupposes javascript.</p>",
    "<h4>Abstract</h4><p>Sales fell while the homepage stays dark after cookies lapse and prices are measured.</p>",
    "<h4>Abstract</h4><p>The paper stays blank after javascript lapsed following a survey of demand.</p>",
    "<h4>Abstract</h4><p>Timeline rose after the nod.</p>",
    "<h4>Abstract</h4><p>Lede rose after the nod.</p>",
    "<h4>Abstract</h4><p>Histogram changed after the stamp.</p>",
    "<h4>Abstract</h4><p>Pagination changed after the stamp.</p>",
    "<h4>Abstract</h4><p>Subtitle grew after the swipe.</p>",
    "<h4>Abstract</h4><p>Sales fell while lede rose after the nod.</p>",
    "<h4>Abstract</h4><p>Cookie bans changed demand until pagination rose after the nod.</p>",
    "<h4>Abstract</h4><p>The homepage waits for javascript after sales fell.</p>",
    "<h4>Abstract</h4><p>Supertitle rose after the nod.</p>",
    "<h4>Abstract</h4><p>Afterimage rose after the nod.</p>",
    "<h4>Abstract</h4><p>Apostrophe changed after the stamp.</p>",
    "<h4>Abstract</h4><p>Sales fell while supertitle rose after the nod.</p>",
    "<h4>Abstract</h4><p>Cookie bans changed demand until afterimage rose after the nod.</p>",
    "<h4>Abstract</h4><p>Cookies used by banks stay lit.</p>",
    "<h4>Abstract</h4><p>Cookies used by banks stay on the hatch.</p>",
    "<h4>Abstract</h4><p>Cookies used by merchants stay on the sacrist pin.</p>",
    "<h4>Abstract</h4><p>Tracking cookies used by the hatch stay lit.</p>",
    "<h4>Abstract</h4><p>Tracking cookies used by the docket stay lit.</p>",
    "<h4>Abstract</h4><p>Websites require cookies before login.</p>",
    "<h4>Abstract</h4><p>Sites require cookies before login.</p>",
    "<h4>Abstract</h4><p>The portal needs cookies before checkout.</p>",
    "<h4>Abstract</h4><p>Banks keep your cookie consent on file after login.</p>",
    "<h4>Abstract</h4><p>The clerk checks cookie consent before checkout.</p>",
    "<h4>Abstract</h4><p>The clerk checks cookie consent on the loan file.</p>",
    "<h4>Abstract</h4><p>The clerk records cookie preference after a quote.</p>",
    "<h4>Abstract</h4><p>The desk checks device cookies during account login.</p>",
    "<h4>Abstract</h4><p>We will study whether sales fell at the hatch.</p>",
    "<h4>Abstract</h4><p>We will study the hatch after sales rose.</p>",
    "<h4>Abstract</h4><p>We will study the narthex after credit grew.</p>",
    "<h4>Abstract</h4><p>Cookie banners grew after a statute.</p>",
    "<h4>Abstract</h4><p>Banks record demand while cookies used by banks stay lit.</p>",
    "<h4>Abstract</h4><p>Banks record demand while cookies used by banks stay on the hatch.</p>",
    "<h4>Abstract</h4><p>Our partners use cookies.</p>",
    "<h4>Abstract</h4><p>Still loading.</p>",
    "<h4>Abstract</h4><p>Our systems have detected unusual traffic from your computer network.</p>",
    "<h4>Abstract</h4><p>403 Forbidden. You do not have permission to access this page.</p>",
    "<h4>Abstract</h4><p>Just a moment... Checking your browser before accessing the site.</p>",
    "<p>Please try again later. The site is down for repairs and will return shortly. We are sorry for the inconvenience and ask you to come back later today.</p>",
    "<h4>Focus</h4><p>We are experiencing technical difficulties. Please try again later.</p>",
])
def test_an_error_page_that_names_the_paper_is_not_its_abstract(naps, body) -> None:
    """维护页、拒绝访问和人机验证也会写着刊号。存成摘要之后，这篇就不会再去补真正的摘要。"""
    text = f'<div class="publication-sidebar__tags">BIS Working Paper 1400</div><div class="text__component">{body}</div>'
    session = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, text=text)))
    with session, bis.BisClient(session) as client:
        assert not client.fetch_detail("/publ/work1400", "https://www.bis.org/publications/costs").has_summary


@pytest.mark.parametrize("body", [
    "<h4>Abstract</h4><p>Credit access is denied when collateral values fall, and banks then cut lending to firms that had borrowed against those assets.</p>",
    "<h4>Focus</h4><p>We ask whether access to credit changes after a funding shock.</p>"
    "<h4>Abstract</h4><p>Households denied a mortgage delay purchases. Access to bank credit is the margin we study.</p>",
    "<h4>Abstract</h4><p>Human capital and schooling raise wages, and the return is larger where credit access is denied to poorer households.</p>",
    "<h4>Abstract</h4><p>Robot adoption lowers routine employment and raises demand for workers who do non-routine tasks.</p>",
    "<h4>Abstract</h4><p>The challenge for monetary policy is to keep inflation expectations anchored after a large supply shock.</p>",
    "<h4>Abstract</h4><p>Cookie banners and privacy rules change online advertising prices and measured demand.</p>",
    "<h4>Abstract</h4><p>Cookie tracking needs better disclosure to protect household privacy.</p>",
    "<h4>Abstract</h4><p>Browser data and cookie identifiers predict online purchases.</p>",
    "<h4>Abstract</h4><p>Advertising on this website depends on third-party cookies and measured conversion.</p>",
    "<h4>Abstract</h4><p>Firms that allow cookies to track users see higher measured demand.</p>",
    "<h4>Abstract</h4><p>JavaScript libraries continue to reduce trading latency in electronic markets.</p>",
    "<h4>Abstract</h4><p>Cookie consent rules must be considered when measuring online advertising.</p>",
    "<h4>Abstract</h4><p>The use of cookies in online advertising changes measured demand.</p>",
    "<h4>Abstract</h4><p>Measured demand falls without cookies once consent is refused.</p>",
    "<h4>Abstract</h4><p>Click-through rates fall when third-party cookies are limited.</p>",
    "<h4>Abstract</h4><p>We ask whether cookie consent changes measured demand.</p>",
    "<h4>Abstract</h4><p>Firms may allow cookies when they measure online demand.</p>",
    "<h4>Abstract</h4><p>We ask whether firms enable cookies after a privacy shock.</p>",
    "<h4>Abstract</h4><p>Online retailers need cookies to complete checkout.</p>",
    "<h4>Abstract</h4><p>Payment apps require cookies before a transfer can start.</p>",
    "<h4>Abstract</h4><p>Households that allow cookies buy more from the same retailer.</p>",
    "<h4>Abstract</h4><p>Investors consent to cookies in a field experiment on portfolio choice.</p>",
    "<h4>Abstract</h4><p>Banks accept cookies as identification for online applicants.</p>",
    "<h4>Abstract</h4><p>We examine whether households accept cookies.</p>",
    "<h4>Abstract</h4><p>Cookie consent laws differ across countries.</p>",
    "<h4>Abstract</h4><p>Necessary cookies remain common on bank websites.</p>",
    "<h4>Abstract</h4><p>Payment pages often require cookies.</p>",
    "<h4>Abstract</h4><p>Merchant sites often require cookies.</p>",
    "<h4>Abstract</h4><p>The survey asks households whether they accept cookies.</p>",
    "<h4>Abstract</h4><p>Online shops that enable cookies collect more customer data.</p>",
    "<h4>Abstract</h4><p>Cookie consent is widespread among large online retailers.</p>",
    "<h4>Abstract</h4><p>Banks permit cookies on their customer portals.</p>",
    "<h4>Abstract</h4><p>Firms enable cookies after users create an account.</p>",
    "<h4>Abstract</h4><p>Payment verification required by correspondent banks raises the cost of cross-border remittances.</p>",
    "<h4>Abstract</h4><p>Identity verification by banks reduces fraud in retail payments and changes who can open an account.</p>",
    "<h4>Abstract</h4><p>Merchants that accept cookies sell more in a checkout trial.</p>",
    "<h4>Abstract</h4><p>Depositors allow cookies on banking sites after a password reset.</p>",
    "<h4>Abstract</h4><p>Savers consent to cookies when they open an account.</p>",
    "<h4>Abstract</h4><p>Banks record your consent to cookies in account openings.</p>",
    "<h4>Abstract</h4><p>Merchants that enable cookies see higher repeat purchases.</p>",
    "<h4>Abstract</h4><p>Exporters require JavaScript for electronic customs filing.</p>",
    "<h4>Abstract</h4><p>Insurers accept cookies on online quote pages.</p>",
    "<h4>Abstract</h4><p>Platforms that allow cookies track repeat visits.</p>",
    "<h4>Abstract</h4><p>Credit card issuers permit cookies during account login.</p>",
    "<h4>Abstract</h4><p>A payment page can run without JavaScript.</p>",
    "<h4>Abstract</h4><p>Merchant studies use your browser history only after consent.</p>",
    "<h4>Abstract</h4><p>This browser cookie identifies a repeat buyer in the merchant panel.</p>",
    "<h4>Abstract</h4><p>Issuers store cookies after a successful login.</p>",
    "<h4>Abstract</h4><p>Issuers keep your cookie consent on file after login.</p>",
    "<h4>Abstract</h4><p>JavaScript is required on merchant sites.</p>",
    "<h4>Abstract</h4><p>Cookies are necessary for marketplace checkout.</p>",
    "<h4>Abstract</h4><p>Cookies are required on insurer portals.</p>",
    "<h4>Abstract</h4><p>Merchants that must enable cookies lose sales.</p>",
    "<h4>Abstract</h4><p>Platforms should allow cookies after a consent law.</p>",
    "<h4>Abstract</h4><p>Accept rates for cookies differ across banks.</p>",
    "<h4>Abstract</h4><p>Review of cookie banners shows consent rates fell.</p>",
    "<h4>Abstract</h4><p>Update of cookie consent rules changes measured demand.</p>",
    "<h4>Abstract</h4><p>Allow lists for cookies differ by country.</p>",
    "<h4>Abstract</h4><p>Enable rates for JavaScript rose after the reform.</p>",
    "<h4>Abstract</h4><p>Banks find that JavaScript is required for filing.</p>",
    "<h4>Abstract</h4><p>Households need to accept cookies to finish the survey.</p>",
    "<h4>Abstract</h4><p>Banks record your cookie preference in the loan file.</p>",
    "<h4>Abstract</h4><p>Retailers show your consent status on the receipt.</p>",
    "<h4>Abstract</h4><p>Accept counts for cookies fell after the privacy law.</p>",
    "<h4>Abstract</h4><p>Review scores for cookie banners rose in the merchant panel.</p>",
    "<h4>Abstract</h4><p>Update frequency of cookie banners changed measured demand.</p>",
    "<h4>Abstract</h4><p>Allow probabilities for cookies differ across countries.</p>",
    "<h4>Abstract</h4><p>Press coverage of cookie bans changed measured demand.</p>",
    "<h4>Abstract</h4><p>Close substitutes for browser cookies predict demand.</p>",
    "<h4>Abstract</h4><p>Refresh cycles for cookie identifiers differ by platform.</p>",
    "<h4>Abstract</h4><p>This website requires cookies in the merchant panel.</p>",
    "<h4>Abstract</h4><p>Checking account balances fell after a cookie ban.</p>",
    "<h4>Abstract</h4><p>Loading of merchant pages slows when JavaScript is blocked.</p>",
    "<h4>Abstract</h4><p>Working capital and cookie consent move together.</p>",
    "<h4>Abstract</h4><p>Browser check deposits into household accounts after consent.</p>",
    "<h4>Abstract</h4><p>Session check data show repeat buyers in the merchant panel.</p>",
    "<h4>Abstract</h4><p>Device check fees rose after the privacy reform.</p>",
    "<h4>Abstract</h4><p>Preparing a loan file requires cookie consent.</p>",
    "<h4>Abstract</h4><p>Verifying cookie consent lowers fraud in retail payments.</p>",
    "<h4>Abstract</h4><p>Verifying bank identities reduces payment fraud.</p>",
    "<h4>Abstract</h4><p>Insurers confirm cookie choices on quote pages.</p>",
    "<h4>Abstract</h4><p>Checking accounts at banks grew after cookie bans.</p>",
    "<h4>Abstract</h4><p>Checking account overdrafts grew after a cookie ban.</p>",
    "<h4>Abstract</h4><p>Our survey shows this website requires cookies.</p>",
    "<h4>Abstract</h4><p>Wait times at branches fell after the reform.</p>",
    "<h4>Abstract</h4><p>Device scans by merchants predict repeat buyers.</p>",
    "<h4>Abstract</h4><p>Household spending can take several years to recover after a credit shock.</p>",
    "<h4>Abstract</h4><p>Issuance shortly after the announcement rose.</p>",
    "<h4>Abstract</h4><p>The working paper will appear in the next bulletin.</p>",
    "<h4>Abstract</h4><p>Credit is being rationed after the funding shock.</p>",
    "<h4>Abstract</h4><p>Loan files in progress at banks fell after the reform.</p>",
    "<h4>Abstract</h4><p>Regulators give us a cleaner default series.</p>",
    "<h4>Abstract</h4><p>Browser scans by merchants predict repeat buys.</p>",
    "<h4>Abstract</h4><p>Human checks on payment pages delay transfers.</p>",
    "<h4>Abstract</h4><p>Compatibility tests of cookie banners grew after disclosure.</p>",
    "<h4>Abstract</h4><p>Checking accounts grew while cookie bans spread.</p>",
    "<h4>Abstract</h4><p>This website requires cookies after a privacy statute.</p>",
    "<h4>Abstract</h4><p>The website uses cookies after households consent.</p>",
    "<h4>Abstract</h4><p>This website requires cookies in 2019.</p>",
    "<h4>Abstract</h4><p>The website requires cookies after banks adopted consent.</p>",
    "<h4>Abstract</h4><p>The website uses cookies when checkout starts.</p>",
    "<h4>Abstract</h4><p>This website requires cookies after the privacy statute.</p>",
    "<h4>Abstract</h4><p>Cookies are used by merchants to track repeat buyers.</p>",
    "<h4>Abstract</h4><p>Tracking cookies are used by banks after consent.</p>",
    "<h4>Abstract</h4><p>Members only discounts grew after cookie banners.</p>",
    "<h4>Abstract</h4><p>This website requires cookies during 2018.</p>",
    "<h4>Abstract</h4><p>Stay lengths of cookie users fell after the ban.</p>",
    "<h4>Abstract</h4><p>If you look at bank filings, credit access fell after the shock.</p>",
    "<h4>Abstract</h4><p>When you compare merchant panels, cookie bans changed demand.</p>",
    "<h4>Abstract</h4><p>This website requires cookies throughout 2017.</p>",
    "<h4>Abstract</h4><p>The website uses cookies throughout the sample.</p>",
    "<h4>Abstract</h4><p>Publishers who use cookies lose repeat buyers.</p>",
    "<h4>Abstract</h4><p>This website requires cookies throughout the merchant sample.</p>",
    "<h4>Abstract</h4><p>If you follow households over time, spending recovers after the shock.</p>",
    "<h4>Abstract</h4><p>When you observe exporters, filing delays rise after a rule change.</p>",
    "<h4>Abstract</h4><p>If you track cookie users, repeat buying falls after the ban.</p>",
    "<h4>Abstract</h4><p>This website requires cookies across the exporter panel.</p>",
    "<h4>Abstract</h4><p>Human verification costs at payment firms rose after the rule.</p>",
    "<h4>Abstract</h4><p>Websites that place cookies saw fewer repeat visits after disclosure.</p>",
    "<h4>Abstract</h4><p>Handset ownership among households rose after the reform.</p>",
    "<h4>Abstract</h4><p>If you wait for a funding shock, household spending still recovers.</p>",
    "<h4>Abstract</h4><p>Handset checks at banks fell after the reform.</p>",
    "<h4>Abstract</h4><p>Passcode failures at ATMs rose after the breach.</p>",
    "<h4>Abstract</h4><p>Login code delays at portals grew after the statute.</p>",
    "<h4>Abstract</h4><p>One-time pin costs at banks fell after the reform.</p>",
    "<h4>Abstract</h4><p>Repeat buyers on later visits fell after the cookie ban.</p>",
    "<h4>Abstract</h4><p>If you continue the panel past 2018, cookie bans changed demand.</p>",
    "<h4>Abstract</h4><p>When you accept the household weights, spending recovers after the shock.</p>",
    "<h4>Abstract</h4><p>When you click through the merchant panel, repeat buying falls after the ban.</p>",
    "<h4>Abstract</h4><p>Handset wait times at branches fell after the reform.</p>",
    "<h4>Abstract</h4><p>Login codes delayed bank transfers after the statute.</p>",
    "<h4>Abstract</h4><p>Buyers spent more on later visits after the cookie ban.</p>",
    "<h4>Abstract</h4><p>If you wait for cookie consent, measured demand still falls.</p>",
    "<h4>Abstract</h4><p>Login code friction on bank portals delayed card openings.</p>",
    "<h4>Abstract</h4><p>If you wait until filings arrive, credit access still recovers.</p>",
    "<h4>Abstract</h4><p>Farm incomes fall when login codes delay warehouse filings.</p>",
    "<h4>Abstract</h4><p>If you reload the customs sample, filing delays fall after the rule.</p>",
    "<h4>Abstract</h4><p>Shippers lengthened delivery queues after the rule.</p>",
    "<h4>Abstract</h4><p>Farms lengthened shipping queues after the reform.</p>",
    "<h4>Abstract</h4><p>The paper shows that firms you survey spend less after disclosure.</p>",
    "<h4>Abstract</h4><p>Handset queues at branches lengthened after the reform.</p>",
    "<h4>Abstract</h4><p>Cardholders faced longer login code waits after the statute.</p>",
    "<h4>Abstract</h4><p>Landlords lengthened vacancy spells after the statute.</p>",
    "<h4>Abstract</h4><p>Municipal payrolls fall after a funding shock.</p>",
    "<h4>Abstract</h4><p>Growers sell less after disclosure.</p>",
    "<h4>Abstract</h4><p>Growers you follow sell less after disclosure.</p>",
    "<h4>Abstract</h4><p>The paper shows that growers you follow sell less after disclosure.</p>",
    "<h4>Abstract</h4><p>The paper shows that firms you follow sell less after disclosure.</p>",
    "<h4>Abstract</h4><p>Notaries lost repeat clients when login codes delayed court filings.</p>",
    "<h4>Abstract</h4><p>Shippers lost repeat buyers when login codes delayed orchard releases.</p>",
    "<h4>Abstract</h4><p>Credit demand fell after the statute.</p>",
    "<h4>Abstract</h4><p>Account openings fell after the cookie ban.</p>",
    "<h4>Abstract</h4><p>Loan accounts rose after the stamp.</p>",
    "<h4>Abstract</h4><p>Rates fell after the funding shock.</p>",
    "<h4>Abstract</h4><p>Repeat buyers fell after disclosure.</p>",
    "<h4>Abstract</h4><p>Issuance fell after the privacy rule.</p>",
    "<h4>Abstract</h4><p>Login counts fell after the statute.</p>",
    "<h4>Abstract</h4><p>Sales rose after the nod.</p>",
    "<h4>Abstract</h4><p>Sales rose after the funding shock.</p>",
    "<h4>Abstract</h4><p>Sales rose after disclosure.</p>",
    "<h4>Abstract</h4><p>Bank demand rose after the nod.</p>",
    "<h4>Abstract</h4><p>Firm volumes fell after the swipe.</p>",
    "<h4>Abstract</h4><p>Login rates fell after the nod.</p>",
    "<h4>Abstract</h4><p>Consent rates rose after the swipe.</p>",
    "<h4>Abstract</h4><p>Checking accounts changed after the stamp.</p>",
    "<h4>Abstract</h4><p>Issuance rose after the nod.</p>",
    "<h4>Abstract</h4><p>Households accept cookies after a statute.</p>",
    "<h4>Abstract</h4><p>Cookie banners changed demand.</p>",
    "<h4>Abstract</h4><p>We will study whether mill volumes fall after disclosure.</p>",
    "<h4>Abstract</h4><p>We will study whether chandler volumes fall after disclosure.</p>",
    "<h4>Abstract</h4><p>Banks permit cookies on their customer portals.</p>",
    "<h4>Abstract</h4><p>Households keep cookies after a login.</p>",
    "<h4>Abstract</h4><p>Banks use cookies after consent.</p>",
    "<h4>Abstract</h4><p>Cookie banners changed prices.</p>",
    "<h4>Abstract</h4><p>Cookie banners change demand after the nod.</p>",
    "<h4>Abstract</h4><p>Cookie banners raise prices after the stamp.</p>",
    "<h4>Abstract</h4><p>Waits grew on the portal.</p>",
    "<h4>Abstract</h4><p>Waits grew at the portals after the swipe.</p>",
    "<h4>Abstract</h4><p>Balances fell after the cookie banners.</p>",
    "<h4>Abstract</h4><p>Balances fell beside the cookie banners.</p>",
    "<h4>Abstract</h4><p>Cookie bans changed demand until cookie banners changed prices.</p>",
    "<h4>Abstract</h4><p>Balances fell after the swipe.</p>",
    "<h4>Abstract</h4><p>Waits grew after the stamp.</p>",
    "<h4>Abstract</h4><p>Prices fell after the chime.</p>",
    "<h4>Abstract</h4><p>Demand fell after the nod.</p>",
    "<h4>Abstract</h4><p>We will study whether sales fell after the statute.</p>",
    "<h4>Abstract</h4><p>Credit demand rose after the nod.</p>",
    "<h4>Abstract</h4><p>Banks check cookie consent before checkout.</p>",
    "<h4>Abstract</h4><p>Banks check device cookies during account login.</p>",
    "<h4>Abstract</h4><p>Banks record cookie preference after a quote.</p>",
    "<h4>Abstract</h4><p>Banks update cookie banners after a statute.</p>",
    "<h4>Abstract</h4><p>Portals require cookies after a consent statute.</p>",
    "<h4>Abstract</h4><p>Margins fell after the chime.</p>",
    "<h4>Abstract</h4><p>Wages fell after the nod.</p>",
    "<h4>Abstract</h4><p>Spreads fell after the swipe.</p>",
    "<h4>Abstract</h4><p>We will study whether balances fell after the statute.</p>",
    "<h4>Abstract</h4><p>Banks review cookie banners after a statute.</p>",
    "<h4>Abstract</h4><p>Yields fell after the chime.</p>",
    "<h4>Abstract</h4><p>Turnover fell after the nod.</p>",
    "<h4>Abstract</h4><p>Withdrawals rose after the swipe.</p>",
    "<h4>Abstract</h4><p>Arrears grew after the stamp.</p>",
    "<h4>Abstract</h4><p>Overdrafts rose after the chime.</p>",
    "<h4>Abstract</h4><p>Defaults rose after the nod.</p>",
    "<h4>Abstract</h4><p>Purchases fell after the swipe.</p>",
    "<h4>Abstract</h4><p>Cookies used by banks to track repeat visits.</p>",
    "<h4>Abstract</h4><p>Cookies used by banks to quote households.</p>",
    "<h4>Abstract</h4><p>Cookies used by publishers to track repeat visits.</p>",
    "<h4>Abstract</h4><p>Cookies used by insurers to track repeat buyers.</p>",
    "<h4>Abstract</h4><p>Cookies are used by firms after consent.</p>",
    "<h4>Abstract</h4><p>Tracking cookies are used by households after consent.</p>",
    "<h4>Abstract</h4><p>We will ask whether cookie consent changed demand.</p>",
    "<h4>Abstract</h4><p>We will study whether sales fell at the bank after the statute.</p>",
    "<h4>Abstract</h4><p>We will examine whether cookie consent fell and demand rose.</p>",
    "<h4>Abstract</h4><p>We will study whether volumes fell at the portal after disclosure.</p>",
    "<h4>Abstract</h4><p>Rents fell after the chime.</p>",
    "<h4>Abstract</h4><p>Deposits rose after the nod.</p>",
    "<h4>Abstract</h4><p>Invoices fell after the swipe.</p>",
    "<h4>Abstract</h4><p>Chargebacks rose after the stamp.</p>",
    "<h4>Abstract</h4><p>Shipments fell after the chime.</p>",
    "<h4>Abstract</h4><p>Quotes fell after the nod.</p>",
    "<h4>Abstract</h4><p>Applications rose after the swipe.</p>",
    "<h4>Abstract</h4><p>We will study whether rents fell after the statute.</p>",
    "<h4>Abstract</h4><p>Cookies used by banks quote households.</p>",
    "<h4>Abstract</h4><p>Marketplaces require cookies during 2024.</p>",
    "<h4>Abstract</h4><p>Transfers fell after the chime.</p>",
    "<h4>Abstract</h4><p>Transfers rose after the nod.</p>",
    "<h4>Abstract</h4><p>Closings fell after the nod.</p>",
    "<h4>Abstract</h4><p>Closings fell after the swipe.</p>",
    "<h4>Abstract</h4><p>Openings rose after the stamp.</p>",
    "<h4>Abstract</h4><p>Openings fell after the chime.</p>",
    "<h4>Abstract</h4><p>Fraud fell after the chime.</p>",
    "<h4>Abstract</h4><p>Spending fell after the nod.</p>",
    "<h4>Abstract</h4><p>Costs rose after the swipe.</p>",
    "<h4>Abstract</h4><p>We will study whether transfers fell after the statute.</p>",
    "<h4>Abstract</h4><p>Settlements fell after the chime.</p>",
    "<h4>Abstract</h4><p>Disputes rose after the nod.</p>",
    "<h4>Abstract</h4><p>Disputes rose after the chime.</p>",
    "<h4>Abstract</h4><p>Churn rose after the stamp.</p>",
    "<h4>Abstract</h4><p>Capital fell after the chime.</p>",
    "<h4>Abstract</h4><p>Capital fell after the nod.</p>",
    "<h4>Abstract</h4><p>Inflation rose after the nod.</p>",
    "<h4>Abstract</h4><p>Failures grew after the swipe.</p>",
    "<h4>Abstract</h4><p>Failures rose after the chime.</p>",
    "<h4>Abstract</h4><p>Visits fell after the stamp.</p>",
    "<h4>Abstract</h4><p>Visits fell after the swipe.</p>",
    "<h4>Abstract</h4><p>Savings fell after the nod.</p>",
    "<h4>Abstract</h4><p>Ownership changed after the nod.</p>",
    "<h4>Abstract</h4><p>Buys fell after the swipe.</p>",
    "<h4>Abstract</h4><p>We will study whether settlements fell after the statute.</p>",
    "<h4>Abstract</h4><p>We will study whether disputes rose after the statute.</p>",
    "<h4>Abstract</h4><p>We will study whether churn rose after the reform.</p>",
    "<h4>Abstract</h4><p>Fees fell after the chime.</p>",
    "<h4>Abstract</h4><p>Remittances fell after the nod.</p>",
    "<h4>Abstract</h4><p>We will study whether fees fell after the statute.</p>",
    "<h4>Abstract</h4><p>We will study whether remittances fell after disclosure.</p>",
    "<h4>Abstract</h4><p>The fees fell after the chime.</p>",
    "<h4>Abstract</h4><p>The sales rose after the nod.</p>",
    "<h4>Abstract</h4><p>The premiums rose after the nod.</p>",
    "<h4>Abstract</h4><p>The refunds grew after the swipe.</p>",
    "<h4>Abstract</h4><p>Interest fell after the chime.</p>",
    "<h4>Abstract</h4><p>Coupons rose after the nod.</p>",
    "<h4>Abstract</h4><p>We will study whether interest fell after the statute.</p>",
    "<h4>Abstract</h4><p>Municipal bond spreads fell after the statute.</p>",
    "<h4>Abstract</h4><p>Pension fund withdrawals rose after the funding shock.</p>",
    "<h4>Abstract</h4><p>Payment verification required by correspondent banks raises the cost of cross-border remittances. Identity verification by banks reduces fraud in retail payments and changes who can open an account. Cookie consent changes measured demand after a privacy statute.</p>",
    "<h4>Abstract</h4><p>Payment verification required by correspondent banks raises the cost of cross-border remittances. We ask whether identity checks and cookie consent change who can open an account, and whether households denied a transfer delay purchases after a funding shock in the merchant panel.</p>",
    "<h4>Abstract</h4><p>The liquidity fell after the chime.</p>",
    "<h4>Abstract</h4><p>The interest fell after the chime.</p>",
    "<h4>Abstract</h4><p>The leverage rose after the nod.</p>",
    "<h4>Abstract</h4><p>The solvency fell after the swipe.</p>",
    "<h4>Abstract</h4><p>The duration grew after the stamp.</p>",
    "<h4>Abstract</h4><p>The premia rose after the nod.</p>",
    "<h4>Abstract</h4><p>The markup fell after the stamp.</p>",
    "<h4>Abstract</h4><p>The coupon rose after the nod.</p>",
    "<h4>Abstract</h4><p>The card spend fell after the swipe.</p>",
    "<h4>Abstract</h4><p>The payroll tax rose after the chime.</p>",
    "<h4>Abstract</h4><p>This demand fell after the chime.</p>",
    "<h4>Abstract</h4><p>Repeat readers rose after the chime.</p>",
    "<h4>Abstract</h4><p>Inventories fell after the stamp.</p>",
    "<h4>Abstract</h4><p>Orders rose after the chime.</p>",
    "<h4>Abstract</h4><p>Delinquencies rose after the swipe.</p>",
    "<h4>Abstract</h4><p>Originations fell after the stamp.</p>",
    "<h4>Abstract</h4><p>Writeoffs rose after the chime.</p>",
    "<h4>Abstract</h4><p>Inventories fell after the nod.</p>",
    "<h4>Abstract</h4><p>Borrowings fell after the nod.</p>",
    "<h4>Abstract</h4><p>Grants fell after the nod.</p>",
    "<h4>Abstract</h4><p>Yields on gilts fell after the chime.</p>",
    "<h4>Abstract</h4><p>The velocity rose after the swipe.</p>",
    "<h4>Abstract</h4><p>This unemployment fell after the swipe.</p>",
    "<h4>Abstract</h4><p>This surplus rose after the stamp.</p>",
    "<h4>Abstract</h4><p>The dilution fell after the stamp.</p>",
    "<h4>Abstract</h4><p>The impairment rose after the chime.</p>",
    "<h4>Abstract</h4><p>The overhang fell after the swipe.</p>",
    "<h4>Abstract</h4><p>The concentration rose after the chime.</p>",
    "<h4>Abstract</h4><p>This utilization fell after the nod.</p>",
    "<h4>Abstract</h4><p>The layoffs rose after the chime.</p>",
    "<h4>Abstract</h4><p>This foreclosure rose after the nod.</p>",
    "<h4>Abstract</h4><p>The arrearage grew after the stamp.</p>",
    "<h4>Abstract</h4><p>The buffer fell after the chime.</p>",
    "<h4>Abstract</h4><p>The ceiling fell after the stamp.</p>",
    "<h4>Abstract</h4><p>The exposure fell after the stamp.</p>",
    "<h4>Abstract</h4><p>The bonds fell after the swipe.</p>",
    "<h4>Abstract</h4><p>A survey finds that cookies on the portal lower sales after disclosure.</p>",
    "<h4>Abstract</h4><p>The ticks fell after the swipe.</p>",
    "<h4>Abstract</h4><p>The anchor fell after the chime.</p>",
    "<h4>Abstract</h4><p>This roof rose after the swipe.</p>",
    "<h4>Abstract</h4><p>This lot rose after the nod.</p>",
    "<h4>Abstract</h4><p>The handle fell after the stamp.</p>",
    "<h4>Abstract</h4><p>The range fell after the swipe.</p>",
    "<h4>Abstract</h4><p>This band rose after the nod.</p>",
    "<h4>Abstract</h4><p>The span fell after the stamp.</p>",
    "<h4>Abstract</h4><p>The discount fell after the chime.</p>",
    "<h4>Abstract</h4><p>The level fell after the nod.</p>",
    "<h4>Abstract</h4><p>The trend rose after the stamp.</p>",
    "<h4>Abstract</h4><p>This cycle fell after the chime.</p>",
    "<h4>Abstract</h4><p>The bid fell after the swipe.</p>",
    "<h4>Abstract</h4><p>This resistance rose after the nod.</p>",
    "<h4>Abstract</h4><p>The figure fell after the stamp.</p>",
    "<h4>Abstract</h4><p>This mile rose after the chime.</p>",
    "<h4>Abstract</h4><p>This headroom fell after the chime.</p>",
    "<h4>Abstract</h4><p>The slope fell after the nod.</p>",
    "<h4>Abstract</h4><p>The depth fell after the chime.</p>",
    "<h4>Abstract</h4><p>The variance rose after the stamp.</p>",
    "<h4>Abstract</h4><p>The ask fell after the swipe.</p>",
    "<h4>Abstract</h4><p>The offer fell after the swipe.</p>",
    "<h4>Abstract</h4><p>The sale fell after the swipe.</p>",
    "<h4>Abstract</h4><p>The turnover fell after the stamp.</p>",
    "<h4>Abstract</h4><p>The ratio fell after the stamp.</p>",
    "<h4>Abstract</h4><p>This median rose after the nod.</p>",
    "<h4>Abstract</h4><p>The skew rose after the nod.</p>",
    "<h4>Abstract</h4><p>This kurtosis fell after the chime.</p>",
    "<h4>Abstract</h4><p>The drift fell after the stamp.</p>",
    "<h4>Abstract</h4><p>The lag rose after the swipe.</p>",
    "<h4>Abstract</h4><p>This weight fell after the nod.</p>",
    "<h4>Abstract</h4><p>The passthrough fell after the swipe.</p>",
    "<h4>Abstract</h4><p>This pass-through rose after the chime.</p>",
    "<h4>Abstract</h4><p>This correlation rose after the chime.</p>",
    "<h4>Abstract</h4><p>The covariance fell after the stamp.</p>",
    "<h4>Abstract</h4><p>This elasticity rose after the nod.</p>",
    "<h4>Abstract</h4><p>The autocorrelation rose after the chime.</p>",
    "<h4>Abstract</h4><p>This heteroskedasticity fell after the stamp.</p>",
    "<h4>Abstract</h4><p>The undershoot rose after the nod.</p>",
    "<h4>Abstract</h4><p>The shock rose after the nod.</p>",
    "<h4>Abstract</h4><p>This hazard fell after the stamp.</p>",
    "<h4>Abstract</h4><p>The herfindahl fell after the swipe.</p>",
    "<h4>Abstract</h4><p>This gini rose after the chime.</p>",
    "<h4>Abstract</h4><p>The spike fell after the stamp.</p>",
    "<h4>Abstract</h4><p>This peak rose after the nod.</p>",
    "<h4>Abstract</h4><p>The take-up fell after the swipe.</p>",
    "<h4>Abstract</h4><p>This uptake rose after the chime.</p>",
    "<h4>Abstract</h4><p>This dip rose after the chime.</p>",
    "<h4>Abstract</h4><p>The trough fell after the stamp.</p>",
    "<h4>Abstract</h4><p>The endogeneity rose after the nod.</p>",
    "<h4>Abstract</h4><p>This exogeneity fell after the chime.</p>",
    "<h4>Abstract</h4><p>The cointegration fell after the stamp.</p>",
    "<h4>Abstract</h4><p>This stationarity fell after the swipe.</p>",
    "<h4>Abstract</h4><p>This hurst rose after the nod.</p>",
    "<h4>Abstract</h4><p>This overshoot rose after the chime.</p>",
    "<h4>Abstract</h4><p>The shortfall fell after the stamp.</p>",
    "<h4>Abstract</h4><p>This serialcorrelation rose after the chime.</p>",
    "<h4>Abstract</h4><p>The crosscorrelation fell after the stamp.</p>",
    "<h4>Abstract</h4><p>Cookies on the portal lower sales after disclosure.</p>",
    "<h4>Abstract</h4><p>The paper shows that cookies on the portal lower sales after disclosure.</p>",
    "<h4>Abstract</h4><p>Households who refuse cookies on the portal spend less after disclosure.</p>",
])
def test_a_real_abstract_that_uses_ordinary_words_is_kept(naps, body) -> None:
    """access、denied、human、robot、challenge 和 verification 是论文里的普通用词，不能因为报错页也用这些词就丢掉摘要。"""
    text = f'<div class="publication-sidebar__tags">BIS Working Paper 1400</div><div class="text__component">{body}</div>'
    session = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, text=text)))
    with session, bis.BisClient(session) as client:
        detail = client.fetch_detail("/publ/work1400", "https://www.bis.org/publications/costs")
    assert detail.has_summary and not detail.error_page
    shown = (detail.abstract + detail.focus).lower()
    assert any(word in shown for word in (
        "access", "human capital", "robot adoption", "challenge", "verification",
        "cookie", "javascript", "retailer", "household", "bank", "investor", "payment",
        "marketplace", "merchant", "depositor", "saver", "exporter", "insurer",
        "device", "privacy", "website", "grew", "reduces", "choices",
        "wait times", "scans", "shortly", "rationed", "give us", "bulletin",
        "platform", "issuer", "filings", "publishers", "sample",
        "atm", "portal", "buyer", "panel", "handset",
        "farm", "municipal", "pension", "customs",
        "queues", "survey", "disclosure", "statute",
        "payrolls", "landlords", "growers", "sell less",
        "notaries", "orchard", "clients", "accounts", "demand", "issuance", "rates",
        "sales", "volumes", "households", "banners", "prices", "waits", "balances", "chandler",
        "margins", "wages", "spreads", "yields", "turnover", "withdrawals",
        "arrears", "overdrafts", "defaults", "purchases",
        "rents", "deposits", "invoices", "chargebacks", "shipments", "quotes", "applications",
        "transfers", "closings", "openings", "fraud", "spending", "costs",
        "settlements", "disputes", "churn", "capital", "inflation", "failures",
        "visits", "savings", "ownership", "buys", "fees", "remittances",
        "interest", "coupons", "premiums", "refunds",
        "liquidity", "leverage", "solvency", "duration", "premia", "markup",
        "coupon", "spend", "payroll", "demand", "remittances",
        "readers", "inventories", "orders", "delinquencies", "originations",
        "writeoffs", "borrowings", "grants", "yields", "gilts", "velocity",
        "unemployment", "surplus", "dilution", "impairment",
        "overhang", "concentration", "utilization", "layoffs",
        "foreclosure", "arrearage", "buffer", "ceiling",
        "exposure", "bonds", "portal", "sales", "ticks", "anchor", "roof",
        "lot", "handle", "range", "band", "span", "discount",
        "level", "trend", "cycle", "bid", "resistance",
        "figure", "mile", "headroom", "slope", "depth",
        "variance", "ask", "offer", "sale", "turnover",
        "ratio", "median", "skew", "kurtosis", "drift",
        "lag", "weight", "passthrough", "pass-through",
        "correlation", "covariance", "elasticity",
        "autocorrelation", "heteroskedasticity", "undershoot", "shock",
        "hazard", "herfindahl", "gini", "spike", "peak", "take-up",
        "uptake", "dip", "trough",
        "endogeneity", "exogeneity", "cointegration", "stationarity", "hurst",
        "overshoot", "shortfall", "serialcorrelation", "crosscorrelation",
        "portal", "cookies"))


def test_a_redirect_away_from_bis_is_not_followed(naps) -> None:
    """跳转目标由对方的网站说了算：不跟到别处去，更不能替它去访问内网地址。"""
    asked = []

    def handler(request):
        asked.append(request.url.host)
        if request.url.host == "www.bis.org":
            return httpx.Response(302, headers={"Location": "http://169.254.169.254/latest"})
        return httpx.Response(200, text='<div class="text__component"><p>' + "Internal answer. " * 20 + "</p></div>")

    session = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    with session, bis.BisClient(session) as client:
        assert client.fetch_detail("/publ/work1400", "https://www.bis.org/publications/x") == bis.PaperDetail()
        assert client.fetch_detail("/publ/work1400") == bis.PaperDetail()
        with pytest.raises(httpx.RequestError, match="169.254.169.254"):
            client.fetch_list()
    assert set(asked) == {"www.bis.org"} and not naps, "这不是暂时的故障，不必重试"


def test_listing_that_changes_midway_is_read_again(naps) -> None:
    """BIS 正好在翻页途中发布新论文：重走一遍，而不是等下周。"""
    odd = _card(series=None, title="Without a number")
    before = _listing(_card("2"), odd, total=3, last_page=1)
    after = [_listing(_card("3"), _card("2"), odd, total=4, last_page=1), _listing(_card("1"), total=4, last_page=1)]
    session, calls = _scripted(httpx.Response(200, text=before), httpx.Response(200, text=after[1]),
                               httpx.Response(200, text=after[0]), httpx.Response(200, text=after[1]))
    with session, bis.BisClient(session) as client:
        assert [s.series for s in client.fetch_list()] == ["3", "2", "1"]
        assert len(client.unreadable) == 1, "第一遍读到的不能再算一次"
    assert len(calls) == 4
