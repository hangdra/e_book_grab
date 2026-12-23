from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from bs4 import BeautifulSoup, Tag
from bs4.element import Comment, Declaration, Doctype, NavigableString, ProcessingInstruction

from .errors import ChapterNotReadyError, FetchError, ParseError
from .urls import (
    book_detail_id,
    book_scope,
    clean_href,
    hjwzw_book_id,
    hjwzw_directory_url,
    is_chapter_like_url,
    is_book_detail_url,
    is_directory_page_url,
    is_hjwzw_chapter_url,
    is_kanunu_chapter_url,
    ixdzs_book_id,
    kanunu_book_key,
    kanunu_directory_url,
    site_key,
    strip_fragment,
)


# 只用于识别站点导航/标题里的常见繁体字，不会改动正文。
_T2S_PAIRS = """
點点 擊击 閱阅 讀读 開开 線线 頁页 節节 錄录 書书 無无 彈弹 載载 雲云 臺台
謝谢 離离 終终 還还 這这 樣样 嗎吗 個个 們们 時时 間间 後后 來来 進进 過过
說说 愛爱 見见 覺觉 讓让 對对 為为 與与 將将 從从 裡里 裏里 麼么 幾几 頭头
長长 門门 問问 實实 現现 發发 異异 聽听 寫写 總总 結结 題题 記记 憶忆 願愿
風风 電电 話话 語语 誰谁 體体 簡简 繁繁 檔档 統统 傳传 類类 別别 內内 國国
學学 習习 畫画 書书 華华 語语 說说 讀读 買买 賣卖 錢钱 時时 間间 東东 車车
馬马 鳥鸟 魚鱼 龍龙 鳳凤 萬万 與与 醜丑 髮发 鬥斗 麵面 麵面 係系 繫系 穀谷
專专 欄栏
"""
_T2S_TABLE = str.maketrans(
    {pair[0]: pair[1] for pair in _T2S_PAIRS.split() if len(pair) == 2}
)

_SITE_STEMS = (
    r"(?:雲台書屋|云台书屋|云台书库|b111\.net|www\.b111\.net|b111|"
    r"努努书坊|努努書坊|kanunu8\.com|www\.kanunu8\.com|kanunu8)"
)
_SITE_SUFFIX_RE = re.compile(
    rf"\s*(?:[_\-—–|｜>]\s*)?{_SITE_STEMS}\s*$", re.IGNORECASE
)
_SITE_PREFIX_RE = re.compile(
    rf"^\s*{_SITE_STEMS}\s*(?:[_\-—–|｜>]\s*)?", re.IGNORECASE
)

_BOOK_TITLE_SUFFIXES = tuple(
    sorted(
        {
            "txt全集下载",
            "txt全文下载",
            "txt下载",
            "全集下载",
            "全文免费阅读",
            "全文阅读",
            "免费阅读",
            "在线阅读",
            "无弹窗阅读",
            "无弹窗",
            "最新章节列表",
            "最新章节",
            "章节列表",
            "章节目录",
            "目录",
            "全文",
            "全集",
        },
        key=len,
        reverse=True,
    )
)

_GENERIC_HEADINGS = {
    "",
    "云台书屋",
    "b111.net",
    "首页",
    "排行榜",
    "目录",
    "章节目录",
    "章节列表",
    "章节",
    "正文",
    "小说",
    "全部章节",
    "分類",
    "分类",
    "阅读",
    "最新章节",
    "最近更新",
    "全部小说",
}

_NAV_TITLES = {
    "最新章节",
    "最近更新",
    "最新更新",
    "目录",
    "章节目录",
    "章节列表",
    "返回目录",
    "返回书目",
    "返回书页",
    "上一章",
    "下一章",
    "上一页",
    "下一页",
    "加入书签",
    "推荐本书",
    "投推荐票",
    "开始阅读",
    "点击阅读",
    "在线阅读",
    "全部章节",
    "展开",
    "收起",
    "倒序",
    "正序",
    "首页",
    "书架",
    "手机阅读",
    "下载",
    "txt下载",
    "全集下载",
    "查看目录",
    "更多章节",
    "最新入库",
    "最新更新",
}

_READ_LINK_SCORES = {
    "点击阅读": 100,
    "开始阅读": 96,
    "在线阅读": 95,
    "点击阅读全文": 95,
    "立即阅读": 92,
    "阅读全文": 90,
    "进入阅读": 88,
    "点击进入": 84,
    "查看目录": 82,
    "章节目录": 82,
    "章节列表": 78,
    "目录": 74,
    "返回目录": 66,
    "返回书目": 64,
}

_NEXT_LABELS = {
    "下一页",
    "下一章",
    "下页",
    "下一节",
    "下一回",
    "next",
    "nextpage",
    "nextchapter",
}

_CONTENT_SELECTORS = (
    "#content",
    "#neirong",
    "#chaptercontent",
    "#chapter-content",
    "#chapterContent",
    "#txtContent",
    "#txtcontent",
    "#booktxt",
    "#htmlContent",
    "#nr1",
    "#nr",
    "#read-content",
    "#article-content",
    "#BookText",
    ".chapter-content",
    ".chapterContent",
    ".read-content",
    ".article-content",
    ".showtxt",
    ".book-content",
    ".novel-content",
    ".neirong",
    ".txt_content",
    ".content",
    ".text",
    "article",
    ".read",
)
_HJWZW_CONTENT_SELECTORS = (
    'div[style*="text-indent"]',
    'div[style*="width: 750px"]',
)
_KANUNU_CONTENT_SELECTORS = (
    "#neirong",
    'td[width="820"][align="left"]',
    "div#Article .text",
    '.text[align="justify"]',
)

_TITLE_SELECTORS = (
    ".bookname h1",
    ".chapter-title",
    "#chapter-title",
    ".chapterTitle",
    "#chapterTitle",
    "#nr_title",
    ".nr_title",
    ".reader-title",
    ".content-title",
    "#title",
    ".head h1",
    "h1",
    ".title",
    "h2",
)

_SKIP_TEXT_TAGS = {
    "script",
    "style",
    "noscript",
    "template",
    "iframe",
    "svg",
    "canvas",
    "button",
    "select",
    "textarea",
}
_BLOCK_TEXT_TAGS = {
    "p",
    "div",
    "section",
    "article",
    "main",
    "li",
    "tr",
    "table",
    "blockquote",
    "pre",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "ul",
    "ol",
    "dl",
    "dt",
    "dd",
}
_NOISE_EXACT = {
    "上一页",
    "下一页",
    "上一章",
    "下一章",
    "目录",
    "返回目录",
    "返回书目",
    "返回书页",
    "加入书签",
    "推荐本书",
    "章节报错",
    "点此举报",
    "举报",
    "返回书页",
    "首页",
    "尾页",
    "上一节",
    "下一节",
    "目录",
    "你創作我來讀",
    "你创作我来读",
    "字体：",
    "字体:",
    "字體：",
    "字體:",
    "速度：",
    "速度:",
}
_NOISE_CONTAINS = (
    "请记住本站",
    "记住本站",
    "最新网址",
    "一秒记住",
    "无弹窗",
    "请点击下一页继续阅读",
    "本章未完",
    "手机用户请",
    "章节错误",
    "点此举报",
    "加入书签",
    "推荐本书",
    "投推荐票",
    "求收藏",
    "求推荐",
    "本书首发",
    "你創作我來",
    "你創作我来",
    "你创作我来",
)


@dataclass
class BookLink:
    title: str
    url: str
    intro: str = ""
    author: str = ""
    word_count: str = ""
    status: str = ""


@dataclass
class IxdzsSearchPage:
    books: list[BookLink]
    page: int
    total_pages: int
    has_next: bool


@dataclass
class IxdzsBookPage:
    title: str
    author: str
    intro: str
    status: str
    word_count: str
    download_url: str


@dataclass
class TextChapter:
    index: int
    title: str
    content: str
    kind: str = "chapter"


@dataclass
class ChapterRef:
    index: int
    title: str
    url: str
    kind: str = "chapter"


@dataclass
class BookDirectory:
    title: str
    author: str
    directory_url: str
    chapters: list[ChapterRef] = field(default_factory=list)
    source_url: str = ""
    serial_status: str = ""
    intro: str = ""
    published_at: str = ""


@dataclass
class BookCategory:
    id: str
    name: str
    url: str


@dataclass
class BrowseBook:
    title: str
    url: str
    latest_chapter: str
    latest_url: str
    author: str
    word_count: str
    updated: str
    status: str


@dataclass
class BrowsePage:
    books: list[BrowseBook]
    page: int
    total_pages: int
    categories: list[BookCategory]
    category_id: str | None = None


@dataclass
class ChapterPage:
    title: str
    content: str
    next_url: str | None = None


def _norm(text: str | None) -> str:
    if not text:
        return ""
    text = (
        str(text)
        .replace("\xa0", " ")
        .replace("\u3000", " ")
        .replace("\u200b", "")
        .replace("\u200c", "")
        .replace("\u200d", "")
        .replace("\ufeff", "")
    )
    return re.sub(r"\s+", " ", text).strip()


def _label_key(text: str | None) -> str:
    return _norm(text).translate(_T2S_TABLE)


def _compact_label_key(text: str | None) -> str:
    """用于比较章节标题时忽略标题里多余的空格。"""
    return re.sub(r"\s+", "", _label_key(text))


_SERIAL_UNKNOWN_VALUES = {"unknown", "未知", "不详", "不詳", "未知状态", "未知狀態"}
_SERIAL_COMPLETED_HINTS = (
    "已完结",
    "已完結",
    "完结",
    "完結",
    "完本",
    "全本",
    "completed",
    "finished",
)
_SERIAL_ONGOING_HINTS = (
    "连载中",
    "連載中",
    "连载",
    "連載",
    "ongoing",
    "serializing",
)
_SERIAL_FIELD_RE = re.compile(
    r"(?:文章狀態|文章状态|連載狀態|连载状态|小說狀態|小说状态|作品狀態|作品状态)"
    r"\s*[：:]\s*([^\s<，,。;；|｜]{1,10})"
)


