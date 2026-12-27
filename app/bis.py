"""BIS Working Papers 抓取层。

2026-08 下旬 BIS 换了新站（Drupal），旧的 JSON 接口全部 404。现在的来源：

  列表   GET /publications?series[BIS Working Paper]=BIS Working Paper&page=N
         服务端渲染的分页页面，每页 10 张卡片（约 140 页）。卡片上有
         「BIS Working Paper」「No 1396」两个徽章、标题、作者、日期和论文页链接；
         页面写着「Displaying 1 - 10 of 1403」，用来核对有没有抓全。
  论文页 GET /publications/<slug>（slug 里不一定带刊号）
         .text__component 里是 <h4>Focus</h4> ... <h4>Abstract</h4> 四段正文，
         末尾是 JEL / Keywords 两行；侧栏有 JEL 链接，PDF 链接的 title 写着页数。

去重键仍然是 /publ/workNNNN（由卡片上的刊号拼出），和旧站时期入库的记录对得上。
旧接口（下面的 parse_list_payload、parse_abstract_page、merge_doc_json）保留，
只在论文页地址拿不到时兜底，以及给旧测试用。纯 HTTP，无需无头浏览器。
"""
from __future__ import annotations

import gzip
import html
import json
import logging
import os
import re
import mimetypes
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from . import config
from .i18n import _

log = logging.getLogger(__name__)

_PATH_RE = re.compile(r"^/publ/work(\d+)$")
_REACT_PROPS_RE = re.compile(r'data-react-props="([^"]*)"')
# 允许标题标签带属性/多余空白（<h4 class="x">），否则 BIS 一加 class 就会解析出 0 段。
# 同时接受 h2 到 h6：BIS 各期层级不一致，同一页里也会混用。2026-12 实测 WP1381 四个
# 小标题全是 h2，WP1380 是三个 h2 加一个 h3；只认 h3/h4 时四段会静默丢掉三段。
_HEADING_RE = re.compile(r"<h([2-6])(?:\s[^>]*)?>\s*(.*?)\s*</h[2-6]>", re.S | re.I)
# 小标题也可能只是加粗的单独一段（<p><strong>Focus</strong></p>），先归一成标题标签。
# 只认已知的板块名，正文里的加粗词不受影响。
_BOLD_HEADING_RE = re.compile(
    r"<p[^>]*>\s*<(strong|b)(?:\s[^>]*)?>\s*(focus|contributions?|findings?|abstract)\s*:?\s*</\1>\s*:?\s*</p>",
    re.I,
)
_BR_RE = re.compile(r"<br\s*/?>", re.I)
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")

# content 尾部的两行元信息。
# BIS 各期用词不统一，实际见过 "JEL Codes:" / "JEL classification:" / "JEL Classifications:" /
# "JEL classification numbers:"，都要认，否则会静默丢掉 JEL（进而影响优先级排序）。
# "JEL:" 的裸写法也要认，否则整行会漏进 Abstract 正文
_JEL_LINE_RE = re.compile(r"JEL(?:\s+(?:codes?|classifications?))?(?:\s+(?:codes?|numbers?))?\s*:\s*(.+)", re.I)
_KEYWORDS_LINE_RE = re.compile(r"Key\s*words?\s*:\s*(.+)", re.I)

# 早年的论文，BIS 把这句放在摘要的位置；后面有时跟着真正的摘要，有时什么都没有。
# 写法有「Abstract of BIS Working Papers No. 162」「BIS Working Papers No 453: 」，也有只剩一个句点的
_PLACEHOLDER_RE = re.compile(r"^(?:(?:Abstract of )?BIS Working Papers?\s+No\.?\s*\d+)?[\s.:]*", re.I)
# 整段只是「by 作者」「Author: 作者」，或者标题加日期：“Bad bank resolutions and bank lending”, January 2020.
_NO_EXCERPT_RE = re.compile(r"(?-i:by )[A-Z]|Authors?\s*:|[\"“][^\"”]+[\"”],?\s+[A-Z][a-z]+ \d{4}\.?$", re.I)
# 控制字符会被终端当成指令；零宽字符、软连字符和改变书写方向的字符看不见，却让搜索和比较对不上。
# WP1268 的摘要里是 "Fi\x02nance"，WP1256 开头有一个 BOM
_INVISIBLE_RE = re.compile("[\x00-\x08\x0e-\x1b\x7f-\x84\x86-\x9f\u00ad\u200b\u200e\u200f\u202a-\u202e\u2060\u2066-\u2069\ufeff]")

_SECTION_ALIASES = {
    "focus": "focus",
    "contribution": "contribution",
    "contributions": "contribution",
    "findings": "findings",
    "finding": "findings",
    "abstract": "abstract",
}


# ---------------------------------------------------------------- 数据结构
@dataclass
class PaperStub:
    """列表接口给出的轻量条目——用于"有没有新论文"的判断。"""

    path: str                       # /publ/work1369
    series: str                     # 1369
    title: str
    authors: list[str] = field(default_factory=list)
    pub_date: str = ""              # YYYY-MM-DD
    source_url: str = ""            # 新站论文页；旧站接口来的条目为空
    teaser: str = ""                # 列表卡片上的截断摘要，论文页抓不到时顶上
    twins: list["PaperStub"] = field(default_factory=list)  # 同一刊号下没有采用的其他条目

    @property
    def abstract_url(self) -> str:
        return self.source_url or config.BIS_ABSTRACT_URL.format(path=self.path)

    @property
    def pdf_url(self) -> str:
        # 新站的 PDF 地址推不出来，要等抓论文页时从链接里拿（PaperDetail.pdf_url）
        return "" if self.source_url else config.BIS_PDF_URL.format(path=self.path)


@dataclass
class PaperDetail:
    """摘要页 + 元数据接口合并后的完整记录。"""

    focus: str = ""
    contribution: str = ""
    findings: str = ""
    abstract: str = ""
    jel_codes: list[str] = field(default_factory=list)
    keywords: list[str] = field(default_factory=list)
    topics: list[str] = field(default_factory=list)   # 侧栏的 Topics；2026-08 改版后 BIS 不再给关键词
    teaser: str = ""                # 页面元数据里的短摘要，正文读不到时顶上，不算抓到了摘要
    pub_date: str = ""              # 页面元数据里的日期，只在列表没给出日期时用
    pdf_pages: int | None = None
    pdf_size_kb: int | None = None
    pdf_url: str = ""               # 新站论文页上的 PDF 链接
    series: str = ""                # 新站论文页侧栏标明的刊号，用来核对抓到的是不是这篇
    moved_to: str = ""              # 旧地址被 BIS 跳到了别的论文时，那篇的刊号（此时其余字段为空）
    authors: list[str] = field(default_factory=list)
    error_page: bool = False        # 200 页其实是维护、拒绝访问或人机验证，不是这篇论文

    @property
    def has_summary(self) -> bool:
        return bool(self.focus or self.findings or self.abstract)


# ---------------------------------------------------------------- 纯函数：解析
def _clean(fragment: str) -> str:
    """HTML 片段 -> 干净纯文本。"""
    return plain_line(html.unescape(_TAG_RE.sub(" ", fragment)))


def _split_csv(value: str) -> list[str]:
    """逗号（个别论文用分号）分隔的一行。句末的句号不属于最后一项。"""
    items = [p.strip() for p in re.split(r"[;]" if ";" in value else r"[,]", value) if p.strip()]
    if items and items[-1].count(".") == 1:
        items[-1] = items[-1].rstrip(".")
    return items


def excerpt(text: str) -> str:
    """短摘要去掉「Abstract of BIS Working Papers No 411」这类开头；剩下的不像摘要就返回空串。"""
    text = _PLACEHOLDER_RE.sub("", plain_line(text), count=1)
    # 有些卡片直接截自论文页正文，开头带着小标题
    text = re.sub(r"^(?:Focus|Abstract)\s+(?=[A-Z])", "", text)
    return "" if len(text) < 40 or _NO_EXCERPT_RE.match(text) else text


def plain_line(value: Any) -> str:
    """一行干净的文字：没有看不见的字符，空白只留一个空格。"""
    return _WS_RE.sub(" ", _INVISIBLE_RE.sub("", str(value or ""))).strip()


def _plain(value: Any) -> str:
    """接口返回的字段统一解码 HTML 实体。

    BIS 的 JSON 里姓名和标题带着未解码的数字实体（Ger&#353;l 应为 Geršl，
    K&#305;sac&#305;ko&#287;lu 应为 Kısacıkoğlu）。原样落库的话，页面上直接
    显示成一串实体码，导出的 BibTeX 更糟——& 和 # 都是 LaTeX 保留字符，
    条目会编译不过，或者静默产出 'Ger353l' 这种乱码姓名进参考文献表。
    全库 1369 篇里有 45 篇受影响。
    """
    return plain_line(html.unescape(str(value or "")))


def _names(raw: Any) -> list[str]:
    """作者列表：解码实体、去空。

    注意顺序不可信 —— BIS 接口返回的顺序与 PDF 封面署名顺序常常不一致，
    引用格式请以总结 JSON 的 citation 字段为准（见 app/main.py 的
    _authors_from_citation）。
    """
    return [
        name
        for a in (raw or [])
        if isinstance(a, dict) and (name := _plain(a.get("name")))
    ]


def extract_react_content(page_html: str) -> str | None:
    """从摘要页 HTML 中取出 data-react-props 里的 content 字段。"""
    for match in _REACT_PROPS_RE.finditer(page_html):
        try:
            payload = json.loads(html.unescape(match.group(1)))
        except (json.JSONDecodeError, ValueError):
            continue
        found = _find_content(payload)
        if found:
            return found
    return None


def _find_content(node: Any, _depth: int = 0) -> str | None:
    """在任意嵌套的 JSON 里深搜正文 content 字段。

    优先取带小标题的（四段式俱全），但**退而求其次也接受没有小标题的正文** ——
    否则 BIS 换个排版就会把 Abstract / JEL / Keywords 一并丢掉。
    """
    best_fallback: str | None = None

    def walk(n: Any, depth: int) -> str | None:
        nonlocal best_fallback
        if depth > 12:
            return None
        if isinstance(n, dict):
            value = n.get("content")
            if isinstance(value, str) and value.strip():
                if _HEADING_RE.search(value):
                    return value
                if best_fallback is None and len(value) > 200:
                    best_fallback = value
            for child in n.values():
                hit = walk(child, depth + 1)
                if hit:
                    return hit
        elif isinstance(n, list):
            for child in n:
                hit = walk(child, depth + 1)
                if hit:
                    return hit
        return None

    return walk(node, _depth) or best_fallback


def _absorb_trailer(detail: PaperDetail, body: str) -> str:
    """从一段 HTML 里摘出 JEL / Keywords 两行，返回剩余的正文。

    BIS 有时把两行放在各自的 <p> 里，有时用 <br> 挤在同一个 <p> 里。早年的页面还会在
    一行写满时插 <br>，关键词因此断成两行，所以紧跟在后面的短行要接回去。
    """
    kept: list[str] = []
    for para in re.split(r"</p>|<p[^>]*>", body, flags=re.I):
        name, value = "", ""
        for text in filter(None, (_clean(line) for line in _BR_RE.split(para))):
            jel, keywords = _JEL_LINE_RE.match(text), _KEYWORDS_LINE_RE.match(text)
            if jel:
                name, value = "jel_codes", jel.group(1)
            elif keywords:
                name, value = "keywords", keywords.group(1)
            elif (name == "keywords" and len(text) < 100) or (name and re.match(r"[A-Z]\d{1,2}\b", text)):
                value = f"{value} {text}"
            else:
                name = ""
                kept.append(text)
            if name:
                setattr(detail, name, _split_csv(value))
    return " ".join(kept).strip()


def parse_sections(content_html: str) -> PaperDetail:
    """把 content HTML 切成 Focus / Contribution / Findings / Abstract。"""
    detail = PaperDetail()
    content_html = _BOLD_HEADING_RE.sub(r"<h4>\2</h4>", content_html)
    # 网页编辑器会留下空的标题标签：当它不存在，后面的正文仍属于前一个板块
    content_html = _HEADING_RE.sub(lambda heading: heading.group(0) if _clean(heading.group(2)) else " ", content_html)
    headings = list(_HEADING_RE.finditer(content_html))

    # 完全没有小标题：整段当 Abstract 处理，至少把摘要和 JEL/关键词救回来
    if not headings:
        detail.abstract = _absorb_trailer(detail, content_html)
        if detail.abstract:
            log.info(_("Body has no section headings; stored as the abstract"))
        return detail

    # 第一个小标题之前不该有正文；有就说明有标题没认出来，内容会丢
    preface = _clean(content_html[:headings[0].start()])
    if len(preface) > 80:
        log.warning(_("Text before the first recognized heading was dropped: %.80s"), preface)

    bodies: dict[str, str] = {}
    current, current_level = "", 0            # 正在收的板块，以及它的标题级别
    for heading, following in zip(headings, [*headings[1:], None]):
        level, name = int(heading.group(1)), _clean(heading.group(2)).lower().rstrip(":").strip()
        part = content_html[heading.end():following.start() if following else None]
        if name in _SECTION_ALIASES:
            current, current_level = _SECTION_ALIASES[name], level
        elif current and level > current_level:
            # 比板块标题低一级的，是板块里自己的小标题，正文留在这个板块
            part = f"<p>{heading.group(2)}</p>{part}"
        else:
            current = ""
            # BIS 改版新增/改名板块时要有声音，不能静默丢弃
            if name != "summary":
                log.warning(_("Skipped unknown section %r (BIS may have changed its layout)"), name)
            continue
        # 同一个小标题出现两次：接在后面。整段重复的不接，页面有时给手机另放一份
        if _clean(part) not in _clean(bodies.setdefault(current, "")):
            bodies[current] += part

    for key, body in bodies.items():
        setattr(detail, key, _absorb_trailer(detail, body))

    # JEL/Keywords 偶尔落在 Abstract 板块之外，兜底再扫一遍最后一段
    if not detail.jel_codes or not detail.keywords:
        spare = PaperDetail()
        _absorb_trailer(spare, content_html[headings[-1].end():])
        detail.jel_codes = detail.jel_codes or spare.jel_codes
        detail.keywords = detail.keywords or spare.keywords
    return detail


def parse_abstract_page(page_html: str) -> PaperDetail:
    content = extract_react_content(page_html)
    if not content:
        log.warning(_("No react content field on the legacy abstract page"))
        return PaperDetail()
    return parse_sections(content)


_LISTING_TOTAL_RE = re.compile(r"Displaying\s+\d+\s*[-–]\s*\d+\s+of\s+(\d+)", re.I)
_SERIES_BADGE_RE = re.compile(r"No\.?\s*(\d{1,6})", re.I)
_APPENDIX_RE = re.compile(r"\b(?:online\s+)?appendix\b", re.I)
_PDF_PAGES_RE = re.compile(r"PDF\s*\((\d+)\s+Pages?\)", re.I)
_PAGE_SERIES_RE = re.compile(r"BIS\s+Working\s+Paper\s+(\d+)", re.I)
_PDF_SERIES_RE = re.compile(r"/working-paper-(\d+)-")


def _listing_date(text: str) -> str:
    """卡片日期 "13 Nov 2026" -> "2026-11-13"。认不出就留空，不为一个日期拖垮整次检查。"""
    text = _WS_RE.sub(" ", text).strip().replace("Sept ", "Sep ")
    for fmt in ("%d %b %Y", "%d %B %Y"):
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            continue
    log.warning(_("Unrecognized date on a listing card: %r"), text)
    return ""


def _teaser(card: Any) -> str:
    """列表卡片上约 250 字符的截断摘要。早年论文只有一句「Abstract of BIS Working Papers No. 04」，不算。"""
    node = card.select_one(".card-description")
    return excerpt(node.get_text(" ", strip=True)) if node else ""


def _same_host(url: str) -> bool:
    """是 BIS 自己的网页地址。协议也要核对：javascript://www.bis.org/ 的主机名同样对得上。

    浏览器把反斜杠当斜杠：https://evil.example\\@www.bis.org/ 在这里读成 BIS，点开却是别的网站。
    """
    try:
        parsed = urlparse(url)
        return (parsed.scheme in ("http", "https") and "\\" not in url and "@" not in parsed.netloc
                and parsed.hostname == urlparse(config.BIS_BASE).hostname)
    except ValueError:
        return False


def _only_bis(request: httpx.Request) -> None:
    """每一步跳转都要还在 BIS 网站上：别处的页面不可信，也免得被引去访问内网地址。"""
    if not _same_host(str(request.url)):
        raise httpx.RequestError(_("BIS redirected to another site: {host}").format(host=request.url.host), request=request)


def _read_card(card: Any, badges: list[str]) -> PaperStub | None:
    """列表上的一张卡片 -> 论文；附录返回 None。读不出来就报错，由调用方决定要不要紧。"""
    heading, link = card.select_one(".card-heading"), card.select_one("a.card-link[href]")
    # 标题里常混有连续空格和尾空格，不归一的话按原文搜索会漏
    title = plain_line(heading.get_text(" ", strip=True)) if heading else ""
    if not title:
        raise ValueError(_("A BIS listing entry has no title: {entry}").format(entry=link["href"] if link else ", ".join(badges)))
    number = next((m.group(1) for b in badges if (m := _SERIES_BADGE_RE.fullmatch(b))), None)
    if not number:
        if _APPENDIX_RE.search(title):
            return None
        raise ValueError(_("A BIS listing entry has no series number: {title}").format(title=title[:80]))
    if not link:
        raise ValueError(_("A BIS listing entry has no link: {title}").format(title=title[:80]))
    url = urljoin(config.BIS_BASE, link["href"])
    if not _same_host(url):
        raise ValueError(_("A BIS listing entry links to another site: {url}").format(url=url))
    date_node = card.select_one(".card-date")
    return PaperStub(
        path=f"/publ/work{number}",
        series=number,
        title=title,
        authors=[name for a in card.select(".card-author__link") if (name := plain_line(a.get_text(" ")))],
        pub_date=_listing_date(date_node.get_text(" ", strip=True)) if date_node else "",
        source_url=url,
        teaser=_teaser(card),
    )


def parse_publications_page(
    page_html: str, unreadable: list[str] | None = None
) -> tuple[list[PaperStub], int, int, int]:
    """新站列表页 -> (本页论文, 页面声称的总条数, 最后一页的页码, 本页附录条数)。

    附录（online appendix）在列表里单独成卡、没有刊号，只计数不当论文。
    其他读不出来的卡片：给了 unreadable 就把原因记进去、接着读别的，没给就报错。
    """
    soup = BeautifulSoup(page_html, "html.parser")
    total_text = soup.find(string=_LISTING_TOTAL_RE)
    if not total_text:
        raise ValueError(_("BIS listing has no recognizable 'Displaying ... of N' total; the page layout may have changed"))
    total = int(_LISTING_TOTAL_RE.search(str(total_text)).group(1))
    last = soup.select_one(".pager__item--last a[href]")
    last_match = re.search(r"[?&]page=(\d+)", last["href"]) if last else None
    last_page = int(last_match.group(1)) if last_match else 0

    stubs: list[PaperStub] = []
    supplements = failed = 0
    for card in soup.select(".card-wrapper"):
        badges = [b.get_text(" ", strip=True) for b in card.select(".card-header .badge")]
        if "BIS Working Paper" not in badges:
            continue
        try:
            stub = _read_card(card, badges)
        except ValueError as exc:
            if unreadable is None:
                raise
            unreadable.append(str(exc))
            failed += 1
            continue
        if stub is None:
            supplements += 1
        else:
            stubs.append(stub)
    if total and not (stubs or supplements or failed):
        raise ValueError(_("No papers could be parsed from a BIS listing page; the page layout may have changed"))
    return stubs, total, last_page, supplements


def _sidebar_topics(soup: BeautifulSoup) -> list[str]:
    """侧栏「Topics」标题下面的标签，例如 Inflation、Monetary policy。"""
    for heading in soup.select(".publication-sidebar__heading"):
        if plain_line(heading.get_text(" ")).lower() != "topics":
            continue
        box = heading.find_next_sibling()
        badges = box.select(".badge, .tag__text") if box else []
        return list(dict.fromkeys(t for b in badges if (t := plain_line(b.get_text(" ")))))
    return []


_ERROR_PAGE = (
    "technical difficulties",
    "service unavailable",
    "temporarily unavailable",
    "scheduled maintenance",
    "undergoing maintenance",
    "access denied",
    "you are a human",
    "are you a human",
    "not a robot",
    "unusual traffic",
    "checking your browser",
    "just a moment",
    "403 forbidden",
    "down for repairs",
    "site is down",
)


def _folded(text: str) -> str:
    """Fold case and treat contractions and hyphenated login words as the spaced instruction."""
    folded = (text or "").casefold().replace("’", "'").replace("`", "'")
    folded = folded.replace("don't", "do not").replace("can't", "cannot").replace("won't", "will not")
    folded = folded.replace("we're", "we are").replace("we'll", "we will").replace("you're", "you are")
    folded = re.sub(r"\blog-in\b", "log in", folded)
    folded = re.sub(r"\bsign-in\b", "sign in", folded)
    folded = re.sub(r"\bsign-on\b", "sign on", folded)
    folded = re.sub(r"\bre-login\b", "relogin", folded)
    folded = re.sub(r"\bstand-by\b", "stand by", folded)
    return " ".join(folded.split())


# Challenge pages change their sentence. These marks are the check itself,
# not ordinary abstract words such as "human capital" or "robot adoption".
_CHALLENGE = re.compile(
    r"captcha|"
    r"\bi am (?:a )?human\b|"
    r"human verification|"
    r"complete the challenge|"
    r"challenge below|"
    r"click the box"
)


# A gate page talks to the visitor. A paper abstract does not, even when it
# uses ordinary words such as challenge, access, human, or robot.
_INSTRUCTION = re.compile(
    r"\b(?:please|click|press and hold|stand by)\b|"
    r"\b(?:confirm|verify|prove) (?:that )?(?:you|i) (?:are|am)\b|"
    r"\byou (?:are|can|need)\b|"
    r"\battention required\b|"
    r"\bpardon our interruption\b"
)
_GATE = re.compile(
    r"\b(?:page|publication|request|button|box|captcha|challenge|check|"
    r"browser|proceed|continue|human|person|bot|robot)\b"
)


# A short page is a gate when any sentence instructs the visitor, acknowledges
# a banner, or is an interstitial, browser check, session check, or consent
# notice. A declarative research claim stays even when its subject is not on a
# noun list. `your` alone is not a visitor instruction.
_ACTION = (
    r"enable|allow|accept|decline|deny|refuse|reject|permit|activate|authorize|"
    r"unblock|consent|agree|manage|save|update|review|confirm|turn|switch|"
    r"select|choose|opt|whitelist|close|reload|refresh|customize|customise|"
    r"press|hold"
)
_FEATURE = r"(?:javascript|js|scripts?|scripting|cookies?|local storage|site data|browser)"
_CHECK_GATE = re.compile(
    r"\b(?:security|bot) check\b|"
    r"\bsolve the puzzle\b"
)


def _sentences(folded: str) -> list[str]:
    """Split on sentence ends. A period inside an abbreviation is not a sentence end."""
    guarded = re.sub(
        r"\b(?:i\.e|e\.g|etc|u\.s|no|fig|dr|mr|mrs|ms|vs|al)\.",
        lambda match: match.group(0).replace(".", "\u2024"),
        folded,
    )
    return [
        part.replace("\u2024", ".").strip(" .!?;")
        for part in re.split(r"(?<=[.!?;])\s+", guarded)
        if part.replace("\u2024", ".").strip(" .!?;")
    ]


def _command_core(sentence: str) -> str:
    """Drop a purpose clause or a politeness lead so the verb of a command is first."""
    text = sentence
    text = re.sub(
        r"^(?:to (?:continue|view|see|access|open)(?: this (?:page|site|publication))?,?\s+|"
        r"before \w+,?\s+|"
        r"in order to continue,?\s+|"
        r"continue after (?:you )?(?:enable|enabling|allow|allowing|accept|accepting)\s+)",
        "",
        text,
    )
    for _pass in range(3):
        text = re.sub(r"^(?:please|kindly|simply|just|now|ok,?|do)\s+", "", text)
    text = re.sub(r"^(?:click|tap)(?: here| below)?(?: to)?\s+", "", text)
    text = re.sub(r"^go to \w+ and\s+", "", text)
    return text


def _visitor_instruction(sentence: str) -> bool:
    """The sentence tells the visitor to do something."""
    if _academic_you(sentence) and _research_outcome(sentence):
        return False
    core = _command_core(sentence)
    # A command names its object. An action word followed by another noun is a research noun.
    command = re.match(
        rf"(?:{_ACTION})(?:\s+(?:cookies?|javascript|js|scripts?|scripting|all|them|it|"
        rf"your|the|this|preferences?|settings?|choices?|banner|page|button|"
        rf"to|and|in|on|off|back|non-essential|third-party|local|storage|"
        rf"{_ACTION}))?$",
        core,
    ) or re.match(
        rf"(?:{_ACTION})\s+(?:cookies?|javascript|js|scripts?|scripting|all|them|it|"
        rf"your|the|this|preferences?|settings?|choices?|banner|page|button|"
        rf"to|and|in|on|off|back|non-essential|third-party|local|storage|{_ACTION})\b",
        core,
    )
    if command or re.match(r"(?:click|tap)(?=\s|$)", core):
        return True
    if re.search(r"\b(?:please|kindly)\b", sentence) and re.match(rf"(?:{_ACTION})\b", core) and not _research_declarative(sentence):
        return True
    if (
        re.match(rf"(?:{_ACTION})\b", core)
        and re.search(r"\b(?:cookies?|javascript|js|consent|preferences?)\b", core)
        and not _research_declarative(sentence)
    ):
        return True
    if re.search(r"\bmake sure\b", sentence) and re.search(rf"\b{_FEATURE}\b", sentence):
        return True
    if re.search(
        rf"\b(?:must|should|need to|needs to|have to|has to)\s+(?:be\s+)?"
        rf"(?:{_ACTION}|enabled|allowed|accepted|permitted|activated|switched|turned|on|off|active)\b",
        sentence,
    ) and (
        re.search(r"\b(?:you|users|visitors|customers)\b", sentence)
        or re.search(r"\b(?:this (?:site|page|website)|to (?:view|see|continue|access|open))\b", sentence)
    ):
        return True
    if re.search(r"\bneeds? (?:enabling|accepting|allowing)\b", sentence):
        return True
    if re.search(r"\byou (?:must|should|need to|have to|are asked|agree)\b", sentence):
        return True
    if re.search(rf"\byou (?:{_ACTION}|enabling|allowing|accepting)\b", sentence):
        return True
    if re.search(r"\b(?:ask|asks|need|needs|require|requires) (?:that )?you to\b", sentence):
        return True
    if re.search(r"\bask that you\b", sentence):
        return True
    if re.search(rf"\b(?:asked|asks?) (?:visitors |users |you )?to (?:{_ACTION})\b", sentence):
        return True
    if re.search(r"\b(?:required|must|necessary) to (?:view|see|continue|access|open)\b", sentence):
        return True
    if re.search(r"\b(?:javascript|js|cookies?) enablement required\b|\benablement required\b", sentence):
        return True
    if re.search(r"\bonce (?:javascript|js|cookies?) (?:is|are) (?:on|enabled)\b", sentence) and re.search(
            r"\b(?:page|site|website) will load\b", sentence):
        return True
    if re.search(r"\bcontinue\b", sentence) and re.search(r"\b(?:accept|consent|agree)\w*\b", sentence):
        return True
    if re.search(r"\bcontinue after (?:you )?(?:enable|enabling|allow|allowing|accept|accepting)\b", sentence):
        return True
    return False


