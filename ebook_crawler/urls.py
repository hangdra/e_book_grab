from __future__ import annotations

import re
from urllib.parse import quote, urlsplit, urlunsplit


_BOOK_SCOPE_RE = re.compile(r"^/(?:novel|book|xiaoshuo)/(\d+)/(\d+)(?=/|$)")
_BOOK_DETAIL_RE = re.compile(r"^/book/(\d+)(?:\.html?)?/?$", re.IGNORECASE)
_DIRECTORY_PAGE_RE = re.compile(
    r"^(?:index|default|list|all|mulu|catalog|directory)(?:\.(?:html?|php|aspx?))?$",
    re.IGNORECASE,
)
_B111_HOSTS = {"www.b111.net", "b111.net"}
_HJWZW_HOSTS = {"tw.hjwzw.com"}
_IXDZS_HOSTS = {"ixdzs8.com", "www.ixdzs8.com"}
_KANUNU_HOSTS = {"www.kanunu8.com", "kanunu8.com"}
_HJWZW_DETAIL_RE = re.compile(r"^/Book/(\d+)/?$", re.IGNORECASE)
_HJWZW_DIRECTORY_RE = re.compile(r"^/Book/Chapter/(\d+)/?$", re.IGNORECASE)
_HJWZW_READ_RE = re.compile(r"^/Book/Read/(\d+),(\d+)/?$", re.IGNORECASE)
_HJWZW_SEARCH_RE = re.compile(r"^/List(?:/.*)?$", re.IGNORECASE)
_IXDZS_READ_RE = re.compile(r"^/read/(\d+)(?:/p\d+\.html)?/?$", re.IGNORECASE)
_IXDZS_SEARCH_RE = re.compile(r"^/bsearch/?$", re.IGNORECASE)
_KANUNU_BOOK_RE = re.compile(
    r"^/(?P<shelf>book\d*|101)/(?P<book>[A-Za-z0-9_-]+)(?:/index\.html)?/?$",
    re.IGNORECASE,
)
_KANUNU_CHAPTER_RE = re.compile(
    r"^/(?P<shelf>book\d*|101)/(?P<book>[A-Za-z0-9_-]+)/(?P<chapter>\d+)\.html$",
    re.IGNORECASE,
)
_KANUNU_DATED_BOOK_RE = re.compile(
    r"^/(?P<shelf>files/[A-Za-z0-9_-]+|wuxia|tuili)/"
    r"(?P<yearmonth>\d{6})/(?P<book>\d+)\.html$",
    re.IGNORECASE,
)
_KANUNU_DATED_CHAPTER_RE = re.compile(
    r"^/(?P<shelf>files/[A-Za-z0-9_-]+|wuxia|tuili)/"
    r"(?P<yearmonth>\d{6})/(?P<book>\d+)/(?P<chapter>\d+)\.html$",
    re.IGNORECASE,
)


def site_key(url: str) -> str | None:
    """识别链接所属站点：b111、hjwzw、ixdzs 或 kanunu（努努书坊）。

    已知域名直接按域名判断；本地仿真站点等未知域名再按路径特征推断，
    避免 http://127.0.0.1:xxxx/Book/5416 这类测试地址无法识别。
    """
    parts = urlsplit(url)
    host = (parts.hostname or "").lower().rstrip(".")
    if host in _B111_HOSTS:
        return "b111"
    if host in _HJWZW_HOSTS:
        return "hjwzw"
    if host in _IXDZS_HOSTS:
        return "ixdzs"
    if host in _KANUNU_HOSTS:
        return "kanunu"
    path = parts.path or "/"
    if _IXDZS_READ_RE.fullmatch(path) or _IXDZS_SEARCH_RE.fullmatch(path):
        return "ixdzs"
    if _HJWZW_DETAIL_RE.fullmatch(path) or _HJWZW_DIRECTORY_RE.fullmatch(path):
        return "hjwzw"
    if _HJWZW_READ_RE.fullmatch(path) or _HJWZW_SEARCH_RE.fullmatch(path):
        return "hjwzw"
    if (
        _KANUNU_BOOK_RE.fullmatch(path)
        or _KANUNU_CHAPTER_RE.fullmatch(path)
        or _KANUNU_DATED_BOOK_RE.fullmatch(path)
        or _KANUNU_DATED_CHAPTER_RE.fullmatch(path)
    ):
        return "kanunu"
    if _BOOK_DETAIL_RE.fullmatch(path) or book_scope(url) is not None:
        return "b111"
    return None


