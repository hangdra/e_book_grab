from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from bs4 import BeautifulSoup, Tag
from bs4.element import Comment, Declaration, Doctype, NavigableString, ProcessingInstruction

from .errors import ChapterNotReadyError, ParseError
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

_SITE_STEMS = r"(?:雲台書屋|云台书屋|云台书库|b111\.net|www\.b111\.net|b111)"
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


@dataclass
class ChapterRef:
    index: int
    title: str
    url: str


@dataclass
class BookDirectory:
    title: str
    author: str
    directory_url: str
    chapters: list[ChapterRef] = field(default_factory=list)
    source_url: str = ""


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


def parse_search_results(html: str, url: str, *, limit: int = 200) -> list[BookLink]:
    if site_key(url) == "hjwzw":
        return parse_hjwzw_search_results(html, url, limit=limit)
    return parse_book_list(html, url, limit=limit)


def parse_book_directory(html: str, url: str, *, source_url: str | None = None) -> BookDirectory:
    soup = _make_soup(html)
    title = extract_book_title(soup)
    author = extract_author(soup)
    chapters = _extract_chapters(soup, url)
    return BookDirectory(
        title=title,
        author=author,
        directory_url=strip_fragment(url),
        chapters=chapters,
        source_url=source_url or strip_fragment(url),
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
    if re.fullmatch(
        r"(?:上一章|下一章|上一页|下一页|目录|返回目录|加入书签|推荐本书|章节报错|点此举报|上一节|下一节){2,}",
        key,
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
    # 黄金屋中文网是服务端渲染页面，末章没有「下一章」链接，因此不要求出现下一章导航。
    if not is_hjwzw and not _has_next_navigation(soup):
        raise ChapterNotReadyError(
            "章节页面尚未加载完成：没有检测到「下一頁」/「下一章」导航。"
        )
    title = _chapter_title_from_tag(soup, book_title)
    if not title:
        title = _clean_chapter_title(fallback_title, book_title) or _norm(fallback_title) or "未命名章节"
    content = _extract_content(soup, url)
    if not content:
        raise ParseError(
            "章节页面没有正文内容"
            + ("" if is_hjwzw else "（已检测到「下一頁」导航）")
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
    return directory


def resolve_book_directory(fetcher: Any, url: str, *, max_hops: int = 4) -> BookDirectory:
    """从目录页、作品详情页或正文页出发，解析出有序章节目录。"""
    original_url = strip_fragment(url)
    if site_key(original_url) == "hjwzw":
        return _resolve_hjwzw_directory(fetcher, original_url)
    current = original_url
    referer: str | None = None
    seen: set[str] = set()
    carried_title = ""
    carried_author = ""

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

        scope = book_scope(final_url)
        if scope:
            directory = parse_book_directory(result.text, final_url, source_url=original_url)
            if directory.chapters:
                directory.title = directory.title or carried_title
                directory.author = directory.author or carried_author
                if not directory.title:
                    raise ParseError("未能识别书名，请确认链接指向正确的作品页面。")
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