def _banner_acknowledgement(sentence: str) -> bool:
    """A cookie-banner button, acknowledgement, or category label."""
    if re.fullmatch(
        r"(?:i (?:consent|agree|understand)(?: and continue)?|"
        r"got it|continue(?: to the site)?|ok|decline all|accept all|"
        r"one more step|cookie notice|cookie banner|cookie choices)",
        sentence,
    ):
        return True
    if re.search(r"\bclose this banner\b", sentence):
        return True
    if re.fullmatch(r"by continuing you agree(?: to cookies)?", sentence):
        return True
    if re.fullmatch(r"(?:strictly )?(?:only )?(?:necessary|essential)(?: cookies)?(?: only)?", sentence):
        return True
    if re.fullmatch(r"only [\w-]+ cookies", sentence):
        return True
    if re.search(r"\bcookie policy\b|\bcontinuing constitutes consent\b", sentence):
        return True
    if re.search(r"\bcookie (?:options|details)\b", sentence) and len(sentence.split()) <= 6:
        return True
    if re.fullmatch(
        r"(?:advertising|required|targeting|analytics|functional|performance|necessary|essential|marketing) cookies|"
        r"always active|cookie consent|privacy policy|show details|cookie declaration",
        sentence,
    ):
        return True
    if re.search(
        r"\b(?:change your consent|withdraw consent|more information about cookies|see cookie details)\b",
        sentence,
    ) and len(sentence.split()) <= 8:
        return True
    if re.match(r"^i (?:accept|agree|consent)\b", sentence):
        return True
    if re.fullmatch(r"(?:yes,? i agree|no thanks|not now|remind me later|adjust settings)", sentence):
        return True
    if re.fullmatch(r"(?:functional|performance|necessary|essential)(?: cookies| only)", sentence):
        return True
    if re.search(
        r"\b(?:preference center|consent manager|learn more about cookies|"
        r"do not sell my personal information|cookies are enabled for this visit)\b",
        sentence,
    ):
        return True
    return False


def _interstitial_or_check(sentence: str) -> bool:
    """A browser check, session check, or wait interstitial. A research mention of a browser stays."""
    if re.search(
        r"\b(?:your|this) browser\b.+\b(?:outdated|unsupported|not supported|"
        r"does not support|cannot|can't|disabled)\b",
        sentence,
    ):
        return True
    if re.search(r"\b(?:unsupported|outdated) browser\b", sentence):
        return True
    if (
        re.search(r"\bbrowser (?:compatibility )?(?:checks?|verification)\b|\bsession checks?\b", sentence)
        and not _noun_check(sentence)
    ):
        return True
    if re.search(r"\bchecking\b.+\b(?:secure|browser|connection|session)\b", sentence):
        return True
    if re.search(
        r"\bplease wait\b|\bverif(?:y|ying) (?:your |the )?session\b|"
        r"\bverification in progress\b|\bsession (?:has )?expired\b",
        sentence,
    ):
        return True
    if re.search(r"\bpress and hold\b|\bhold the button\b", sentence):
        return True
    if re.search(
        r"^(?:hang tight|hang on|almost there|please stand by|stand by|working|stay with us|"
        r"just a second|hold on|one moment|please be patient|still working|connecting)\b",
        sentence,
    ) and not _research_declarative(sentence):
        return True
    if re.match(
        r"^(?:redirecting|loading|preparing|checking|validating|verifying|inspecting|confirming|"
        r"fetching|retrieving|opening|processing|connecting|attesting|renewing|refreshing|extending)\b",
        sentence,
    ) and not _research_declarative(sentence):
        return True
    if re.search(
        r"\b(?:browser|session|client|device|request) (?:\w+ )?(?:check|validation|verification|"
        r"attestation|screening|challenge)\b",
        sentence,
    ) and not _noun_check(sentence):
        return True
    if re.search(
        r"\b(?:validat|verif|check|inspect|confirm)\w* (?:the|your|this) (?:browser|session|client|device|request)\b",
        sentence,
    ) and not _research_declarative(sentence):
        return True
    if re.search(
        r"\b(?:validat|verif|check|inspect|confirm)\w* (?:browser|session|client|device|request)\b",
        sentence,
    ) and not _research_declarative(sentence) and not re.search(r"\b(?:browser|session|device) (?:logs?|data|files?)\b", sentence):
        return True
    if re.search(r"\b(?:session|request) (?:is being |has )?(?:checked|verified|expired)\b", sentence):
        return True
    if re.search(r"\bsecurity verification\b|\bsign in again\b", sentence):
        return True
    if re.search(r"\b(?:sit tight|bear with me|give us)\b", sentence) and not _research_declarative(sentence):
        return True
    if (
        re.search(r"\bmoment\b", sentence)
        and not re.search(r"\b(?:a )?moment of\b", sentence)
        and not _research_declarative(sentence)
    ):
        return True
    if re.search(
        r"\b(?:still loading|is loading|are loading|being verified|being checked|"
        r"will be checked)\b",
        sentence,
    ):
        return True
    if re.match(r"^(?:authorizing|establishing|securing)\b", sentence):
        return True
    if re.search(
        r"\b(?:session|login)\b.+\b(?:timed out|timeout|expired|could not be verified)\b|"
        r"\bsession timeout\b",
        sentence,
    ):
        return True
    if re.search(
        r"\bbrowser\b.+\b(?:too old|will be checked|being checked)\b|\bold browser\b|"
        r"\bunsupported client\b|\bclient is not supported\b|\bproof of browser\b",
        sentence,
    ):
        return True
    if re.search(
        r"\b(?:authentication required|reauthenticate|token expired|idle timeout|"
        r"logged out|session idle|invalid session|missing session|sign in to continue|"
        r"session refresh required|do not refresh|do not close this window|"
        r"keep this window open|page load in progress|being processed|"
        r"risk check|javascript environment check)\b",
        sentence,
    ):
        return True
    return False


def _browser_state(sentence: str) -> bool:
    """The sentence's subject is the browser setting, not an economic actor."""
    if re.fullmatch(r"no javascript", sentence):
        return True
    if re.search(
        rf"\b{_FEATURE}\b.+\b(?:unavailable|unsupported|blocked|disabled|outdated|"
        rf"not supported|not enabled|switched off|turned off)\b",
        sentence,
    ) and not (
        _research_declarative(sentence)
        and len(sentence.split()) > 6
        and not re.search(r"\b(?:your|this) (?:browser|page|site|website)\b", sentence)
    ):
        return True
    if re.search(
        r"\b(?:javascript|js|scripts?|scripting|cookies?|local storage|site data) "
        r"(?:must|should|needs? to|have to|has to) be\b",
        sentence,
    ):
        return True
    if re.search(r"\b(?:javascript|js|cookies?|scripts?) (?:is|are) (?:off|required|necessary)\b", sentence):
        located = re.search(r"\b(?:required|necessary|needed) (?:on|for)\b", sentence) and not re.search(
            r"\b(?:this page|this site|this website|to view|to continue)\b", sentence)
        if not located:
            return True
    if re.search(r"\bmust have (?:javascript|js|cookies?)\b", sentence):
        return True
    if re.search(r"\b(?:javascript|js|cookies?) required\b|\bconsent required\b", sentence):
        return True
    if re.search(r"\bbrowser (?:javascript|cookies?|scripting) (?:is |are )?(?:off|disabled|unavailable)\b", sentence):
        return True
    return False


def _site_banner(sentence: str) -> bool:
    """The current site is telling the visitor that it uses cookies or tracking."""
    if re.search(
        r"^(?:this|our|the) (?:website|site|page|publication|payment page|portal|service|"
        r"application|app|domain)\b.+"
        r"\b(?:uses?|places?|stores?|sets?|needs?|requires?|relies|cannot|will not|can not)\b",
        sentence,
    ) and not _located_site_finding(sentence):
        return True
    if re.search(
        r"^(?:we(?: and our \w+)?|partners|our partners|this site|this website|this portal|"
        r"this service|this application|the application|the website|our site|our website|"
        r"our service|vendors|third part(?:y|ies)) "
        r"(?:uses?|places?|stores?|sets?) .*\b(?:cookies?|tracking)\b",
        sentence,
    ) and not _located_site_finding(sentence):
        return True
    if re.search(
        r"\bcookies (?:help (?:this|the) site|enable this site|are used on this site|"
        r"are stored on your device)\b",
        sentence,
    ):
        return True
    if re.search(r"\bthis (?:page|site|website) (?:will not work|cannot be displayed)\b", sentence):
        return True
    if re.search(r"\bwithout (?:javascript|js|cookies?)\b", sentence) and re.search(
            r"\b(?:will not work|cannot be displayed|does not work)\b", sentence):
        return True
    if re.search(r"\bwe value your privacy\b", sentence):
        return True
    if re.search(r"\byour privacy\b", sentence) and len(sentence.split()) <= 6:
        return True
    if (
        re.search(r"\b(?:cookie|privacy) (?:notice|banner|choices|preferences|settings)\b", sentence)
        and len(sentence) < 48
        and not _research_declarative(sentence)
    ):
        return True
    return bool(re.fullmatch(
        r"(?:please )?(?:manage|update|review|save|confirm) (?:your )?(?:cookie |privacy )?"
        r"(?:preferences|settings|choices)(?: to continue)?",
        sentence,
    ))


_STOP = {
    "and", "or", "of", "for", "in", "on", "at", "to", "by", "with", "from",
    "after", "before", "the", "a", "an", "this", "that", "these", "those",
    "your", "our", "their", "its", "as", "than", "then", "when", "while",
    "into", "onto", "over", "under", "about", "across", "among", "between",
    "is", "are", "was", "were", "be", "been", "being", "do", "does", "did",
}
_IRREGULAR = {
    "fell", "rose", "grew", "held", "made", "took", "saw", "began", "became",
    "shown", "kept", "left", "found", "lost", "went", "came", "bought", "sold",
    "paid", "spent", "wrote", "ran", "led", "met", "got", "put", "set", "cut",
}
_PRESENT = {
    "has", "have", "use", "uses", "offer", "offers", "argue", "argues",
    "identify", "identifies", "document", "documents", "estimate", "estimates",
    "show", "shows", "find", "finds", "study", "studies", "examine", "examines",
    "measure", "measures", "compare", "compares", "analyse", "analyses",
    "analyze", "analyzes", "investigate", "investigates", "consider", "considers",
    "delay", "delays", "give", "gives", "differ", "differs",
}


def _plural(word: str) -> bool:
    return word.endswith("s") and not word.endswith(("ss", "us", "is", "ous")) and len(word) > 3


def _site_research_context(sentence: str) -> bool:
    """A website sentence is research when it names a sample, year, panel, statute, or survey."""
    return bool(re.search(
        r"\b(?:panel|across|during \d{4}|throughout|sample|in \d{4}|privacy statute|consent statute|"
        r"adopted consent|adopt consent|households consent|checkout starts|password reset|survey|finds?|javascript)\b",
        sentence,
    ))


def _script_practice(sentence: str) -> bool:
    """A cookie or javascript sentence describes institutional practice, not this visit."""
    return bool(re.search(
        r"\b(?:on|for) (?:merchant|insurer|payment|marketplace)\b|"
        r"\b(?:merchants?|insurers?|exporters?|issuers?|retailers?|platforms?|apps?|shops?) "
        r"(?:that )?(?:require|requires|need|needs|accept|enable|permit|allow)\b|"
        r"\brequired for filing\b|\boften require\b",
        sentence,
    ))


def _script_research(sentence: str) -> bool:
    """A JavaScript or cookie sentence reports a measured effect or a study, not this visit."""
    # A measured clause does not turn a page need for the script into a finding.
    if _page_script_need(sentence):
        return False
    if re.search(r"\b(?:we (?:ask|study|find|examine|show)|survey (?:finds|shows|asks)|whether)\b", sentence):
        return True
    outcome = re.search(
        r"\b(?:fell|fall|falls|rose|rise|grew|grow|changed|change|lower|lowers|reduce|reduces|"
        r"slow|slows|predict|predicts|sell|sells|sold|differ|differs|lose|loses|collect|"
        r"see higher|buy more|move together)\b",
        sentence,
    )
    measure = re.search(
        r"\b(?:demand|sales|prices?|measured|conversion|latency|purchases?|rates?|fraud|volumes?|data)\b",
        sentence,
    )
    return bool(outcome and measure)


def _page_script_failure(sentence: str) -> bool:
    """The page cannot be read, or the script it needs is not available for this visit."""
    if re.search(
            r"\b(?:closed|shut|blank|dark|empty|unreadable|"
            r"withholds?|withheld|presupposes?|pending|lapsed?|lapse|drops?|dropped)\b",
            sentence):
        return True
    if re.search(r"\b(?:waits?|goes)\b", sentence) and re.search(
            r"\b(?:javascript|cookies|page|paper|catalog|listing|homepage|viewer|dashboard|site|website)\b",
            sentence):
        return True
    # Stay or remain is a page failure only when the page or the script is the thing that stays shut.
    return bool(re.search(
        r"\b(?:stays?|remains?)\b.{0,24}\b(?:shut|closed|blank|dark|empty|unreadable|sealed|lit)\b|"
        r"\b(?:shut|closed|blank|dark|empty|unreadable|sealed)\b.{0,24}\b(?:stays?|remains?)\b",
        sentence,
    ))


def _page_script_need(sentence: str) -> bool:
    """The sentence tells the visitor that this page, catalog, listing, or paper needs JavaScript."""
    if not re.search(r"\b(?:javascript|cookies)\b", sentence):
        return False
    if _script_practice(sentence) or re.search(
            r"\b(?:merchant sites?|payment pages?|merchant pages?|retailers?|exporters?|"
            r"insurers?|issuers?|platforms?|shops?|households?|firms?|banks?|merchants?)\b",
            sentence):
        return False
    need = re.search(
        r"\b(?:needs?|needed|requires?|required|opens? only with|only with|is needed)\b",
        sentence,
    )
    if not need:
        return False
    # Any named place the visitor is reading counts, not only a short list of page nouns.
    if re.search(r"\b(?:the|this|our|a|an) [a-z]+ (?:needs?|requires?|(?:opens?|stays? open|remains? open|is open) only with)\b", sentence):
        return True
    if re.search(r"\b(?:javascript|cookies) (?:is|are) needed\b", sentence):
        return True
    return bool(re.search(r"\b(?:catalog|listing|paper|homepage|dashboard|page|abstract|website|site)\b", sentence))


def _researched_script_use(sentence: str) -> bool:
    """A javascript or cookie sentence describes a researched or institutional use, not this visit."""
    if _page_script_need(sentence) or (_page_script_failure(sentence) and re.search(r"\b(?:javascript|cookies)\b", sentence)):
        return False
    if _script_practice(sentence) or _script_research(sentence):
        return True
    if re.search(r"\bcan (?:run|work|load|display|appear) without\b", sentence):
        return True
    if re.search(
        r"\b(?:banks?|merchants?|households?|firms?|retailers?|insurers?|exporters?|"
        r"issuers?|platforms?|shops?|depositors?|savers?|investors?|consumers?|"
        r"payment pages?|merchant sites?|online retailers?|online shops?|publishers?)\b",
        sentence,
    ):
        return True
    return bool(re.search(
        r"\b(?:survey|sample|panel|statute|disclosure|whether|latency|advertising|"
        r"conversion|merchant panel)\b",
        sentence,
    ))


def _visitor_requirement(sentence: str) -> bool:
    """The sentence asserts that JavaScript or cookies must be present for this page."""
    if not re.search(r"\b(?:javascript|cookies)\b", sentence):
        return False
    if re.search(
        r"\b(?:without|unless|for want of)\b|"
        r"\b(?:when|if)\b.{0,48}\b(?:javascript|cookies)\b.{0,32}\b(?:unavailable|disabled|missing|absent|off|blocked)\b|"
        r"\b(?:javascript|cookies)\b.{0,32}\b(?:unavailable|disabled|missing|absent|off|blocked)\b|"
        r"\b(?:unavailable|disabled|missing|absent|unreadable)\b|"
        r"\b(?:depends?|relies|rely) (?:upon|on) (?:javascript|cookies)\b|"
        r"\b(?:requires?|needs?|wants?|expects?) (?:javascript|cookies)\b|"
        r"\b(?:advisable|recommended|required|necessary|expected|needed|essential|"
        r"compulsory|mandatory|vital|indispensable|enabled)\b|"
        r"\b(?:javascript|cookies) (?:is|are|remains?|stays?|should|must)\b|"
        r"\b(?:will not|cannot|can't|won't)\b|"
        r"^(?:please |kindly )?(?:enable|turn on|switch on|permit|allow|activate)\b",
        sentence,
    ):
        return True
    # A sentence that names the script and does not describe a researched use
    # tells the visitor that this page needs JavaScript or cookies.
    return not _researched_script_use(sentence)


def _visitor_script_need(sentence: str) -> bool:
    """The sentence tells the visitor this page needs JavaScript or cookies to appear or be used."""
    if not re.search(r"\b(?:javascript|cookies)\b", sentence):
        return False
    if _script_practice(sentence):
        return False
    if re.search(r"\bcan (?:run|work|load|display|appear) without\b", sentence):
        return False
    if _cookie_research_result(sentence):
        return False
    if not _visitor_requirement(sentence):
        return False
    # A measured clause does not cancel a sentence that still tells the visitor the page needs the script.
    if (_page_script_failure(sentence) or _page_script_need(sentence)) and not _script_practice(sentence):
        return True
    if _script_research(sentence) and re.search(
            r"\b(?:fell|fall|falls|rose|grew|changed|lower|reduce|slow|sell|predict|finds?)\b", sentence):
        return False
    if re.search(r"\b(?:conversion|advertising|merchant|checkout starts|open an account)\b", sentence) and not _page_script_failure(sentence):
        return False
    if re.search(r"\b(?:remain common|widespread|used by|differ|check|permit|enable|accept|allow)\b", sentence) and not re.search(
            r"\b(?:unavailable|disabled|shut|blank|depends?|advisable|without|unless|for want)\b", sentence) and not _page_script_failure(sentence):
        return False
    return True


def _names_visitor_place(sentence: str) -> bool:
    """The sentence names the place the visitor is using, including a noun whose meaning is that place."""
    if re.search(r"\b(?:this|the|our) (?:website|site|page)\b", sentence):
        return True
    _noun_tables()
    places = _VISITOR_PLACES or set()
    for match in re.finditer(r"\b(?:this|the|our) ([a-z]+)\b", sentence):
        if match.group(1) in places:
            return True
    return False


def _cookie_research_result(sentence: str) -> bool:
    """A cookie sentence reports a researched effect, not a requirement of this visit."""
    if _page_script_failure(sentence) or _page_script_need(sentence):
        return False
    if not re.search(r"\bcookies?\b", sentence):
        return False
    # A portal research sentence names the portal and an outcome, including who stays away.
    if re.search(r"\bportal\b", sentence) and re.search(
            r"\b(?:lower|lowers|raise|raises|raised|spend|spends|spent|buy|buys|bought|"
            r"change|changes|finds?|shows|asks|whether|away)\b",
            sentence):
        return True
    return bool(re.search(
        r"\b(?:lower|lowers|spend|spends|spent|buy|buys|bought|change|changes|finds?|shows|asks|whether)\b",
        sentence,
    ))


def _cookie_page_requirement(sentence: str) -> bool:
    """A cookie or javascript requirement tells the visitor what this website needs."""
    claim = sentence.rstrip(" .")
    if re.fullmatch(r"(?:payment pages?|merchant sites?) often require cookies", claim):
        return False
    if not re.search(r"\b(?:javascript|cookies)\b", sentence):
        return False
    if _cookie_research_result(sentence):
        return False
    visit_need = re.search(r"\b(?:login|checkout)\b", sentence) and not re.search(r"\bcheckout starts\b", sentence)
    research_site = re.search(
        r"\b(?:merchant panel|merchant sample|exporter panel|panel|sample|survey shows|survey|"
        r"privacy statute|consent statute|statute|measured|conversion|"
        r"households consent|adopted consent|adopt consent|"
        r"checkout starts|during \d{4}|throughout \d{4}|throughout the (?:merchant |exporter )?sample|in \d{4})\b",
        sentence,
    )
    if _visitor_script_need(sentence) and (
            _page_script_failure(sentence)
            or re.search(
                r"\b(?:without|unless|when|if|missing|absent|unavailable|disabled|depends?|wants?|expects?|stays?|remains?|advisable|for want)\b",
                sentence,
            )):
        return True
    if _visitor_script_need(sentence) or _names_visitor_place(sentence):
        if research_site and not visit_need and not _page_script_failure(sentence):
            # A bare panel does not turn a page-script notice into a researched finding.
            researched = re.search(
                r"\b(?:merchant panel|merchant sample|exporter panel|sample|survey shows|survey|"
                r"privacy statute|consent statute|statute|measured|conversion|"
                r"households consent|adopted consent|adopt consent|"
                r"checkout starts|during \d{4}|throughout \d{4}|throughout the (?:merchant |exporter )?sample|in \d{4})\b",
                sentence,
            )
            if not (_page_script_need(sentence) and not researched):
                return False
        if re.search(r"\b(?:merchant panel|merchant sample|exporter panel)\b", sentence):
            return False
        if _script_practice(sentence) and not _visitor_script_need(sentence):
            return False
        return True
    if visit_need:
        if re.search(r"\b(?:marketplace|complete checkout)\b", sentence):
            return False
        if re.search(
            r"\b(?:sell more|sells more|sold more|trial|successful|complete checkout|"
            r"retailers?|exporters?|insurers?|issuers?|households?|merchants?)\b",
            sentence,
        ) and not re.search(r"\b(?:require|requires|need|needs) (?:cookies|javascript)\b", sentence):
            return False
        if re.search(r"\b(?:check|checks|store|stores|permit|permits|keep|keeps|accept|accepts)\b", sentence) and not re.search(
                r"\b(?:require|requires|need|needs)\b", sentence):
            return False
        return True
    return bool(re.search(r"\b(?:often|must) require (?:cookies|javascript)\b", claim))


def _specific_site_finding(sentence: str) -> bool:
    """A site finding names a researched website, a sample, a year, or a later visit result."""
    if _cookie_page_requirement(sentence):
        return False
    if re.search(r"\bthis (?:merchant )?website\b", sentence) and _site_research_context(sentence) and not re.search(
            r"\b(?:requires|uses|needs) cookies before login\b", sentence):
        return True
    if re.search(r"\b(?:a|an) (?:\w+ )?website\b|\bthe website\b", sentence) and _site_research_context(sentence):
        return True
    return bool(
        re.search(r"\b(?:websites?|sites?)\b", sentence)
        and re.search(
            r"\b(?:disclosure|sample|throughout|in \d{4}|during \d{4}|saw fewer|repeat visits|privacy statute|consent statute|password reset)\b",
            sentence,
        )
    )


def _study_question(sentence: str) -> bool:
    """We will study stays when the question is about a measured change after a research event."""
    if re.search(r"\bat the (?!bank|banks|portal|portals|sample|panel|merchant)\w+\b", sentence):
        return False
    return bool(
        re.search(r"\bwe will (?:study|ask|find|examine|show|investigate)\b", sentence)
        and re.search(r"\bwhether\b", sentence)
        and (
            (
                (_research_quantity(sentence) or re.search(r"\bconsent\b", sentence))
                and _research_outcome(sentence)
                and re.search(r"\b(?:disclosure|statutes?|rules?|bans?|shocks?|reforms?|privacy|laws?)\b", sentence)
            )
            or (
                re.search(r"\bwe will (?:ask|examine|find|show)\b", sentence)
                and re.search(r"\bcookie consent\b", sentence)
                and re.search(r"\bdemand\b", sentence)
                and (_research_outcome(sentence) or re.search(r"\b(?:fell|rose|changed)\b", sentence))
            )
        )
    )


def _located_site_finding(sentence: str) -> bool:
    """A website cookie sentence is a finding when it names a panel, a time, an event, or a survey."""
    return bool(re.search(
        r"\b(?:in the|for the|before (?:login|checkout)|panel|across|merchant panel|household panel|"
        r"survey|finds?|study|after (?:disclosure|households|banks|a law|a statute|a rule|"
        r"a privacy statute|the privacy statute|a consent statute|the consent statute|a password reset)|"
        r"following|during \d{4}|throughout|sample|in \d{4}|when|once)\b",
        sentence,
    ) and not re.search(r"\b(?:you|your|visitor|visitors)\b", sentence))


def _noun_check(sentence: str) -> bool:
    """A check, scan, or test word used as a research noun, not as a live visitor check."""
    if re.search(r"\b(?:required|in progress|failed|are required|is required)\b", sentence):
        return False
    if re.search(r"\b(?:are you|click to|scan your|scanning your)\b", sentence):
        return False
    if not _research_declarative(sentence):
        return False
    return bool(re.search(
        r"\b(?:checks?|scans?|tests?|check|scan|test) (?:by|of|on|from|deposits|fees|data|logs|log)\b|"
        r"\b(?:browser|session|device|human|compatibility) (?:checks?|scans?|tests?) (?:by|of|on|from)\b",
        sentence,
    ))


def _research_declarative(sentence: str) -> bool:
    """A later finite predicate means the opening word is a noun or a research gerund."""
    if re.search(r"\b(?:to view|to continue|to access|this page)\b", sentence):
        return False
    if sentence.startswith(("do not ", "please ", "kindly ")):
        return False
    if _located_site_finding(sentence) and re.search(r"\b(?:website|site|portal)\b", sentence):
        return True
    if _cookie_research_result(sentence):
        return True
    words = re.findall(r"[a-z0-9'-]+", sentence)
    if len(words) < 3:
        return False
    status_subject = (
        words[0] in {"this", "the", "your"}
        and len(words) > 1
        and words[1] in {"page", "paper", "file", "document", "publication", "site", "tab", "window"}
    )
    if len(words) < 5 and not any(word in _IRREGULAR or word.endswith("ed") for word in words[1:]):
        if not any(words[index] in {"will", "can", "may"} for index in range(1, len(words) - 1)):
            return False
    for index, word in enumerate(words):
        if index == 0:
            continue
        prev = words[index - 1]
        if word in {"will", "can", "may"} and not status_subject and words[0] not in {"this"}:
            return True
        if word in _IRREGULAR or word in _PRESENT or word == "used" or (
            word.endswith("ed") and len(word) > 4 and word not in {"required", "needed", "failed", "enabled", "placed"}
        ):
            return True
        if word in {"is", "are"} and index + 1 < len(words) and len(words[index + 1]) > 4 and not status_subject:
            return True
        if word.endswith(("es", "ies")) and len(word) > 4 and _plural(prev):
            return True
        if word.endswith("es") and len(word) > 4 and prev not in _STOP and not word.endswith(("ches", "shes", "sses")):
            nxt = words[index + 1] if index + 1 < len(words) else ""
            if nxt and nxt not in {"and", "or"}:
                return True
        if _plural(prev) and word not in _STOP and not _plural(word):
            return True
        if _plural(word) and _plural(prev) and word.endswith(("s", "es")) and not word.endswith(("ers", "ors", "ies")):
            return True
        if (
            word not in _STOP
            and len(word) > 3
            and word.endswith("s")
            and not word.endswith(("ings", "ments"))
            and prev not in _STOP
            and not _plural(prev)
            and index + 1 < len(words)
        ):
            if words[index + 1] in {"on", "in", "to", "for", "after", "before", "when", "the", "a", "more"}:
                return True
        if word not in _STOP and not _plural(word) and prev not in _STOP and index + 1 < len(words):
            if words[index + 1] in {"together", "after", "before", "across", "when"}:
                return True
    if re.match(r"^[a-z]+ing\b", sentence) and not re.search(
        r"\b(?:your|the) (?:session|browser|request|page|paper|document|device|client|publication|application)\b|"
        r"\bin progress\b|\bis being\b|\bif the\b|\byou to\b",
        sentence,
    ):
        return True
    return False