def is_hjwzw_url(url: str) -> bool:
    return site_key(url) == "hjwzw"


def hjwzw_book_id(url: str) -> str | None:
    """识别黄金屋中文网的作品 ID：/Book/1、/Book/Chapter/1、/Book/Read/1,2。"""
    if site_key(url) != "hjwzw":
        return None
    path = urlsplit(url).path
    for pattern in (_HJWZW_DETAIL_RE, _HJWZW_DIRECTORY_RE, _HJWZW_READ_RE):
        match = pattern.fullmatch(path)
        if match:
            return match.group(1)
    return None


def hjwzw_chapter_id(url: str) -> str | None:
    """返回黄金屋中文网正文页的章节 ID（上一章/下一章占位的 0 不算）。"""
    if site_key(url) != "hjwzw":
        return None
    match = _HJWZW_READ_RE.fullmatch(urlsplit(url).path)
    if not match or match.group(2) == "0":
        return None
    return match.group(2)


def is_hjwzw_directory_url(url: str) -> bool:
    return site_key(url) == "hjwzw" and bool(
        _HJWZW_DIRECTORY_RE.fullmatch(urlsplit(url).path)
    )


def is_hjwzw_chapter_url(url: str) -> bool:
    return hjwzw_chapter_id(url) is not None


def is_hjwzw_search_url(url: str) -> bool:
    return site_key(url) == "hjwzw" and bool(
        _HJWZW_SEARCH_RE.fullmatch(urlsplit(url).path)
    )


def hjwzw_directory_url(url: str, book_id: str) -> str:
    """根据作品 ID 构造黄金屋中文网的章节目录地址。"""
    parts = urlsplit(url)
    scheme = parts.scheme.lower() or "https"
    netloc = parts.netloc or "tw.hjwzw.com"
    return f"{scheme}://{netloc}/Book/Chapter/{book_id}"


def build_hjwzw_search_url(
    keyword: str,
    *,
    scheme: str = "https",
    netloc: str = "tw.hjwzw.com",
) -> str:
    """黄金屋中文网按书名搜索：/List/<URL 编码后的关键词>。"""
    return f"{scheme}://{netloc}/List/{quote(keyword.strip(), safe='')}"


def is_ixdzs_url(url: str) -> bool:
    return site_key(url) == "ixdzs"


def ixdzs_book_id(url: str) -> str | None:
    """识别爱下电子书的作品 ID：/read/<ID>/ 或 /read/<ID>/p<页码>.html。"""
    if site_key(url) != "ixdzs":
        return None
    match = _IXDZS_READ_RE.fullmatch(urlsplit(url).path)
    return match.group(1) if match else None


def is_ixdzs_search_url(url: str) -> bool:
    return site_key(url) == "ixdzs" and bool(
        _IXDZS_SEARCH_RE.fullmatch(urlsplit(url).path)
    )


def ixdzs_read_url(url: str, book_id: str) -> str:
    """根据作品 ID 构造爱下电子书的作品页地址。"""
    parts = urlsplit(url)
    scheme = parts.scheme.lower() or "https"
    netloc = parts.netloc or "ixdzs8.com"
    return f"{scheme}://{netloc}/read/{book_id}/"


def ixdzs_chapter_url(read_url: str, index: int) -> str:
    """根据作品页地址和章节序号构造爱下电子书的章节页地址。"""
    book_id = ixdzs_book_id(read_url)
    if not book_id:
        return read_url
    parts = urlsplit(read_url)
    return f"{parts.scheme}://{parts.netloc}/read/{book_id}/p{int(index)}.html"


def build_ixdzs_search_url(
    keyword: str,
    page: int = 1,
    *,
    scheme: str = "https",
    netloc: str = "ixdzs8.com",
) -> str:
    """爱下电子书搜索地址：/bsearch?q=<关键词>&page=<页码>（第 1 页省略 page）。"""
    base = f"{scheme}://{netloc}/bsearch?q={quote(keyword.strip(), safe='')}"
    page_number = int(page)
    if page_number > 1:
        base += f"&page={page_number}"
    return base


def is_kanunu_url(url: str) -> bool:
    return site_key(url) == "kanunu"