def normalize_serial_status(raw: Any) -> str:
    """把各站点的连载状态统一成 unknown / ongoing / completed。

    无法识别的值返回空字符串，由调用方决定是否保留原值（默认 unknown）。
    """
    if raw is None:
        return ""
    candidates = (
        _norm(str(raw)).strip().lower(),
        _label_key(str(raw)).strip().lower(),
    )
    if not any(candidates):
        return ""
    for text in candidates:
        if text in ("completed", "ongoing", "unknown"):
            return text
        if text in _SERIAL_UNKNOWN_VALUES or "未知" in text:
            return "unknown"
        if any(hint in text for hint in _SERIAL_COMPLETED_HINTS):
            return "completed"
        if any(hint in text for hint in _SERIAL_ONGOING_HINTS):
            return "ongoing"
    return ""


def extract_serial_status(html: str) -> str:
    """从作品详情页的文字里读取「文章狀態：已完結 / 連載中」。"""
    soup = _make_soup(html)
    text = soup.get_text(" ", strip=True)
    match = _SERIAL_FIELD_RE.search(text)
    if not match:
        return ""
    return normalize_serial_status(match.group(1))


def _make_soup(html: str) -> BeautifulSoup:
    soup = BeautifulSoup(html or "", "html.parser")
    for tag in soup(["script", "style", "noscript", "template", "iframe"]):
        tag.decompose()
    return soup


def _plain_text(tag: Tag | None) -> str:
    if tag is None:
        return ""
    return _norm(tag.get_text("", strip=True))


def _is_generic_heading(text: str) -> bool:
    key = _label_key(text).strip("《》[]【】 ")
    return key in _GENERIC_HEADINGS or len(key) <= 1


def _strip_site_suffix(raw: str | None) -> str:
    text = _norm(raw)
    if not text:
        return ""
    text = _SITE_SUFFIX_RE.sub("", text).strip()
    text = re.sub(r"[\s_\-—–|｜>]+$", "", text).strip()
    match = _SITE_PREFIX_RE.match(text)
    if match:
        rest = text[match.end():].strip()
        if rest:
            text = rest
    return text


def _strip_book_suffix_markers(text: str) -> str:
    value = text
    while value:
        key = _label_key(value)
        matched = False
        for marker in _BOOK_TITLE_SUFFIXES:
            if key.endswith(marker):
                value = value[: -len(marker)]
                value = re.sub(r"[\s_\-—–|｜:：>.]+$", "", value).strip()
                matched = True
                break
        if not matched:
            break
    return value


def _clean_book_title(raw: str | None, *, from_title_tag: bool = False) -> str:
    if not raw:
        return ""
    if from_title_tag:
        text = _strip_site_suffix(raw)
        if not text:
            return ""
        parts = re.split(r"\s*(?:_|\||｜|\s[-–—]\s)\s*", text)
        for part in parts:
            if part.strip():
                text = part.strip()
                break
    else:
        text = _strip_site_suffix(raw)
    text = text.strip().strip("《》[]【】 ")
    text = _strip_book_suffix_markers(text)
    text = _norm(text).strip("《》[]【】 ")
    if not text or _is_generic_heading(text):
        return ""
    if len(text) > 80:
        return ""
    if re.match(
        r"^第[0-9零一二三四五六七八九十百千万两]+[章节回節]",
        _label_key(text),
    ):
        return ""
    return text


def extract_book_title(soup: BeautifulSoup) -> str:
    meta_selectors = (
        'meta[property="og:novel:book_name"]',
        'meta[name="book_name"]',
        'meta[property="book:title"]',
    )
    for selector in meta_selectors:
        tag = soup.select_one(selector)
        if tag and tag.get("content"):
            title = _clean_book_title(str(tag.get("content")))
            if title:
                return title

    selectors = (
        "#title h1",
        ".bookname h1",
        ".book-name h1",
        "h1.bookname",
        "h1.book-name",
        "h1.book-title",
        "#bookTitle",
        ".book-title h1",
        "#title .bookname",
        ".bookname",
        "h1",
    )
    for selector in selectors:
        for tag in soup.select(selector)[:5]:
            title = _clean_book_title(_plain_text(tag))
            if title:
                return title

    if soup.title:
        title = _clean_book_title(soup.title.get_text("", strip=True), from_title_tag=True)
        if title:
            return title
    return ""


def extract_author(soup: BeautifulSoup) -> str:
    meta_selectors = (
        'meta[property="og:novel:author"]',
        'meta[name="author"]',
        'meta[property="book:author"]',
    )
    for selector in meta_selectors:
        tag = soup.select_one(selector)
        if tag and tag.get("content"):
            author = _clean_author(str(tag.get("content")))
            if author:
                return author

    for selector in (
        "#info a[href*='author']",
        ".book-info a[href*='author']",
        ".author a",
        "a.author",
        "a[href*='/author/']",
        "a[href*='author_']",
    ):
        for tag in soup.select(selector)[:5]:
            author = _clean_author(_plain_text(tag))
            if author:
                return author

    scopes = (
        soup.select_one("#info"),
        soup.select_one(".book-info"),
        soup.select_one(".bookinfo"),
        soup.select_one(".book_info"),
        soup.select_one("#centerm"),
        soup.body,
    )
    pattern = re.compile(r"作\s*者\s*[:：]\s*([^\s|｜/,，、;；]{1,30})")
    for scope in scopes:
        if scope is None:
            continue
        match = pattern.search(scope.get_text(" ", strip=True))
        if match:
            author = _clean_author(match.group(1))
            if author:
                return author
    return ""


def _clean_author(raw: str) -> str:
    text = _norm(raw).strip("《》[]【】:： ")
    text = re.sub(r"^(?:作\s*者|author)\s*[:：]\s*", "", text, flags=re.IGNORECASE)
    text = text.strip()
    if not text or len(text) > 30:
        return ""
    if _label_key(text) in {"未知", "佚名", "作者", "作者专栏"}:
        return ""
    return text


def _kanunu_author_from_text(raw: str) -> str:
    text = _norm(raw)
    if not text:
        return ""
    match = re.search(r"作\s*者\s*[:：]\s*([^\s|｜/,，、;；]{1,30})", text)
    if match:
        return _clean_author(match.group(1))
    text = re.sub(
        r"(?:的)?(?:作品集|小说全集|小說全集|全集)\s*$", "", text
    ).strip()
    return _clean_author(text)


def _extract_kanunu_metadata(soup: BeautifulSoup) -> dict[str, str]:
    """解析努努书坊目录页的书名、作者、简介和发布时间。

    站点同时存在新版 ``.catalog`` 布局、旧版表格布局和
    ``/files/<分类>/<年月>/<id>.html`` 旧地址，字段散落在
    ``td[height=30]``、``td.l15``、``td.p10-24`` 等位置，这里统一兜底。
    """
    title = ""
    for selector in (
        ".catalog h1",
        ".book-content h1",
        "h1",
        "h2",
    ):
        for tag in soup.select(selector)[:3]:
            raw = _plain_text(tag)
            # 例如「现代奇门遁甲[完本、文字版]」，去掉书名末尾的版本说明。
            raw = re.sub(
                r"\s*[\[【（(][^\]】）)]*(?:完本|全本|完结|文字版)"
                r"[^\]】）)]*[\]】）)]\s*$",
                "",
                raw,
            ).strip()
            title = _clean_book_title(raw)
            if title:
                break
        if title:
            break
    if not title and soup.title:
        title = _clean_book_title(
            soup.title.get_text("", strip=True), from_title_tag=True
        )

    author = ""
    for selector in (
        ".catalog .author a[href]",
        ".catalog .author",
        ".catalog .info",
        'td[height="30"][valign="middle"]',
        "td.l15",
        'td.p10-24 a[href*="/files/writer/"]',
    ):
        for tag in soup.select(selector)[:3]:
            author = _kanunu_author_from_text(_plain_text(tag))
            if author:
                break
        if author:
            break
    if not author:
        author_scope = soup.select_one(".catalog") or soup.body
        if author_scope is not None:
            author = _kanunu_author_from_text(
                author_scope.get_text(" ", strip=True)
            )

    published_at = ""
    pattern = re.compile(
        r"(?:发布时间|更新日期|发表时间|出版时间|发布日期)"
        r"\s*[:：]\s*(\d{4})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})\s*日?"
    )
    for selector in (
        ".catalog .info",
        'td[height="30"][valign="middle"]',
        "td.l15",
        ".catalog",
        "body",
    ):
        for tag in soup.select(selector)[:2]:
            match = pattern.search(tag.get_text(" ", strip=True))
            if match:
                published_at = (
                    f"{match.group(1)}-{int(match.group(2)):02d}-"
                    f"{int(match.group(3)):02d}"
                )
                break
        if published_at:
            break

    intro = ""
    for selector in (
        ".catalog .summary .intro",
        ".catalog .intro",
        "td.p10-24",
        ".intro",
    ):
        for tag in soup.select(selector)[:3]:
            if tag.find("a", href=True):
                continue
            text = tag.get_text("\n", strip=True)
            text = re.sub(
                r"^\s*(?:内容简介|作品简介|简介)\s*[:：]\s*", "", text
            )
            text = "\n".join(
                line.strip() for line in text.splitlines() if line.strip()
            )
            if text:
                intro = text
                break
        if intro:
            break
    if not intro:
        meta = soup.select_one('meta[name="description"]')
        if meta and meta.get("content"):
            intro = _norm(str(meta.get("content")))

    return {
        "title": title,
        "author": author,
        "intro": intro,
        "published_at": published_at,
    }