def _wait_noun(sentence: str) -> bool:
    """Wait, hold, or stay used as a research noun rather than a visitor instruction."""
    return bool(re.search(r"\b(?:wait|waiting|hold|stay) (?:times?|rates?|periods?|costs?|lengths?)\b", sentence))


def _imperative_wait(sentence: str) -> bool:
    """The visitor is told to wait, stay, keep the page open, or not leave."""
    if _wait_noun(sentence) and _research_declarative(sentence):
        return False
    if _academic_you(sentence) and _research_outcome(sentence):
        return False
    return bool(re.search(
        r"\b(?:please |kindly )?(?:wait|await|hold on|hold tight|hold still|sit still)\b|"
        r"\b(?:please |kindly )?(?:remain|stay) (?:on|with|here|calm|seated|put|tuned|online|patient|in place)\b|"
        r"^(?:please |kindly )?(?:remain|stay)\b|"
        r"\bdo not (?:navigate|leave|refresh|close|exit|go|hit)\b|"
        r"\b(?:keep|leave) (?:this |the )?(?:page|window|tab) open\b|"
        r"\bkeep waiting\b|\bstand ?by\b|\bhang (?:on|tight|in)\b|\bhold the line\b",
        sentence,
    ))


def _status_wait(sentence: str) -> bool:
    """The page says the document is not ready yet."""
    if re.search(
        r"\b(?:almost (?:ready|there|done)|not ready|coming soon|back soon|on the way|on its way|"
        r"will (?:load|open|appear|be ready)|may take|can take|a few seconds|ready in|"
        r"in progress|is being \w+|shortly|one sec(?:ond)?|just a (?:tick|second|moment)|"
        r"give (?:it|us|the page) a second|will be with you|right back|right with you|be right|"
        r"still (?:preparing|loading|working)|we are (?:getting|opening|preparing|loading)|"
        r"is coming|is ready|paper is ready|sit tight|bear with)\b",
        sentence,
    ) and not re.search(r"\b(?:a )?moment of\b", sentence):
        return True
    return bool(re.fullmatch(
        r"(?:standby|patience|initializing|booting|warming up|back shortly|coming right up|"
        r"content is coming|spinning up|transferring you|handing you over|coming soon|back soon)",
        sentence,
    ))


def _wait_gate(sentence: str) -> bool:
    """The page tells the visitor to wait, stay, hold, or not leave, or says the page is not ready."""
    if _wait_noun(sentence) and _research_declarative(sentence):
        return False
    if _imperative_wait(sentence):
        return True
    if _research_declarative(sentence):
        return False
    if _status_wait(sentence):
        return True
    if re.search(r"\bwe (?:are|will) (?:be )?\w+", sentence):
        if re.search(r"\bwe (?:are|will) (?:scanning|checking|opening|preparing|getting|be|with)\b|\bshortly\b|\bright back\b", sentence):
            return True
    started = re.match(r"^([a-z]+ing)\b(?:\s+(\S+))?", sentence)
    if started:
        nxt = started.group(2) or ""
        if not nxt or nxt in {"the", "your", "this", "a", "while", "you"}:
            return True
    return False


def _login_gate(sentence: str) -> bool:
    """The page requires the visitor to log in, sign in, or authenticate. Login is the same instruction as log in."""
    if re.search(
        r"\b(?:login|log in|sign in|authentication|session) (?:rates?|friction|costs?|demand|length|checks?|screens?|waits?)\b",
        sentence,
    ) and _research_declarative(sentence):
        return False
    if re.search(
        r"\bbefore login\b|\bduring account login\b|\bafter (?:a )?(?:successful )?login\b|\bfirst logins?\b",
        sentence,
    ) and _research_declarative(sentence):
        if not re.search(
                r"(?:^|\bplease |\bkindly )(?:log in|login|sign in|authenticate)\b|"
                r"\b(?:login|log in|sign in) (?:required|to)\b",
                sentence):
            return False
    if _research_declarative(sentence) and re.match(r"^login\s+(?!required\b|needed\b|to\b|now\b)[a-z]+", sentence):
        return False
    if _research_declarative(sentence) and not re.search(
            r"(?:^|\bplease |\bkindly )(?:log in|login|sign in|authenticate|relogin)\b|"
            r"\b(?:required|needed|only|signed in|signed out|renewed|confirmed)\b",
            sentence):
        return False
    return bool(re.search(
        r"(?:^|\bplease |\bkindly )(?:log in|login|sign in|authenticate|relogin)\b|"
        r"\b(?:login|log in|sign in|authentication|sso|relogin|account login|mfa|password|username|"
        r"account|credentials?|two[- ]factor|multi[- ]factor|single sign[- ]on|single sign on) (?:is )?(?:required|needed|failed|expired)\b|"
        r"\b(?:login|log in|sign in|authenticate) to (?:continue|view)\b|"
        r"\bauthentication (?:needed|failed|required)\b|"
        r"\b(?:not signed in|must be signed in|unauthorized|two[- ]factor|identity check|"
        r"enter (?:your )?(?:password|credentials)|verify your (?:identity|account)|"
        r"access requires login|must sign in|must be signed in|continue to (?:login|log in|sign in)|"
        r"you must log in|you need (?:an account|to sign in|to log in)|"
        r"members only$|registered users only|continue after login|sso login|"
        r"(?:visitors|members|users) must (?:login|log in|sign in)|"
        r"(?:otp|2fa|mfa|pin|one[- ]time code|authenticator|session) (?:required|needed)|"
        r"enter (?:your |the |a )?(?:pin|code|mfa code|one[- ]time code)|"
        r"signed out|password has expired|"
        r"no active session|session missing)\b|"
        r"\b(?:credentials?|password|token|session)\b.+\b(?:expired|missing|not found|unavailable|ended|invalid)\b|"
        r"\bsession (?:not found|unavailable|ended|timeout|timed out|missing)\b",
        sentence,
    ))


def _check_gate(sentence: str) -> bool:
    """The page scans or checks the browser, device, compatibility, or human."""
    if _noun_check(sentence):
        return False
    if _research_declarative(sentence) and _research_subject(sentence) and re.search(
            r"\bscan(?:s|ning)? browser history\b", sentence):
        return False
    if re.search(
        r"\b(?:browser|device|human|client|fingerprint|compatibility)s? "
        r"(?:\w+ )?(?:checks?|scans?|tests?|challenges?|screening|detection|integrity|fingerprint)\b|"
        r"\b(?:scanning|detecting|screening|scan) (?:your |the |this )?(?:browser|device|client)\b|"
        r"\b(?:your |this )?(?:browser|device|client) (?:needs|is not|is being|is blocked|is unsupported|detection|not|blocked|unsupported)\b|"
        r"\b(?:unknown browser|unknown device|javascript challenge|human check|browser not allowed|"
        r"device (?:is )?not (?:trusted|recognized)|checking compatibility|compatibility tests?|"
        r"are you (?:a )?(?:human|robot|person|bot)|click to verify|click the images|"
        r"(?:bot|person|liveness|face|automated) (?:detection|check|scan)|"
        r"identity verification required)\b",
        sentence,
    ):
        return True
    return False


def _consent_gate(sentence: str) -> bool:
    """A cookie or consent notice, not a research claim about consent."""
    if re.search(
        r"\b(?:places? cookies|cookies (?:are )?placed|vendors use cookies|third part(?:y|ies) use cookies|"
        r"we (?:value|collect|use) cookies|cookies (?:help us|collect)|"
        r"cookie wall|consent wall|cookie information|about cookies|cookie categories|"
        r"cookie consent banner|cookie settings|marketing preferences|implied consent|"
        r"reject optional|i decline|i understand cookies|"
        r"got it|your choices|learn more|better with cookies|essential cookies|"
        r"accept recommended cookies|(?:advertising|analytics|performance|marketing|functional) cookies|"
        r"advertisers use cookies|cookies are (?:used|in use|enabled)|tracking cookies are used|"
        r"cookies help personalize|we collect data with cookies|tracking notice|cookie disclosure|"
        r"cookies and privacy|continue with cookies|only strictly necessary|"
        r"necessary cookies are used|cookies enabled)\b",
        sentence,
    ):
        if re.search(r"\bcookies collect\b", sentence) and _research_declarative(sentence) and not re.search(
                r"\bcookies collect data\b", sentence):
            return False
        if re.search(r"\bcookies (?:are )?used by\b|\btracking cookies are used by\b", sentence) and _research_declarative(sentence):
            return False
        if re.search(r"\b(?:websites?|publishers?|merchants?|banks?) that (?:place|use|store) cookies\b", sentence) and _research_declarative(sentence):
            return False
        return True
    if re.fullmatch(
        r"(?:performance and analytics|third[- ]party|advertising|analytics|marketing) cookies|"
        r"i decline|reject optional|learn more|your choices|ok,? got it",
        sentence,
    ):
        return True
    return False


def _gate_sentence(sentence: str) -> bool:
    """A gate wins even when the same sentence also states a research claim."""
    if (
        _visitor_instruction(sentence)
        or _banner_acknowledgement(sentence)
        or _interstitial_or_check(sentence)
        or _browser_state(sentence)
        or _site_banner(sentence)
        or _wait_gate(sentence)
        or _login_gate(sentence)
        or _check_gate(sentence)
        or _consent_gate(sentence)
    ):
        return True
    for clause in re.split(r"\s+(?:while|until)\s+", sentence):
        if clause == sentence:
            continue
        if (
            _research_finding(clause)
            and not _login_gate(clause)
            and not _check_gate(clause)
            and not _wait_gate(clause)
            and not _consent_gate(clause)
        ):
            continue
        if (
            _wait_gate(clause)
            or _login_gate(clause)
            or _check_gate(clause)
            or _consent_gate(clause)
            or _interstitial_or_check(clause)
            or _site_banner(clause)
            or _visitor_instruction(clause)
        ):
            return True
    return False


def _browser_or_consent_gate(folded: str) -> bool:
    """Reject a short page if any sentence or clause is a wait, login, check, or consent gate."""
    if any(_gate_sentence(sentence) for sentence in _sentences(folded)):
        return True
    return _gate_sentence(folded)


def _research_actor(sentence: str) -> bool:
    """The sentence names a firm, household, bank, or another economic actor."""
    return bool(re.search(
        r"\b(?:households?|firms?|banks?|merchants?|exporters?|insurers?|buyers?|issuers?|"
        r"publishers?|investors?|retailers?|borrowers?|lenders?|depositors?|savers?|"
        r"platforms?|regulators?|shops?|marketplaces?|customs|payments?|interviews?)\b",
        sentence,
    ))


def _research_subject(sentence: str) -> bool:
    """The sentence is about households, firms, banks, buyers, a sample, or another research subject."""
    return bool(re.search(
        r"\b(?:households?|firms?|banks?|merchants?|exporters?|insurers?|buyers?|issuers?|"
        r"publishers?|investors?|retailers?|borrowers?|lenders?|depositors?|savers?|"
        r"sample|panel|panels|filings?|weights|atms?|portals?|demand|credit|spending|"
        r"deposits?|quotes?|ownership|failures?|costs?|"
        r"payments?|loans?|regulators?|platforms?|customs|checkout|markets?|"
        r"settlement|invoices?|statutes?|visits|advertising|conversion|websites?|"
        r"supervisors?|series|interviews?|risks?|conditions)\b",
        sentence,
    ))


def _research_outcome(sentence: str) -> bool:
    """The sentence reports a measured change, delay, cost, or recovery."""
    if re.search(r"\bfall(?:s|en)?\s+into\b|\bfell\s+into\b", sentence):
        without_motion = re.sub(r"\bfall(?:s|en)?\s+into\b|\bfell\s+into\b", " ", sentence)
    else:
        without_motion = sentence
    if re.search(
        r"\b(?:rose|rise|rises|fell|fall|falls|grew|grow|grows|changed|change|changes|"
        r"recover|recovers|recovered|predict|predicts|predicted|"
        r"delay|delays|delayed|costs?|failures?|ownership|lose|lost|loses|"
        r"speeds?|spent|spend|spends|lowered|lowers|reduced|reduces|"
        r"raised|raises|increased|increases|lengthen|lengthens|lengthened|shifts?|shifted|"
        r"sell|sells|sold)\b",
        without_motion,
    ):
        return True
    if re.search(r"\blonger\b.+\b(?:waits?|delays?|queues?)\b|\b(?:waits?|delays?|queues?) lengthened\b", sentence):
        return True
    return bool(re.search(r"\blower(?:s|ed)?\s+(?:the|a|an|their|its|our)\b", sentence))


def _delay_noun(sentence: str) -> bool:
    """Delay used as a measured research noun, not as a verb about the current visit."""
    return bool(re.search(
        r"\b(?:filing|invoice|login[- ]code|card|quote|wait|identity|handset|passcode|claim) delays?\b|"
        r"\bdelays? (?:grew|fell|lengthen|lengthens|rose|at|on|after|among)\b|"
        r"\b(?:delay|delays|delayed) (?:[a-z]+ )?(?:filings?|releases?|transfers?|openings?|payments?)\b",
        sentence,
    ))


_CHANGE = r"(?:fell|fall|rose|rise|grew|grow|changed|change)"
_ECONOMIC_MODIFIER = {
    "municipal", "household", "bank", "firm", "card", "payroll", "mortgage", "trade",
    "credit", "pension", "loan", "retail", "payment", "measured", "account", "repeat",
}


def _change_head(sentence: str) -> str:
    """The noun that the change verb is about."""
    match = re.search(rf"\b{_CHANGE}\b", sentence)
    if not match:
        return ""
    words = re.findall(r"[a-z0-9'-]+", sentence[:match.start()])
    if "after" in words:
        words = words[:words.index("after")]
    if "for" in words:
        words = words[:words.index("for")]
    while words and words[-1] in {"still", "slowly", "already", "also", "shortly"}:
        words.pop()
    if not words:
        return ""
    head = words[-1]
    if _quantity_head(head) and "on" not in words:
        return head
    for prep in ("at", "among", "of", "on"):
        if prep in words:
            before = words[:words.index(prep)]
            if before and _quantity_head(before[-1]) and not _quantity_head(head):
                return before[-1]
            if prep == "on" and before and _quantity_head(before[-1]):
                return before[-1]
    if _quantity_head(head):
        return head
    return head


_NOUN_FLAGS: dict[str, str] | None = None
_NOUN_ALIASES: dict[str, str] | None = None
_VISITOR_PLACES: set[str] | None = None
_NOUN_GLOSSES: dict[str, str] | None = None
_CLOSED_GLOSSES: dict[str, str] | None = None
_TYPE_NAMES: set[str] | None = None
_NOUN_SOURCES: dict[str, tuple[str, ...]] | None = None
_ORDINARY_WORDS: set[str] | None = None
_TYPE_SIZE_NAMES: set[str] | None = None
_TEXT_FORMULA_ENDINGS: tuple[str, ...] | None = None
_TYPEFACE_NAMES: set[str] | None = None
_RESEARCH_MEASURE_NAMES: set[str] | None = None
_UNICODE_PAGE_MARKS: set[str] | None = None


def _noun_tables() -> tuple[dict[str, str], dict[str, str]]:
    """Load the dictionary meaning of nouns once. The flags say what a noun denotes."""
    global _NOUN_FLAGS, _NOUN_ALIASES, _VISITOR_PLACES
    if _NOUN_FLAGS is None or _NOUN_ALIASES is None or _VISITOR_PLACES is None:
        flags: dict[str, str] = {}
        aliases: dict[str, str] = {}
        places: set[str] = set()
        path = os.path.join(os.path.dirname(__file__), "noun_meaning.txt.gz")
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("# visitor-place "):
                    places.add(line.split()[-1])
                    continue
                if not line.strip() or line.startswith("#"):
                    continue
                word, flag = line.split()
                if flag.startswith("="):
                    aliases[word] = flag[1:]
                else:
                    flags[word] = flag
        _NOUN_FLAGS, _NOUN_ALIASES, _VISITOR_PLACES = flags, aliases, places
    return _NOUN_FLAGS, _NOUN_ALIASES


def _noun_sources() -> dict[str, tuple[str, ...]]:
    """A missing headword can still be a translation, an older form, or another spelling of a glossed noun."""
    global _NOUN_SOURCES
    if _NOUN_SOURCES is None:
        found: dict[str, list[str]] = {}
        path = os.path.join(os.path.dirname(__file__), "noun_sources.txt.gz")
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            for line in handle:
                if not line.strip() or line.startswith("#") or "\t" not in line:
                    continue
                form, source = line.rstrip("\n").split("\t", 1)
                found.setdefault(form, []).append(source)
        _NOUN_SOURCES = {form: tuple(sources) for form, sources in found.items()}
    return _NOUN_SOURCES


def _index_type_sizes(glosses: dict[str, str]) -> None:
    """A type size is named by its own definition, or as a bound of another type size."""
    global _TYPE_SIZE_NAMES
    names: set[str] = set()
    for noun, gloss in glosses.items():
        if "size of type" not in gloss and "size of a type" not in gloss:
            continue
        names.add(noun)
        names.add(noun.replace("-", " "))
        for match in re.finditer(
                r"size of type between ([a-z][a-z -]*?) and ([a-z][a-z -]*?)(?:,|\.| standardized|$)",
                gloss):
            for name in match.groups():
                name = name.strip()
                if name:
                    names.add(name)
                    names.add(name.replace(" ", "-"))
                    names.add(name.replace("-", " "))
    _TYPE_SIZE_NAMES = names


def _lookup_gloss_form(form: str) -> str:
    """Return a stored gloss for a spaced, hyphenated, or closed form."""
    glosses = _NOUN_GLOSSES or {}
    if form in glosses:
        return glosses[form]
    spaced = form.replace("-", " ")
    if spaced in glosses:
        return glosses[spaced]
    hyphenated = form.replace(" ", "-")
    if hyphenated in glosses:
        return glosses[hyphenated]
    return ""


def _printing_form_gloss(word: str) -> str:
    """A closed printing form can still resolve to a glossed space, binding, or longer compound."""
    if not word or not re.fullmatch(r"[a-z]{4,}", word) or _NOUN_GLOSSES is None:
        return ""
    if word.endswith("sp") and len(word) > 4:
        stem = word[:-2]
        found = _lookup_gloss_form(stem + " space") or _lookup_gloss_form(stem + "space")
        # A figure space can be abbreviated from the short figure name.
        if not found and stem == "fig":
            found = _lookup_gloss_form("figure space") or _lookup_gloss_form("figurespace")
        if found:
            return found
    # A closed space name can still be the abbreviated printing form.
    if word.endswith("space") and len(word) > 6:
        found = _lookup_gloss_form(word[:-5] + "sp")
        if found:
            return found
    if word.endswith("bound") and len(word) > 6:
        stem = word[:-5]
        found = (
            _lookup_gloss_form(stem + " binding")
            or _lookup_gloss_form(stem + "bound")
            or _lookup_gloss_form(stem + " bound")
        )
        if found:
            return found
    return ""


_RESEARCH_TAIL = re.compile(
    r"\b(?:tests?|statistics?|criteri(?:on|a)|estimators?|index(?:es)?|indices|"
    r"exponents?|corrections?|coefficients?|inequalit(?:y|ies)|models?|"
    r"filters?|regressions?|correlations?)\b"
)


def _index_research_measure_names(glosses: dict[str, str]) -> None:
    """A missing headword stays a research measure when a glossed phrase names that measure."""
    global _RESEARCH_MEASURE_NAMES
    names: set[str] = set()
    for noun in glosses:
        if " " not in noun and "-" not in noun:
            continue
        if not _RESEARCH_TAIL.search(noun):
            continue
        for token in re.split(r"[\s\-]+", noun):
            if token.isalpha() and len(token) >= 4:
                names.add(token)
    _RESEARCH_MEASURE_NAMES = names


def _research_measure_name(word: str) -> bool:
    """An unglossed name reports a measured change when it names a test, index, or statistic."""
    if not word or _noun_gloss(word):
        return False
    if _NOUN_GLOSSES is None:
        _noun_gloss(word or "typeface")
    names = _RESEARCH_MEASURE_NAMES or set()
    for form in _noun_forms(word):
        if _measured_coinage(form) or form in names:
            return True
        for cut in range(3, len(form) - 2):
            left, right = form[:cut], form[cut:]
            if not (_noun_gloss(left) and _noun_gloss(right)):
                continue
            # A page line is not a research measure just because one part has a measured gloss.
            if _page_document_gloss(left) or _page_document_gloss(right) or right in {"line", "lines"}:
                continue
            if (
                _measured_coinage(right)
                or right in {"root", "stat", "correlation", "index", "test"}
                or left in {"unit", "serial", "cross", "partial"}
            ):
                return True
    return False


# Surname and research-name endings. A face is decided before this keep.
_RESEARCH_NAME_ENDINGS = (
    "son", "sen", "ski", "man", "strom", "berg", "stein", "ez", "eira", "ard",
    "oni", "ano", "za", "baugh", "homme", "ford", "mans", "land", "ey", "ell",
    "an", "in", "gen", "om", "ong", "ole", "ardo", "po", "sa", "ux", "ry",
    "ke", "ridge", "er", "ton", "old", "rpo",
)


def _research_finding_name(word: str) -> bool:
    """An unglossed head stays a finding when it names a research measure or a research name."""
    if not word:
        return False
    # Judge the head itself. A stripped stem counts only as the singular of that head.
    forms = [word]
    if word.endswith("s") and not word.endswith(("ss", "us", "is")) and len(word) > 4:
        forms.append(word[:-1])
    # A page label is not a research name. Judge the head before a stripped stem.
    if _display_page_label(word) or _page_coinage(word) or _names_a_typeface(word):
        return False
    for form in forms:
        if _research_measure_name(form):
            return True
        if _noun_gloss(form) and form != word:
            continue
        # A display label is not a research name merely because an ending matches.
        if _display_page_label(form) or _page_coinage(form) or _names_a_typeface(form):
            continue
        if form.startswith(("mc", "mac")) and len(form) >= 6:
            return True
        endings = tuple(ending for ending in _RESEARCH_NAME_ENDINGS if ending != "po")
        if any(form.endswith(ending) and len(form) >= len(ending) + 2 for ending in endings):
            return True
        # A compact unglossed label with at most one vowel can still name a research statistic.
        if (
            not _ordinary_word(form)
            and re.fullmatch(r"[a-z]{4,6}", form)
            and sum(letter in "aeiou" for letter in form) <= 1
            and not _display_page_label(form)
        ):
            return True
        # A research name stays a finding when the closed name is a personal name and not a page label.
        # The missing dictionary match alone neither keeps nor rejects the name.
        if _research_person_name(form):
            return True
    return False


def _names_a_letter(word: str) -> bool:
    """A short glossed form is a letter name when its main reading is a letter of an alphabet."""
    clause = _first_gloss_clause(word)
    return bool(re.search(
        r"\b(?:greek letter|letter representing|letter of the|letter in the|a letter of)\b",
        clause,
    ))


def _display_page_label(form: str) -> bool:
    """A closed name is a page label when its parts name a font, a letter, a foundry, or a display compound."""
    if not form or not re.fullmatch(r"[a-z]{4,}", form):
        return False
    if _ordinary_finding_sense(form) or _typeface_finding_sense(form) or _research_measure_name(form):
        return False
    forms = [form]
    if form.endswith("s") and not form.endswith(("ss", "us", "is")) and len(form) > 4:
        forms.append(form[:-1])
    for item in forms:
        if _noun_gloss(item) and item != form:
            continue
        # A closed name ending in font is a page font, including a short form.
        if item.endswith("font") and len(item) >= 5 and not _noun_gloss(item):
            return True
        if _noun_gloss(item) or _ordinary_word(item):
            continue
        # A closed name ending in a letter name is a display label, not a research name.
        for size in range(3, min(7, len(item) - 1)):
            tail = item[-size:]
            if len(item) - size >= 2 and _names_a_letter(tail):
                return True
        # A foundry tag closed onto a readable word names a face.
        for tag in ("abc", "neue", "itc", "gt"):
            if item.startswith(tag) and len(item) - len(tag) >= 3:
                rest = item[len(tag):]
                if _noun_gloss(rest) or _ordinary_word(rest) or not _noun_gloss(item):
                    if tag in {"gt", "abc", "neue", "itc"}:
                        return True
        # A short readable prefix closed onto an ordinary misspelling names a display label.
        for cut in range(2, min(5, len(item) - 2)):
            left, right = item[:cut], item[cut:]
            if (_noun_gloss(left) or _ordinary_word(left)) and _ordinary_word(right) and re.search(
                    r"\bmisspelling of\b", _noun_gloss(right)):
                return True
        # A display coinage can open with sch, keep a y, and close with er.
        if item.startswith("sch") and item.endswith("er") and "y" in item and len(item) >= 6:
            return True
    return False


def _page_coinage(form: str) -> bool:
    """An unglossed closed name is a page coinage when its spelling is a display label rather than a research name."""
    if not form or not re.fullmatch(r"[a-z]{4,}", form):
        return False
    if _direct_noun_gloss(form) or _ordinary_word(form) or _research_measure_name(form):
        return False
    if _ordinary_finding_sense(form) or _typeface_finding_sense(form):
        return False
    if _display_page_label(form) or _names_a_typeface(form) or _names_a_page_font(form) or _names_a_page_mark(form):
        return True
    # A display coinage often joins a readable stem to a short coined ending, or repeats a display cluster.
    if re.search(r"(?:ify|ammo|deck|mix|bit|jet)$", form) and len(form) >= 6:
        return True
    return False


def _research_person_name(form: str) -> bool:
    """A closed name stays a research subject when it names a person and is not a page label."""
    if not form or not re.fullmatch(r"[a-z]{4,}", form):
        return False
    if _direct_noun_gloss(form) or _ordinary_word(form):
        return False
    if _display_page_label(form) or _page_coinage(form) or _names_a_typeface(form):
        return False
    # A personal name can carry a Slavic, Romance, or other surname reading
    # that a display label does not use as its own page meaning.
    if "zh" in form and len(form) >= 6:
        return True
    if form.endswith(("ov", "ev", "oglu", "enko", "ovich", "ski")) and len(form) >= 6:
        return True
    if form.endswith(("eo", "ens", "ist", "ie")) and len(form) >= 6:
        return True
    if "sch" in form and not form.startswith("sch") and len(form) >= 6:
        return True
    if form.endswith("lo") and len(form) >= 5:
        return True
    # A short personal name can repeat a vowel or close on a final e.
    if len(form) == 4 and sum(form.count(v) > 1 for v in "aeiou") >= 1:
        return True
    if len(form) == 4 and form.endswith("e") and sum(letter in "aeiou" for letter in form) >= 2:
        return True
    return False