def kanunu_book_key(url: str) -> str | None:
    """返回努努书坊一本书的规范路径前缀。

    ``/book4/9332/index.html`` 和 ``/book4/9332/211945.html`` 都对应
    ``/book4/9332/``；``/files/yuanchuang/200806/623/18239.html`` 对应
    ``/files/yuanchuang/200806/623.html``。
    """
    if site_key(url) != "kanunu":
        return None
    path = urlsplit(url).path
    match = _KANUNU_CHAPTER_RE.fullmatch(path) or _KANUNU_BOOK_RE.fullmatch(path)
    if match:
        return f"/{match.group('shelf')}/{match.group('book')}/"
    match = _KANUNU_DATED_CHAPTER_RE.fullmatch(path) or _KANUNU_DATED_BOOK_RE.fullmatch(path)
    if match:
        return (
            f"/{match.group('shelf')}/{match.group('yearmonth')}/"
            f"{match.group('book')}.html"
        )
    return None


def is_kanunu_chapter_url(url: str) -> bool:
    if site_key(url) != "kanunu":
        return False
    path = urlsplit(url).path
    return bool(
        _KANUNU_CHAPTER_RE.fullmatch(path) or _KANUNU_DATED_CHAPTER_RE.fullmatch(path)
    )


def is_kanunu_directory_url(url: str) -> bool:
    return (
        site_key(url) == "kanunu"
        and kanunu_book_key(url) is not None
        and not is_kanunu_chapter_url(url)
    )


def kanunu_directory_url(url: str) -> str:
    """把努努书坊的作品页 / 正文页统一成可解析目录的地址。"""
    book_key = kanunu_book_key(url)
    if not book_key:
        return url
    parts = urlsplit(url)
    scheme = parts.scheme.lower() or "https"
    netloc = parts.netloc or "www.kanunu8.com"
    if book_key.endswith("/"):
        return f"{scheme}://{netloc}{book_key}index.html"
    return f"{scheme}://{netloc}{book_key}"


def is_host_allowed(host: str | None, allowed_hosts: tuple[str, ...] | list[str]) -> bool:
    if not host:
        return False
    host = host.lower().rstrip(".")
    for allowed in allowed_hosts:
        normalized = allowed.strip().lower().rstrip(".")
        if normalized == "*" or normalized == host:
            return True
        # 爱下电子书的 TXT 文件放在 down*.ixdzs8.com 这类子域名上。
        if normalized == "ixdzs8.com" and host.endswith(".ixdzs8.com"):
            return True
        # 努努书坊的 www / m 等子域名都指向同一个站点。
        if normalized == "kanunu8.com" and host.endswith(".kanunu8.com"):
            return True
    return False


def strip_fragment(url: str) -> str:
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query, ""))


def clean_href(base_url: str, href: str | None) -> str | None:
    """把页面里的 href 转成绝对 HTTP(S) 地址，去掉锚点和危险协议。"""
    if not href:
        return None
    href = href.strip()
    if not href or href.startswith(("#", "javascript:", "mailto:", "tel:", "data:")):
        return None
    from urllib.parse import urljoin

    url = urljoin(base_url, href)
    parts = urlsplit(url)
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        return None
    return strip_fragment(url)


def book_scope(url: str) -> str | None:
    """返回一本书的路径前缀，例如 /novel/9/9337/。"""
    parts = urlsplit(url)
    match = _BOOK_SCOPE_RE.match(parts.path)
    if not match:
        return None
    prefix = "novel" if parts.path.startswith("/novel/") else (
        "book" if parts.path.startswith("/book/") else "xiaoshuo"
    )
    return f"/{prefix}/{match.group(1)}/{match.group(2)}/"


def book_identity(url: str) -> tuple[str, str] | None:
    parts = urlsplit(url)
    match = _BOOK_SCOPE_RE.match(parts.path)
    if not match:
        return None
    return match.group(1), match.group(2)


def book_detail_id(url: str) -> str | None:
    """识别 /book/9337.html 这类作品详情页。"""
    if site_key(url) in ("hjwzw", "ixdzs"):
        return None
    match = _BOOK_DETAIL_RE.fullmatch(urlsplit(url).path)
    return match.group(1) if match else None


def is_book_detail_url(url: str) -> bool:
    return book_detail_id(url) is not None


def is_book_source_url(url: str) -> bool:
    """判断链接是否指向一本书（目录、正文或详情），而不是榜单页面。"""
    if site_key(url) == "hjwzw":
        return hjwzw_book_id(url) is not None
    if site_key(url) == "ixdzs":
        return ixdzs_book_id(url) is not None
    if site_key(url) == "kanunu":
        return kanunu_book_key(url) is not None
    return book_scope(url) is not None or is_book_detail_url(url)