def _same_site(base_url: str, target_url: str) -> bool:
    def host_key(url: str) -> str:
        host = (urlsplit(url).hostname or "").lower().rstrip(".")
        return host[4:] if host.startswith("www.") else host

    return host_key(base_url) == host_key(target_url)


def _anchor_title(anchor: Tag) -> str:
    text = _plain_text(anchor)
    if text:
        return text
    title_attr = _norm(anchor.get("title"))
    if title_attr:
        return title_attr
    image = anchor.find("img")
    if image:
        return _norm(image.get("alt"))
    return ""


def _is_nav_title(title: str) -> bool:
    key = _label_key(title).strip("[]【】《》()（） ")
    return key in _NAV_TITLES


def _raw_chapter_anchors(root: Tag | BeautifulSoup, base_url: str, scope: str) -> list[ChapterRef]:
    raw: list[tuple[str, str]] = []
    for anchor in root.find_all("a", href=True):
        target = clean_href(base_url, str(anchor.get("href")))
        if not target or not _same_site(base_url, target):
            continue
        path = urlsplit(target).path
        if not path.startswith(scope):
            continue
        if not is_chapter_like_url(target):
            continue
        title = _anchor_title(anchor)
        if not title or _is_nav_title(title):
            continue
        raw.append((title, strip_fragment(target)))
    return [ChapterRef(index=0, title=title, url=url) for title, url in raw]