def _index_type_name_prefixes(glosses: dict[str, str]) -> None:
    """Record glossed type, script, and type-size names."""
    global _TYPE_NAMES
    names: set[str] = set()
    type_words = re.compile(
        r"typeface|point size|size of type|style of type|script style|black letter|gothic script|minuscule"
    )
    for noun, gloss in glosses.items():
        if not noun.isalpha() or len(noun) < 4:
            continue
        text = gloss
        followed = re.search(r"ellipsis of ([a-z][a-z0-9 -]*[a-z0-9])", gloss)
        if followed:
            base = followed.group(1).strip()
            text = text + " | " + glosses.get(base, "") + " | " + glosses.get(base.replace(" ", "-"), "")
        if type_words.search(text):
            names.add(noun)
    _TYPE_NAMES = names


def _cross_reference_only(gloss: str) -> bool:
    """The gloss only points at another form and does not define the noun."""
    clauses = [part.strip() for part in gloss.split("|") if part.strip()]
    if not clauses:
        return False
    return all(re.match(
        r"(?:plural of|alternative form of|alternative spelling of|obsolete form of|"
        r"synonym of|initialism of|abbreviation of|acronym of|ellipsis of)\b",
        clause,
    ) for clause in clauses)


def _type_size_name(word: str) -> bool:
    """The noun is a type size, including a form whose gloss only names that size."""
    names = _TYPE_SIZE_NAMES or set()
    if not word or not names:
        return False
    forms = {word, word.replace("-", " ")}
    if word.endswith("s") and len(word) > 4:
        forms.add(word[:-1])
    gloss = _noun_gloss(word)
    # A noun with its own definition is judged from that definition, not from a neighbor list.
    if gloss and not _cross_reference_only(gloss):
        return False
    if gloss:
        for base in re.findall(
                r"(?:plural of|alternative form of|alternative spelling of|acronym of|"
                r"abbreviation of|synonym of) ([a-z][a-z0-9 -]*[a-z0-9])",
                gloss):
            forms.add(base.strip())
            forms.add(base.strip().replace(" ", ""))
    return any(form in names for form in forms)


def _direct_noun_gloss(word: str) -> str:
    """Return a gloss stored for this spelling itself, not for a stripped plural."""
    if not word:
        return ""
    if _NOUN_GLOSSES is None:
        _noun_gloss(word)
    glosses = _NOUN_GLOSSES or {}
    if word in glosses:
        return glosses[word]
    closed = _CLOSED_GLOSSES or {}
    return closed.get(word, "")


def _noun_gloss(word: str) -> str:
    """Return the dictionary glosses for a noun. Lookup uses the whole word, not a short prefix."""
    global _NOUN_GLOSSES, _CLOSED_GLOSSES
    if not word:
        return ""
    if _NOUN_GLOSSES is None:
        glosses: dict[str, str] = {}
        closed: dict[str, str] = {}
        path = os.path.join(os.path.dirname(__file__), "noun_gloss.txt.gz")
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            for line in handle:
                if not line.strip() or line.startswith("#") or "\t" not in line:
                    continue
                noun, gloss = line.rstrip("\n").split("\t", 1)
                gloss = gloss.lower()
                glosses[noun] = gloss
                if "-" in noun or " " in noun:
                    key = noun.replace("-", "").replace(" ", "")
                    if key and key not in glosses:
                        closed[key] = gloss if key not in closed else closed[key] + " | " + gloss
        _NOUN_GLOSSES = glosses
        _CLOSED_GLOSSES = closed
        _index_type_sizes(glosses)
        _index_type_name_prefixes(glosses)
        _index_research_measure_names(glosses)
    flags, aliases = _noun_tables()
    candidates = [word]
    if word in aliases:
        candidates.append(aliases[word])
    if word.endswith("ies") and len(word) > 4:
        candidates.append(word[:-3] + "y")
    if word.endswith("s") and not word.endswith(("ss", "us", "is")) and len(word) > 3:
        candidates.append(word[:-1])
    if word.endswith("es") and len(word) > 4:
        candidates.append(word[:-2])
    found = ""
    for candidate in candidates:
        if candidate in _NOUN_GLOSSES:
            found = _NOUN_GLOSSES[candidate]
            break
        if candidate in aliases and aliases[candidate] in _NOUN_GLOSSES:
            found = _NOUN_GLOSSES[aliases[candidate]]
            break
    if not found and "-" not in word and " " not in word:
        # A one-letter left part still names the glossed form, as in a type measure.
        for cut in range(1, len(word) - 1):
            for joined in (word[:cut] + "-" + word[cut:], word[:cut] + " " + word[cut:]):
                if joined in _NOUN_GLOSSES:
                    found = _NOUN_GLOSSES[joined]
                    break
            if found:
                break
        if not found and _CLOSED_GLOSSES is not None:
            found = _CLOSED_GLOSSES.get(word, "")
    if not found:
        found = _printing_form_gloss(word)
    if not found and word.endswith("ing") and len(word) > 5:
        stem = word[:-3]
        for candidate in (stem, stem + "e", stem[:-1] if len(stem) > 2 and stem[-1] == stem[-2] else ""):
            if candidate and candidate in _NOUN_GLOSSES:
                found = _NOUN_GLOSSES[candidate]
                break
    if not found and word.endswith("ed") and len(word) > 4:
        for candidate in (word[:-1], word[:-2]):
            if candidate in _NOUN_GLOSSES:
                found = _NOUN_GLOSSES[candidate]
                break
    if not found:
        sources = _noun_sources()
        linked: list[str] = []
        for candidate in candidates:
            for source in sources.get(candidate, ()):
                gloss = _NOUN_GLOSSES.get(source, "")
                if gloss and gloss not in linked:
                    linked.append(gloss)
            if linked:
                break
        if linked:
            found = " | ".join(linked)
    if not found:
        return ""
    # A gloss that only names another headword still carries that headword's meaning.
    bare = found.strip(" .")
    folded = "".join(
        ch for ch in unicodedata.normalize("NFKD", bare) if not unicodedata.combining(ch)
    ).lower()
    if re.fullmatch(r"[a-z][a-z-]*", folded) and folded in _NOUN_GLOSSES and folded != word:
        found = found + " | " + _NOUN_GLOSSES[folded]
    seen: set[str] = set()
    pending = [found]
    while pending:
        current = pending.pop()
        for base in re.findall(
                r"(?:plural of|alternative form of|alternative spelling of|obsolete form of|"
                r"synonym of|initialism of|abbreviation of|acronym of|ellipsis of) ([a-z][a-z0-9 -]*[a-z0-9])",
                current):
            base = base.strip(" .")
            if base in seen:
                continue
            seen.add(base)
            followed = ""
            if base in _NOUN_GLOSSES:
                followed = _NOUN_GLOSSES[base]
            elif base.replace(" ", "-") in _NOUN_GLOSSES:
                followed = _NOUN_GLOSSES[base.replace(" ", "-")]
            elif base.replace("-", " ") in _NOUN_GLOSSES:
                followed = _NOUN_GLOSSES[base.replace("-", " ")]
            if followed and followed not in found:
                found = found + " | " + followed
                pending.append(followed)
    return found


def _page_document_gloss(word: str) -> bool:
    """The noun names a page mark, a document part, a printing object, or a screen object."""
    if not word:
        return False
    for form in _noun_forms(word):
        # A glossed plural stays that noun. A stripped stem is not a separate page object.
        if form != word and _direct_noun_gloss(word):
            continue
        if form != word and _page_document_gloss(form):
            return True
    gloss = _noun_gloss(word)
    if _type_size_name(word):
        return True
    # A typeface or font-format change stays a page object even when the name is ordinary or also has another sense.
    # An ordinary finding sense or a research name keeps the measured change even when the same spelling is also a face.
    if (_names_a_typeface(word) or _names_a_font_format(word) or _names_a_page_font(word) or _display_page_label(word)) and not (
            _typeface_finding_sense(word) or _ordinary_finding_sense(word) or _research_person_name(word)):
        return True
    # A character or mark used on the page stays a page object even when the closed form has no gloss.
    if _names_a_page_mark(word) and not _typeface_finding_sense(word):
        return True
    if not gloss:
        return (
            _compound_names_page_object(word)
            or _missing_form_names_page_object(word)
        )
    if re.search(
        r"punctuation|full stops|printed symbol|printed or written|used in printing|"
        r"word printed|book page|top of the page|head of a page|"
        r"diacritical|annotation|footnote|"
        r"image .{0,48}persists|"
        r"epilogue|postscript|appendix|typeface|layout has|"
        r"set of books|written on a book|selection object|side note|"
        r"ornament or knob|cloth placed over|initial letter|cover of a book|paper cover|"
        r"margin of a (?:document|book|page)|notes (?:written )?in the margin|"
        r"heading of a|under the main heading|character or symbol|"
        r"star-shaped character|symbol resembling|used to draw attention|"
        r"document or chapter|part of a larger composition|written work|"
        r"first letter of a word|page of (?:a |some )?book|title page|"
        r"covers of a book|jacket for a book|graphical user interface|"
        r"website|on-screen|screen object|text character|"
        r"line drawn underneath|line placed underneath|line overlaid|"
        r"first few words of a text|treatise|scholarly book|"
        r"projected on(?:to)? a screen|written by one's own hand|"
        r"person's own signature|figure that is a part of another figure|"
        r"cross reference|stands for a name or word",
        gloss,
    ):
        return True
    # Read each definition: a mark, book part, printed space, quotation, or screen object.
    for clause in _gloss_clauses(word):
        if _clause_names_page_object(clause):
            return True
    # A closed spelling can carry the page meaning even when the short gloss does not.
    closed = (_CLOSED_GLOSSES or {}).get(word, "")
    if closed and closed != gloss:
        for clause in (part.strip() for part in closed.split("|") if part.strip()):
            if _clause_names_page_object(clause):
                return True
    return False


def _clause_names_page_object(clause: str) -> bool:
    """One dictionary sense names a mark, a part of a book, printed text, or a screen object."""
    # A quoted example is not the definition of the noun.
    clause = re.sub(r'"[^"]*"', " ", clause)
    if re.search(r"\b(?:punctuation|paragraph break|paragraph mark|full stop)\b", clause):
        return True
    if re.search(r"\bsymbol\b", clause) and re.search(r"\b(?:paragraph|mark|printed|text|character)\b", clause):
        return True
    if re.search(r"\b(?:printing|printed|printer'?s?|manuscript|calligraphy|chase|typeset|type case)\b", clause) and re.search(
            r"\b(?:spaces?|characters?|type|text|letters?|book|page|manuscript|words?)\b", clause):
        return True
    if re.search(r"\b(?:book|page|document|endpaper|manuscript|article|chapter)\b", clause) and re.search(
            r"\b(?:part|cover|pasted|plot|excerpt|quotation|text|margin|corner|entry|heading)\b", clause):
        return True
    if re.search(r"\b(?:quotation|excerpt)\b", clause) and re.search(
            r"\b(?:text|document|webpage|page|type)\b", clause):
        return True
    if re.search(r"\b(?:webpage|website|web page|blog entry)\b", clause):
        return True
    if re.search(r"\b(?:note|heading)\b", clause) and re.search(r"\b(?:top of a page|page or galley)\b", clause):
        return True
    if re.search(r"\b(?:beginning of a line|dictionary|encyclopedia|thesaurus)\b", clause) and re.search(
            r"\b(?:word|entry|line|paragraph)\b", clause):
        return True
    if re.search(r"\b(?:space character|non-breaking space|raster|computer display|pixels?)\b", clause):
        return True
    if re.search(r"\b(?:ornament|asterisks?)\b", clause) and re.search(
            r"\b(?:text|chapter|article|magazine|periodical)\b", clause):
        return True
    if re.search(r"\b(?:line|character)\b", clause) and re.search(
            r"\b(?:above|placed above)\b", clause) and re.search(r"\b(?:text|character)\b", clause):
        return True
    if re.search(r"\bmetal block used to separate words\b", clause):
        return True
    # A definition can name the page, the book, or the printed mark without the older co-words.
    if re.search(r"\b(?:pages?|leaf|leaves|flyleaf|spine|textblock)\b", clause) and re.search(
            r"\b(?:books?|protective|text|printed|spine|binding|fold|folded|sheets?|textblock)\b", clause):
        return True
    if re.search(r"\bflyleaf\b", clause) and re.search(r"\bbooks?\b", clause):
        return True
    if re.search(r"\b(?:size of a book|book size|size of paper|paper size|size of type|style of type)\b", clause):
        return True
    if re.search(r"\b(?:book binding|style of book binding|bound book)\b", clause):
        return True
    if re.search(r"\b(?:hanging paragraph|paragraph indent)\b", clause) or re.fullmatch(r"an? hanging paragraph\.?", clause):
        return True
    if re.search(r"\bprinted\b", clause) and re.search(r"\bsheets?\b", clause) and re.search(
            r"\b(?:visible|other side|reverse)\b", clause):
        return True
    if re.search(r"\b(?:middle|thin|hair|word|figure|punctuation) space\b", clause):
        return True
    if re.search(r"\bmetal type\b", clause) and re.search(r"\bspaces?\b", clause):
        return True
    if re.search(r"\bspace\b", clause) and re.search(r"\b(?:letters?|punctuation|words?)\b", clause) and re.search(
            r"\b(?:between|narrowest|separate)\b", clause):
        return True
    if re.search(r"^the sign\b", clause) or re.search(r"⟨\s*№\s*⟩", clause):
        return True
    if re.search(r"\b(?:typeface|letterforms?|lower-case letters?|upper-case letters?|capital letters?|small letters|minuscule)\b", clause) and re.search(
            r"\b(?:baseline|midline|height|tops?|type|lower-case|upper-case|uppercase|letters?)\b", clause):
        return True
    if re.search(r"\b(?:type case|compositor'?s type)\b", clause):
        return True
    if re.search(r"\b(?:typeset|quoins?|hold the type)\b", clause) and re.search(
            r"\b(?:page|type|foot|side)\b", clause):
        return True
    if re.search(r"\b(?:slide chart|paper construction)\b", clause):
        return True
    if re.search(r"\bstatic text\b", clause) and re.search(r"\b(?:film|inserted|text)\b", clause):
        return True
    if re.search(r"\b(?:a quad|quad which|mutton quad|en quad|em quad)\b", clause):
        return True
    if re.search(r"\b(?:point size|size of type|former point)\b", clause):
        return True
    if re.search(r"\b(?:cast metal sorts?|metal sorts)\b", clause) and re.search(r"\b(?:printing|receptacle|thrown)\b", clause):
        return True
    if re.search(r"\b(?:hand press|form of type)\b", clause) and re.search(r"\b(?:platen|handle|bed|type)\b", clause):
        return True
    if re.search(r"\b(?:gothic script|black letter|blackletter|calligraphic form)\b", clause):
        return True
    if re.search(r"\bline of text\b", clause) and re.search(r"\b(?:overruns?|margin|column)\b", clause):
        return True
    if re.search(r"\b(?:hanging indentation|indentation that indents|indents the rest of the text)\b", clause):
        return True
    if re.search(r"\b(?:bookbinders?|covers for books|make covers)\b", clause):
        return True
    if re.search(r"\b(?:parchment|papyrus)\b", clause) and re.search(r"\b(?:roll|written|record)\b", clause):
        return True
    if re.search(r"\bbook\b", clause) and re.search(r"\b(?:folded|strip of paper|writing on one side)\b", clause):
        return True
    if re.search(r"\b(?:margins? of a text|margins to draw|mark .{0,24}margins)\b", clause):
        return True
    if re.search(r"\b(?:preface|introduction, preface|preamble)\b", clause):
        return True
    if re.search(r"\b(?:writing tablet|notebook or tablet|wooden writing)\b", clause):
        return True
    if re.search(r"\b(?:blank spaces in a book|ornamental design)\b", clause) and re.search(r"\bbook\b", clause):
        return True
    if re.search(r"\bprinted impression\b", clause) or (
            re.search(r"\bdouble impression\b", clause) and re.search(r"\b(?:paper|printing|printed)\b", clause)):
        return True
    if re.search(r"\b(?:sheets of paper|ream of paper|leaves which are stitched)\b", clause):
        return True
    if re.search(r"\b(?:above a headline|introductory paragraph|introductory section of a story)\b", clause):
        return True
    if re.search(r"\b(?:roll of paper or parchment|writing formed into a roll|document that can be rolled)\b", clause):
        return True
    if re.search(r"\bzero-width (?:joiner|non-joiner|space|character)\b", clause):
        return True
    if re.search(r"\b(?:script style|text set in)\b", clause) and re.search(r"\b(?:type|letterforms?|script)\b", clause):
        return True
    if re.search(r"\b(?:style of handwriting|handwriting developed|cursive handwriting|secretary hand)\b", clause):
        return True
    if re.search(r"\b(?:space between|gap between|amount of space)\b", clause) and re.search(
            r"\b(?:text|letters?|characters?|lines?|words?)\b", clause):
        return True
    if re.search(r"\b(?:proof taken|trial page|trial proof|made up into pages)\b", clause):
        return True
    if re.search(r"\bdeckle\b", clause) and re.search(r"\b(?:paper|edge|sheet)\b", clause):
        return True
    if re.search(r"\b(?:capitalization of text|beginning of the sentence)\b", clause):
        return True
    if re.search(r"\b(?:numerator|denominator)\b", clause) and re.search(r"\b(?:line|bar|separating)\b", clause):
        return True
    if re.search(r"\b(?:at sign|symbol @|right-to-left mark|grapheme joiner|combining grapheme)\b", clause):
        return True
    if re.search(r"\bcontrol character\b", clause) and re.search(r"\b(?:line break|width|joiner)\b", clause):
        return True
    if re.search(r"\b(?:printing press|printing-press)\b", clause) and re.search(
            r"\b(?:paper|sheet|frame|mask)\b", clause):
        return True
    if re.search(r"\b(?:marginal note|beside the main text|written beside)\b", clause):
        return True
    if re.search(r"\b(?:dash|symbol|hash)\b", clause) and re.search(
            r"\b(?:em|en|break|emphasis|telephony|computing|section|document)\b", clause):
        return True
    if re.search(r"\bspace\b", clause) and re.search(
            r"\b(?:em|en|digit|width|font|fonts|nominal)\b", clause):
        return True
    if re.search(r"\b(?:letter|initial)\b", clause) and re.search(
            r"\b(?:ornamental|begins a section|beginning of a section|section)\b", clause):
        return True
    if re.search(r"\b(?:first|final|opening|closing) few words of a text\b", clause):
        return True
    if re.search(r"\b(?:control character|line break)\b", clause) and re.search(
            r"\b(?:character|line|break|width)\b", clause):
        return True
    # A printed discoloration, a capitalised font, a combining mark, or a text indent is a page object.
    if re.search(r"\bdiscoloration of printed material\b", clause):
        return True
    if re.search(r"\ball letters are capitali[sz]ed\b", clause) or re.search(
            r"\b(?:text or a font|font) in which all letters\b", clause):
        return True
    if re.search(r"\bcombining (?:character|mark)\b", clause) or re.search(
            r"\bmodifies the appearance of other characters\b", clause):
        return True
    if re.search(r"\bunicode\b", clause) and re.search(r"\b(?:glyph|glyphs|character|metacharacter)\b", clause):
        return True
    if re.search(r"\b(?:left-to-right|right-to-left) embedding\b", clause):
        return True
    if re.search(r"\b(?:digital font|font designed|font whose design|used on the internet)\b", clause):
        return True
    if re.search(r"\btypesetting format\b", clause) or re.search(
            r"\bflush on the left\b", clause):
        return True
    if re.search(r"\b(?:character set|code point)\b", clause) and re.search(
            r"\b(?:grapheme|character|numerical offset)\b", clause):
        return True
    if re.search(r"\b(?:first print of a movie|offline editing of a film|stages of offline editing)\b", clause):
        return True
    if re.search(r"\bindented line\b", clause) or re.search(
            r"\bmargin and the start of an indented\b", clause):
        return True
    if re.search(r"\bmarks used to clarify meaning\b", clause) or re.search(
            r"\bsymbols and marks which are used to clarify meaning\b", clause):
        return True
    if re.search(r"\bsubdivision of a text\b", clause) or re.search(
            r"\bpassage in text\b", clause):
        return True
    return bool(re.search(r"\b(?:width of an em|half an em|unit of type)\b", clause))


def _typeface_names() -> set[str]:
    """Load typeface names once. These names describe a face, not a measured finding."""
    global _TYPEFACE_NAMES
    if _TYPEFACE_NAMES is None:
        found: set[str] = set()
        path = os.path.join(os.path.dirname(__file__), "typeface_names.txt.gz")
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            for line in handle:
                name = "".join(
                    ch for ch in unicodedata.normalize("NFKD", line.strip()) if not unicodedata.combining(ch)
                ).lower()
                name = name.replace(" ", "").replace("-", "")
                if name and not name.startswith("#") and re.fullmatch(r"[a-z]{4,}", name):
                    found.add(name)
        _TYPEFACE_NAMES = found
    return _TYPEFACE_NAMES


def _noun_forms(word: str) -> list[str]:
    """A plural or closed head still names the same noun."""
    forms = [word]
    if word.endswith("ies") and len(word) > 4:
        forms.append(word[:-3] + "y")
    if word.endswith("es") and len(word) > 4:
        forms.append(word[:-2])
    if word.endswith("s") and not word.endswith(("ss", "us", "is")) and len(word) > 3:
        forms.append(word[:-1])
    seen: list[str] = []
    for form in forms:
        if form and form not in seen:
            seen.append(form)
    return seen


_TYPE_STYLE_WORDS = (
    "sans", "serif", "mono", "code", "display", "text", "pro", "black", "neue",
    "condensed", "narrow", "slab", "rounded", "italic", "bold", "light", "thin",
    "regular", "medium", "font",
)
_SCRIPT_CUTS = ("sc", "tc", "jp", "kr", "hk", "cn", "tw")


def _names_a_typeface(word: str) -> bool:
    """A name is a page object when it names a typeface, even if the noun is ordinary or glossed."""
    if not word or not re.fullmatch(r"[a-z]{4,}", word):
        return False
    names = _typeface_names()
    style_endings = ("sans", "serif", "mono", "code")
    forms = list(_noun_forms(word))
    # A plural of a face whose singular ends in i is still that face.
    if word.endswith("s") and len(word) > 4 and word[:-1] not in forms:
        forms.append(word[:-1])
    for form in forms:
        # A glossed plural is still that noun. A stripped stem is not a separate face.
        # A resolved gloss on a missing plural does not hide the singular face.
        if form != word and (_direct_noun_gloss(word) or _ordinary_word(word)):
            continue
        if form in names:
            return True
        # A family name can be the opening of a listed face whose rest is a style word.
        if not _ordinary_word(form) and not _noun_gloss(form) and not _typeface_finding_sense(form):
            for ending in style_endings:
                if form + ending in names:
                    return True
            # The same family can open a listed face whose rest is another style or weight.
            for name in names:
                if name.startswith(form) and name != form and name[len(form):] in _TYPE_STYLE_WORDS:
                    return True
        # A closed family can add a style ending to a known face.
        for ending in _TYPE_STYLE_WORDS + _SCRIPT_CUTS + ("headline",):
            if form.endswith(ending) and len(form) - len(ending) >= 2:
                left = form[: -len(ending)]
                if left in names:
                    return True
                # A closed name ending in a type style is a face when that style is itself a typeface.
                if ending in {"sans", "serif"} and len(left) >= 2 and (_noun_gloss(left) or left in names) and (
                        "sans-serif" in (_NOUN_GLOSSES or {}) or _noun_gloss("sans-serif")):
                    return True
                # An unglossed closed name that ends in a type style, weight, or script cut is a face, not a finding.
                if (
                    ending in {"sans", "serif", "mono", "display", "pro", "black", "text", "headline"} | set(_SCRIPT_CUTS)
                    and not _noun_gloss(form)
                    and not _ordinary_word(form)
                    and not _typeface_finding_sense(form)
                    and (len(left) >= 4 or _noun_gloss(left) or left in names)
                ):
                    return True
        # A closed name that opens with a type style is a face, not a finding.
        if (
            not _noun_gloss(form)
            and not _ordinary_word(form)
            and not _research_measure_name(form)
            and not _typeface_finding_sense(form)
            and any(form.startswith(style) and len(form) - len(style) >= 3 for style in ("neue",))
        ):
            return True
        # A closed family can join a company initialism, a place, or an ordinary word to a page mark.
        if (
            not _noun_gloss(form)
            and not _ordinary_word(form)
            and not _research_measure_name(form)
            and not _typeface_finding_sense(form)
            and (
                _closed_family_names_typeface(form)
                or _coined_face_name(form)
                or _descriptive_face_compound(form)
                or _listed_face_variant(form)
                or _ends_with_typeface_word(form)
                or _glossed_prefix_face(form)
                or _ordinary_tail_face(form)
                or _shelter_stem_notice(form)
                or _family_stem_face(form)
                or _listed_family_stem(form)
                or _listed_face_ending(form)
                or _number_cut_face(form)
                or _short_ordinary_cut_face(form)
                or _joined_display_phrase(form)
                or _coined_page_label(form)
            )
        ):
            return True
    return False


def _coined_page_label(form: str) -> bool:
    """A closed label with no reading of its own is a page face when the spelling is a display coinage."""
    if not form or not re.fullmatch(r"[a-z]{4,}", form):
        return False
    if _direct_noun_gloss(form) or _ordinary_word(form) or _research_measure_name(form) or _typeface_finding_sense(form):
        return False
    # A display coinage can be the bare stem of a glossed tone, manner, or animal word.
    if _noun_gloss(form + "e"):
        return True
    # A display coinage can add a final e to a glossed word that already ends in e.
    if form.endswith("lee") and len(form) >= 6 and (_noun_gloss(form[:-1]) or _ordinary_word(form[:-1])):
        return True
    # A feminine display form can drop a final e from a glossed national or ordinary word.
    if form.endswith("ale") and len(form) >= 6 and (_noun_gloss(form[:-1]) or _ordinary_word(form[:-1])):
        return True
    # A display coinage can drop the opening h of an ordinary word.
    if _ordinary_word("h" + form) or _noun_gloss("h" + form):
        return True
    # A display coinage can close a short stem with ifer.
    if form.endswith("ifer") and len(form) >= 6:
        return True
    return False


def _stripped_plural_of_glossed(form: str) -> bool:
    """A stripped plural stem is still the glossed noun, not a separate face."""
    return bool(
        form
        and (
            _noun_gloss(form + "s")
            or _noun_gloss(form + "es")
            or _ordinary_word(form + "s")
            or _ordinary_word(form + "es")
        )
    )


def _display_face_part(part: str) -> bool:
    """A part names a display face when its reading is a type, script, brush, or letterform."""
    if not part:
        return False
    if part in _TYPE_STYLE_WORDS or part in _SCRIPT_CUTS or part in _typeface_names():
        return True
    gloss = _noun_gloss(part)
    return bool(re.search(
        r"\b(?:typeface|letterform|script style|calligraphy|brush|display type|printed letter|printing|printed)\b",
        gloss,
    ))