def is_directory_page_url(url: str) -> bool:
    parts = urlsplit(url)
    if site_key(url) == "hjwzw":
        return is_hjwzw_directory_url(url)
    if site_key(url) == "ixdzs":
        return bool(_IXDZS_READ_RE.fullmatch(parts.path)) and not parts.path.lower().endswith(
            ".html"
        )
    if site_key(url) == "kanunu":
        return is_kanunu_directory_url(url)
    scope = book_scope(url)
    if not scope:
        return False
    remainder = parts.path[len(scope):]
    return not remainder or bool(_DIRECTORY_PAGE_RE.fullmatch(remainder))


def is_chapter_like_url(url: str) -> bool:
    """判断地址是否像某本书的正文页（而不是目录页或书详情页）。"""
    if site_key(url) == "hjwzw":
        return is_hjwzw_chapter_url(url)
    if site_key(url) == "ixdzs":
        return bool((urlsplit(url).path or "").lower().endswith(".html"))
    if site_key(url) == "kanunu":
        return is_kanunu_chapter_url(url)
    scope = book_scope(url)
    if not scope:
        return False
    path = urlsplit(url).path
    if not path.startswith(scope):
        return False
    remainder = path[len(scope):].strip("/")
    if not remainder:
        return False
    first = remainder.split("/", 1)[0]
    if _DIRECTORY_PAGE_RE.fullmatch(first):
        return False
    return True


def canonical_book_start_url(url: str) -> str:
    """把正文页地址换成同书的目录页，避免把章节页当成目录页解析。"""
    if site_key(url) == "hjwzw":
        book_id = hjwzw_book_id(url)
        if not book_id:
            return url
        return hjwzw_directory_url(url, book_id)
    if site_key(url) == "ixdzs":
        book_id = ixdzs_book_id(url)
        if not book_id:
            return url
        return ixdzs_read_url(url, book_id)
    if site_key(url) == "kanunu":
        return kanunu_directory_url(url)
    scope = book_scope(url)
    if not scope:
        return url
    if is_chapter_like_url(url):
        parts = urlsplit(url)
        return f"{parts.scheme}://{parts.netloc}{scope}index.html"
    return url


def build_paged_url(base_url: str, page: int) -> str:
    """把分类列表首页地址改写成指定的页码地址（第 1 页保持原地址）。"""
    page = int(page)
    if page <= 1:
        return strip_fragment(base_url)
    parts = urlsplit(base_url)
    path = parts.path or "/"
    filename = path.rsplit("/", 1)[-1]
    if "." in filename:
        stem, extension = path.rsplit(".", 1)
        suffix = f".{extension}"
    else:
        stem = path
        suffix = ".htm"
    stem = re.sub(r"_page_\d+$", "", stem)
    return urlunsplit((parts.scheme, parts.netloc, f"{stem}_page_{page}{suffix}", parts.query, ""))


def normalize_user_url(raw_url: str, allowed_hosts: tuple[str, ...] | list[str]) -> str:
    """校验并规范化用户在后台输入的链接。"""
    value = (raw_url or "").strip()
    if not value:
        raise ValueError("请输入目录页、作品详情页或排行榜/分类页链接")
    if re.search(r"[\s\x00-\x1f\x7f]", value):
        raise ValueError("链接中不能包含空格或控制字符")
    had_scheme = bool(re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", value))
    if not had_scheme:
        value = "http://" + value.lstrip("/")
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError as exc:
        raise ValueError("链接格式不正确") from exc

    if parts.scheme.lower() not in ("http", "https"):
        raise ValueError("仅支持 http/https 链接")
    if not parts.hostname:
        raise ValueError("链接缺少域名")
    if parts.username or parts.password:
        raise ValueError("链接中不支持用户名或密码")
    host = parts.hostname.lower().rstrip(".")
    if not is_host_allowed(host, allowed_hosts):
        allowed = "、".join(allowed_hosts)
        raise ValueError(f"仅支持抓取以下站点：{allowed}")

    scheme = parts.scheme.lower()
    if not had_scheme and host in _HJWZW_HOSTS:
        scheme = "https"
    if not had_scheme and host in _IXDZS_HOSTS:
        scheme = "https"
    if not had_scheme and host in _KANUNU_HOSTS:
        scheme = "https"
    default_port = 443 if scheme == "https" else 80
    netloc = host
    if port and port != default_port:
        netloc = f"{host}:{port}"
    path = parts.path or "/"
    return urlunsplit((scheme, netloc, path, parts.query, ""))


def is_b111_host(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return host in _B111_HOSTS