def _trim_duplicate_prefix(refs: list[ChapterRef]) -> list[ChapterRef]:
    """目录页顶部偶尔会重复一份「最新章节」；有重复时优先保留后面的完整正文列表。"""
    if len(refs) < 2:
        return refs
    urls = [ref.url for ref in refs]
    if len(set(urls)) == len(urls):
        return refs
    total = len(urls)
    half = max(1, total // 2)
    for start in range(1, total):
        suffix_urls = urls[start:]
        if len(suffix_urls) < half:
            break
        if len(set(suffix_urls)) != len(suffix_urls):
            continue
        if set(urls[:start]).issubset(set(suffix_urls)):
            return refs[start:]
    # 找不到合适的后缀时，至少按首次出现去重。
    seen: set[str] = set()
    deduped: list[ChapterRef] = []
    for ref in refs:
        if ref.url in seen:
            continue
        seen.add(ref.url)
        deduped.append(ref)
    return deduped


def _extract_chapters(soup: BeautifulSoup, url: str) -> list[ChapterRef]:
    if site_key(url) == "hjwzw":
        return _extract_hjwzw_chapters(soup, url)
    if site_key(url) == "kanunu":
        return _extract_kanunu_chapters(soup, url)
    scope = book_scope(url)
    if not scope:
        # /book/9337.html 详情页可能带有最新一章链接，但它不是完整目录。
        return []
    root: Tag | BeautifulSoup = soup.body or soup
    refs = _raw_chapter_anchors(root, url, scope)
    refs = _trim_duplicate_prefix(refs)
    seen: set[str] = set()
    ordered: list[ChapterRef] = []
    for ref in refs:
        if ref.url in seen:
            continue
        seen.add(ref.url)
        ref.index = len(ordered) + 1
        ordered.append(ref)
    return ordered


_KANUNU_IGNORED_VOLUME_TITLES = {
    "正文",
    "正文内容",
    "目录",
    "章节目录",
    "章节列表",
    "全部章节",
    "最新章节",
}


def _kanunu_volume_title(node: Tag) -> str:
    for selector in ("h1", "h2", "h3", "h4", "h5", "h6", ".title"):
        for tag in node.select(selector)[:2]:
            text = _plain_text(tag)
            if text:
                return text
    return _plain_text(node)


def _kanunu_chapter_from_anchor(
    anchor: Tag,
    base_url: str,
    *,
    required_book_key: str | None,
) -> tuple[str, str] | None:
    target = clean_href(base_url, str(anchor.get("href")))
    if not target or not _same_site(base_url, target):
        return None
    if site_key(target) != "kanunu":
        return None
    if required_book_key is not None and kanunu_book_key(target) != required_book_key:
        return None
    if not is_kanunu_chapter_url(target):
        return None
    title = _anchor_title(anchor)
    if not title or _is_nav_title(title):
        return None
    return title, strip_fragment(target)


def _extract_kanunu_flat_chapters(
    root: Tag | BeautifulSoup, url: str, book_key: str
) -> list[ChapterRef]:
    raw: list[ChapterRef] = []
    seen: set[str] = set()
    for anchor in root.find_all("a", href=True):
        found = _kanunu_chapter_from_anchor(
            anchor, url, required_book_key=book_key
        )
        if found is None:
            continue
        title, target = found
        if target in seen:
            continue
        seen.add(target)
        raw.append(ChapterRef(index=0, title=title, url=target))
    raw = _trim_duplicate_prefix(raw)
    for index, ref in enumerate(raw, start=1):
        ref.index = index
    return raw


def _extract_kanunu_chapters(soup: BeautifulSoup, url: str) -> list[ChapterRef]:
    """解析努努书坊目录页的卷和章节链接。

    新版页面用 ``.mulu-title`` 标卷名、紧跟的 ``.mulu-list`` 列章节，多卷
    书的目录由多组这样的兄弟节点组成；旧版页面直接在表格单元格里列章节。
    「正文」这类单卷占位标题不生成卷条目。合集页面里跨到同站另一本书的
    章节也保留，因为它们在当前目录页里就是这本书的可见目录。
    """
    book_key = kanunu_book_key(url)
    if not book_key:
        return []
    catalog = soup.select_one(".catalog") or soup.body or soup
    group_nodes = catalog.select(".mulu-title, .mulu-list")
    if not any("mulu-list" in (node.get("class") or []) for node in group_nodes):
        return _extract_kanunu_flat_chapters(catalog, url, book_key)

    raw: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    current_volume = ""
    volume_added = False
    for node in group_nodes:
        classes = node.get("class") or []
        if "mulu-title" in classes:
            title = _kanunu_volume_title(node)
            if not title or _label_key(title) in _KANUNU_IGNORED_VOLUME_TITLES:
                current_volume = ""
            else:
                current_volume = title
            volume_added = False
            continue
        entries: list[tuple[str, str]] = []
        for anchor in node.find_all("a", href=True):
            found = _kanunu_chapter_from_anchor(
                anchor, url, required_book_key=None
            )
            if found is None:
                continue
            title, target = found
            if target in seen:
                continue
            seen.add(target)
            entries.append((title, target))
        if not entries:
            continue
        if current_volume and not volume_added:
            raw.append(("volume", current_volume, ""))
            volume_added = True
        for title, target in entries:
            raw.append(("chapter", title, target))

    return [
        ChapterRef(index=index, title=title, url=target, kind=kind)
        for index, (kind, title, target) in enumerate(raw, start=1)
    ]


def _extract_hjwzw_chapters(soup: BeautifulSoup, url: str) -> list[ChapterRef]:
    """解析黄金屋中文网目录页里 /Book/Read/<书ID>,<章节ID> 形式的章节链接。"""
    book_id = hjwzw_book_id(url)
    if not book_id:
        return []
    root: Tag | BeautifulSoup = soup.body or soup
    raw: list[ChapterRef] = []
    for anchor in root.find_all("a", href=True):
        target = clean_href(url, str(anchor.get("href")))
        if not target or not _same_site(url, target):
            continue
        if site_key(target) != "hjwzw":
            continue
        if hjwzw_book_id(target) != book_id:
            continue
        if not is_hjwzw_chapter_url(target):
            continue
        title = _anchor_title(anchor)
        if not title or _is_nav_title(title):
            continue
        raw.append(
            ChapterRef(index=0, title=title, url=strip_fragment(target))
        )
    raw = _trim_duplicate_prefix(raw)
    seen: set[str] = set()
    ordered: list[ChapterRef] = []
    for ref in raw:
        if ref.url in seen:
            continue
        seen.add(ref.url)
        ref.index = len(ordered) + 1
        ordered.append(ref)
    return ordered


def parse_hjwzw_search_results(
    html: str, url: str, *, limit: int = 200
) -> list[BookLink]:
    """解析黄金屋中文网的搜索结果（/List/<关键词>）。"""
    soup = _make_soup(html)
    books: list[BookLink] = []
    seen: set[str] = set()
    for card in soup.select("div.list-book"):
        anchor = card.select_one(".list-book-name a[href]")
        if anchor is None:
            anchor = card.select_one("a.list-book-cover[href]")
        if anchor is None:
            continue
        target = clean_href(url, str(anchor.get("href")))
        if not target or not _same_site(url, target):
            continue
        book_id = hjwzw_book_id(target)
        if not book_id or book_id in seen:
            continue
        title = _clean_book_title(_anchor_title(anchor))
        if not title:
            title = _clean_book_title(_norm(anchor.get("title"))) or "未命名"
        intro_tag = card.select_one(".list-book-intro")
        intro = _plain_text(intro_tag) if intro_tag is not None else ""
        intro = re.sub(r"\s*(?:>>|»)+\s*$", "", intro).strip()
        if len(intro) > 200:
            intro = intro[:199] + "…"
        seen.add(book_id)
        books.append(
            BookLink(title=title, url=strip_fragment(target), intro=intro)
        )
        if len(books) >= limit:
            break
    return books


def _parse_ixdzs_pagination(
    soup: BeautifulSoup, url: str
) -> tuple[int, int, bool]:
    """读取爱下电子书搜索页的翻页信息，返回 (当前页, 总页数, 是否有下一页)。"""
    from urllib.parse import parse_qs

    query_page = 1
    try:
        raw = (parse_qs(urlsplit(url).query).get("page") or ["1"])[0]
        query_page = max(1, int(raw))
    except (TypeError, ValueError):
        query_page = 1

    current = 1
    numbers: list[int] = []
    next_href = ""
    for anchor in soup.select(".pagei a[href]"):
        classes = " ".join(anchor.get("class") or [])
        text = _norm(anchor.get_text(" ", strip=True))
        if text.isdigit():
            numbers.append(int(text))
            if "current" in classes.split():
                current = int(text)
        title = _norm(anchor.get("title"))
        if "下一页" in title or text in ("下一页", "»", "›", ">"):
            next_href = str(anchor.get("href") or "")
    if not numbers and current == 1 and query_page > 1:
        current = query_page
    elif current == 1 and query_page > 1 and query_page not in numbers:
        current = query_page
    total_pages = max(numbers) if numbers else current
    has_next = current < total_pages or bool(next_href)
    return current, max(total_pages, current), has_next


def parse_ixdzs_search_page(
    html: str, url: str, *, limit: int = 200
) -> IxdzsSearchPage:
    """解析爱下电子书搜索结果页（/bsearch?q=...&page=N）。"""
    soup = _make_soup(html)
    books: list[BookLink] = []
    seen: set[str] = set()
    for card in soup.select("li.burl"):
        anchor = card.select_one("h3.bname a[href]") or card.select_one(
            ".bname a[href]"
        )
        if anchor is None:
            continue
        target = clean_href(url, str(anchor.get("href")))
        if not target or site_key(target) != "ixdzs":
            continue
        book_id = ixdzs_book_id(target)
        if not book_id or book_id in seen:
            continue
        title = _norm(anchor.get("title")) or _norm(_anchor_title(anchor))
        if not title:
            continue
        intro_tag = card.select_one(".l-p2")
        intro = _plain_text(intro_tag) if intro_tag is not None else ""
        if len(intro) > 300:
            intro = intro[:299] + "…"
        author = _plain_text(card.select_one(".bauthor"))
        word_count = _plain_text(card.select_one(".size"))
        status = _plain_text(card.select_one(".end")) or _plain_text(
            card.select_one(".lz")
        )
        seen.add(book_id)
        books.append(
            BookLink(
                title=title,
                url=strip_fragment(target),
                intro=intro,
                author=_clean_author(author) or author,
                word_count=word_count,
                status=status,
            )
        )
        if len(books) >= limit:
            break
    page, total_pages, has_next = _parse_ixdzs_pagination(soup, url)
    return IxdzsSearchPage(
        books=books,
        page=page,
        total_pages=total_pages,
        has_next=has_next,
    )


def parse_ixdzs_search_results(
    html: str, url: str, *, limit: int = 200
) -> list[BookLink]:
    return parse_ixdzs_search_page(html, url, limit=limit).books


def parse_ixdzs_book_page(html: str, url: str) -> IxdzsBookPage:
    """解析爱下电子书作品页，找出标题、作者、简介和 TXT 下载按钮。"""
    soup = _make_soup(html)
    title = extract_book_title(soup)
    author = extract_author(soup)
    intro_tag = soup.select_one("#intro") or soup.select_one(".pintro")
    intro = _plain_text(intro_tag) if intro_tag is not None else ""
    if len(intro) > 1000:
        intro = intro[:999] + "…"
    status = (
        _plain_text(soup.select_one(".novel .end"))
        or _plain_text(soup.select_one(".novel .lz"))
        or _plain_text(soup.select_one(".end"))
        or _plain_text(soup.select_one(".lz"))
    )
    word_count = (
        _plain_text(soup.select_one(".novel .nsize"))
        or _plain_text(soup.select_one(".nsize"))
    )
    download_url = ""
    candidates: list[tuple[int, str]] = []
    for anchor in soup.find_all("a", href=True):
        text = _norm(anchor.get_text(" ", strip=True)).lower()
        href = str(anchor.get("href") or "")
        if not href.lower().split("?")[0].endswith(".zip") and "下载" not in text:
            continue
        target = clean_href(url, href)
        if not target:
            continue
        score = 0
        if href.lower().split("?")[0].endswith(".zip"):
            score += 2
        if "txt" in text or "txt" in href.lower():
            score += 1
        if "下载" in text:
            score += 1
        candidates.append((score, target))
    if candidates:
        candidates.sort(key=lambda item: item[0], reverse=True)
        download_url = candidates[0][1]
    return IxdzsBookPage(
        title=title,
        author=author,
        intro=intro,
        status=status,
        word_count=word_count,
        download_url=download_url,
    )


_IXDZS_START_RE = re.compile(r"^\s*-{2,}\s*章节内容开始\s*-{2,}\s*$")
_IXDZS_POLLUTION_RE = re.compile(r"^内容还在处理中\s*[,，]?\s*请稍后重\s*")
_IXDZS_VOLUME_RE = re.compile(
    r"^第[0-9０-９零〇一二三四五六七八九十百千万两]+[卷部篇]"
)
_IXDZS_VOLUME_CHAPTER_RE = re.compile(
    r"^(?P<volume>第\s*[0-9０-９零〇一二三四五六七八九十百千万两]+\s*[卷部篇]"
    r"[^\n]*?)"
    r"(?P<chapter>(?:第\s*)?"
    r"[0-9０-９零〇一二三四五六七八九十百千万两]+\s*[章节回].*)$"
)
_IXDZS_CHAPTER_RE = re.compile(
    r"^第[0-9０-９零〇一二三四五六七八九十百千万两]+[章节回]"
)
_IXDZS_SPECIAL_TITLE_RE = re.compile(
    r"(?:楔子|序章|序言|引子|尾声|后记|番外|终章|终篇|附录|后传|外传|前传|最末篇)"
)
_IXDZS_TITLE_END_PUNCTUATION = "。！？!?…，,；;：:、"
_IXDZS_INLINE_HEADING_RE = re.compile(
    r"(?P<title>第(?P<num>[0-9０-９零〇一二三四五六七八九十百千万两]+)[章节回]\s*[^\n]{1,30})$"
)
_IXDZS_NUMBER_RE = re.compile(
    r"^第([0-9０-９零〇一二三四五六七八九十百千万两]+)[章节回]"
)
_IXDZS_CN_DIGITS = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
_IXDZS_CN_UNITS = {"十": 10, "百": 100, "千": 1000, "万": 10000}
_IXDZS_ASCII_DIGITS = str.maketrans(
    "０１２３４５６７８９", "0123456789"
)


def _ixdzs_number_value(raw: str) -> int | None:
    value = raw.translate(_IXDZS_ASCII_DIGITS).strip()
    if not value:
        return None
    if value.isdigit():
        return int(value)
    total = 0
    current = 0
    for char in value:
        if char in _IXDZS_CN_DIGITS:
            current = _IXDZS_CN_DIGITS[char]
        elif char in _IXDZS_CN_UNITS:
            unit = _IXDZS_CN_UNITS[char]
            total += (current or 1) * unit
            current = 0
        else:
            return None
    return total + current


def _ixdzs_chapter_number(title: str) -> int | None:
    match = _IXDZS_NUMBER_RE.match(title)
    if not match:
        return None
    return _ixdzs_number_value(match.group(1))


def _ixdzs_split_inline_heading(
    line: str, expected_number: int
) -> tuple[str, str, int] | None:
    """部分 TXT 的章节标题没有换行，直接粘在上一段末尾；按序号识别并切开。"""
    match = _IXDZS_INLINE_HEADING_RE.search(line)
    if not match:
        return None
    if match.group("title")[-1] in _IXDZS_TITLE_END_PUNCTUATION:
        return None
    number = _ixdzs_number_value(match.group("num"))
    if number is None or number != expected_number:
        return None
    before = line[: match.start()].strip()
    return before, match.group("title").strip(), number


def _strip_ixdzs_pollution(text: str) -> str:
    match = _IXDZS_POLLUTION_RE.match(text)
    return text[match.end() :].strip() if match else text


def _ixdzs_looks_like_heading_candidate(text: str) -> bool:
    """判断一行（可能带缩进）像不像章节/卷标题，用于「卷下一行必是章」的判断。"""
    stripped = text.strip()
    if not stripped or stripped[-1] in _IXDZS_TITLE_END_PUNCTUATION:
        return False
    if _IXDZS_VOLUME_RE.match(stripped):
        return True
    if _IXDZS_CHAPTER_RE.match(stripped):
        return len(stripped) <= 60
    return len(stripped) <= 40 and bool(_IXDZS_SPECIAL_TITLE_RE.search(stripped))


def _ixdzs_is_indented_chapter_heading(
    stripped: str, current_title: str, last_number: int | None
) -> bool:
    """带缩进的章节标题：必须是短标题、不带句末标点，且不是重复标题。"""
    if not _IXDZS_CHAPTER_RE.match(stripped):
        return False
    if len(stripped) > 60 or stripped[-1] in _IXDZS_TITLE_END_PUNCTUATION:
        return False
    if stripped == current_title:
        return False
    number = _ixdzs_chapter_number(stripped)
    if number is not None and last_number is not None and number == last_number:
        return False
    return True


def _is_ixdzs_end_line(line: str) -> bool:
    text = line.strip()
    if not text:
        return False
    if re.fullmatch(r"[=＝|｜\-\s]*已完结[=＝|｜\-\s]*", text):
        return True
    if text.startswith("更多电子书请访问"):
        return True
    if re.fullmatch(
        r"[『【\[]?\s*(?:还在)?(?:连载中|已完结|完结)\s*[.。…~～]*\s*[』】\]]?",
        text,
    ):
        return True
    return False


def parse_ixdzs_txt(text: str) -> list[TextChapter]:
    """把爱下电子书下载的 TXT 拆成「卷 / 章」条目。

    - 前 20 行里找「章节内容开始」分隔线；
    - 顶头的「第X卷 / 第X部 / 第X篇」是卷标题，卷下面紧跟的一行必然是章；
    - 章标题可能顶头，也可能带缩进（例如屏蔽词被移除之后）；
    - 其余带缩进的行是正文；
    - 遇到顶头的「=已完结=」就停止。
    """
    normalized = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    start_index: int | None = None
    for index, line in enumerate(lines[:20]):
        if _IXDZS_START_RE.match(line):
            start_index = index
            break
    if start_index is None:
        for index, line in enumerate(lines):
            if _IXDZS_START_RE.match(line):
                start_index = index
                break
    if start_index is None:
        raise ParseError("TXT 中没有找到「章节内容开始」标记，无法拆分章节。")

    chapters: list[TextChapter] = []
    title = ""
    paragraphs: list[str] = []
    last_number: int | None = None
    expect_chapter = False
    pending_chapter_title = ""

    def flush() -> None:
        nonlocal paragraphs
        if title:
            body = "\n\n".join(paragraphs).strip()
            chapters.append(
                TextChapter(index=len(chapters) + 1, title=title, content=body)
            )
        paragraphs = []

    def add_volume(name: str) -> None:
        nonlocal title, paragraphs, last_number, expect_chapter
        nonlocal pending_chapter_title
        flush()
        title = ""
        paragraphs = []
        chapters.append(
            TextChapter(index=len(chapters) + 1, title=name, content="", kind="volume")
        )
        last_number = None
        expect_chapter = True
        pending_chapter_title = ""

    items: list[tuple[str, str, bool]] = []
    for raw in lines[start_index + 1 :]:
        line = raw.rstrip()
        if not line.strip():
            continue
        items.append((line, line.strip(), not line[:1].isspace()))

    for position, (line, stripped, is_top) in enumerate(items):
        if _is_ixdzs_end_line(stripped):
            break
        next_item = items[position + 1] if position + 1 < len(items) else None
        next_stripped = next_item[1] if next_item else ""

        if expect_chapter:
            # 卷下面一行，必然是章（即使标题不是「第X章」这种标准格式）。
            flush()
            if pending_chapter_title:
                # 有些站点的 TXT 把「第X卷 卷名」和「第Y章 章名」写在同一
                # 行。拆出的章标题已经预置好，卷下面这一行是这一章的第一段
                # 正文，不能再拿去当章标题。
                title = pending_chapter_title
                paragraphs = [stripped]
                pending_chapter_title = ""
            else:
                title = _strip_ixdzs_pollution(stripped)
                paragraphs = []
            last_number = _ixdzs_chapter_number(title)
            expect_chapter = False
            continue

        if is_top:
            if _IXDZS_VOLUME_RE.match(stripped):
                combined = _IXDZS_VOLUME_CHAPTER_RE.match(stripped)
                if combined is not None:
                    # 「第九卷灵界百族第一千六百五十三章尸体与真血」这种
                    # 卷名前缀 + 章标题挤在一行的标题，不是卷标题；拆成
                    # 卷条目和真正的章标题，后面的第一段正文才不会变成
                    # 下一章的标题。
                    add_volume(combined.group("volume").strip())
                    pending_chapter_title = combined.group("chapter").strip()
                else:
                    add_volume(stripped)
                continue
            if _IXDZS_CHAPTER_RE.match(stripped):
                flush()
                title = stripped
                paragraphs = []
                last_number = _ixdzs_chapter_number(title)
                continue
            next_heading = _strip_ixdzs_pollution(next_stripped)
            if (
                next_item is not None
                and _ixdzs_looks_like_heading_candidate(next_heading)
            ):
                # 上一行不像标准章节，但下一行很像章标题 → 这一行是卷。
                add_volume(stripped)
                continue
            flush()
            title = stripped
            paragraphs = []
            last_number = _ixdzs_chapter_number(title)
            continue

        if not is_top:
            polluted = _IXDZS_POLLUTION_RE.match(stripped)
            cleaned = _strip_ixdzs_pollution(stripped)
            if polluted and _ixdzs_looks_like_heading_candidate(cleaned):
                flush()
                title = cleaned
                paragraphs = []
                last_number = _ixdzs_chapter_number(title)
                continue
            if _ixdzs_is_indented_chapter_heading(
                stripped, title, last_number
            ):
                flush()
                title = stripped
                paragraphs = []
                last_number = _ixdzs_chapter_number(title)
                continue
            if title and stripped == title:
                # 有些书的章标题会在正文第一行重复一遍，跳过重复行。
                continue
            if not title:
                continue
            if (
                next_item is not None
                and next_item[2] is False
                and not _ixdzs_looks_like_heading_candidate(
                    _strip_ixdzs_pollution(next_stripped)
                )
            ):
                inline = _ixdzs_split_inline_heading(
                    stripped, (last_number or 0) + 1
                )
                if inline is not None:
                    before, new_title, number = inline
                    if before:
                        paragraphs.append(before)
                    flush()
                    title = new_title
                    last_number = number
                    continue
            paragraphs.append(stripped)
    flush()

    if not chapters:
        raise ParseError("TXT 中没有解析出任何章节。")
    for index, chapter in enumerate(chapters, start=1):
        chapter.index = index
    return chapters


# ------------------------------------------------------------------ 本地 TXT 上传
# 用户自己上传的 TXT 格式五花八门：这里只做宽松的「第X章 / 第X卷 / 序章」识别，
# 找不到章节标题时再按段落分块，保证整本文字都能进入书库。
_LOCAL_CHAPTER_RE = re.compile(
    r"^第\s*[0-9０-９零〇一二三四五六七八九十百千万萬两兩]+\s*[章回节節话話]"
)
_LOCAL_VOLUME_RE = re.compile(
    r"^(?:第\s*[0-9０-９零〇一二三四五六七八九十百千万萬两兩]+\s*[卷部篇集]"
    r"|卷\s*[0-9０-９零〇一二三四五六七八九十百千万萬两兩]+)"
)
_LOCAL_SPECIAL_TITLE_RE = re.compile(
    r"^(?:序章|序言|序幕|楔子|引子|前言|序|后记|後記|尾声|尾聲|终章|終章"
    r"|番外(?:篇|章)?(?:[0-9０-９一二三四五六七八九十]+)?"
    r"|外传|外傳|前传|前傳|附录|附錄|作品相关|作品相關)"
    r"(?:[\s:：、.\-—–·].*)?$"
)
_LOCAL_ENGLISH_CHAPTER_RE = re.compile(
    r"^chapter\s+(?:\d+|[ivxlcdm]+)\b", re.IGNORECASE
)
_LOCAL_TITLE_END_PUNCTUATION = "。！？!?…，,；;：:、"
_LOCAL_HEADING_MAX_LENGTH = 60
_LOCAL_SPECIAL_TITLE_MAX_LENGTH = 24
_LOCAL_FALLBACK_CHUNK_SIZE = 4000


def _local_heading_kind(stripped: str) -> str | None:
    """判断一行是不是章节 / 卷标题：返回 "chapter"、"volume" 或 None。"""
    if not stripped or len(stripped) > _LOCAL_HEADING_MAX_LENGTH:
        return None
    if stripped[-1] in _LOCAL_TITLE_END_PUNCTUATION:
        return None
    if _LOCAL_VOLUME_RE.match(stripped):
        return "volume"
    if _LOCAL_CHAPTER_RE.match(stripped):
        return "chapter"
    if (
        len(stripped) <= _LOCAL_SPECIAL_TITLE_MAX_LENGTH
        and _LOCAL_SPECIAL_TITLE_RE.match(stripped)
    ):
        return "chapter"
    if _LOCAL_ENGLISH_CHAPTER_RE.match(stripped):
        return "chapter"
    return None


def _local_chunk_paragraphs(
    paragraphs: list[str], target_size: int = _LOCAL_FALLBACK_CHUNK_SIZE
) -> list[list[str]]:
    """没有章节标题时按段落分块，尽量在段落边界处切开。"""
    chunks: list[list[str]] = []
    current: list[str] = []
    current_size = 0
    for paragraph in paragraphs:
        size = len(re.sub(r"\s", "", paragraph))
        if current and current_size + size > target_size:
            chunks.append(current)
            current = []
            current_size = 0
        current.append(paragraph)
        current_size += size
    if current:
        chunks.append(current)
    return chunks


def parse_uploaded_txt(text: str) -> list[TextChapter]:
    """把用户上传的整本 TXT 拆成章节。

    - 带「章节内容开始」标记的爱下电子书 TXT 直接复用 ``parse_ixdzs_txt``；
    - 其余 TXT 按「第X章 / 第X回 / 第X节 / Chapter N / 序章 / 番外」拆章，
      「第X卷 / 第X部 / 第X篇」作为卷标题；
    - 章节标题前面的文字（书名页、内容简介等）保留为「前言」章节；
    - 完全识别不到章节标题时，按段落切成若干「第N部分」，保证正文不会丢。
    """
    normalized = (
        (text or "")
        .replace("\ufeff", "")
        .replace("\r\n", "\n")
        .replace("\r", "\n")
        .replace("\x00", "")
    )
    if not normalized.strip():
        raise ParseError("TXT 文件中没有可用的正文内容。")

    if any(_IXDZS_START_RE.match(line) for line in normalized.split("\n")):
        try:
            return parse_ixdzs_txt(normalized)
        except ParseError:
            # 标记存在但内容结构不符合爱下电子书的格式，退回到通用拆章。
            pass

    entries: list[dict[str, Any]] = []
    preamble: list[str] = []
    current: dict[str, Any] | None = None
    has_chapter = False

    def flush_current() -> None:
        nonlocal current
        if current is None:
            return
        entries.append(
            {
                "title": current["title"],
                "kind": "chapter",
                "content": "\n\n".join(current["paragraphs"]).strip(),
            }
        )
        current = None

    for raw in normalized.split("\n"):
        stripped = raw.strip()
        if not stripped:
            continue
        kind = _local_heading_kind(stripped)
        if kind == "volume":
            flush_current()
            entries.append({"title": stripped, "kind": "volume", "content": ""})
            continue
        if kind == "chapter":
            flush_current()
            current = {"title": stripped, "paragraphs": []}
            has_chapter = True
            continue
        if current is None:
            preamble.append(stripped)
        else:
            current["paragraphs"].append(stripped)
    flush_current()

    if not has_chapter:
        chunks = _local_chunk_paragraphs(preamble)
        if not chunks:
            raise ParseError("TXT 文件中没有可用的正文内容。")
        if len(chunks) == 1:
            return [TextChapter(index=1, title="正文", content="\n\n".join(chunks[0]))]
        return [
            TextChapter(
                index=index,
                title=f"第{index}部分",
                content="\n\n".join(chunk),
            )
            for index, chunk in enumerate(chunks, start=1)
        ]

    if preamble:
        entries.insert(
            0,
            {"title": "前言", "kind": "chapter", "content": "\n\n".join(preamble)},
        )
    return [
        TextChapter(
            index=index,
            title=entry["title"],
            content=entry["content"],
            kind=entry["kind"],
        )
        for index, entry in enumerate(entries, start=1)
    ]


def parse_search_results(html: str, url: str, *, limit: int = 200) -> list[BookLink]:
    if site_key(url) == "hjwzw":
        return parse_hjwzw_search_results(html, url, limit=limit)
    if site_key(url) == "ixdzs":
        return parse_ixdzs_search_results(html, url, limit=limit)
    return parse_book_list(html, url, limit=limit)


def parse_book_directory(html: str, url: str, *, source_url: str | None = None) -> BookDirectory:
    soup = _make_soup(html)
    title = extract_book_title(soup)
    author = extract_author(soup)
    intro = ""
    published_at = ""
    if site_key(url) == "kanunu":
        metadata = _extract_kanunu_metadata(soup)
        title = metadata["title"] or title
        author = metadata["author"] or author
        intro = metadata["intro"]
        published_at = metadata["published_at"]
    chapters = _extract_chapters(soup, url)
    return BookDirectory(
        title=title,
        author=author,
        directory_url=strip_fragment(url),
        chapters=chapters,
        source_url=source_url or strip_fragment(url),
        serial_status=extract_serial_status(html),
        intro=intro,
        published_at=published_at,
    )


def _clean_chapter_title(raw: str, book_title: str = "") -> str:
    text = _strip_site_suffix(raw)
    text = text.strip("《》[]【】 ")
    if book_title:
        book_key = _label_key(book_title)
        if book_key and _label_key(text).startswith(book_key):
            rest = text[len(_norm(book_title)):]
            if not rest or rest[0] in " \t_-—–:：·|｜":
                text = rest.lstrip(" \t_-—–:：·|｜")
        # 黄金屋中文网的 og:title 形如「章节名 书名」，去掉末尾重复的书名。
        if book_key and _label_key(text).endswith(book_key):
            prefix = text[: -len(_norm(book_title))].rstrip(" \t_-—–:：·|｜")
            if prefix:
                text = prefix
    text = _norm(text)
    # 页面标题经常带有模板中的「正文」/「VIP章节」等栏目名。
    while True:
        key = _label_key(text)
        removed = False
        for prefix in ("vip章节", "公众章节", "免费章节", "正文", "章节目录", "章节"):
            if key.startswith(prefix):
                rest = text[len(prefix):]
                if not rest:
                    return ""
                if rest[0] in " \t:：·-—–|｜":
                    text = rest.lstrip(" \t:：·-—–|｜")
                    removed = True
                    break
                if prefix == "正文" and not removed:
                    # 少数页面把「正文」直接拼在章节名前面。
                    text = rest
                    removed = True
                    break
        if not removed:
            break
    text = _norm(text)
    if not text or _is_generic_heading(text):
        return ""
    if book_title and _label_key(text) == _label_key(book_title):
        return ""
    return text


def _chapter_title_from_tag(soup: BeautifulSoup, book_title: str) -> str:
    candidates: list[str] = []
    for selector in (
        'meta[property="og:novel:chapter_name"]',
        'meta[name="chapter_name"]',
        'meta[property="og:title"]',
    ):
        tag = soup.select_one(selector)
        if tag and tag.get("content"):
            candidates.append(str(tag.get("content")))
    for selector in _TITLE_SELECTORS:
        for tag in soup.select(selector)[:3]:
            candidates.append(tag.get_text("", strip=True))
    if soup.title:
        candidates.append(soup.title.get_text("", strip=True))

    for raw in candidates:
        if not raw:
            continue
        title = _clean_chapter_title(raw, book_title)
        if title:
            return title
    return ""


def _collect_text(node: Any, parts: list[str]) -> None:
    if isinstance(node, NavigableString):
        if isinstance(node, (Comment, Declaration, Doctype, ProcessingInstruction)):
            return
        parts.append(str(node))
        return
    if not isinstance(node, Tag):
        return
    name = (node.name or "").lower()
    if name in _SKIP_TEXT_TAGS:
        return
    style = str(node.get("style") or "").replace(" ", "").lower()
    if "display:none" in style or "visibility:hidden" in style:
        return
    if name == "br":
        parts.append("\n")
        return
    is_block = name in _BLOCK_TEXT_TAGS
    if is_block:
        parts.append("\n")
    for child in node.children:
        _collect_text(child, parts)
    if is_block:
        parts.append("\n")


def _element_text(tag: Tag) -> str:
    parts: list[str] = []
    _collect_text(tag, parts)
    return "".join(parts)


def _is_content_noise(line: str) -> bool:
    key = _label_key(line).strip()
    if not key:
        return True
    if key in _NOISE_EXACT:
        return True
    if len(key) > 100:
        return False
    for token in _NOISE_CONTAINS:
        if token in key:
            return True
    compact_nav = re.sub(r"[\s|｜·•\-—]+", "", key)
    if re.fullmatch(
        r"(?:上一章|下一章|上一页|下一页|目录|回目录|返回目录|返回书目|"
        r"加入书签|推荐本书|章节报错|点此举报|上一节|下一节|返回书页){2,}",
        compact_nav,
    ):
        return True
    if re.fullmatch(r"(?:https?://|www\.)\S+", key, flags=re.IGNORECASE):
        return True
    # 黄金屋中文网部分章节开头会带「第X卷……第Y章」的分卷标题。
    if len(key) <= 40 and re.match(
        r"第[0-9零一二三四五六七八九十百千万两]+卷.*"
        r"第[0-9零一二三四五六七八九十百千万两]+[章节節节回]",
        key,
    ):
        return True
    return False


def _clean_content_text(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\xa0", " ")
    text = re.sub(r"[\u200b\u200c\u200d\ufeff]", "", text)
    lines: list[str] = []
    for raw in text.split("\n"):
        line = re.sub(r"[ \t\f\v]+", " ", raw).strip()
        # 云台书屋部分页面在正文开头夹带 part1 / part2 之类的模板残留。
        line = re.sub(r"^(?:part\d+)+", "", line, flags=re.IGNORECASE).strip()
        if not line:
            continue
        if _is_content_noise(line):
            continue
        lines.append(line)
    return "\n\n".join(lines).strip()


def _extract_content(soup: BeautifulSoup, url: str = "") -> str:
    if site_key(url) == "hjwzw":
        best_hjwzw = ""
        for selector in _HJWZW_CONTENT_SELECTORS:
            for tag in soup.select(selector)[:5]:
                text = _clean_content_text(_element_text(tag))
                if text and len(text) > len(best_hjwzw):
                    best_hjwzw = text
            if best_hjwzw:
                return best_hjwzw
    if site_key(url) == "kanunu":
        for selector in _KANUNU_CONTENT_SELECTORS:
            for tag in soup.select(selector)[:3]:
                cleaned = BeautifulSoup(str(tag), "html.parser")
                for noise in cleaned.select(
                    "script, style, iframe, ins, .adsbygoogle, "
                    ".adsbygoogle-noablate, .google-auto-placed, "
                    ".adstrip, .ad-insert"
                ):
                    noise.decompose()
                text = _clean_content_text(_element_text(cleaned))
                if text:
                    return text
    for selector in _CONTENT_SELECTORS:
        tags = soup.select(selector)
        best = ""
        for tag in tags[:5]:
            text = _clean_content_text(_element_text(tag))
            if not text:
                continue
            if not best or len(text) > len(best):
                best = text
        if best:
            return best

    # 没有命中常见选择器时，寻找文本最多、链接密度最低的块级容器。
    candidates: list[tuple[int, Tag]] = []
    for tag in soup.find_all(["div", "section", "article", "td", "main"]):
        ident = f"{tag.get('id', '')} {tag.get('class', '')}".lower()
        if any(token in ident for token in ("nav", "menu", "footer", "header", "comment", "recommend", "related", "sidebar")):
            continue
        text = _clean_content_text(_element_text(tag))
        if len(text) < 30:
            continue
        link_chars = sum(len(_plain_text(a)) for a in tag.find_all("a"))
        raw_len = max(1, len(_norm(tag.get_text(" ", strip=True))))
        link_ratio = link_chars / raw_len
        if link_ratio > 0.35:
            continue
        score = int(len(text) * (1 - link_ratio))
        candidates.append((score, tag))
    if not candidates:
        return ""
    candidates.sort(key=lambda item: item[0], reverse=True)
    return _clean_content_text(_element_text(candidates[0][1]))


def _extract_kanunu_chapter_title(
    soup: BeautifulSoup, book_title: str, fallback_title: str = ""
) -> str:
    """从努努书坊正文页提取章节名。

    新版页面 h1 形如「书名 第X部 卷名 章节名 作者: xxx」，目录里已经
    有干净的章节名时，优先采用目录标题，避免把卷名和作者拼进章节标题。
    """
    candidates: list[str] = []
    for selector in (
        ".book-content h1",
        ".book-content h2",
        "h1",
        "h2",
        ".title",
    ):
        for tag in soup.select(selector)[:3]:
            text = _plain_text(tag)
            text = re.sub(
                r"\s*(?:作\s*者|author)\s*[:：].*$",
                "",
                text,
                flags=re.IGNORECASE,
            ).strip()
            if text:
                candidates.append(text)
    crumb = soup.select_one("div.crumb, .crumb")
    if crumb is not None:
        parts = [
            part.strip()
            for part in re.split(r"[>》»]+", _plain_text(crumb))
            if part.strip()
        ]
        for part in reversed(parts):
            if _is_nav_title(part):
                continue
            candidates.append(part)
            break
    if soup.title:
        raw_title = soup.title.get_text("", strip=True)
        raw_title = re.split(r"\s+by\s+", raw_title, maxsplit=1)[0].strip()
        # 「第一天_西游日记_今何在 小说在线阅读」这类标题，章节名在最前面。
        candidates.append(re.split(r"[_|｜]", raw_title, maxsplit=1)[0].strip())
    # 目录里有一字章节名（例如「病」「序」），通用清洗会把单字当成占位标题
    # 丢掉；这里保留目录提供的原始标题，再用它从「卷名 + 章节名」里截取。
    fallback = _clean_chapter_title(fallback_title, book_title) or _norm(
        fallback_title
    )
    fallback_key = _compact_label_key(fallback)
    for raw in candidates:
        title = _clean_chapter_title(raw, book_title)
        if title:
            if fallback and _compact_label_key(title).endswith(fallback_key):
                return fallback
            return title
    if fallback:
        return fallback
    return ""


def _is_next_label(text: str) -> bool:
    key = _label_key(text)
    compact = re.sub(r"[\s>＞»→➔➜➤›》〉\)）\]】]+", "", key)
    return compact.lower() in _NEXT_LABELS


def _has_next_navigation(soup: BeautifulSoup) -> bool:
    """章节页出现「下一頁/下一章」导航时，才认为页面已经完整返回。"""
    for anchor in soup.find_all("a", href=True):
        if _is_next_label(_anchor_title(anchor)):
            return True
    return bool(soup.select_one('link[rel="next"], a[rel="next"]'))


def _extract_next_url(soup: BeautifulSoup, url: str) -> str | None:
    if site_key(url) == "kanunu":
        for selector in (
            "div.book-nav div.next a[href]",
            ".book-nav .next a[href]",
            ".book-nav a[rel='next'][href]",
        ):
            for anchor in soup.select(selector)[:3]:
                target = clean_href(url, str(anchor.get("href")))
                if (
                    target
                    and _same_site(url, target)
                    and is_chapter_like_url(target)
                    and _same_book(url, target)
                    and strip_fragment(target) != strip_fragment(url)
                ):
                    return target
    for anchor in soup.find_all("a", href=True):
        if not _is_next_label(_anchor_title(anchor)):
            continue
        target = clean_href(url, str(anchor.get("href")))
        if not target or not _same_site(url, target):
            continue
        if strip_fragment(target) == strip_fragment(url):
            continue
        if not is_chapter_like_url(target):
            continue
        if not _same_book(url, target):
            continue
        return target
    for link in soup.select('link[rel="next"], a[rel="next"]'):
        href = link.get("href")
        target = clean_href(url, str(href)) if href else None
        if target and _same_site(url, target) and is_chapter_like_url(target):
            return target
    return None


def _same_book(first_url: str, second_url: str) -> bool:
    if site_key(first_url) == "hjwzw" or site_key(second_url) == "hjwzw":
        first_id = hjwzw_book_id(first_url)
        return bool(first_id) and first_id == hjwzw_book_id(second_url)
    if site_key(first_url) == "kanunu" or site_key(second_url) == "kanunu":
        if site_key(first_url) != site_key(second_url):
            return False
        first_key = kanunu_book_key(first_url)
        return bool(first_key) and first_key == kanunu_book_key(second_url)
    first_scope = book_scope(first_url)
    return bool(first_scope) and first_scope == book_scope(second_url)


def parse_chapter(
    html: str,
    url: str,
    *,
    book_title: str = "",
    fallback_title: str = "",
) -> ChapterPage:
    soup = _make_soup(html)
    is_hjwzw = site_key(url) == "hjwzw"
    is_kanunu = site_key(url) == "kanunu"
    # 黄金屋中文网、努努书坊是服务端渲染页面，末章没有「下一章」链接，
    # 因此不要求出现下一章导航。
    if not (is_hjwzw or is_kanunu) and not _has_next_navigation(soup):
        raise ChapterNotReadyError(
            "章节页面尚未加载完成：没有检测到「下一頁」/「下一章」导航。"
        )
    title = (
        _extract_kanunu_chapter_title(soup, book_title, fallback_title)
        if is_kanunu
        else _chapter_title_from_tag(soup, book_title)
    )
    if not title:
        title = _clean_chapter_title(fallback_title, book_title) or _norm(fallback_title) or "未命名章节"
    content = _extract_content(soup, url)
    if not content:
        raise ParseError(
            "章节页面没有正文内容"
            + ("" if is_hjwzw or is_kanunu else "（已检测到「下一頁」导航）")
            + "，已跳过。"
        )

    # 有些站点会在正文第一行重复章节标题（或「书名 章节名」），去掉这些行。
    lines = content.split("\n\n")
    title_key = _label_key(title)
    book_key = _label_key(book_title)
    duplicate_heads = {title_key}
    if book_key:
        duplicate_heads.add(f"{book_key} {title_key}")
        duplicate_heads.add(f"{title_key} {book_key}")
    while lines and _label_key(lines[0]) in duplicate_heads:
        lines.pop(0)
    compact_heads = {_compact_label_key(item) for item in duplicate_heads}
    while lines and _compact_label_key(lines[0]) in compact_heads:
        lines.pop(0)
    content = "\n\n".join(lines).strip()
    if not content:
        raise ParseError("章节正文为空。")
    next_url = _extract_next_url(soup, url)
    return ChapterPage(title=title, content=content, next_url=next_url)


def _reading_link_score(text: str, target: str) -> int:
    key = _label_key(text).strip()
    score = _READ_LINK_SCORES.get(key, 0)
    if not score:
        for label, value in _READ_LINK_SCORES.items():
            if label in key and len(key) <= len(label) + 6:
                score = max(score, value)
    if any(token in key for token in ("下载", "手机", "客户端", "加入书签", "推荐")):
        return 0
    if book_scope(target) and is_directory_page_url(target):
        score += 18
    if target.endswith("index.html") or target.endswith("/"):
        score += 5
    return score


def find_reading_link(soup: BeautifulSoup, url: str) -> str | None:
    best: tuple[int, str] | None = None
    for anchor in soup.find_all("a", href=True):
        text = _anchor_title(anchor)
        if not text:
            continue
        target = clean_href(url, str(anchor.get("href")))
        if not target or target == strip_fragment(url):
            continue
        if not _same_site(url, target):
            continue
        if is_chapter_like_url(target):
            continue
        score = _reading_link_score(text, target)
        if score <= 0:
            continue
        if best is None or score > best[0]:
            best = (score, target)
    return best[1] if best else None


def _resolve_kanunu_directory(fetcher: Any, url: str) -> BookDirectory:
    original_url = strip_fragment(url)
    if not kanunu_book_key(original_url):
        raise ParseError(
            "没有找到这本书的章节目录。请确认链接指向努努书坊的作品页、目录页或正文页。"
        )
    directory_url = kanunu_directory_url(original_url)
    result = fetcher.get(directory_url, referer=original_url)
    final_url = strip_fragment(result.url)
    if site_key(final_url) != "kanunu":
        raise ParseError("章节目录跳转到了不支持的站点，无法继续解析。")
    directory = parse_book_directory(result.text, final_url, source_url=original_url)
    if not directory.chapters:
        raise ParseError(
            "没有找到这本书的章节目录。请确认链接指向努努书坊的作品页或目录页，并且页面包含章节列表。"
        )
    if not directory.title:
        raise ParseError("未能识别书名，请确认链接指向正确的作品页面。")
    return directory


def _resolve_hjwzw_directory(fetcher: Any, url: str) -> BookDirectory:
    original_url = strip_fragment(url)
    book_id = hjwzw_book_id(original_url)
    if not book_id:
        raise ParseError(
            "没有找到这本书的章节目录。请确认链接指向黄金屋中文网的作品页、目录页或正文页。"
        )
    directory_url = hjwzw_directory_url(original_url, book_id)
    result = fetcher.get(directory_url, referer=original_url)
    final_url = strip_fragment(result.url)
    if site_key(final_url) != "hjwzw":
        raise ParseError("章节目录跳转到了不支持的站点，无法继续解析。")
    directory = parse_book_directory(
        result.text, final_url, source_url=original_url
    )
    if not directory.chapters:
        raise ParseError(
            "没有找到这本书的章节目录。请确认链接指向黄金屋中文网的作品页或目录页，并且页面包含章节列表。"
        )
    if not directory.title:
        raise ParseError("未能识别书名，请确认链接指向正确的作品页面。")
    # 黄金屋中文网的页面没有可靠的连载状态，统一按「未知」处理。
    directory.serial_status = ""
    return directory


def _b111_detail_link(soup: BeautifulSoup, base_url: str) -> str:
    """从云台书屋目录页的「书名」面包屑里找到作品详情页链接。"""
    scope = book_scope(base_url)
    expected_id = scope.rsplit("/", 1)[-1] if scope else ""
    fallback = ""
    for anchor in soup.find_all("a", href=True):
        target = clean_href(base_url, str(anchor.get("href")))
        if not target or site_key(target) != "b111":
            continue
        detail_id = book_detail_id(target)
        if not detail_id:
            continue
        cleaned = strip_fragment(target)
        if expected_id and detail_id == expected_id:
            return cleaned
        if not fallback:
            fallback = cleaned
    return fallback


def resolve_book_directory(fetcher: Any, url: str, *, max_hops: int = 4) -> BookDirectory:
    """从目录页、作品详情页或正文页出发，解析出有序章节目录。"""
    original_url = strip_fragment(url)
    if site_key(original_url) == "kanunu":
        return _resolve_kanunu_directory(fetcher, original_url)
    if site_key(original_url) == "hjwzw":
        return _resolve_hjwzw_directory(fetcher, original_url)
    current = original_url
    referer: str | None = None
    seen: set[str] = set()
    carried_title = ""
    carried_author = ""
    carried_serial_status = ""

    for _ in range(max_hops + 1):
        if current in seen:
            break
        seen.add(current)
        result = fetcher.get(current, referer=referer)
        final_url = strip_fragment(result.url)
        referer = final_url
        soup = _make_soup(result.text)
        page_title = extract_book_title(soup)
        page_author = extract_author(soup)
        if page_title and not carried_title:
            carried_title = page_title
        if page_author and not carried_author:
            carried_author = page_author
        page_serial_status = extract_serial_status(result.text)
        if page_serial_status and not carried_serial_status:
            carried_serial_status = page_serial_status

        scope = book_scope(final_url)
        if scope:
            directory = parse_book_directory(result.text, final_url, source_url=original_url)
            if directory.chapters:
                directory.title = directory.title or carried_title
                directory.author = directory.author or carried_author
                if not directory.title:
                    raise ParseError("未能识别书名，请确认链接指向正确的作品页面。")
                if not directory.serial_status:
                    directory.serial_status = carried_serial_status
                if not directory.serial_status and site_key(final_url) == "b111":
                    # 目录页本身不显示连载状态，按左上角面包屑进入作品详情页读取。
                    detail_url = _b111_detail_link(soup, final_url)
                    if detail_url and detail_url not in seen:
                        try:
                            detail_page = fetcher.get(detail_url, referer=final_url)
                        except FetchError:
                            detail_page = None
                        if detail_page is not None:
                            directory.serial_status = extract_serial_status(
                                detail_page.text
                            )
                return directory

        next_url = find_reading_link(soup, final_url)
        if not next_url and scope and not is_directory_page_url(final_url):
            parts = urlsplit(final_url)
            guessed = f"{parts.scheme}://{parts.netloc}{scope}index.html"
            if guessed not in seen:
                next_url = guessed
        if not next_url or next_url in seen:
            break
        current = next_url

    raise ParseError(
        "没有找到这本书的章节目录。请确认链接指向目录页、作品详情页或排行榜，并且页面包含章节列表。"
    )


def parse_book_list(html: str, url: str, *, limit: int = 200) -> list[BookLink]:
    """解析排行榜/分类页里的作品详情链接（/book/9337.html）。"""
    soup = _make_soup(html)
    books: list[BookLink] = []
    seen: set[str] = set()
    for anchor in soup.find_all("a", href=True):
        target = clean_href(url, str(anchor.get("href")))
        if not target or not _same_site(url, target):
            continue
        detail_id = book_detail_id(target)
        if not detail_id or detail_id in seen:
            continue
        title = _anchor_title(anchor)
        title = _clean_book_title(title) if title else ""
        if not title or _is_nav_title(title):
            continue
        seen.add(detail_id)
        books.append(BookLink(title=title, url=strip_fragment(target)))
        if len(books) >= limit:
            break
    return books


def _categories_from_soup(soup: BeautifulSoup, url: str) -> list[BookCategory]:
    categories: list[BookCategory] = []
    seen: set[str] = set()
    for anchor in soup.find_all("a", href=True):
        target = clean_href(url, str(anchor.get("href")))
        if not target or not _same_site(url, target):
            continue
        match = re.fullmatch(r"/toplist/class_(all|\d+)\.html?", urlsplit(target).path)
        if not match or match.group(1) in seen:
            continue
        name = _anchor_title(anchor)
        if not name:
            continue
        seen.add(match.group(1))
        categories.append(
            BookCategory(id=match.group(1), name=name, url=strip_fragment(target))
        )
    return categories


def parse_categories(html: str, url: str) -> list[BookCategory]:
    """解析「分類閱讀」中的全部分类（全部文章、玄幻小說等）。"""
    soup = _make_soup(html)
    return _categories_from_soup(soup, url)


_RANK_TYPE_ORDER = (
    "allvisit",
    "allvote",
    "monthvisit",
    "monthvote",
    "weekvisit",
    "weekvote",
    "postdate",
    "lastupdate",
    "authorupdate",
    "masterupdate",
    "goodnum",
    "size",
)
_RANK_TYPE_NAMES = {
    "allvisit": "總排行榜",
    "allvote": "總推薦榜",
    "monthvisit": "月排行榜",
    "monthvote": "月推薦榜",
    "weekvisit": "周排行榜",
    "weekvote": "周推薦榜",
    "postdate": "最新入庫",
    "lastupdate": "最近更新",
    "authorupdate": "原創更新",
    "masterupdate": "轉載更新",
    "goodnum": "總收藏榜",
    "size": "字數排行",
}


def parse_rank_types(html: str, url: str) -> list[BookCategory]:
    """解析排行榜页左侧「排行榜」区块里的全部榜单。"""
    soup = _make_soup(html)
    rank_block: Tag | None = None
    for block in soup.select("div.block"):
        title = block.select_one(".blocktitle")
        if title is None:
            continue
        title_key = re.sub(r"\s+", "", _label_key(title.get_text(" ", strip=True)))
        if title_key == "排行榜":
            rank_block = block
            break

    anchors = (
        rank_block.select(".blockcontent a[href]")
        if rank_block is not None
        else soup.find_all("a", href=True)
    )
    found: dict[str, BookCategory] = {}
    for anchor in anchors:
        target = clean_href(url, str(anchor.get("href")))
        if not target or not _same_site(url, target):
            continue
        match = re.fullmatch(r"/toplist/([a-z]+)\.html?", urlsplit(target).path)
        if not match:
            continue
        rank_id = match.group(1)
        if rank_id not in _RANK_TYPE_NAMES or rank_id in found:
            continue
        label = _anchor_title(anchor) if rank_block is not None else ""
        if not label:
            label = _RANK_TYPE_NAMES[rank_id]
        found[rank_id] = BookCategory(
            id=rank_id,
            name=label,
            url=strip_fragment(target),
        )
    return [found[rank_id] for rank_id in _RANK_TYPE_ORDER if rank_id in found]


def _browse_table(soup: BeautifulSoup) -> Tag | None:
    table = soup.select_one("table.grid")
    if table is not None:
        return table
    for candidate in soup.find_all("table"):
        header_text = _label_key(candidate.get_text(" ", strip=True)[:800])
        if "文章名称" in header_text or "最新章节" in header_text:
            return candidate
    return None


def parse_browse_page(html: str, url: str) -> BrowsePage:
    """解析分类/排行榜列表页：书籍信息、分类列表以及当前页/总页数。"""
    soup = _make_soup(html)
    categories = _categories_from_soup(soup, url)
    books: list[BrowseBook] = []
    table = _browse_table(soup)
    if table is not None:
        for row in table.find_all("tr"):
            cells = row.find_all("td", recursive=False)
            if len(cells) < 6:
                continue
            title_anchor: Tag | None = None
            title_url = ""
            for anchor in cells[0].find_all("a", href=True):
                target = clean_href(url, str(anchor.get("href")))
                if target and _same_site(url, target) and is_book_detail_url(target):
                    title_anchor = anchor
                    title_url = strip_fragment(target)
                    break
            if title_anchor is None:
                continue
            title = _clean_book_title(_anchor_title(title_anchor)) or "未命名"
            latest_anchor = cells[1].find("a", href=True)
            latest_url = (
                clean_href(url, str(latest_anchor.get("href")))
                if latest_anchor is not None
                else ""
            )
            books.append(
                BrowseBook(
                    title=title,
                    url=title_url,
                    latest_chapter=_plain_text(cells[1]),
                    latest_url=strip_fragment(latest_url) if latest_url else "",
                    author=_plain_text(cells[2]),
                    word_count=_plain_text(cells[3]),
                    updated=_plain_text(cells[4]),
                    status=_plain_text(cells[5]),
                )
            )

    page_url = urlsplit(url).path
    category_match = re.search(r"/toplist/class_(all|\d+)(?:_page_\d+)?\.html?$", page_url)
    category_id = category_match.group(1) if category_match else None

    current_page = 0
    total_pages = 0
    stats = soup.select_one("#pagestats") or soup.select_one("#pagelink em")
    if stats is not None:
        stats_match = re.search(r"(\d+)\s*/\s*(\d+)", _plain_text(stats))
        if stats_match:
            current_page = int(stats_match.group(1))
            total_pages = int(stats_match.group(2))
    if current_page <= 0:
        suffix_match = re.search(r"_page_(\d+)\.html?$", page_url)
        current_page = int(suffix_match.group(1)) if suffix_match else 1
    if total_pages <= 0:
        total_pages = current_page
    total_pages = max(total_pages, current_page, 1)
    current_page = max(1, current_page)

    return BrowsePage(
        books=books,
        page=current_page,
        total_pages=total_pages,
        categories=categories,
        category_id=category_id,
    )