def _family_stem_face(form: str) -> bool:
    """A closed name is a face when a listed family opens it and the rest is a script, style, or cut."""
    if not form or _noun_gloss(form) or _ordinary_word(form) or _research_measure_name(form):
        return False
    names = _typeface_names()
    stems: dict[str, int] = {}
    for name in names:
        for size in range(4, min(len(name), 8)):
            stems[name[:size]] = stems.get(name[:size], 0) + 1
    for size in range(min(len(form) - 2, 8), 3, -1):
        stem = form[:size]
        rest = form[size:]
        listed = stem in names
        if stems.get(stem, 0) < 2 and not listed:
            continue
        if len(rest) < 2:
            continue
        # The rest has to be a style, a script cut, a listed face, or a script reading.
        if rest in names or rest in _TYPE_STYLE_WORDS or rest in _SCRIPT_CUTS or _display_face_part(rest):
            return True
        # A family stem can take a script cut even when that script has no dictionary gloss.
        if stems.get(stem, 0) >= 2 and any(
            name.startswith(stem) and any(style in name for style in ("sans", "serif", "mono"))
            for name in names
        ) and rest.isalpha() and len(rest) >= 4 and not _research_measure_name(rest):
            return True
    return False


def _listed_family_stem(form: str) -> bool:
    """A closed name is a face when a listed family opens with it and the rest is a type cut."""
    if not form or len(form) < 5 or _noun_gloss(form) or _ordinary_word(form) or _research_measure_name(form):
        return False
    if _typeface_finding_sense(form) or _stripped_plural_of_glossed(form):
        return False
    for name in _typeface_names():
        if not name.startswith(form) or name == form:
            continue
        rest = name[len(form):]
        if rest in _TYPE_STYLE_WORDS or rest in _SCRIPT_CUTS or rest in _typeface_names() or rest in {"ui"}:
            return True
        if rest and re.search(r"\btypeface\b", _noun_gloss(rest)):
            return True
    return False


def _listed_face_ending(form: str) -> bool:
    """A closed name is a face when it ends with a listed typeface."""
    if not form or _noun_gloss(form) or _ordinary_word(form):
        return False
    for name in _typeface_names():
        if len(name) >= 6 and form.endswith(name) and len(form) > len(name):
            return True
    return False


def _short_ordinary_cut_face(form: str) -> bool:
    """A short vowel-final name is a face when an ordinary stem leaves a two-letter ending."""
    if not form or len(form) != 6 or form[-1] not in "aeiou":
        return False
    if _noun_gloss(form) or _ordinary_word(form) or _research_measure_name(form):
        return False
    stem = form[:-2]
    return bool(len(stem) >= 4 and (_ordinary_word(stem) or stem in _typeface_names()) and not _ordinary_physical_tool(stem))


def _joined_display_phrase(form: str) -> bool:
    """A closed display phrase joins readable words with a short ordinary link."""
    if not form or _noun_gloss(form) or _ordinary_word(form) or _research_measure_name(form):
        return False
    for link in ("into", "and", "the"):
        cut = form.find(link)
        if cut >= 4 and cut + len(link) <= len(form) - 4:
            left, right = form[:cut], form[cut + len(link):]
            if (_noun_gloss(left) or _ordinary_word(left)) and (_noun_gloss(right) or _ordinary_word(right)):
                return True
    return False


def _number_cut_face(form: str) -> bool:
    """A closed display name can end with a spelled number."""
    if not form or _noun_gloss(form) or _ordinary_word(form) or _research_measure_name(form):
        return False
    for number in ("one", "two", "three", "four", "five"):
        if form.endswith(number) and len(form) - len(number) >= 4:
            left = form[: -len(number)]
            if not _ordinary_word(left) and not _research_measure_name(left):
                return True
    return False


def _descriptive_face_compound(form: str) -> bool:
    """A closed display name joins two glossed words, unless a part is a physical or measured finding."""
    if not form or not re.fullmatch(r"[a-z]{7,}", form):
        return False
    if _noun_gloss(form) or _ordinary_word(form) or _research_measure_name(form) or _typeface_finding_sense(form):
        return False
    if _stripped_plural_of_glossed(form):
        return False
    for cut in range(3, len(form) - 3):
        left, right = form[:cut], form[cut:]
        if not (_noun_gloss(left) and _noun_gloss(right)):
            continue
        if not ((len(left) >= 4 and len(right) >= 4) or (len(left) >= 3 and len(right) >= 7)):
            continue
        # A display phrase can open with a quality or size word and a glossed noun.
        if left in {"great", "big", "small", "little", "grand"} and _noun_gloss(right):
            return True
        # A research surname can split into ordinary words when one part is itself a physical finding.
        if (
            _physical_or_mark_sense(left)
            or _physical_or_mark_sense(right)
            or _quantity_sense(left)
            or _quantity_sense(right)
            or _measured_sense_gloss(left)
            or _measured_sense_gloss(right)
            or _ordinary_physical_tool(left)
            or _ordinary_physical_tool(right)
            or _ordinary_mark_finding(left)
            or _ordinary_mark_finding(right)
            or _typeface_finding_sense(left)
            or _typeface_finding_sense(right)
        ):
            continue
        left_display = _display_face_part(left) or bool(re.search(
            r"\b(?:machine used for printing|printing press|printing machine)\b", _noun_gloss(left)))
        right_display = _display_face_part(right) or bool(re.search(
            r"\b(?:machine used for printing|printing press|printing machine)\b", _noun_gloss(right)))
        # A research name stays a finding when one split part can be read as a typeface
        # and the other part is not a display modifier.
        if (left_display or right_display) and not (left_display and right_display):
            other = right if left_display else left
            if other not in _TYPE_STYLE_WORDS and other not in _SCRIPT_CUTS and not _ordinary_word(other):
                continue
        if left_display or right_display:
            return True
    return False


def _listed_face_variant(form: str) -> bool:
    """An unlisted closed name is a face when it extends a listed face or a listed family and a type style."""
    if not form or _noun_gloss(form) or _ordinary_word(form) or _research_measure_name(form):
        return False
    if _stripped_plural_of_glossed(form):
        return False
    names = _typeface_names()
    for name in names:
        if len(name) >= 4 and form.startswith(name) and len(form) > len(name):
            rest = form[len(name):]
            # The added part names a face, a style, a script cut, or a display edition. An ordinary remainder alone is not a face.
            if rest in names or rest in _TYPE_STYLE_WORDS or rest in _SCRIPT_CUTS or rest in {"premier", "next", "headline"}:
                return True
    # A script cut of a listed family still names that face when the closed form carries the style.
    if any(style in form for style in ("sans", "serif", "mono")):
        for name in names:
            shared = 0
            limit = min(len(form), len(name))
            while shared < limit and form[shared] == name[shared]:
                shared += 1
            if shared >= 7 and name != form:
                return True
    return False


def _ordinary_tail_face(form: str) -> bool:
    """A vowel-final closed name is a face when a short prefix closes onto an ordinary word with no finding sense."""
    if not form or len(form) < 6 or form[-1] not in "aeiou":
        return False
    if _noun_gloss(form) or _ordinary_word(form) or _research_measure_name(form) or _typeface_finding_sense(form):
        return False
    if _stripped_plural_of_glossed(form):
        return False
    for size in range(4, len(form) - 1):
        tail = form[-size:]
        prefix = form[:-size]
        if (
            len(prefix) <= 2
            and _ordinary_word(tail)
            and not _physical_or_mark_sense(tail)
            and not _quantity_sense(tail)
            and not _ordinary_physical_tool(tail)
        ):
            return True
    return False


def _shelter_stem_notice(form: str) -> bool:
    """A closed name is not a measured finding when its glossed stem names a shelter or a hillside cavity."""
    if not form or _noun_gloss(form) or _ordinary_word(form) or _research_measure_name(form):
        return False
    if _stripped_plural_of_glossed(form):
        return False
    if len(form) < 5 or form[-1] in "aeiou":
        return False
    stem = form[:-1]
    gloss = _noun_gloss(stem)
    return bool(len(stem) >= 4 and re.search(r"\b(?:shelter|hillside|cavity in a hill)\b", gloss))


def _glossed_prefix_face(form: str) -> bool:
    """A vowel-final closed name is a face when a glossed prefix leaves a short ending and no part is a finding."""
    if not form or len(form) < 6 or form[-1] not in "aeiou":
        return False
    if _noun_gloss(form) or _ordinary_word(form) or _research_measure_name(form) or _typeface_finding_sense(form):
        return False
    if _stripped_plural_of_glossed(form):
        return False
    prefixed = False
    names = _typeface_names()
    for cut in range(4, len(form)):
        ending = form[cut:]
        prefix = form[:cut]
        # A short ending names a face only when the prefix is a listed face or the ending is a style or script cut.
        # A research name can share a glossed prefix. Only a listed face, a style, or a script cut names a face.
        if prefix in names and (ending in names or ending in _TYPE_STYLE_WORDS or ending in _SCRIPT_CUTS):
            prefixed = True
            break
        if ending in _TYPE_STYLE_WORDS or ending in _SCRIPT_CUTS:
            prefixed = True
            break
    if not prefixed:
        return False
    # A research surname stays a finding when one readable part is a physical or measured mark.
    for cut in range(3, len(form) - 2):
        left, right = form[:cut], form[cut:]
        if (
            _physical_or_mark_sense(left)
            or _physical_or_mark_sense(right)
            or _ordinary_physical_tool(left)
            or _ordinary_physical_tool(right)
            or _ordinary_mark_finding(left)
            or _ordinary_mark_finding(right)
            or _quantity_sense(left)
            or _quantity_sense(right)
        ):
            return False
    return True


def _ends_with_typeface_word(form: str) -> bool:
    """A closed name is a face when it ends with a glossed word whose definition is a typeface."""
    if not form or _noun_gloss(form) or _ordinary_word(form) or len(form) < 10:
        return False
    if _stripped_plural_of_glossed(form):
        return False
    for cut in range(4, len(form) - 5):
        tail = form[cut:]
        if len(tail) >= 6 and re.search(r"\btypeface\b", _noun_gloss(tail)):
            return True
    return False


def _coined_face_name(form: str) -> bool:
    """A closed name with no reading of its own is a face when its parts are a coined label, not a finding."""
    if not form or not re.fullmatch(r"[a-z]{5,}", form):
        return False
    if _noun_gloss(form) or _ordinary_word(form) or _research_measure_name(form) or _typeface_finding_sense(form):
        return False
    # A stripped plural of a glossed noun is still that noun, not a coined face.
    if (
        _noun_gloss(form + "s")
        or _noun_gloss(form + "es")
        or _ordinary_word(form + "s")
        or _ordinary_word(form + "es")
    ):
        return False
    # A short glossed stem with a final vowel is a coined face. A longer research name is not.
    stem = form[:-1]
    if (
        form[-1] in "aeiou"
        and 5 <= len(form) <= 6
        and len(stem) >= 4
        and (_noun_gloss(stem) or _ordinary_word(stem))
    ):
        return True
    # A glossed stem closed with ito or ita is a face name.
    if len(form) >= 6 and form.endswith(("ito", "ita")):
        left = form[:-3]
        if len(left) >= 3 and (_noun_gloss(left) or _ordinary_word(left)):
            return True
    # An ordinary word with no gloss of its own, closed onto a cardinal number, names a face.
    if len(form) >= 7:
        for cut in range(4, len(form) - 2):
            left, right = form[:cut], form[cut:]
            if (
                _ordinary_word(left)
                and not _noun_gloss(left)
                and _first_gloss_clause(right).startswith("the cardinal number")
            ):
                return True
    return False


def _first_gloss_clause(word: str) -> str:
    """The main dictionary sense, used when a later clause would blur the reading."""
    gloss = _noun_gloss(word)
    if not gloss:
        return ""
    return gloss.split("|")[0].strip()


def _closed_family_names_typeface(form: str) -> bool:
    """A closed name with no gloss is a typeface when its parts name a company, a place, or a page mark."""
    if not form or len(form) < 6:
        return False
    # A company initialism closed onto another glossed word names a family, not a measured finding.
    for cut in range(2, len(form) - 2):
        left, right = form[:cut], form[cut:]
        clause = _first_gloss_clause(left)
        # A research name can share letters with an initialism. Only a company initialism names a family.
        if (
            clause.startswith(("initialism", "abbreviation", "acronym"))
            and len(right) >= 3
            and _noun_gloss(right)
            and re.search(r"\b(?:company|corporation|firm)\b", _noun_gloss(left))
        ):
            return True
        # An ordinary word closed onto a city or capital names a place family.
        # A later mention of towns does not make the right part a place.
        place = _first_gloss_clause(right)
        followed = re.match(r"(?:plural of|alternative form of) ([a-z]+)\b", place)
        if followed:
            place = _first_gloss_clause(followed.group(1))
        if _ordinary_word(left) and len(left) >= 3 and re.search(
                r"^(?:a |an |the )?(?:city|capital|town|village|municipality)\b|\b(?:city|capital|town) (?:in|of)\b",
                place):
            return True
    # A place name closed onto an international abbreviation names a family.
    if form.endswith("intl") and len(form) > 7:
        left = form[:-4]
        if re.search(r"\b(?:country|republic|kingdom|state)\b", _noun_gloss(left)):
            return True
    # An ordinary display word closed onto a short edition word names a face.
    if form.endswith("new") and len(form) > 6 and _ordinary_word(form[:-3]) and not _typeface_finding_sense(form):
        return True
    # A foundry tag closed onto a longer name can be a family. A research name that only opens
    # with the same letters as an initialism stays a finding.
    if len(form) >= 8 and form.startswith(("gt", "abc", "itc")):
        right = form[2:] if form.startswith("gt") else form[3:]
        if len(right) >= 4 and not _typeface_finding_sense(form) and not _research_measure_name(form):
            return True
    # A closed name ending in type names a face when the form itself has no reading.
    if form.endswith("type") and len(form) >= 8 and not _research_measure_name(form) and not _typeface_finding_sense(form):
        return True
    # A closed display name can join spelled numbers to a glossed word.
    for number in ("one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "sixty"):
        at = form.find(number)
        if at >= 0 and _noun_gloss(form[at + len(number):]) and not _typeface_finding_sense(form):
            return True
    # An ordinary word closed onto a short page mark is a face, not a finding.
    if len(form) >= 7 and _ordinary_word(form[:-2]) and _page_document_gloss(form[-2:]):
        return True
    return False


def _names_a_page_font(word: str) -> bool:
    """A closed form names a page font when it joins a document or graphics format, or an embedding, to a font."""
    if not word or not re.fullmatch(r"[a-z]{5,}", word) or _noun_gloss(word):
        return False
    for form in _noun_forms(word):
        if not form.endswith("font") or len(form) < 5:
            continue
        # A short closed name ending in font is still a page font.
        if len(form) <= 6 and not _noun_gloss(form):
            return True
        left = form[:-4]
        if left in {
            "web", "variable", "embedded", "embed", "pdf", "svg", "digital",
            "opentype", "truetype", "sfnt", "cff", "otf", "ttf", "woff", "eot",
        }:
            return True
        left_gloss = _noun_gloss(left) or _noun_gloss(left[:-2] + "ed" if left.endswith("ed") else "")
        if not left_gloss and left.endswith("ed"):
            left_gloss = _noun_gloss(left[:-2]) or _noun_gloss(left[:-1])
        if re.search(r"\b(?:portable document|scalable vector|embedded|embedding|document format|graphic stored)\b", left_gloss):
            return True
        guessed = _font_media_type(left)
        if guessed:
            return True
    return False


def _font_media_type(label: str) -> bool:
    """A format label names a page font when the standard media type is a font, including an embedded font object."""
    if not label:
        return False
    spelled = label
    for word, digit in (("one", "1"), ("two", "2"), ("three", "3")):
        if spelled.endswith(word) and len(spelled) > len(word):
            spelled = spelled[: -len(word)] + digit
    # SFNT and CFF are font formats even when the media-type table has no entry for the label.
    if label in {"sfnt", "cff", "otf", "ttf", "woff", "woff2", "eot"} or spelled in {"sfnt", "cff", "otf", "ttf", "woff", "woff2", "eot"}:
        return True
    mimetypes.init()
    for candidate in (label, spelled):
        guessed = mimetypes.guess_type("file." + candidate)[0] or ""
        if guessed.startswith("font/") or guessed in {
            "application/pdf",
            "image/svg+xml",
            "application/vnd.ms-fontobject",
            "application/vnd.ms-opentype",
            "application/font-sfnt",
            "application/x-font-ttf",
            "application/x-font-otf",
        }:
            return True
    return False


def _unicode_page_marks() -> set[str]:
    """Fold Unicode names of marks, spaces, signs, and symbols used on a page."""
    global _UNICODE_PAGE_MARKS
    if _UNICODE_PAGE_MARKS is None:
        found: set[str] = set()
        for code in range(0x110000):
            char = chr(code)
            if unicodedata.category(char)[0] in {"L", "N"}:
                continue
            try:
                name = unicodedata.name(char)
            except ValueError:
                continue
            folded = re.sub(r"[^a-z]", "", name.lower())
            if len(folded) >= 4:
                found.add(folded)
        _UNICODE_PAGE_MARKS = found
    return _UNICODE_PAGE_MARKS


def _names_a_page_mark(word: str) -> bool:
    """A missing closed form is a page mark when a Unicode character name identifies that mark."""
    if not word or not re.fullmatch(r"[a-z]{4,}", word):
        return False
    if _noun_gloss(word) or _ordinary_word(word) or _typeface_finding_sense(word):
        return False
    marks = _unicode_page_marks()
    continuations = ("space", "joiner", "mark", "sign", "symbol", "character", "separator", "accent", "accents")
    for form in _noun_forms(word):
        if form in marks:
            return True
        # A closed name can omit the final space, joiner, mark, accent, or formatting word of the character name.
        if len(form) >= 8:
            for ending in continuations + ("formatting", "isolate"):
                if form + ending in marks:
                    return True
            for mark in marks:
                if mark.startswith(form) and mark != form and len(mark) - len(form) <= 12:
                    return True
        # A closed name can omit the leading combining word of a joiner or mark.
        if len(form) >= 10 and form.endswith(("joiner", "mark", "sign", "symbol", "accent", "space")):
            for mark in marks:
                if mark != form and mark.endswith(form) and (
                        mark.startswith("combining") or "joiner" in mark or mark.endswith("mark")):
                    return True
        # A closed name can omit the leading control word of a formatting character.
        if len(form) >= 12:
            for mark in marks:
                if mark != form and mark.endswith(form) and len(mark) - len(form) <= 16:
                    return True
    return False


def _names_a_font_format(word: str) -> bool:
    """A missing name is a page object when the standard media type says it is a font format."""
    if not word or not re.fullmatch(r"[a-z0-9]{3,}", word):
        return False
    mimetypes.init()
    for form in _noun_forms(word):
        guessed = mimetypes.guess_type("file." + form)[0] or ""
        if guessed.startswith("font/"):
            return True
    return False


def _ordinary_finding_sense(word: str) -> bool:
    """An ordinary word stays a finding when a sense is a dwelling, drink, garment, textbook, weapon, or mark."""
    if not word or not _noun_gloss(word):
        return False
    clauses = _gloss_clauses(word)
    if not clauses:
        return False
    # A later rope, projectile, or sheet sense does not keep a head whose main reading is a page object.
    if _clause_names_page_object(clauses[0]) or re.search(
            r"\b(?:heading or caption|newspaper article|size of a book|printed symbol|bullet)\b", clauses[0]):
        return False
    senses = (
        r"\b(?:pustule|pus-filled|formed as a scar|pit, especially)\b",
        r"\b(?:small house|room on a ship|where people sleep|enclosed compartment)\b",
        r"\b(?:ale|beer)\b",
        r"\b(?:pullover shirt|machine-knit fabric|garment knitted|breed of .{0,12}cattle|channel islands)\b",
        r"\b(?:introductory textbook|coat of paint|igniter)\b",
        r"\b(?:weapons and equipment|arms and ammunition|where arms and ammunition)\b",
    )
    for clause in _gloss_clauses(word):
        if any(re.search(sense, clause) for sense in senses):
            return True
    return False


def _typeface_finding_sense(word: str) -> bool:
    """A typeface name stays a finding when another sense is a quantity, occupation, or physical mark."""
    for form in _noun_forms(word):
        if (
            _explicit_quantity(form)
            or _quantity_head(form)
            or _quantity_sense(form)
            or _price_or_statistic_gloss(form)
            or _measured_sense_gloss(form)
            or _physical_or_mark_sense(form)
            or _ordinary_person_finding(form)
            or _ordinary_mark_finding(form)
            or _ordinary_physical_tool(form)
            or _ordinary_role_or_object_finding(form)
            or _ordinary_finding_sense(form)
        ):
            return True
    return False


def _compound_names_page_object(word: str) -> bool:
    """A closed compound with no gloss can still name a page line, mark, or space."""
    if not word or not re.fullmatch(r"[a-z]{4,}", word):
        return False
    if _noun_gloss(word):
        return False
    for cut in range(2, len(word) - 1):
        left, right = word[:cut], word[cut:]
        if not (_noun_gloss(left) and _noun_gloss(right)):
            continue
        # A repeated line at the head or foot of the page is a page object.
        if left == "running" and right in {"head", "foot", "header", "footer"}:
            return True
        if _page_document_gloss(left) and _page_document_gloss(right):
            return True
        # A closed form with two glossed parts is a page object when one part is a page line, mark, or document part.
        # A research name stays a finding when the only page reading is a typeface split out of the name.
        if len(left) >= 4 and len(right) >= 4 and (_page_document_gloss(left) or _page_document_gloss(right)):
            page_part = left if _page_document_gloss(left) else right
            other = right if page_part == left else left
            # A typeface reading of one split part does not make a research name a page object.
            if (
                re.search(r"\btypeface\b", _noun_gloss(page_part))
                and not _page_document_gloss(other)
                and other not in _TYPE_STYLE_WORDS
            ):
                continue
            return True
        # A closed name can join a short text form to another glossed part.
        if left in {"tex", "text"} and _noun_gloss(right) and _page_document_gloss(left):
            return True
    return False


def _type_name_variant(form: str) -> bool:
    """A missing name is a type object when it is a short variant of a glossed type name."""
    for noun in _TYPE_NAMES or ():
        if noun == form or len(noun) < 4:
            continue
        shared = 0
        while shared < min(len(form), len(noun)) and form[shared] == noun[shared]:
            shared += 1
        if shared >= 4 and (len(form) - shared) <= 2 and (len(noun) - shared) <= 2:
            return True
    return False


def _french_ite_names_no_finding(form: str) -> bool:
    """A missing French -ite spelling reports no finding when the English -ity noun is not a measure."""
    english = form[:-3] + "ity"
    if not _noun_gloss(english):
        return False
    return not (
        _explicit_quantity(english)
        or _quantity_sense(english)
        or _price_or_statistic_gloss(english)
        or _measured_sense_gloss(english)
        or _physical_or_mark_sense(english)
        or _ordinary_person_finding(english)
        or _measured_coinage(english)
    )


def _missing_form_names_page_object(word: str) -> bool:
    """A missing form can still be a text formula, a cancel leaf, or a type measure."""
    if not word or not re.fullmatch(r"[a-z]{5,}", word) or _noun_gloss(word):
        return False
    forms = [word]
    if word.endswith("s") and not word.endswith(("ss", "us", "is")) and len(word) > 4:
        forms.append(word[:-1])
    glosses = _NOUN_GLOSSES or {}
    for form in forms:
        # An unglossed name can still be the same page object as a longer glossed stem.
        for stem_len in range(6, len(form)):
            stem = form[:stem_len]
            if stem in glosses and _page_document_gloss(stem):
                return True
        # A missing type name can be a short variant of a glossed type, script, or type size.
        if not _ordinary_word(form) and not _measured_coinage(form) and _type_name_variant(form):
            return True
        # A French spelling of an English noun is not a measured finding unless that noun is one.
        if (
            form.endswith("ite")
            and len(form) >= 6
            and not _ordinary_word(form)
            and not _measured_coinage(form)
            and _french_ite_names_no_finding(form)
        ):
            return True
        if form.endswith("cipit"):
            for noun in glosses:
                if noun.endswith("cipit") and noun != form and _page_document_gloss(noun):
                    return True
        for ending in ("ans", "um"):
            if form.endswith(ending) and len(form) - len(ending) >= 6:
                stem = form[:-len(ending)]
                if _page_document_gloss(stem):
                    return True
        if form.endswith("umen") and len(form) > 5:
            english = form[:-2] + "e"
            english_gloss = _noun_gloss(english)
            if re.search(r"\b(?:roll or scroll|bound book|ancient books)\b", english_gloss):
                return True
        if form.endswith("figure") and len(form) > 8:
            left = form[:-6]
            left_gloss = _noun_gloss(left)
            if re.search(r"\b(?:machine used for printing|printing press)\b", left_gloss):
                return True
            # A lining, oldstyle, or text figure is a numeral style used on the page.
            if left in {
                "lining", "oldstyle", "text", "ranging", "tabular", "nonlining", "proportional",
                "medieval", "hanging", "denominator", "numerator", "petite", "small",
            } and re.search(r"\b(?:numeral|digit|number)\b", _noun_gloss("figure")):
                return True
            # A petite figure is a small numeral style when petite means small and figure names a number.
            if (
                left == "petite"
                and re.search(r"\b(?:small|short|slender)\b", _noun_gloss("petite"))
                and re.search(r"\b(?:numeral|digit|number)\b", _noun_gloss("figure"))
            ):
                return True
            # A glossed measure closed onto a figure is a numeral style when the figure names a number.
            if _noun_gloss(left) and re.search(r"\b(?:numeral|digit|number)\b", _noun_gloss("figure")) and re.search(
                    r"\b(?:proportion|proportional|numeral|digit|figure)\b", left_gloss or _noun_gloss(left)):
                return True
        if form.endswith("figures") and len(form) > 9:
            left = form[:-7]
            if _noun_gloss(left) and re.search(
                    r"\b(?:textual material|numeral|digit)\b", _noun_gloss("figures") or _noun_gloss("figure")):
                return True
            if left in {"lining", "oldstyle", "text", "ranging", "tabular", "nonlining"} and re.search(
                    r"\b(?:numeral|digit|number)\b", _noun_gloss("figure")):
                return True
        if form.endswith("edges") and len(form) > 7:
            left = form[:-5]
            left_gloss = _noun_gloss(left) or _noun_gloss(left[:-1] if left.endswith("d") else "")
            if left_gloss and re.search(r"\b(?:sprinkl\w*|gild\w*|gold|colou?r)\b", left_gloss):
                return True
        if form.endswith("edge") and len(form) > 6:
            left = form[:-4]
            left_gloss = _noun_gloss(left) or _noun_gloss(left + "e")
            if re.search(r"\b(?:gild\w*|gold|coating|deckle|paper)\b", left_gloss):
                return True
            if _lookup_gloss_form((left + "e" if left.endswith("l") else left) + " edge"):
                edge_gloss = _lookup_gloss_form((left + "e" if not _noun_gloss(left) else left) + " edge")
                if re.search(r"\b(?:paper|deckle|rough)\b", edge_gloss):
                    return True
        if form.endswith("edges") and len(form) > 7:
            left = form[:-5]
            left_gloss = " ".join(part for part in (
                left,
                _noun_gloss(left),
                _noun_gloss(left[:-1]) if left.endswith("d") else "",
                _noun_gloss(left[:-2] + "ing") if left.endswith("ed") else "",
                _noun_gloss(left[2:]) if left.startswith("un") else "",
            ) if part)
            if re.search(r"\b(?:marbl\w*|decorat\w*|paper|mottled|speck\w*|stain\w*|discolor\w*|uncut|cut)\b", left_gloss):
                return True
        if form.endswith("spacing") and len(form) > 8:
            left = form[:-7]
            if _noun_gloss(left) and re.search(
                    r"\b(?:space between|spaces?|separated by spaces)\b", _noun_gloss("spacing")):
                return True
        if form.endswith("proof") and len(form) > 7:
            left = form[:-5]
            proof_gloss = _noun_gloss(left + " proof") or _noun_gloss(form) or _lookup_gloss_form(left + " proof")
            if _noun_gloss(left) and re.search(r"\b(?:trial|proof|pages?|galley)\b", proof_gloss or _noun_gloss("proof")):
                return True
        if form.endswith("em") and len(form) > 4:
            left = form[:-2]
            if re.search(r"\b(?:cardinal number|digit)\b", _noun_gloss(left)) and _page_document_gloss("em"):
                return True
        if form.endswith("perem") and len(form) > 6:
            left = form[:-5]
            if re.search(r"\b(?:cardinal number|digit)\b", _noun_gloss(left)) and _page_document_gloss("em"):
                return True
        if form.endswith("width") and len(form) > 7:
            left = form[:-5]
            wide = _lookup_gloss_form(left + "-width space") or _lookup_gloss_form(left + " width space")
            if wide and re.search(r"\b(?:control character|line break|space)\b", wide):
                return True
        if form.endswith("joiner") and len(form) > 8:
            left = form[:-6]
            if _noun_gloss(left) and re.search(r"\b(?:joins?|joining)\b", _noun_gloss("joiner")):
                joined = _lookup_gloss_form(left + " joiner") or _lookup_gloss_form("zero-width joiner")
                if re.search(r"\b(?:word|language|text)\b", _noun_gloss(left)) or (
                        joined and _clause_names_page_object(joined)):
                    return True
        if form.endswith("indent") and len(form) > 7:
            left = form[:-6]
            hanging = _noun_gloss("hanging indent") or _noun_gloss("hanging indentation")
            if left in {"hang", "hanging"} and hanging and _page_document_gloss("hanging indent"):
                return True
            indent_gloss = _noun_gloss("indent") or _noun_gloss("indentation")
            if indent_gloss and re.search(r"\bindented line\b", indent_gloss) and (
                    left in {"left", "right", "first", "firstline", "par", "paragraph", "hang", "hanging"}
                    or left.endswith("line")
                    or _noun_gloss(left)):
                return True
        if form.endswith("skip") and len(form) > 6:
            left = form[:-4]
            if left in {"baseline", "par", "paragraph", "line"} and (
                    _noun_gloss(left) or left == "par"):
                return True
        if form in {"flushleft", "flushright"} or form.endswith(("flushleft", "flushright")):
            if _noun_gloss("flush") and (_noun_gloss("left") or _noun_gloss("right")):
                return True
        if form.endswith("punctuation") and len(form) > 12:
            left = form[:-11]
            punct = _noun_gloss("punctuation")
            if (_noun_gloss(left) or left in {"hanging", "hang"}) and punct and re.search(
                    r"\b(?:marks used to clarify|symbols and marks)\b", punct):
                return True
        if form in {"nonbreaking", "nobreak"} or form.startswith("nonbreaking"):
            spaced = _lookup_gloss_form("non-breaking space") or _lookup_gloss_form("nonbreaking space")
            if spaced and (_clause_names_page_object(spaced) or re.search(r"\bspace character\b", spaced)):
                return True
        if form in {"typeone", "type1"} and (_page_document_gloss("type") or _page_document_gloss("font")):
            return True
        if form.endswith("hyphen") and len(form) > 7:
            left = form[:-6]
            if left in {"nb", "nonbreaking", "nobreak"} and _page_document_gloss("hyphen"):
                return True
        if form.endswith("case") and len(form) > 6:
            left = form[:-4]
            case_gloss = _noun_gloss(left + " case") or _lookup_gloss_form(left + " case")
            if case_gloss and re.search(r"\b(?:capitalization|capital|letter)\b", case_gloss):
                return True
            # Unicase is a letter case with a single set of letters.
            letter_case = _lookup_gloss_form("letter case") or _noun_gloss("lettercase")
            if left in {"uni", "single"} and letter_case and re.search(
                    r"\b(?:majuscule|minuscule|uppercase|lowercase|letter)\b", letter_case):
                return True
        if form.endswith("ligature") and len(form) > 10:
            left = form[:-8]
            ligature = _noun_gloss("ligature")
            if ligature and re.search(r"\b(?:character|glyph|letters)\b", ligature) and (
                    left in {"discretionary", "optional", "standard", "required"} or _noun_gloss(left) or _ordinary_word(left) or (
                        left.endswith("ed") and (
                            _ordinary_word(left[:-2]) or _ordinary_word(left[:-1])
                            or _noun_gloss(left[:-2]) or _noun_gloss(left[:-1])))):
                return True
        if form.endswith("zero") and len(form) > 6:
            left = form[:-4]
            slashed = _noun_gloss("slashed zero") or _lookup_gloss_form("slashed zero")
            if left in {"dotted", "slashed", "dashed"} and (
                    slashed or re.search(r"\b(?:numeral|digit|glyph)\b", _noun_gloss("zero"))):
                return True
            # An alternate zero is a numeral style when the left part names an alternate form.
            if re.search(r"\b(?:alternate|alternative)\b", _noun_gloss(left)) and re.search(
                    r"\b(?:numeral|digit|glyph)\b", _noun_gloss("zero")):
                return True
        if form.endswith("alternates") and len(form) > 12:
            left = form[:-10]
            alternate = _noun_gloss("alternate") or _noun_gloss("alternative")
            if (_ordinary_word(left) or _noun_gloss(left)) and re.search(
                    r"\b(?:substitute|alternative|take the place)\b", alternate):
                return True
        if form.endswith(("ify", "ise", "ize")) and len(form) > 6:
            stem = form[:-3]
            if len(stem) >= 5 and _page_document_gloss(stem):
                return True
        if form.startswith("narrownobreak") or form.endswith("nobreak"):
            spaced = _lookup_gloss_form("narrow no-break space") or _lookup_gloss_form("no-break space")
            if spaced and re.search(r"\b(?:space character|wrapping|line break)\b", spaced):
                return True
        if form.endswith("sewn") and len(form) > 6:
            left = form[:-4]
            if _noun_gloss(left) and re.search(r"\b(?:stitch\w*|sewing|sew)\b", _noun_gloss("sewing")):
                return True
        if form.endswith("sewing") and len(form) > 8:
            left = form[:-6]
            if _noun_gloss(left) and re.search(r"\bstitch\w*\b", _noun_gloss("sewing")):
                return True
        if form.endswith("bound") and len(form) > 7:
            left = form[:-5]
            if _noun_gloss(left) and re.search(r"\b(?:binding|bound|book)\b", _noun_gloss("binding") or "binding"):
                return True
        if form.endswith("mount") and len(form) > 7:
            left = form[:-5]
            if _noun_gloss(left) and re.search(r"\bmount(?:ing|ed)?\b", _noun_gloss("mount")):
                return True
        if form.endswith("in") and len(form) > 6:
            left = form[:-2]
            stem = left[:-2] if left.endswith("ed") else left
            if _noun_gloss(stem) or _noun_gloss(left):
                tip = _noun_gloss(stem) or _noun_gloss(left)
                if re.search(r"\b(?:end of something|pointed|tip)\b", tip):
                    return True
        if form.endswith("height") and len(form) > 8:
            left = form[:-6]
            left_gloss = " ".join(part for part in (_noun_gloss(left), _noun_gloss(left + "s")) if part)
            if re.search(r"\b(?:capital letters?|lower-case letter|lowercase|typeface|capitals)\b", left_gloss):
                return True
        if form.endswith("box") and len(form) > 6:
            left = form[:-3]
            # A missing compound whose right part is a container names that container.
            if left in glosses and _noun_gloss("box") and re.search(
                    r"\b(?:container|enclosure|receptacle|case)\b", _noun_gloss("box")):
                return True
    return False


def _price_or_statistic_gloss(word: str) -> bool:
    """A page sense does not hide a price, rate, or statistic that the same noun also names."""
    gloss = _noun_gloss(word)
    return bool(re.search(r"\b(?:price|statistic|interest rate|exchange rate)\b", gloss))


def _gloss_clauses(word: str) -> list[str]:
    """Each dictionary sense is judged on its own, not against words from another sense."""
    gloss = _noun_gloss(word)
    if not gloss:
        return []
    return [part.strip() for part in gloss.split("|") if part.strip()]


def _measured_sense_gloss(word: str) -> bool:
    """A measured amount or deviation stays a finding even when another sense is a mark."""
    for clause in _gloss_clauses(word):
        # A mark, a sheet of paper, or a jot is not a measured economic amount.
        if re.search(
            r"\b(?:mark|diacritical|punctuation|paper|sheets?|page|jot|whit|printed|screen)\b",
            clause,
        ):
            continue
        # A space between letters, words, or lines of text is not a measured economic amount.
        if re.search(r"\b(?:space|gap)\b", clause) and re.search(
                r"\b(?:text|letters?|characters?|lines?|words?)\b", clause):
            continue
        # An average mass of a followed animal or element is not a measured economic amount.
        if re.search(r"\b(?:average mass|atomic mass|relative atomic)\b", clause):
            continue
        if re.search(r"\bsmallest amount\b", clause):
            continue
        # A quantity of food or a slash synonym is not a measured economic amount.
        if re.search(r"\b(?:food|broth|drink|watery)\b", clause):
            continue
        # Favorable conditions or an optimum are not a measured economic finding.
        if re.search(r"\b(?:favou?rable conditions?|optimum)\b", clause):
            continue
        if re.search(r"\b(?:amount|quantity|average|statistic|percent|deformation|deviation|frequency range|range of frequencies)\b", clause):
            return True
    return False


def _measured_gloss(word: str) -> bool:
    """The noun names a measured property, including one that also has a physical sense."""
    gloss = _noun_gloss(word)
    if not gloss:
        return False
    return bool(re.search(
        r"curvature|convexity|\bbevel\b|\bslant\b|degree of deviation|"
        r"\bstatistic\b|\bexponent\b|eigenvalue|correlation",
        gloss,
    ))


def _noun_flag(word: str) -> str:
    """Return q for a measured quantity, o for a concrete object, or empty when the noun is unknown."""
    if not word:
        return ""
    flags, aliases = _noun_tables()
    found = []
    if word in flags:
        found.append(flags[word])
    elif word in aliases and aliases[word] in flags:
        found.append(flags[aliases[word]])
    candidates = []
    if word.endswith("ies") and len(word) > 4:
        candidates.append(word[:-3] + "y")
    if word.endswith("s") and not word.endswith(("ss", "us", "is")) and len(word) > 3:
        candidates.append(word[:-1])
    if word.endswith("es") and len(word) > 4:
        candidates.append(word[:-2])
    if word.endswith("ia") and len(word) > 4:
        candidates.append(word[:-1] + "um")
    if word == "spend":
        candidates.append("spending")
    for candidate in candidates:
        if candidate in flags:
            found.append(flags[candidate])
        elif candidate in aliases and aliases[candidate] in flags:
            found.append(flags[aliases[candidate]])
    if not found:
        sources = _noun_sources()
        for candidate in [word, *candidates]:
            for source in sources.get(candidate, ()):
                if source in flags:
                    found.append(flags[source])
            if found:
                break
    if "q" in found:
        return "q"
    if "o" in found:
        return "o"
    return found[0] if found else ""


def _explicit_quantity(word: str) -> bool:
    """A head noun named in the quantity list is an economic amount, even if another sense is a mark."""
    return bool(word) and _quantity_head(word) and _noun_flag(word) != "q" or bool(re.fullmatch(
        r"(?:demand|credit|spending|costs?|failures?|ownership|visits|quotes?|deposits?|"
        r"invoices?|settlements?|incomes?|margins?|spreads?|withdrawals?|arrears?|"
        r"volumes?|rents?|prices?|wages?|inflation|fraud|"
        r"balances?|overdrafts?|capital|purchases?|shipments?|defaults?|"
        r"churn|disputes?|buys|issuance|transfers?|openings?|completion|chargebacks?|"
        r"payrolls?|sales|applications?|closings?|delays?|yields?|turnover|waits?|"
        r"rates?|accounts?)",
        word or "",
    ))


def _quantity_head(word: str) -> bool:
    """A head noun is a measured quantity when its meaning is an amount, rate, price, or financial condition."""
    if not word:
        return False
    if re.fullmatch(
        r"(?:demand|credit|spending|costs?|failures?|ownership|visits|quotes?|deposits?|"
        r"invoices?|settlements?|incomes?|margins?|spreads?|withdrawals?|arrears?|"
        r"volumes?|rents?|prices?|wages?|inflation|fraud|"
        r"balances?|overdrafts?|capital|purchases?|shipments?|defaults?|"
        r"churn|disputes?|buys|issuance|transfers?|openings?|completion|chargebacks?|"
        r"payrolls?|sales|applications?|closings?|delays?|yields?|turnover|waits?|"
        r"rates?|accounts?)",
        word,
    ):
        return True
    return _noun_flag(word) == "q"


def _status_change(sentence: str) -> bool:
    """A status change reports that the subject itself fell, rose, grew, or changed."""
    if re.search(r"\b(?:fell|fall|rose|rise|grew|grow)\b", sentence):
        return True
    match = re.search(r"\bchanged?\b", sentence)
    if not match:
        return False
    rest = sentence[match.end():].lstrip(" ,")
    return (not rest) or bool(re.match(
        r"(?:after|before|during|while|until|when|slowly|already|also|shortly|today|yesterday)\b",
        rest,
    ))


def _measured_finding_head(word: str) -> bool:
    """A head noun reports a measured change when its meaning is a quantity, interval, rate, or research count."""
    if not word:
        return False
    # An ordinary finding sense stays a finding even when the same word is also a face.
    if _ordinary_finding_sense(word):
        return True
    # A research name stays a finding even when part of the name can be read as a typeface or an initialism.
    if _research_person_name(word):
        return True
    if (
        word.endswith("s")
        and not word.endswith(("ss", "us", "is"))
        and len(word) > 4
        and _research_person_name(word[:-1])
        and not _names_a_typeface(word)
        and not _page_coinage(word)
    ):
        return True
    # A face with no gloss of its own stays a notice even when a stripped stem has a tool or amount sense.
    if (_names_a_typeface(word) or _display_page_label(word) or _page_coinage(word)) and not (
            _direct_noun_gloss(word) and (_typeface_finding_sense(word) or _ordinary_finding_sense(word))):
        return False
    measured = bool(
        _quantity_head(word) or _noun_flag(word) == "q" or _measured_gloss(word) or _measured_coinage(word)
        or _quantity_sense(word)
    )
    # An economic quantity stays a finding even when another sense is a mark.
    if _explicit_quantity(word) or _quantity_sense(word) or _price_or_statistic_gloss(word) or _measured_sense_gloss(word):
        return True
    # A physical impression or ordinary mark stays a finding even when another sense is a page tool.
    if _ordinary_mark_finding(word):
        return True
    # An ordinary tool or weapon stays a finding even when another sense is a page mark.
    if _ordinary_physical_tool(word):
        return True
    # A page mark is not a finding unless another sense is a measured quantity.
    if _page_document_gloss(word):
        return False
    # An unglossed research measure stays a finding even when the headword itself has no gloss.
    if _research_measure_name(word):
        return True
    # A measured change stays a finding even when another sense is a physical object.
    if measured or _property_sense(word) or _physical_or_mark_sense(word):
        return True
    if _building_object_gloss(word):
        return False
    # An ordinary person or occupation stays a finding when no sense is a device or fixture.
    if _ordinary_person_finding(word):
        return True
    # An ordinary role, garment, or rope stays a finding even when the same word is also a published face.
    if _ordinary_role_or_object_finding(word):
        return True
    if _concrete_object_gloss(word) or _morph_object(word) or _noun_flag(word) == "o":
        return False
    if _noun_flag(word) == "a":
        return True
    # A glossed ordinary word can still report a measured change.
    if _ordinary_word(word) and _noun_gloss(word):
        return True
    # An unglossed ordinary word stays a finding only when it names a research name.
    if _ordinary_word(word) and _research_finding_name(word):
        return True
    # A head with no dictionary reading stays a finding when it names a research measure or a research name.
    # A typeface or other page label with no reading is a notice, not this keep.
    if not _noun_gloss(word) and re.fullmatch(r"[a-z][a-z-]*", word) and _research_finding_name(word):
        return True
    # A gloss that exists only as a linked spelling does not turn a measured change into a notice
    # when that linked sense is not a page object.
    if _source_linked_gloss_only(word) and not _page_document_gloss(word) and re.fullmatch(r"[a-z][a-z-]*", word):
        return True
    return False


def _source_linked_gloss_only(word: str) -> bool:
    """The head has a gloss only because a missing spelling is linked to another noun."""
    if not word or not _noun_gloss(word):
        return False
    if _NOUN_GLOSSES is None:
        _noun_gloss(word)
    glosses = _NOUN_GLOSSES or {}
    aliases = _noun_tables()[1]
    for form in _noun_forms(word):
        if form in glosses or form in aliases:
            return False
        closed = form.replace("-", "").replace(" ", "")
        if closed in glosses:
            return False
    return bool(_noun_sources().get(word) or any(_noun_sources().get(form) for form in _noun_forms(word)))


def _ordinary_word(word: str) -> bool:
    """The word is an ordinary English word rather than a technical measure."""
    global _ORDINARY_WORDS
    if _ORDINARY_WORDS is None:
        found: set[str] = set()
        path = os.path.join(os.path.dirname(__file__), "ordinary_nouns.txt.gz")
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            for line in handle:
                if line.strip() and not line.startswith("#"):
                    found.add(line.strip())
        _ORDINARY_WORDS = found
    return word in _ORDINARY_WORDS


def _quantity_sense(word: str) -> bool:
    """A quantity noun stays measured when another sense is a mark."""
    gloss = _noun_gloss(word)
    return bool(re.search(
        r"\b(?:decimal|coordinate|percent|basis point|interest rate|earns interest|pays interest)\b",
        gloss,
    ))


def _measured_coinage(word: str) -> bool:
    """A noun still reports a measured change when its form is a statistic or property."""
    return bool(re.search(r"(?:correlation|skedasticity|cedasticity|geneity|integration|arity|stat)$", word))


def _concrete_object_gloss(word: str) -> bool:
    """The noun names a concrete object rather than a measured change."""
    gloss = _noun_gloss(word)
    if not gloss or _measured_gloss(word) or _property_sense(word):
        return False
    return bool(re.search(
        r"\b(?:gable|gablet|punctuation|tool|canopy|building|architectural|vault|curtain|altar)\b",
        gloss,
    ))


def _property_sense(word: str) -> bool:
    """A physical object sense does not hide a measured property named by the same noun."""
    gloss = _noun_gloss(word)
    return bool(re.search(r"\(physics\)|\b(?:deformation|slant|curvature|bevel)\b", gloss))


def _ordinary_physical_tool(word: str) -> bool:
    """An ordinary tool or weapon reports a measured change even beside a page-mark sense."""
    if not word or not _noun_gloss(word):
        return False
    clauses = _gloss_clauses(word)
    # A plural or alternate spelling is judged from the noun it names.
    if clauses:
        followed = re.match(
            r"(?:plural of|alternative form of|alternative spelling of) ([a-z]+)\b",
            clauses[0],
        )
        if followed and followed.group(1) != word:
            return _ordinary_physical_tool(followed.group(1))
    # A later dagger sense does not keep a church fitting or a monastery seat.
    if clauses and not re.search(
            r"\b(?:tool|weapon|knife|hammer|lever|spear|dagger|bow|axe|ax)\b", clauses[0]
    ) and any(re.search(r"\b(?:church|monastery|monastic|seat)\b", clause) for clause in clauses):
        return False
    # A page object stays a notice when a later linked sense merely mentions a tool or a weapon.
    if clauses and _clause_names_page_object(clauses[0]) and not re.search(
            r"\b(?:tool|weapon|knife|hammer|lever|spear|dagger|sword|saw|awl|axe|ax)\b", clauses[0]):
        return False
    tool_words = (
        r"\b(?:tool|weapon|knife|hammer|lever|spear|dagger|bow|sword|saw|awl|"
        r"axe|ax|file|vise|vice|jaws|implement|blade)\b"
    )
    # A tool gloss keeps the finding even when the noun is missing from the ordinary-word list.
    if not _ordinary_word(word) and not re.search(tool_words, _noun_gloss(word)):
        return False
    for clause in clauses:
        # A printed dagger, symbol, or reference mark is not a physical tool.
        if re.search(r"\b(?:symbol|character|punctuation|printed matter|used in printing|reference mark|footnote)\b", clause):
            continue
        if re.search(r"\bdagger sign\b", clause):
            continue
        if re.search(
            r"\b(?:hand tool|edge tool|cutting tool|cleaving tool|small ax|small axe|fighting ax|fighting axe|"
            r"short knife|stabbing weapon|keen-edged knife|tool resembling a hammer|"
            r"sports implement|used in shaving|designed for shaving|"
            r"ax with a short handle|axe with a short handle|battle ax|battle axe|"
            r"cutting instrument|blade with a sharp|used as a tool or weapon|surgical knife|"
            r"pointed tool|pointed instrument|holds things firmly|instrument or tool|"
            r"tool used for|iron lever|used as a lever|stout lever|butcher'?s knife|heavy knife|"
            r"spoon-shaped|long-handled hammer|sledgehammer|dagger|spear|sword|"
            r"wooden bow|bow drawn|bow fixed|farm tool|used for digging|agricultural tool|"
            r"large heavy knife|barbed point|three prongs|pick that is used|"
            r"coarse file|filelike tool|saw used|a saw\b|holding device|two jaws|workbench|"
            r"an awl|an ax\b|an axe\b)\b",
            clause,
        ):
            return True
        opening = " ".join(re.findall(r"[a-z]+", clause)[:8])
        if re.search(tool_words, opening) and re.search(
                r"\b(?:used for|used to|used as|cutting|splitting|holding|handle|weapon)\b", clause):
            return True
    return False


def _ordinary_mark_finding(word: str) -> bool:
    """A raised mark, scrape, stain, or surface impression stays a finding even beside a tool sense."""
    for clause in _gloss_clauses(word):
        if re.search(r"\bdiscoloration of printed material\b", clause):
            continue
        if re.search(
            r"\b(?:raised mark|mark on the skin|mark left by|discolored appearance|"
            r"discolored spot|soiled or discolored|impression in a surface|"
            r"blemish made by dirt|blemish or smear|narrow marking|"
            r"irregular line|smearing or motion|different color or texture|"
            r"mottled marking|mottled or spotted|spotted skin|fleck of|"
            r"small brownish spot|spot on the skin|pigmentation spot|"
            r"small spot|different colou?r from its background|"
            r"pustule|pus-filled swelling|pit, especially one formed as a scar)\b",
            clause,
        ):
            return True
    return False


def _physical_or_mark_sense(word: str) -> bool:
    """A measured change stays kept when the noun also names a physical shape, color, or mark."""
    for clause in _gloss_clauses(word):
        if re.search(
            r"\b(?:sharp bend|bend in a line|twist, or bend|curl, twist|"
            r"raised strip|natural elevation|range of hills|chain of hills|"
            r"made by folding|fold in|slight depression or fold|"
            r"furrow|achromatic color|the color of snow|color of light|"
            r"centre of a mark|center of a mark|round shape|oval shape|"
            r"concentric circles|series of loops|looping and tying|"
            r"impression in a surface|small cut|fragment of something broken|"
            r"depression in a surface|distorted by twisting|narrow opening|"
            r"opening made|pulling apart|hole or break|line of people|"
            r"semiautomatic rifle|semi-automatic rifle|rifle|"
            r"raised mark|mark on the skin|mark left by|raised or strengthened seam|"
            r"discolored appearance|discolored spot|soiled or discolored|"
            r"firearm|handgun|heavy block of iron|heavy iron block|"
            r"pointed rod|cutting instrument|blade with a sharp|"
            r"used as a tool or weapon|surgical knife|"
            r"hand tool|edge tool|cutting tool|small ax|small axe|"
            r"fighting ax|fighting axe|short knife|stabbing weapon|"
            r"keen-edged knife|tool resembling a hammer|sports implement|"
            r"used in shaving|designed for shaving|blemish made by dirt|"
            r"ropes? used|set of clothing|set of articles or tools)\b",
            clause,
        ):
            return True
    return False


def _ordinary_person_finding(word: str) -> bool:
    """An ordinary person or occupation can report a measured change when no sense is a fixture."""
    if not _ordinary_word(word) or _building_object_gloss(word):
        return False
    clauses = _gloss_clauses(word)
    if not clauses:
        return False
    trade = r"\b(?:occupation|craftsman|bricklayer|workman|who is employed|who works|who weaves|who fulls|who saws|who cuts|who carves|whose work is|works in a mill|manufacturer of|feathers arrows|administrator|member of a commission)\b"
    person = r"\b(?:person who|someone who|someone whose|one who)\b"
    # A canopy, vault, basket, or hanging is not an occupation finding.
    fixture = r"\b(?:canopy|church|vault|tapestry|pannier|hinge|pintle)\b|\b(?:a|or|the) basket\b"
    # A trade stays a finding even when another sense is a tool or a device.
    if any(re.search(trade, clause) for clause in clauses) and not any(re.search(fixture, clause) for clause in clauses):
        return True
    # A person sense keeps the noun when that sense is the first meaning and no building or hanging follows.
    # A later device sense does not cancel the occupation.
    if re.search(person, clauses[0]) and not any(re.search(fixture, clause) for clause in clauses):
        return True
    return False


def _ordinary_role_or_object_finding(word: str) -> bool:
    """An ordinary role, garment, rope, or mark stays a finding even when the word is also a face."""
    if not word or not _ordinary_word(word) or not _noun_gloss(word):
        return False
    if _building_object_gloss(word):
        return False
    if _ordinary_person_finding(word) or _ordinary_mark_finding(word) or _ordinary_physical_tool(word):
        return True
    # Judge the main sense. A later rope sense does not turn a page heading into a finding.
    clause = _gloss_clauses(word)[0] if _gloss_clauses(word) else ""
    return bool(re.search(
        r"\b(?:administrator|official|member of a commission|set of clothing|"
        r"set of articles or tools|ropes? used|military company)\b",
        clause,
    ))


def _building_object_gloss(word: str) -> bool:
    """A church, vault, courtyard, or relic place is a building object, not a measured finding."""
    clauses = _gloss_clauses(word)
    if not clauses:
        return False
    building = (
        r"\b(?:church|cathedral|monastery|basilica|courtyard|architectural|"
        r"ogival vault|arch or vault|walls or buildings)\b"
    )
    # Judge the main sense: a later church mention does not turn a loft or a reader into a building part.
    if re.search(building, clauses[0]):
        return True
    # A relic receptacle is a church object when another sense is the church area that keeps those relics.
    if re.search(r"\b(?:relics?|reliquary)\b", clauses[0]) and any(re.search(building, clause) for clause in clauses[1:]):
        return True
    return False


def _morph_object(word: str) -> bool:
    """A diminutive or plural of a known object is still that object."""
    if word.endswith("et") and _noun_flag(word[:-2]) == "o":
        return True
    return bool(word.endswith("e") and _noun_flag(word[:-1] + "ia") == "o")


def _page_object_head(word: str) -> bool:
    """A short status change is a page object unless the head reports a measured economic change."""
    if not word or _measured_finding_head(word):
        return False
    return True


def _page_object_change(sentence: str) -> bool:
    """A short report that a page object rose, grew, or changed is a notice, not a measured finding."""
    if sentence.startswith(("we will ", "if you ", "when you ", "we ask ", "we study ")):
        return False
    if re.search(r"\bwhether\b", sentence) and not _status_change(sentence):
        return False
    if not _status_change(sentence):
        return False
    # A queue fixture change is a visitor notice, unless the queue itself is the measured head.
    head = _change_head(sentence)
    if re.search(r"\bqueue\b", sentence) and head != "queue" and not _quantity_head(head):
        return True
    # A page spinner, or a spinner that changes, is a page control. A measured fall or rise of the occupation stays a finding.
    if head in {"spinner", "spinners"} and (re.search(r"\bpage\b", sentence) or re.search(r"\bchanged\b", sentence)):
        return True
    # A page progress control tells the visitor the page is still loading. An economic change after a reform stays a finding.
    if head in {"progress", "progresses"} and not re.search(
            r"\b(?:statute|reform|disclosure|survey|paper shows|credit|demand|sales|prices?)\b", sentence):
        return True
    if re.search(r"\b(?:statute|reform|disclosure|survey|paper shows)\b", sentence):
        return False
    return _page_object_head(_change_head(sentence))


def _measured_economic_change(sentence: str) -> bool:
    """A measured change in an economic quantity is a finding unless the change is a page or visit status."""
    if _page_object_change(sentence):
        return False
    if re.search(r"\bfall(?:s|en)?\s+into\b|\bfell\s+into\b", sentence):
        return False
    if re.search(
        r"\b(?:tracking cookies|cookie tracking|cookie banners?|lights?|lamps?|folios?|"
        r"turnstiles?|shutters?|boards?|hatch|lobby|vestibule|annex)\b",
        sentence,
    ):
        return False
    if re.search(r"\bthe (?:logins?|panel|weights|sample|checkout)\b", sentence):
        return False
    return bool(re.search(
        r"\b[a-z]+\b(?:\s+[a-z]+){0,2}\s+(?:still\s+)?(?:fell|fall|rose|rise|grew|grow|changed|change)\b",
        sentence,
    ))


def _research_quantity(sentence: str) -> bool:
    """The sentence reports a change in a measured quantity, not a noun that only appears nearby."""
    quantity = (
        r"(?:demand|credit|spending|costs?|failures?|ownership|visits|quotes?|deposits?|"
        r"invoices?|settlement|incomes?|margins?|spreads?|withdrawals?|arrears?|"
        r"volumes?|rents?|prices?|wages|inflation|fraud|"
        r"balances?|overdrafts?|capital|purchases?|shipments?|defaults?|"
        r"churn|disputes?|buys|issuance|transfers?|openings?|completion|chargebacks?|"
        r"payrolls?|sales|applications?|purchases?|settlement|checkout|shipments?|closings?|logins?|delays?)"
    )
    outcome = (
        r"(?:fell|fall|falls|rose|rise|grew|grow|changed|change|changes|recover|recovers|"
        r"lengthened|lengthen|delayed|sold|spent|sell|sells|lost|lose|"
        r"raise|raises|raised|lower|lowers|lowered|reduce|reduces|reduced|"
        r"increase|increases|increased|predict|predicts|delay|delays|speeds|shifts|shifted)"
    )
    shock = r"(?:reforms?|statutes?|rules?|bans?|shocks?|disclosure|breach|privacy|laws?)"
    if re.search(rf"\b(?:credit|loan|account|measured|household|bank|firm)\s+{quantity}\b(?:\s+still)?\s+{outcome}\b", sentence):
        return True
    if re.search(rf"\b(?:credit|spending|costs?|failures?|ownership|visits|quotes?|deposits?|"
                 rf"invoices?|settlement|incomes?|margins?|spreads?|withdrawals?|arrears?|"
                 rf"volumes?|rents?|prices?|wages|inflation|fraud|"
                 rf"balances?|overdrafts?|capital|purchases?|shipments?|defaults?|"
                 rf"churn|disputes?|buys|issuance|transfers?|openings?|completion|chargebacks?|"
                 rf"payrolls?|sales|applications?|closings?|delays?)\b(?:\s+still)?\s+{outcome}\b", sentence) and re.search(
            rf"\b{shock}\b", sentence):
        return True
    if re.search(rf"\b(?:credit|loan|measured|bank|firm|household)\s+(?:demand|incomes?|payrolls?|volumes?)\b(?:\s+\w+){{0,3}}\s+(?:still\s+)?{outcome}\b", sentence):
        return True
    if re.search(rf"\b(?:incomes?|payrolls?|volumes?|sales|prices?|balances?|waits?|margins?|wages|spreads?|yields?|turnover|withdrawals?|arrears?|overdrafts?|defaults?|purchases?|rents?|deposits?|invoices?|chargebacks?|shipments?|quotes?|applications?|transfers?|closings?|openings?|fraud|spending|costs?)\b(?:\s+still)?\s+{outcome}\b", sentence):
        return True
    if _measured_economic_change(sentence):
        return True
    if re.search(rf"\bdemand\b(?:\s+still)?\s+{outcome}\b", sentence) and not re.search(r"\bboard\b", sentence) and not re.search(
            r"\b\w+\s+demand\b", sentence):
        return True
    if re.search(rf"\b(?:credit|loan|measured|bank|firm|household)\s+demand\b(?:\s+still)?\s+{outcome}\b", sentence):
        return True
    if re.search(rf"\b{outcome}\s+(?:(?:the|a|an|measured|payment|retail|account|repeat|merchant|online|later|first|mortgage|exporter|customs|remittance|card|customer)\s+){{0,3}}{quantity}\b", sentence):
        return True
    if re.search(r"\b(?:credit|loan|account|measured|accept|login|click-through|checking|consent|sign[- ]?in)\s+(?:\w+\s+){0,2}(?:rates|accounts|openings|balances|deposits|overdrafts)\b(?:\s+\w+){0,3}\s+(?:still\s+)?(?:fell|fall|rose|grew|changed|differ|differs)\b", sentence):
        return True
    if re.search(r"\b(?:waits?|balances)\b(?:\s+\w+){0,3}\s+(?:grew|fell|rose|changed)\b", sentence) and re.search(
            r"\b(?:portals?|cookie banners|merchant)\b", sentence):
        return True
    if re.search(r"\b(?:rates|accounts|openings)\b(?:\s+still)?\s+(?:fell|fall|rose|grew|changed)\b", sentence) and re.search(
            rf"\b{shock}\b", sentence):
        return True
    if re.search(r"\bissuance\b(?!\s+lights)(?:\s+\w+){0,5}\s+(?:fell|fall|rose|grew|recover|recovers)\b", sentence):
        return True
    if re.search(r"\bcan take\b", sentence) and re.search(r"\b(?:issuance|settlement|recovery)\b", sentence):
        return True
    return bool(re.search(r"\brepeat (?:buyers|readers|clients)\b", sentence) and _research_outcome(sentence))


def _cookie_research(sentence: str) -> bool:
    """A cookie or consent sentence is research when it names a site, sample, law, or measured use."""
    if not _research_declarative(sentence):
        return False
    if not re.search(r"\b(?:cookies?|javascript|consent|privacy)\b", sentence):
        return False
    actor = r"(?:merchants?|banks?|households?|firms?|retailers?|publishers?|insurers?|websites?|sites?)"
    claim = sentence.rstrip(".")
    if re.fullmatch(
            rf"cookies (?:are )?(?:used|stored) by {actor} (?:to track repeat (?:buyers|visits|clients|purchases)|(?:to )?quote households)|"
            rf"cookies are (?:used|stored) by {actor} after consent|"
            rf"tracking cookies are used by {actor} after consent",
            claim,
        ):
        return True
    if _cookie_page_requirement(sentence):
        return False
    if _located_site_finding(sentence) and _specific_site_finding(sentence):
        return True
    if re.search(r"\b(?:widespread|common|together|differ|differs)\b", sentence):
        return True
    if re.search(r"\bcookie tracking\b", sentence) and re.search(r"\b(?:disclosure|privacy|household)\b", sentence) and (
            _research_quantity(sentence) or re.search(r"\b(?:needs?|protect|measure)\b", sentence)):
        return True
    if re.search(r"\bcookies?\b", sentence) and re.search(
            r"\b(?:surveys?|identification|quotes?|sell more|see higher|lose sales|customer data|"
            r"create an account|finish the survey|households?|measure online demand|transfer|"
            r"field experiment|open an account|account openings|repeat visits|successful login|"
            r"consent law|track buyers|quote pages?|account login|after a statute|browser history|"
            r"complete checkout|checkout trial)\b",
            sentence,
        ) and re.search(r"\b(?:permit|allow|accept|enable|need|needs|require|requires|store|stores|use|uses|consent)\b", sentence) and not re.search(
            r"\b(?:at checkout|on the account|for the account|at the )\b", sentence):
        return True
    if re.search(r"\bscan(?:s|ned)? browser history\b", sentence) and re.search(r"\bafter consent\b", sentence):
        return True
    if re.fullmatch(r"(?:payment pages?|merchant sites?) often require cookies", claim):
        return True
    if _cookie_page_requirement(sentence):
        return False
    if re.search(r"\b(?:marketplaces?|panels?)\b", sentence) and re.search(
            r"\b(?:require|requires|need|needs) cookies (?:during \d{4}|after (?:households|disclosure|a consent statute|a privacy statute|the privacy statute))\b",
            sentence,
        ):
        return True
    if re.search(r"\bportals?\b", sentence) and re.search(
            r"\brequire(?:s|d)? cookies after a consent statute\b", sentence):
        return True
    if re.search(r"\bpermit cookies on their customer portals\b", sentence):
        return True
    if re.search(r"\bhouseholds? keep cookies after a login\b", sentence):
        return True
    if re.search(r"\b(?:banks?|merchants?|households?) use cookies\b", sentence) and re.search(
            r"\b(?:portals?|after consent|after a login)\b", sentence):
        return True
    if re.search(r"\bissuers? keep(?:s)? your cookie consent on file after login\b", sentence):
        return True
    if _research_actor(sentence) and re.search(
            r"\b(?:record|check|verify|confirm)(?:s|ed)? (?:your )?(?:cookie consent|cookie preference|cookie choices)\b",
            sentence,
        ) and re.search(r"\b(?:loan file|quote pages?|after a quote|before checkout)\b", sentence):
        return True
    if _research_actor(sentence) and re.search(r"\bcheck(?:s|ed)? device cookies during account login\b", sentence):
        return True
    if re.search(r"\bverify browser cookies before checkout\b", sentence):
        return True
    if re.search(r"\brecord cookie consent after a law\b", sentence):
        return True
    if re.search(r"\brequires cookie consent\b", sentence) and re.search(r"\b(?:loan file|preparing)\b", sentence):
        return True
    if re.search(r"\bretailers? show(?:s|ed)? your consent status on the receipt\b", sentence):
        return True
    if re.search(r"\bcookie banners\b", sentence) and re.search(
            r"\b(?:demand|prices?|scores?|discounts?)\b", sentence):
        return True
    if re.search(r"\bfrequency of cookie banners\b", sentence) and re.search(r"\b(?:demand|prices?)\b", sentence):
        return True
    if re.search(r"\b(?:banks?|platforms?|retailers?) (?:update|review)(?:s|ed)? cookie banners after a statute\b", sentence):
        return True
    if _specific_site_finding(sentence) and re.search(
            r"\b(?:require|requires|use|uses|need|needs|permit|allow|accept|enable)\b.+\b(?:cookies?|javascript)\b|"
            r"\b(?:cookies?|javascript)\b.+\b(?:required|necessary)\b",
            sentence,
        ) and re.search(r"\b(?:often|across|among|throughout|sample|panel|survey|in \d{4}|during \d{4}|after (?:disclosure|households|a privacy statute|the privacy statute|a consent statute))\b", sentence):
        return True
    return bool(
        _research_outcome(sentence)
        and re.search(r"\b(?:cookies?|consent|privacy|javascript)\b", sentence)
        and re.search(r"\b(?:samples?|surveys?|panels?|households?|laws?|countries|disclosure)\b", sentence)
    )


def _research_measure(sentence: str) -> bool:
    """The sentence names a research subject the measured change is about."""
    if _wait_noun(sentence) or _delay_noun(sentence) or _research_quantity(sentence):
        return True
    if re.search(r"\bmembers only\b", sentence) and _research_outcome(sentence):
        return True
    if _research_outcome(sentence) and re.search(r"\b(?:sold|spent|sell|sells) less\b", sentence):
        return True
    if not (_research_outcome(sentence) and re.search(
            r"\b(?:reforms?|statutes?|rules?|bans?|shocks?|disclosure|breach|privacy|laws?)\b", sentence)):
        return False
    if re.search(r"\bdemand\b", sentence) and not re.search(
            r"\b(?:credit|bank|firm|household|measured|loan)\s+demand\b|\bchanged demand\b|\bmeasured demand\b", sentence):
        return False
    if re.search(r"\bcookie banners\b", sentence) and not re.search(
            r"\b(?:demand|prices?|scores?|discounts?|balances?|waits?)\b", sentence):
        return False
    return True


def _measured_research(sentence: str) -> bool:
    """A measured finding needs a research subject and a measured change about that subject."""
    if _research_outcome(sentence) and _research_measure(sentence) and (
            _research_declarative(sentence) or _has_subject(sentence)):
        return True
    if _located_site_finding(sentence) and _specific_site_finding(sentence):
        return True
    return False


def _academic_you(sentence: str) -> bool:
    """If you or when you frames a research comparison, not a visitor condition."""
    if not re.search(r"\b(?:if|when) you [a-z]+\b", sentence):
        return False
    if re.search(
        r"\b(?:when|once|if) you (?:continue|accept|enable|allow|click|proceed|log|sign|are|need|must|wait|reload)\b",
        sentence,
    ) and not _research_outcome(sentence):
        return False
    return True


def _addresses_visitor(sentence: str) -> bool:
    """The sentence talks to the visitor, asks the visitor a question, or demands a visitor action."""
    if "?" in sentence:
        return True
    if sentence.startswith(("do not ", "please ", "kindly ", "keep ", "leave ")):
        return True
    if _academic_you(sentence) and _research_outcome(sentence):
        return False
    if re.search(
        r"\b(?:are you|do you|prove you|if you are|you are|you must|you need|"
        r"visitors must|members must|users must|"
        r"(?:when|once|if) you (?:continue|accept|enable|allow|click|proceed|log|sign|need|must))\b",
        sentence,
    ):
        return True
    if re.search(r"\b(?:when you|once you|if you)\b", sentence) and not _academic_you(sentence):
        return True
    if re.search(r"\byou\b", sentence) and not _academic_you(sentence):
        if not (
            _research_outcome(sentence)
            and re.search(r"\b[a-z]{3,}s you [a-z]+\b", sentence)
        ):
            return True
    if re.search(r"\byour consent is required\b|\bwe need your consent\b", sentence):
        return True
    if re.search(r"\byour (?:paper|page|file|document|session|device|password|pin|account|download|visit)\b", sentence):
        return True
    if re.search(r"\byou have been signed out\b|\byou are signed out\b", sentence):
        return True
    if re.search(r"\byour browser\b", sentence) and not _research_declarative(sentence):
        return True
    return False


def _page_status(sentence: str) -> bool:
    """The sentence describes the paper or the page loading, not a research finding."""
    if re.search(
        r"\b(?:loading|fetching|preparing|opening) (?:costs?|costs|fees|merchant|household|customs|loan)\b",
        sentence,
    ):
        return False
    if re.search(r"\b(?:bulletin|meeting|embargo|revision)\b", sentence):
        return False
    return bool(re.search(
        r"\b(?:your |the |this )?(?:paper|page|file|document|publication|download)\b.+"
        r"\b(?:load|loads|loading|ready|fetched|fetching|download|coming|being)\b|"
        r"\b(?:is being|will be) (?:fetched|loaded|prepared|opened|downloaded)\b|"
        r"\b(?:download|content) (?:will|is|are) (?:start|starting|ready|soon)\b|"
        r"\bwill start soon\b|"
        r"\bthe page loads\b",
        sentence,
    ))


def _visit_state(sentence: str) -> bool:
    """The sentence describes the current page, visit, browser, or sign-in, not a measured finding."""
    if _measured_research(sentence) or (_academic_you(sentence) and _research_outcome(sentence)):
        return False
    if re.search(r"\b(?:bulletin|working paper)\b", sentence):
        return False
    if _research_subject(sentence) and re.search(r"\b(?:is being|rationed|identifies|panel)\b", sentence):
        return False
    return bool(re.search(
        r"\bwe are \w+ing\b|"
        r"\bwill (?:appear|refresh|update|open|surface|unlock)\b|"
        r"\b(?:is|are) (?:waiting|still|being|underway)\b|"
        r"\bwas (?:dispatched|mailed|issued|sent)\b|"
        r"\b(?:is|are|have|has) (?:locked|expired|unanswered|unsaved)\b|"
        r"\bmust be (?:restored|entered|solved|confirmed|renewed)\b|"
        r"\bthis (?:browser|client|visit)\b|"
        r"\bstill (?:open|unanswered|owed)\b|"
        r"\bhave not been\b",
        sentence,
    ))


def _session_notice(sentence: str) -> bool:
    """The sentence describes verification, a one-time code, a QR scan, visit tracking, or content after a check."""
    if _measured_research(sentence):
        return False
    if _visit_state(sentence):
        return True
    return bool(re.search(
        r"\b(?:verification|verifying|validating|validation)\b.+\b(?:visitor|access|session|background|finishes|finished|continues|now)\b|"
        r"\b(?:visitor|access rights|session)\b.+\b(?:verification|validating|validation|verifying)\b|"
        r"\b(?:one[- ]time (?:code|password))\b|"
        r"\b(?:a |the )?code (?:was |is |has been )?sent\b|"
        r"\bcode (?:was |is )?sent to\b|"
        r"\b(?:scan|scanning) (?:the |a |this )?(?:qr|code)\b|"
        r"\bqr code\b|"
        r"\btracking (?:is |are )?(?:enabled|on|active)\b|"
        r"\b(?:this visit|later visits)\b|"
        r"\bcontent (?:becomes|is|will be|will follow).{0,40}\b(?:available|appears?|appear)\b|"
        r"\b(?:after|before) (?:verification|a check|checks|checking)\b.+\b(?:content|available|appears?)\b|"
        r"\b(?:additional )?checks will follow\b|"
        r"\bsecond factor\b|"
        r"\bstored identifiers\b|"
        r"\bpersonalization depends\b|"
        r"\b(?:identity|session) must be (?:confirmed|renewed|verified)\b|"
        r"\b(?:signed out|session must be renewed)\b|"
        r"\b(?:secure )?connection (?:is )?(?:established|checked|being checked)\b|"
        r"\baccess will be granted\b|"
        r"\b(?:content|access) is almost ready\b|"
        r"\bcookie consent is required\b|"
        r"\bcookies help (?:remember|improve)\b|"
        r"\btracking is enabled\b|"
        r"\b(?:we|this site|the site|hosts?) use analytics\b|"
        r"\b(?:passcode|handset|one[- ]time pin|login code)\b|"
        r"\b(?:unlock|unlocks|unlocking)\b.+\b(?:challenge|check|shortly)\b|"
        r"\b(?:manuscript|paper|article|publication|content)\b.+\bunlock|"
        r"\bgated content\b|"
        r"\bchallenge must be solved\b|"
        r"\baccess remains locked\b|"
        r"\b(?:this|the) browser\b.+\blocked\b|"
        r"\bsession will refresh\b|\brefresh momentarily\b|"
        r"\bcookies remember\b|"
        r"\b(?:document|file|records|abstract|results) (?:will be |are |is )?(?:available|show up|loading|underway)\b|"
        r"\b(?:almost finished |still )?loading the (?:records|file|document|paper|page|abstract)\b|"
        r"\b(?:momentarily|in a moment|show up in a moment)\b|"
        r"\b(?:spinner|server) (?:will|needs|is)\b|"
        r"\bwindow (?:should |must )?(?:remain|stay) open\b|"
        r"\b(?:pin|code) was issued\b|\btexted a (?:login )?code\b|"
        r"\b(?:checking|checked) credentials\b|\bcredentials are being checked\b|"
        r"\b(?:sign[- ]on|sign on|single sign[- ]on) is pending\b|"
        r"\bguest access has ended\b|\breauthentication is needed\b|"
        r"\bcookies are active\b|\bvisit tracking remains\b|"
        r"\banalytics remain enabled\b|\bremember preferences with cookies\b|"
        r"\bidentifiers are stored\b|\bcookie acceptance\b|\bbanner choices\b|"
        r"\btracking remains active\b|"
        r"\b(?:type|tick) the (?:characters|checkbox)\b|"
        r"\b(?:headless|scripted) (?:browser|client)\b|"
        r"\b(?:untrusted network|inspecting traffic)\b|"
        r"\bconsent remains outstanding\b",
        sentence,
    ))


def _has_subject(sentence: str) -> bool:
    """A research finding names a subject. An imperative aimed at the visitor does not."""
    words = re.findall(r"[a-z0-9'-]+", sentence)
    if len(words) < 3:
        return False
    if words[0] in {"enter", "verify", "slide", "prove", "complete"}:
        return False
    if words[0] == "scan" and not re.search(r"\bscan (?:costs?|fees?|rates?|times?)\b", sentence):
        return False
    if words[0] in {"stay", "wait", "hold"} and not _wait_noun(sentence):
        return False
    return True


def _measured_claim(sentence: str) -> bool:
    """A subject plus a measured or research claim, not a notice about the current visit."""
    if not _has_subject(sentence) or _session_notice(sentence):
        return False
    if re.search(r"\bwe will (?:study|ask|find|examine|show|investigate)\b", sentence) and not _study_question(sentence):
        return False
    if _located_site_finding(sentence) and _specific_site_finding(sentence):
        return True
    if _wait_noun(sentence) and _research_declarative(sentence):
        return True
    if _noun_check(sentence) and _research_declarative(sentence):
        return True
    if re.search(r"\bidentifies\b", sentence) and re.search(r"\brepeat (?:buyers?|purchases?|buys)\b", sentence) and _research_declarative(sentence):
        return True
    if re.search(
        r"\b(?:we (?:study|ask|find|examine|show|investigate|argue|offer|use|identify))\b",
        sentence,
    ) or (_academic_you(sentence) and _research_outcome(sentence)):
        return True
    if _study_question(sentence):
        return True
    if re.search(r"\bthe paper shows\b", sentence) and (
            _research_outcome(sentence) or _research_measure(sentence) or _cookie_research(sentence)):
        return True
    if re.search(
        r"\b(?:fell|fall|falls|rose|rise|grew|changed|changes|change|predict|predicts|differ|differs|"
        r"delay|delays|delayed|raise|raises|lowers|lowered|reduce|reduces|increase|increases|"
        r"spent|spend|sell|sells|sold|"
        r"widespread|common|together|rationed|denied|anchored|recover|recovers|"
        r"see higher|saw fewer|move together|lose|slows|identifies|"
        r"required on|necessary for|used by|need cookies|needs? cookies|"
        r"require cookies|requires cookies|allow cookies|accept cookies|enable cookies)\b",
        sentence,
    ) and _research_measure(sentence):
        return True
    if _measured_research(sentence) or (_academic_you(sentence) and _research_outcome(sentence)):
        return True
    if not _research_declarative(sentence) or _visit_state(sentence):
        return False
    if re.search(r"\b(?:bulletin|working paper|rationed)\b", sentence):
        return True
    if _cookie_research(sentence):
        return True
    if re.search(r"\b(?:advertising|conversion|javascript)\b", sentence) and _research_declarative(sentence) and re.search(
            r"\b(?:cookies?|javascript|websites?|consent)\b", sentence) and not _cookie_page_requirement(sentence) and not (
            re.search(r"\bcookie banners\b", sentence) and not re.search(r"\b(?:prices?|demand|measured)\b", sentence)):
        return True
    if re.search(r"\bshows\b", sentence) and _research_declarative(sentence) and not sentence.startswith("show ") and (
            _research_outcome(sentence) or _research_measure(sentence) or _cookie_research(sentence)
            or (re.search(r"\b(?:inspecting|loading)\b", sentence)
                and re.search(r"\brepeat (?:visits|buyers|applicants|purchases)\b", sentence))):
        return True
    if _research_declarative(sentence) and re.search(
            r"\b(?:identifiers?|certificates?|filings?)\b", sentence) and (
            (_research_outcome(sentence) and _research_measure(sentence))
            or _cookie_research(sentence)
            or re.search(r"\b(?:preparing|check|confirm|verify)\b.+\b(?:filings?|identifiers?|quotes?)\b", sentence)):
        return True
    if _research_subject(sentence) and re.search(r"\bcan take\b", sentence) and _research_declarative(sentence):
        return True
    if _research_subject(sentence) and _research_declarative(sentence) and re.search(
            r"\b(?:series|wages|inflation|expectations|capital|shock|reform|default)\b", sentence):
        return True
    words = re.findall(r"[a-z0-9'-]+", sentence)
    if re.search(r"\bwe will (?:study|ask|find|examine|show|investigate)\b", sentence):
        return False
    return len(words) >= 8 and bool(re.search(
        r"\b(?:paper|study|studies|data|growth|prices?|evidence|effects?|analys[ei]s|"
        r"markets?|shocks?|reform|productivity|automation|gold|dollars?|borrowing|profits?|"
        r"businesses|promises|accelerate|fluctuations|risks?|conditions|financial|"
        r"returns?|relationship|associated|credit|collateral|lending)\b",
        sentence,
    ))


def _research_finding(sentence: str) -> bool:
    """A declarative research finding with a subject and a measured claim."""
    if _cookie_page_requirement(sentence) or _page_object_change(sentence) or _visitor_instruction(sentence):
        return False
    if re.search(r"\b(?:tracking cookies|cookie tracking)\b", sentence) and not _research_quantity(sentence) and not (
            _cookie_research(sentence) and re.search(r"\b(?:used by|after consent|needs?|protect)\b", sentence)):
        return False
    if _addresses_visitor(sentence) or _page_status(sentence) or _session_notice(sentence) or _visit_state(sentence):
        return False
    if _status_wait(sentence) and not (
        (_measured_claim(sentence) or (_research_subject(sentence) and re.search(r"\bcan take\b", sentence)))
        and re.search(r"\b(?:fell|rose|grew|changed|predict|can take|will appear|rationed|in progress|bulletin|shortly after|ready for)\b", sentence)
        and (_research_subject(sentence) or re.search(r"\b(?:bulletin|paper|spending|issuance|settlement|credit|statute|market)\b", sentence))
        and not re.search(r"\b(?:document|file|records|spinner|server|download|content|access)\b.+\b(?:available|moment|soon|ready|underway)\b", sentence)
        and not sentence.startswith("we will")
        and not re.search(r"\b(?:your |the |this )?(?:paper|page|file|document|publication|download|content|access)\b.+\b(?:load|ready|fetched|being|granted|soon|start)\b", sentence)
    ):
        return False
    if re.search(r"\bwe will (?:study|ask|find|examine|show)\b", sentence):
        return _study_question(sentence)
    if _located_site_finding(sentence) and _specific_site_finding(sentence):
        return True
    if re.search(r"\b(?:required|necessary) (?:on|for)\b", sentence) and re.search(
            r"\b(?:merchant|insurer|exporter|marketplace|checkout|filing)\b", sentence):
        return True
    if re.search(r"\bwe (?:study|ask|find|examine|show)\b", sentence):
        return True
    if (
        re.search(r"\bsurvey\b", sentence)
        and re.search(r"\bcookies?\b", sentence)
        and re.search(r"\b(?:lower|lowers|fell|sales)\b", sentence)
        and re.search(r"\b(?:disclosure|sample|panel)\b", sentence)
        and not _cookie_page_requirement(sentence)
    ):
        return True
    if (
        re.search(r"\bcookies?\b", sentence)
        and re.search(r"\bportal\b", sentence)
        and _cookie_research_result(sentence)
        and not _cookie_page_requirement(sentence)
        and _research_declarative(sentence)
    ):
        return True
    return _measured_claim(sentence)


def _cookie_announcement(sentence: str) -> bool:
    """The page announces cookie use, unless the sentence is a research finding about that use."""
    if re.search(r"\bcookies (?:are )?used by\b|\btracking cookies are used by\b", sentence) and _research_declarative(sentence):
        return False
    if _located_site_finding(sentence):
        return False
    if _research_declarative(sentence) and re.search(r"\b(?:by|after|to track|predict|fell|grew|remain|widespread|lose|throughout|sample|who use)\b", sentence):
        return False
    return bool(re.search(
        r"\b(?:use|uses|using|store|stores|place|places) (?:cookies|tracking|analytics)\b|"
        r"\bcookies (?:are used|are in use|may be stored|are stored|stored|enabled|policy|help)\b|"
        r"\bcookie consent is required\b|"
        r"\b(?:cookie|cookies) (?:policy|notice|banner)\b|"
        r"\b(?:first-party|optional|necessary) cookies\b",
        sentence,
    ))


def _protected_research(sentence: str) -> bool:
    """A research finding that is not itself a visitor notice."""
    if not _research_finding(sentence):
        return False
    if _visitor_instruction(sentence) or _addresses_visitor(sentence) or _page_status(sentence) or _session_notice(sentence):
        return False
    if (
        (_located_site_finding(sentence) and _specific_site_finding(sentence))
        or _noun_check(sentence)
        or _wait_noun(sentence)
    ):
        return True
    if re.search(r"\bcookies (?:are )?used by\b|\bmembers only \w+", sentence):
        return True
    if _cookie_announcement(sentence) or _login_gate(sentence) or _site_banner(sentence) or _wait_gate(sentence):
        return False
    if _check_gate(sentence) or _consent_gate(sentence) or _visitor_instruction(sentence):
        return False
    if _browser_state(sentence) or _interstitial_or_check(sentence) or _banner_acknowledgement(sentence):
        return False
    return True


def _notice_clause(clause: str, whole: str = "") -> bool:
    """A while or until clause is a notice when it is not itself a research finding."""
    if whole and _academic_you(whole) and _research_outcome(whole) and (
            re.match(r"^(?:if|when) you\b", clause) or re.search(r"\b(?:filings?|sample|panel)\b", clause)):
        return False
    if re.search(r"\bwe will (?:study|ask|find|examine|show|investigate)\b", clause) and not _study_question(clause):
        return True
    if _cookie_page_requirement(clause) or _page_object_change(clause) or _visitor_instruction(clause) or _visitor_script_need(clause):
        return True
    if re.search(r"\b(?:tracking cookies|cookie tracking)\b", clause) and not _research_finding(clause):
        return True
    return (
        _addresses_visitor(clause) or _page_status(clause) or _session_notice(clause)
        or _visit_state(clause)
        or (_gate_sentence(clause) and not _research_finding(clause))
        or (
            not _research_finding(clause)
            and not (_research_outcome(clause) and _research_measure(clause))
            and not (
                whole
                and _measured_research(whole)
                and _cookie_research(clause)
                and not _gate_sentence(clause)
            )
            and not re.search(r"\b(?:spread|tighten|tightened)\b", clause)
            and not (
                _research_actor(clause)
                and re.search(r"\b(?:demand|credit|spending)\b", clause)
            )
            and not re.search(r"\brecord(?:s|ed)? (?:demand|consent)$", clause)
            and not (
                not re.search(r"\bwe will study\b", clause)
                and (_research_quantity(clause) or (_research_outcome(clause) and re.search(r"\bconsent rates\b", clause)))
            )
            and not (
                whole and _research_quantity(whole) and re.search(r"\bcookie banners\b", clause)
                and not _research_outcome(clause)
            )
        )
    )


def _only_an_instruction(text: str) -> bool:
    """Keep a short page only when every sentence is a research finding with a subject and a measured claim."""
    folded = _folded(text)
    if not folded:
        return False
    sentences = _sentences(folded) or [folded]
    saw_finding = False
    for sentence in sentences:
        excerpt = "[...]" in sentence or sentence.endswith("...")
        stem = sentence.replace("[...]", " ").replace("...", " ").strip()
        judge = " ".join(stem.split()) or sentence
        if (
            _addresses_visitor(judge)
            or _page_status(judge)
            or _cookie_announcement(judge)
            or _session_notice(judge)
            or _visit_state(judge)
        ):
            return True
        if excerpt and not _research_finding(judge):
            if _gate_sentence(judge) and not _protected_research(judge):
                return True
            continue
        if _cookie_page_requirement(judge) or _page_object_change(judge) or not _research_finding(judge):
            return True
        saw_finding = True
        if _gate_sentence(judge) and not _protected_research(judge):
            return True
        for clause in re.split(r"\s+(?:while|until)\s+", judge):
            if clause != judge and _notice_clause(clause, judge):
                return True
    if not saw_finding and folded:
        return True
    if _CHECK_GATE.search(folded):
        return True
    return False


def _error_phrase(text: str) -> bool:
    folded = _folded(text)
    if not folded:
        return False
    if any(phrase in folded for phrase in _ERROR_PAGE) or _only_an_instruction(text):
        return True
    if _CHALLENGE.search(folded):
        sentences = _sentences(folded) or [folded]
        return not all(_research_finding(sentence.replace("[...]", " ").strip() or sentence) for sentence in sentences)
    return False


def _interstitial(text: str) -> bool:
    """A BIS error page repeats one short sentence. A real abstract does not."""
    folded = _folded(text)
    if not folded:
        return False
    if _error_phrase(text):
        return True
    sentence = folded.split(".")[0].strip()
    return bool(sentence) and folded.count(sentence) >= 3 and len(sentence) < 80


def _error_page(detail: PaperDetail) -> bool:
    """Error wording can sit under a section heading. A repeated sentence only counts when the page has no paper sections."""
    if any(_error_phrase(getattr(detail, name)) for name in ("focus", "contribution", "findings", "abstract")):
        return True
    unlike_a_paper = not (detail.focus or detail.contribution or detail.findings)
    if unlike_a_paper and "please try again later" in _folded(detail.abstract):
        return True
    return unlike_a_paper and _interstitial(detail.abstract)


def stored_error(row: object) -> bool:
    """库里已经存着的正文，是不是一张报错页留下来的。"""
    return _error_page(PaperDetail(
        focus=row["focus"] or "",
        contribution=row["contribution"] or "",
        findings=row["findings"] or "",
        abstract=row["abstract"] or "",
    ))


def parse_publication_detail(page_html: str) -> PaperDetail:
    """新站论文页 -> PaperDetail（四段正文、JEL、关键词、PDF 地址与页数）。"""
    soup = BeautifulSoup(page_html, "html.parser")
    detail = PaperDetail()
    blocks = [_BOLD_HEADING_RE.sub(r"<h4>\2</h4>", str(node)) for node in soup.select(".text__component")
              if not node.find_parent(class_="text__component")]        # 外面那块已经包含它
    plain = [block for block in blocks if not _HEADING_RE.search(block)]
    # 四段可能分在几块里；没有认识的小标题的那几块是别的内容，不收
    known = [block for block in blocks if any(
        _clean(h.group(2)).lower().rstrip(":").strip() in _SECTION_ALIASES for h in _HEADING_RE.finditer(block))]
    if known:
        detail = parse_sections("".join(known))
    # 2018 年以前的论文只有一段摘要，没有小标题
    elif plain and len(_clean(longest := max(plain, key=len))) > 100:
        detail = parse_sections(longest)
    old_format = bool(detail.abstract) and not (detail.focus or detail.contribution or detail.findings)
    missing = [name for name in ("focus", "contribution", "findings", "abstract") if not getattr(detail, name)]
    if missing and not (old_format and plain):
        log.warning(_("Paper page is missing sections: %s"), ", ".join(missing))
    # <head> 里也有一段摘要，但它和正文不是一回事：现网 30 篇全都对不上，多数只有一两句。
    # 所以只当短摘要用；当成正文存下来的话，这篇就再也不会去补真正的摘要了
    meta = soup.select_one('meta[name="abstract"]')
    if meta:
        detail.teaser = excerpt(_clean(meta.get("content", "")))
    # 侧栏的 JEL 链接最规整；没有侧栏时保留正文末尾那行解析出来的
    sidebar_jel = [a.get_text(" ", strip=True) for a in soup.select('a[href*="field_jel"]')]
    if sidebar_jel:
        detail.jel_codes = sidebar_jel
    detail.topics = _sidebar_topics(soup)
    # 作者和日期以列表为准，这里只备着给列表缺字段时用（见 pipeline.fetch_and_store_detail）
    detail.authors = [
        name for m in soup.select('meta[name="citation_author"]') if (name := plain_line(m.get("content")))
    ]
    date_meta = soup.select_one('meta[name="citation_publication_date"]')
    if date_meta and re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_meta.get("content", "")):
        detail.pub_date = date_meta["content"]
    # 侧栏写着「BIS Working Paper 1300」
    for tag in soup.select(".publication-sidebar__tags"):
        match = _PAGE_SERIES_RE.search(tag.get_text(" ", strip=True))
        if match:
            detail.series = match.group(1)
            break
    _read_pdf_link(soup, detail)
    return detail


_NOT_PAPER = re.compile(
    r"appendix|supplement|annex|(?:^|[-_])(?:suppl|supp|sup)(?:[-_.]|$)"
)


def _not_the_paper(path: str) -> bool:
    return bool(_NOT_PAPER.search(path))


def not_paper_pdf(url: str) -> bool:
    """已经存下的 PDF 地址，是不是附录、附件或补充材料，而不是论文本身。"""
    return bool(url) and _not_the_paper(urlparse(url).path.lower())


def _read_pdf_link(soup: BeautifulSoup, detail: PaperDetail) -> None:
    """论文的 PDF 地址和页数。页面上还可能有别的 PDF：附录、年报、使用条款。"""
    found: list[tuple[tuple[bool], str, int | None]] = []
    for a in soup.select("a[href]"):
        url = urljoin(config.BIS_BASE, a["href"])
        if not _same_host(url) or not (path := urlparse(url).path.lower()).endswith(".pdf"):
            continue
        label = a.get("title", "") or a.get_text(" ", strip=True)
        pages = int(count.group(1)) if (count := _PDF_PAGES_RE.search(label)) else None
        named = _PDF_SERIES_RE.search(path)
        # 新站有后台残留的坏链接：WP1287 的页面上挂的是 working-paper-4444-test-cloned.pdf，
        # 标着「PDF (0 Pages)」，实际 404。宁可不要 PDF 地址，也不存一个死链
        if pages == 0 or (named and detail.series and named.group(1) != detail.series):
            continue
        # 附录和补充材料不是论文本身。文件名里没有 appendix 的 supplement 也一样
        if _not_the_paper(path):
            continue
        # 名字里没有刊号的，要像论文那样标着「PDF (89 Pages)」或者「PDF」才算
        if named or label.startswith("PDF"):
            found.append(((bool(named),), url, pages))
            # 侧栏没写刊号时以文件名为准，好核对这一页是不是这篇论文的
            detail.series = detail.series or (named.group(1) if named else "")
    if found:
        _order, detail.pdf_url, detail.pdf_pages = max(found, key=lambda link: link[0])


def parse_list_payload(payload: dict[str, Any]) -> list[PaperStub]:
    """document_lists/wppubls.json -> PaperStub 列表（按发布日期倒序）。"""
    raw = payload.get("list") or {}
    stubs: list[PaperStub] = []
    for path, item in raw.items():
        match = _PATH_RE.match(path or "")
        if not match:
            continue
        categories = item.get("recurse_category") or []
        if categories and "Working Papers" not in categories:
            continue
        stubs.append(
            PaperStub(
                path=path,
                series=match.group(1),
                title=_plain(item.get("short_title")),
                authors=_names(item.get("authors")),
                pub_date=(item.get("publication_start_date") or "")[:10],
            )
        )
    # 日期相同时用刊号做次级排序，保证顺序稳定
    stubs.sort(key=lambda s: (s.pub_date, int(s.series)), reverse=True)
    return stubs


def merge_doc_json(detail: PaperDetail, doc: dict[str, Any]) -> PaperDetail:
    """把 /api/documents/... 的元数据并入 detail（作者、带释义的 JEL、PDF 信息）。"""
    authors = _names(doc.get("authors"))
    if authors:
        detail.authors = authors
    jel = [c for c in (doc.get("jel_codes") or []) if isinstance(c, str) and c.strip()]
    if jel:
        # 接口给的是 "F34 - International Lending and Debt Problems"，信息更全，优先采用
        detail.jel_codes = jel
    if isinstance(doc.get("pdf_pages"), int):
        detail.pdf_pages = doc["pdf_pages"]
    if isinstance(doc.get("pdf_file_size"), int):
        detail.pdf_size_kb = doc["pdf_file_size"]
    return detail


# ---------------------------------------------------------------- IO：抓取
class ListingChanged(ValueError):
    """翻页途中列表变了，多半是 BIS 正好在发布新论文。重走一遍即可。"""


class OutOfTime(httpx.TimeoutException):
    """这次检查的时间用完了，或者 BIS 要求停一阵：剩下的请求都不发了，留给下次检查。"""


# 暂时性故障才重试；404、403 这类重试也没用
_RETRY_STATUS = {408, 425, 429, 500, 502, 503, 504}


def _retry_after(response: httpx.Response) -> float | None:
    """Retry-After 的秒数写法。日期写法少见，按没给处理。"""
    try:
        return max(0.0, float(response.headers.get("retry-after", "")))
    except ValueError:
        return None


# 一页最多读多少秒、多少字节。HTTP_TIMEOUT 只管两次收到数据之间的间隔：对方一点一点地发，请求就一直
# 不结束，「检查在跑」的锁也一直占着，以后每周的检查都会被挡在外面。BIS 的页面不到 1 MB
MAX_PAGE_SECONDS = 120
MAX_PAGE_BYTES = 20_000_000


# 整个列表最多放过几条读不出来的。一两条多半是 BIS 录入时的笔误（漏了刊号、刊号打重了），
# 为它把整期简报停掉不值得，等 BIS 改好了那几篇自然会报；再多就是页面改版，要当失败处理
MAX_UNREADABLE = 3


class BisClient:
    """对 BIS 的 HTTP 访问，串行 + 固定间隔，保持礼貌。"""

    def __init__(self, client: httpx.Client | None = None, *, budget: float = 0) -> None:
        """budget：最多用多少秒，0 表示不限。"""
        self._owns = client is None
        self._client = client or httpx.Client(
            timeout=config.HTTP_TIMEOUT,
            follow_redirects=True,
            headers={
                "User-Agent": config.USER_AGENT,
                "Accept": "text/html, application/json;q=0.9, */*;q=0.8",
                "Referer": config.BIS_SOURCE_PAGE,
            },
        )
        self._client.event_hooks["request"].append(_only_bis)
        self._last_call = 0.0
        # 接连几个地址重试到底都失败了。到 2 就当站点整个挂了：后面每篇都再退避一轮会拖上
        # 几小时，所以先只试一次，直到有一次成功。只坏一页不算，免得连累后面的论文
        self._failures = 0
        self._deadline = time.monotonic() + budget if budget > 0 else None
        self._stopped = ""       # 不再发请求的原因
        self.unreadable: list[str] = []         # 最近一次读列表时没有收进来的条目，一条一句

    def __enter__(self) -> "BisClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        if self._owns:
            self._client.close()

    def _throttle(self) -> None:
        gap = config.FETCH_DELAY_MS / 1000.0
        elapsed = time.monotonic() - self._last_call
        if self._last_call and elapsed < gap:
            time.sleep(gap - elapsed)
        self._last_call = time.monotonic()

    @property
    def stopped(self) -> str:
        """已经不再发请求的原因；还能继续时是空串。"""
        return self._stopped

    def _out_of_time(self, wait: float = 0) -> bool:
        return self._deadline is not None and time.monotonic() + wait >= self._deadline

    def _read(self, url: str) -> httpx.Response:
        """GET 并读完正文，总时长和大小都有上限，也不会超过这次检查的时限。"""
        until = time.monotonic() + MAX_PAGE_SECONDS
        if self._deadline is not None:
            until = min(until, self._deadline)
        body = bytearray()
        with self._client.stream("GET", url) as response:
            for chunk in response.iter_bytes():
                body += chunk
                if len(body) > MAX_PAGE_BYTES:
                    raise httpx.RequestError(_("The page is larger than {limit} MB").format(limit=MAX_PAGE_BYTES // 1_000_000), request=response.request)
                if time.monotonic() > until:
                    raise httpx.ReadTimeout(_("The page did not arrive in time"), request=response.request)
        # 正文已经解压，描述压缩和长度的头就不对了
        headers = [(name, value) for name, value in response.headers.multi_items()
                   if name.lower() not in ("content-encoding", "content-length", "transfer-encoding")]
        return httpx.Response(response.status_code, headers=headers, content=bytes(body), request=response.request)

    def _get(self, url: str) -> httpx.Response:
        """GET，对超时、断连、429 和 5xx 退避重试。

        走完一次列表要约 140 个请求，不重试的话其中任何一个超时，整周的检查就失败。
        """
        attempts = 1 + (max(0, config.FETCH_RETRIES) if self._failures < 2 else 0)
        for attempt in range(1, attempts + 1):
            if not self._stopped and self._out_of_time():
                self._stopped = _("this check has used up its time")
            if self._stopped:
                raise OutOfTime(self._stopped)
            self._throttle()
            wait = config.FETCH_BACKOFF_SECONDS * 2 ** (attempt - 1)
            try:
                response = self._read(url)
                if response.status_code not in _RETRY_STATUS:
                    self._failures = 0
                    response.raise_for_status()
                    return response
                reason = f"HTTP {response.status_code}"
                asked = _retry_after(response)
                if asked is not None:
                    # 对方要求等得太久：不硬等，也不拿后面的论文接着去敲门
                    if asked > config.FETCH_MAX_WAIT_SECONDS:
                        attempts = attempt
                        self._stopped = _("BIS asked for a pause of {seconds:.0f} s").format(seconds=asked)
                    wait = max(wait, asked)
                wait = min(wait, config.FETCH_MAX_WAIT_SECONDS)
                if attempt >= attempts or self._out_of_time(wait):
                    self._failures += 1
                    response.raise_for_status()
            except httpx.TransportError as exc:
                reason = type(exc).__name__
                wait = min(wait, config.FETCH_MAX_WAIT_SECONDS)
                if attempt >= attempts or self._out_of_time(wait):
                    self._failures += 1
                    raise
            log.warning(_("%s from %s; retry %d of %d in %.0f s"), reason, url, attempt, attempts - 1, wait)
            time.sleep(wait)
        raise AssertionError("unreachable")

    def fetch_list(self) -> list[PaperStub]:
        """走完整个列表。途中变了就重走一次，免得 BIS 刚好在发布时整周落空。"""
        try:
            return self._walk_listing()
        except ListingChanged as exc:
            log.warning(_("%s; reading it again from the first page"), exc)
            return self._walk_listing(again=True)

    def _walk_listing(self, *, again: bool = False) -> list[PaperStub]:
        """逐页走完新站列表（约 140 页），核对总数后按刊号去重。

        任何一页对不上都整体失败、不动去重状态：放行一份残缺列表的后果，
        是漏掉的论文下次重新出现时被当成新论文重发（见 pipeline._guard_listing）。
        个别条目自己有问题的不算：留在 unreadable 里，其他论文照常。
        """
        base = config.BIS_LISTING_URL
        self.unreadable = unreadable = []
        stubs, total, last_page, supplements = parse_publications_page(self._get(base).text, unreadable)
        for page in range(1, last_page + 1):
            batch, page_total, _last, page_supplements = parse_publications_page(
                self._get(f"{base}&page={page}").text, unreadable
            )
            if page_total != total:
                raise ListingChanged(
                    _("The BIS listing changed while it was being read ({before} -> {after} items)")
                    .format(before=total, after=page_total)
                )
            stubs.extend(batch)
            supplements += page_supplements
        if not stubs:
            raise ValueError(_("No papers could be parsed from a BIS listing page; the page layout may have changed"))
        if len(stubs) + supplements + len(unreadable) != total:
            raise ValueError(
                _("Incomplete BIS listing: parsed {papers} papers and {appendices} appendices, but the page reports {total} items")
                .format(papers=len(stubs), appendices=supplements, total=total)
            )

        # 同一张卡片出现在两页，说明翻页时顺序动过，总数对得上也可能漏了别的论文。
        # 重走之后仍这样就照用：漏掉的若是已知论文没有影响，若是新论文下次会补报
        repeated = len(stubs) - len({s.source_url for s in stubs})
        if repeated and not again:
            raise ListingChanged(
                _("The BIS listing repeated {count} entries, so others may be missing").format(count=repeated)
            )
        if repeated:
            log.warning(_("The BIS listing still repeats %d entries; papers it left out will be reported once it lists them"), repeated)

        # 同一刊号偶尔挂两个地址：另一个以 -0 结尾（WP142、978、1105、1234），或者是同一篇的旧标题
        # （WP944，作者和日期都一样）。合并成一条，没用上的记在 twins 里。
        # 其余的不知道刊号该归谁，两篇都先不收：库里已有的那篇原样留着，另一篇等 BIS 改对刊号后再报
        unique: dict[str, PaperStub] = {}
        unclear: set[str] = set()
        for paper in stubs:
            previous = unique.get(paper.path)
            if previous is None:
                unique[paper.path] = paper
                continue
            same_title = paper.title.casefold() == previous.title.casefold()
            same_authors = bool(paper.authors) and set(paper.authors) == set(previous.authors)
            if same_title or (same_authors and paper.pub_date == previous.pub_date):
                if previous.source_url.endswith("-0") and not paper.source_url.endswith("-0"):
                    previous, paper = paper, previous
                    unique[previous.path] = previous
                previous.twins += [*paper.twins, paper]
                continue
            unclear.add(paper.path)
            unreadable.append(
                _("No {number} is listed for two different papers: {first} / {second}")
                .format(number=paper.series, first=previous.title[:80], second=paper.title[:80])
            )
        for path in unclear:
            del unique[path]

        if len(unreadable) > MAX_UNREADABLE:
            raise ValueError(
                _("{count} entries of the BIS listing cannot be read, so its layout may have changed. The first: {example}")
                .format(count=len(unreadable), example=unreadable[0])
            )
        for problem in unreadable:
            log.error(_("Left out of this check: %s"), problem)

        result = sorted(unique.values(), key=lambda s: (s.pub_date, int(s.series)), reverse=True)
        log.info(_("BIS listing returned %d working papers (and %d appendices)"), len(result), supplements)
        return result

    def fetch_detail(self, path: str, source_url: str = "") -> PaperDetail:
        """优先抓新站论文页；没有新站地址时退回旧站地址。失败都降级返回已拿到的部分。

        抓到的论文页要核对侧栏上的刊号：BIS 的跳转表有错，比如 /publ/work1323.htm
        会 301 到 WP1242 的页面，照单全收就会把别的论文的摘要和 PDF 记到这一篇名下。
        """
        match = _PATH_RE.match(path)
        expected = match.group(1) if match else ""
        parsed = urlparse(source_url) if source_url else None
        if parsed and _same_host(source_url) and parsed.path.startswith("/publications/"):
            try:
                response = self._get(source_url)
                detail = parse_publication_detail(response.text)
            except (httpx.HTTPError, ValueError) as exc:
                log.warning(_("Could not fetch paper page %s: %s"), path, exc)
                return PaperDetail()
            # 地址来自列表卡片上的刊号，页面没写刊号时照样采用；写了却对不上，或者没写刊号
            # 又被跳到了别处，就不要。连论文特有的小标题也没有的，可能是一张报错的页面，也不要
            moved = response.url.path.rstrip("/") != parsed.path.rstrip("/")
            unlike_a_paper = not (detail.focus or detail.contribution or detail.findings)
            if expected and detail.series != expected and (detail.series or moved or unlike_a_paper):
                log.warning(_("Rejected paper page %s: it names WP%s, not %s"), response.url, detail.series or "?", path)
                return PaperDetail()
            # A 200 error page can name the paper, and can even carry a section heading.
            if _error_page(detail):
                log.warning(_("Rejected paper page %s: the body is not the paper"), response.url)
                return PaperDetail(error_page=True)
            return detail

        detail = PaperDetail()
        try:
            response = self._get(config.BIS_ABSTRACT_URL.format(path=path))
            # 旧站摘要页 /publ/workNNNN.htm 现在 301 到新站论文页。跳转不可全信，
            # 只有页面上的刊号和这一篇一致才采用
            if response.url.path.startswith("/publications/"):
                moved = parse_publication_detail(response.text)
                if expected and moved.series == expected:
                    if _error_page(moved):
                        log.warning(_("Rejected paper page %s: the body is not the paper"), response.url)
                        return PaperDetail(error_page=True)
                    return moved
                log.warning(
                    _("Rejected redirect of %s to %s: the page names WP%s"),
                    path, response.url, moved.series or "?",
                )
                # 只有页面明确标着另一个刊号，才算确认「跳错了」；认不出刊号时不下结论
                return PaperDetail(moved_to=moved.series if moved.series and expected else "")
            detail = parse_abstract_page(response.text)
        except (httpx.HTTPError, ValueError) as exc:
            log.warning(_("Could not fetch abstract page %s: %s"), path, exc)
        try:
            doc = self._get(config.BIS_DOC_JSON.format(path=path)).json()
            detail = merge_doc_json(detail, doc)
        except (httpx.HTTPError, ValueError) as exc:
            log.warning(_("Could not fetch metadata %s: %s"), path, exc)
        return detail
