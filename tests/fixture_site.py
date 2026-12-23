from __future__ import annotations

import io
import re
import threading
import zipfile
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit


@dataclass(frozen=True)
class FixtureChapter:
    id: str
    title: str
    paragraphs: tuple[str, ...]


@dataclass(frozen=True)
class FixtureBook:
    id: str
    cat: str
    title: str
    author: str
    chapters: tuple[FixtureChapter, ...]


BOOKS: dict[str, FixtureBook] = {
    "1001": FixtureBook(
        id="1001",
        cat="1",
        title="測試之書",
        author="作者甲",
        chapters=(
            FixtureChapter(
                "10001",
                "第一章 初見",
                ("這是一段測試正文。", "窗外下著雨，他翻開書頁。", "故事從這裡開始。"),
            ),
            FixtureChapter(
                "10002",
                "第二章 遠行",
                ("第二章的內容。", "山間的霧氣慢慢散開。"),
            ),
            FixtureChapter(
                "10003",
                "終章",
                ("終章內容。", "旅程在這裡結束。"),
            ),
        ),
    ),
    "1002": FixtureBook(
        id="1002",
        cat="1",
        title="雨夜手記",
        author="作者乙",
        chapters=(
            FixtureChapter(
                "20001",
                "第一章 雨夜",
                ("夜色沉沉，雨聲敲打著屋簷。", "他點亮一盞燈。"),
            ),
            FixtureChapter(
                "20002",
                "第二章 燈火",
                ("燈火在風裡輕輕搖晃。", "遠處傳來一陣腳步聲。"),
            ),
            FixtureChapter(
                "20003",
                "第三章 天明",
                ("天亮了，雨也停了。", "他推開門，走了出去。"),
            ),
        ),
    ),
}

CATEGORIES: dict[str, str] = {
    "all": "全部文章",
    "1": "玄幻小說",
    "2": "武俠小說",
    "3": "都市小說",
    "4": "言情小說",
    "5": "歷史小說",
    "6": "軍事小說",
    "7": "網游小說",
    "8": "競技小說",
    "9": "科幻小說",
    "10": "靈異小說",
    "11": "同人小說",
    "12": "港台小言",
    "13": "穿越小說",
    "14": "青春校園",
    "99": "其他類型",
}

RANKINGS: dict[str, str] = {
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


def chapter_by_id(book: FixtureBook, chapter_id: str) -> tuple[int, FixtureChapter]:
    for index, chapter in enumerate(book.chapters):
        if chapter.id == chapter_id:
            return index, chapter
    raise KeyError(chapter_id)


def render_detail(book: FixtureBook) -> str:
    latest = book.chapters[-1]
    return f"""<!DOCTYPE html>
<html>
<head>
<title>{book.title} - {book.author} - 雲台書屋</title>
<meta http-equiv="Content-Type" content="text/html; charset=big5" />
</head>
<body>
<div id="headlink"><a href="../index.htm">雲台書屋</a> -&gt; <a href="../book/{book.id}.html">{book.title}</a></div>
<div class="main">
  <table>
    <tr><td>作&nbsp;&nbsp;&nbsp; 者：{book.author}</td><td>文章狀態：已完結</td></tr>
  </table>
  <ul>
    <li><a class="btnlink" href="../novel/{book.cat}/{book.id}/index.html">點擊閱讀</a></li>
    <li><a href="../author/author_1.htm">作者專欄</a></li>
  </ul>
  <p>最新章節：<a href="../novel/{book.cat}/{book.id}/{latest.id}.html">{latest.title}</a></p>
</div>
</body>
</html>
"""


def render_directory(book: FixtureBook) -> str:
    cells = "".join(
        f'<td><a href="{chapter.id}.html">{chapter.title}</a></td>'
        for chapter in book.chapters
    )
    return f"""<!DOCTYPE html>
<html>
<head>
<title>{book.title}全文閱讀_{book.title}TXT全集下載_雲台書屋</title>
<meta http-equiv="Content-Type" content="text/html; charset=big5" />
</head>
<body>
<div id="headlink"><a href="../../../index.htm">雲台書屋</a> -&gt; <a href="../../../book/{book.id}.html">{book.title}</a></div>
<div id="title"><h1>{book.title}全文閱讀</h1></div>
<div id="info">
  <a href="../../../author/author_1.htm">{book.author}</a>
  <a href="../../../book/{book.id}.html">{book.title}TXT下載</a>
</div>
<table class="a"><tr>{cells}</tr></table>
<div class="d">友情提示:《<a href="index.html">{book.title}</a>》是一本測試作品。</div>
</body>
</html>
"""


def render_chapter(book: FixtureBook, chapter_id: str) -> str:
    index, chapter = chapter_by_id(book, chapter_id)
    next_name = (
        f"{book.chapters[index + 1].id}.html"
        if index + 1 < len(book.chapters)
        else "index.html"
    )
    paragraphs = "".join(
        f"&nbsp;&nbsp;&nbsp;&nbsp;{paragraph}<br />\n<br />\n" for paragraph in chapter.paragraphs
    )
    marker = "part1" if index == 0 else ""
    return f"""<!DOCTYPE html>
<html>
<head>
<title>{book.title}  {chapter.title}_雲台書屋</title>
<meta http-equiv="Content-Type" content="text/html; charset=big5" />
<script type="text/javascript">var next_page = "{next_name}";</script>
</head>
<body>
<div id="headlink">
  <a href="index.html">上一頁</a> |
  <a href="index.html">返回書目</a> |
  <a href="{next_name}">下一頁</a> |
  <a href="../../../book/{book.id}.html">返回書頁</a>
</div>
<div id="title">{book.title}  {chapter.title}</div>
<div id="content">
  <div class="fltext1"></div><div class="floattext1"></div>
  <!--end`ende-->
  &nbsp;&nbsp;&nbsp;&nbsp;{marker}{paragraphs}
</div>
<div id="footlink">
  <a href="{'index.html' if index == 0 else f'{book.chapters[index - 1].id}.html'}">上一頁</a>
  &nbsp;&nbsp;&nbsp;&nbsp;
  <a href="index.html">返回目錄</a>
  &nbsp;&nbsp;&nbsp;&nbsp;
  <a href="{next_name}">下一頁</a>
</div>
</body>
</html>
"""


def render_chapter_shell(
    book: FixtureBook, chapter_id: str, *, with_next: bool = False
) -> str:
    """没有正文的章节页，可选择是否包含「下一頁」导航。"""

    index, chapter = chapter_by_id(book, chapter_id)
    next_name = f"{book.chapters[index + 1].id}.html" if index + 1 < len(book.chapters) else "index.html"
    navigation = (
        f'<div id="footlink"><a href="index.html">返回目錄</a> '
        f'<a href="{next_name}">下一頁</a></div>'
        if with_next
        else ""
    )
    return f"""<!DOCTYPE html>
<html>
<head>
<title>{book.title}  {chapter.title}_雲台書屋</title>
<meta http-equiv="Content-Type" content="text/html; charset=big5" />
</head>
<body>
<div id="content"> </div>
{navigation}
</body>
</html>
"""


def render_rank(
    books: list[FixtureBook] | None = None,
    *,
    rank_id: str = "allvisit",
    page: int = 1,
    total_pages: int = 2,
) -> str:
    all_books = list(books or BOOKS.values())
    page_books = all_books[1:2] if page > 1 else all_books
    rows = []
    for book in page_books:
        latest = book.chapters[-1]
        rows.append(
            f"""
            <tr>
              <td class="odd"><a href="../book/{book.id}.html">{book.title}</a></td>
              <td class="even"><a href="../novel/{book.cat}/{book.id}/index.html" target="_blank">{latest.title}</a></td>
              <td class="odd"><a href="../author/author_1.htm">{book.author}</a></td>
              <td class="even">12K</td>
              <td class="odd">26-01-01</td>
              <td class="even">已完結</td>
            </tr>
            """
        )
    if page not in (1, 2):
        raise KeyError(page)
    category_links = "".join(
        f'<li><a href="class_{category}.htm">{name}</a></li>'
        for category, name in CATEGORIES.items()
    )
    rank_links = "".join(
        f'<li><a href="{page_id}.htm">{name}</a></li>'
        for page_id, name in RANKINGS.items()
    )
    previous_link = (
        f'<a href="{rank_id}.htm" class="prev">&lt;</a>' if page > 1 else ""
    )
    next_link = (
        f'<a href="{rank_id}_page_{page + 1}.htm" class="next">&gt;</a>'
        if page < total_pages
        else ""
    )
    return f"""<!DOCTYPE html>
<html>
<head>
<title>雲台書屋</title>
<meta http-equiv="Content-Type" content="text/html; charset=big5" />
</head>
<body>
<div class="m_menu"><a href="../index.htm">首頁</a> <a href="allvisit.htm">排行榜</a> <a href="../list/1.html">玄幻小說</a></div>
<div class="main">
  <div id="left">
    <div class="block">
      <div class="blocktitle">分類閱讀</div>
      <div class="blockcontent"><ul class="ulcenter">{category_links}</ul></div>
    </div>
    <div class="block">
      <div class="blocktitle">排 行 榜</div>
      <div class="blockcontent"><ul class="ulcenter">{rank_links}</ul></div>
    </div>
  </div>
  <table class="grid" width="100%">
    <caption>{RANKINGS.get(rank_id, "總排行榜")}</caption>
    <tr><th>文章名稱</th><th>最新章節</th><th>作者</th><th>字數</th><th>更新</th><th>狀態</th></tr>
    {''.join(rows)}
  </table>
  <div class="pages"><div class="pagelink" id="pagelink">
    <em id="pagestats">{page}/{total_pages}</em>
    <a href="{rank_id}.htm" class="first">1</a>
    {previous_link}
    <strong>{page}</strong>
    {next_link}
    <a href="{rank_id}_page_{total_pages}.htm" class="last">{total_pages}</a>
  </div></div>
</div>
</body>
</html>
"""


def render_browse_page(category_id: str, page: int = 1) -> str:
    if category_id not in CATEGORIES or page not in (1, 2):
        raise KeyError((category_id, page))
    book = BOOKS["1001"] if page == 1 else BOOKS["1002"]
    latest = book.chapters[-1]
    words = "12K" if book.id == "1001" else "9K"
    category_links = "".join(
        f'<li><a href="class_{category}.htm">{name}</a></li>'
        for category, name in CATEGORIES.items()
    )
    base = f"class_{category_id}"
    previous_link = (
        f'<a href="{base}.htm" class="prev">&lt;</a>' if page > 1 else ""
    )
    next_link = (
        f'<a href="{base}_page_{page + 1}.htm" class="next">&gt;</a>'
        if page < 2
        else ""
    )
    current_mark = f"<strong>{page}</strong>"
    return f"""<!DOCTYPE html>
<html>
<head>
<title>{CATEGORIES[category_id]}-雲台書屋</title>
<meta http-equiv="Content-Type" content="text/html; charset=big5" />
</head>
<body>
<div class="main">
  <div id="left">
    <div class="block">
      <div class="blocktitle">分類閱讀</div>
      <div class="blockcontent"><ul class="ulcenter">{category_links}</ul></div>
    </div>
  </div>
  <div id="centerm"><div id="content">
    <table class="grid" width="100%" align="center">
      <caption></caption>
      <tr align="center">
        <th width="20%">文章名稱</th>
        <th width="40%">最新章節</th>
        <th width="15%">作者</th>
        <th width="9%">字數</th>
        <th width="10%">更新</th>
        <th width="6%">狀態</th>
      </tr>
      <tr>
        <td class="odd"><a href="../book/{book.id}.html">《{book.title}》</a></td>
        <td class="even"><a href="../novel/{book.cat}/{book.id}/index.html">{latest.title}</a></td>
        <td class="odd"><a href="../author/author_1.htm">{book.author}</a></td>
        <td class="even">{words}</td>
        <td class="odd" align="center">26-01-01</td>
        <td class="even" align="center">已完結</td>
      </tr>
    </table>
    <div class="pages"><div class="pagelink" id="pagelink">
      <em id="pagestats">{page}/2</em>
      <a href="{base}.htm" class="first">1</a>
      <a href="{base}.htm" class="pgroup">&lt;&lt;</a>
      {previous_link}
      {current_mark}
      {next_link}
      <a href="{base}_page_2.htm" class="last">2</a>
    </div></div>
  </div></div>
</div>
</body>
</html>
"""


def render_hjwzw_search(keyword: str) -> str:
    matches = [
        book
        for book in BOOKS.values()
        if keyword and (keyword in book.title or keyword in book.author)
    ]
    cards = []
    for book in matches:
        cards.append(
            f"""
<div class="list-book">
  <a class="list-book-cover" href="/Book/{book.id}" title="{book.title}">
    <img src="/images/id/{book.id}.jpg" alt="{book.title}" />
  </a>
  <div class="list-book-main">
    <div class="list-book-name"><a href="/Book/{book.id}" title="{book.title}">{book.title}</a></div>
    <div class="list-book-intro"><a href="/Book/{book.id}" title="{book.title}">{book.author}的作品簡介。<span class="list-book-more">&gt;&gt;</span></a></div>
  </div>
</div>
"""
        )
    body = (
        "".join(cards)
        if cards
        else "<div>對不起,沒有找到文章.請更換關鍵詞再次檢索!</div>"
    )
    sidebar = "".join(
        f'<div class="paihang_right_01"><a href="/Book/{book.id}" title="{book.title}">{book.title}</a></div>'
        for book in BOOKS.values()
    )
    return f"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
<meta http-equiv="Content-Type" content="text/html; charset=utf-8" />
<title>{keyword}小說 | 黃金屋中文</title>
</head>
<body>
<div class="search-main">{body}</div>
<aside class="paihang">{sidebar}</aside>
</body>
</html>
"""


def render_hjwzw_directory(book: FixtureBook) -> str:
    cells = "".join(
        f'<td><a href="/Book/Read/{book.id},{chapter.id}" '
        f'title=" {chapter.title} {book.title} {book.author} 更新時間: 26-01-01">'
        f"{chapter.title}</a></td>"
        for chapter in book.chapters
    )
    return f"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
<meta http-equiv="Content-Type" content="text/html; charset=utf-8" />
<title>{book.title}/{book.author}/txt下載-黃金屋中文</title>
</head>
<body>
<div class="breadcrumb">
  <a href="/">黃金屋中文</a>&nbsp;&gt;&gt;&nbsp;<a href="/Book/{book.id}">{book.title}</a>
  &nbsp;&gt;&gt;&nbsp;<a href="/Book/Chapter/{book.id}">目錄</a>
</div>
<h1>{book.title}</h1>
<div>作者:<a href="/List/{book.author}">{book.author}</a>&nbsp;&nbsp;分類:&nbsp;<a href="/Channel/玄幻">玄幻</a></div>
<table><tr>{cells}</tr></table>
</body>
</html>
"""


def render_hjwzw_chapter(book: FixtureBook, chapter_id: str) -> str:
    index, chapter = chapter_by_id(book, chapter_id)
    is_last = index + 1 >= len(book.chapters)
    if index > 0:
        previous_href = f"/Book/Read/{book.id},{book.chapters[index - 1].id}"
    else:
        previous_href = f"/Book/Read/{book.id},0"
    if is_last:
        next_link = "末頁"
    else:
        next_href = f"/Book/Read/{book.id},{book.chapters[index + 1].id}"
        next_link = f'<a href="{next_href}" title="{book.chapters[index + 1].title} {book.title}">下一章</a>'
    opening_noise = ""
    if is_last:
        opening_noise = (
            "你創作我來讀<p/><p/>第十二卷十面埋伏第八章雙雄會<p/><p/>"
            "字體：<p/><p/>速度：<p/><p/>"
        )
    paragraphs = "".join(f"{paragraph}<p/><p/>" for paragraph in chapter.paragraphs)
    return f"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
<meta http-equiv="Content-Type" content="text/html; charset=utf-8" />
<title>{book.title} {chapter.title}</title>
<meta property="og:title" content="{chapter.title} {book.title}" />
<meta property="og:novel:book_name" content="{book.title}" />
<meta property="og:novel:author" content="{book.author}" />
</head>
<body>
<h1>{chapter.title}</h1>
<div>作者:<a href="/List/{book.author}">{book.author}</a>&nbsp;&nbsp;分類:&nbsp;<a href="/Channel/玄幻">玄幻</a></div>
<div style="font-size: 20px; line-height: 30px; word-wrap: break-word; table-layout: fixed; word-break: break-all; width: 750px; margin: 0 auto; text-indent: 2em;">
請記住本站域名: <b>黃金屋</b><p />
<a href="/Book/{book.id}" title="{book.title}">{book.title}</a>&nbsp;{chapter.title}<p/>
{opening_noise}{paragraphs}
</div>
<div style="font-size: 20px; line-height: 30px; width: 750px; margin: 0 auto; text-indent: 2em;">
請記住本站域名: <b>黃金屋</b><p />
</div>
<div style="margin: 0 auto; width: 1000px; text-align: center; font-size: 20px;">
  <a href="{previous_href}" title=" {book.title}">上一章</a> &nbsp;|&nbsp;
  <a href="/Book/Chapter/{book.id}" title="{book.title}目錄">{book.title}目錄</a> &nbsp;|&nbsp;
  {next_link}
</div>
</body>
</html>
"""


def render_hjwzw_detail(book: FixtureBook) -> str:
    latest = book.chapters[-1]
    return f"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
<meta http-equiv="Content-Type" content="text/html; charset=utf-8" />
<meta property="og:novel:book_name" content="{book.title}" />
<meta property="og:novel:author" content="{book.author}" />
<meta property="og:novel:read_url" content="/Book/Read/{book.id},{book.chapters[0].id}" />
<title>{book.title} 黃金屋中文</title>
</head>
<body>
<h1>{book.title}</h1>
<div>【作    者】<a href="/List/{book.author}">{book.author}</a></div>
<a href="/Book/Chapter/{book.id}" title="小說名:{book.title} 作者:{book.author} TXT下載 手打">【目錄】</a>
<div>最新章節：<a href="/Book/Read/{book.id},{latest.id}">{latest.title}</a></div>
    </body>
</html>
"""


def render_kanunu_directory(book: FixtureBook) -> str:
    links = "".join(
        f'<a href="{chapter.id}.html">{chapter.title}</a>'
        for chapter in book.chapters
    )
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta http-equiv="Content-Type" content="text/html; charset=gbk" />
<title>{book.title} - {book.author} - 努努书坊</title>
</head>
<body>
<div class="catalog">
  <h1>{book.title}</h1>
  <div class="info">作者：{book.author} 发布时间：2013-01-19</div>
  <div class="summary">
    <b>内容简介：</b>
    <div class="intro"><p>這是一本用於測試努努書坊目錄解析的書。</p></div>
  </div>
  <div class="mulu-list">{links}</div>
</div>
</body>
</html>
"""


def render_kanunu_chapter(book: FixtureBook, chapter_id: str) -> str:
    index, chapter = chapter_by_id(book, chapter_id)
    if index + 1 < len(book.chapters):
        next_href = f"{book.chapters[index + 1].id}.html"
        next_nav = f'<div class="next"><a href="{next_href}">下一页</a></div>'
    else:
        next_nav = ""
    previous_nav = (
        f'<div class="prev"><a href="{book.chapters[index - 1].id}.html">上一页</a></div>'
        if index > 0
        else ""
    )
    paragraphs = "".join(
        f"<p>&nbsp;&nbsp;&nbsp;&nbsp;{paragraph}</p>" for paragraph in chapter.paragraphs
    )
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta http-equiv="Content-Type" content="text/html; charset=gbk" />
<title>{book.title} {chapter.title}_努努书坊</title>
</head>
<body>
<div class="crumb"><a href="/">努努书坊</a>&nbsp;&gt;&nbsp;<a href="/book4/{book.id}/">{book.title}</a>&nbsp;&gt;&nbsp;{chapter.title}</div>
<div class="book-content">
  <h1>{book.title} {chapter.title}</h1>
  <div id="neirong">
    {paragraphs}
    <ins class="adsbygoogle">廣告</ins>
  </div>
</div>
<div class="book-nav">{previous_nav}{next_nav}</div>
</body>
</html>
"""


KANUNU_VOLUME_BOOK = FixtureBook(
    id="11009",
    cat="2",
    title="聽雪樓(全集)",
    author="滄月",
    chapters=(
        FixtureChapter("198281", "第一節", ("卷一第一章正文。",)),
        FixtureChapter("198282", "第二節", ("卷一第二章正文。",)),
        FixtureChapter("198287", "第一章 夢幻空花", ("卷二第一章正文。",)),
        FixtureChapter("198288", "第二章 星墮往世", ("卷二第二章正文。",)),
    ),
)


KANUNU_VOLUME_GROUPS = (
    ("第一部 血薇", ("198281", "198282")),
    ("第二部 護花鈴（拜月教之戰）", ("198287", "198288")),
)


def render_kanunu_volume_directory(book: FixtureBook) -> str:
    sections = []
    for volume_title, chapter_ids in KANUNU_VOLUME_GROUPS:
        links = "".join(
            f'<li><a href="{chapter_id}.html">'
            f"{chapter_by_id(book, chapter_id)[1].title}</a></li>"
            for chapter_id in chapter_ids
        )
        sections.append(
            f'<div class="mulu-title"><h2>{volume_title}</h2></div>'
            f'<div class="mulu-list"><ul>{links}</ul></div>'
        )
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta http-equiv="Content-Type" content="text/html; charset=gbk" />
<title>{book.title} - {book.author} - 努努书坊</title>
</head>
<body>
<div class="catalog">
  <h1>{book.title}</h1>
  <div class="info">作者：{book.author}</div>
  <div class="summary"><div class="intro"><p>測試多卷目錄。</p></div></div>
  {''.join(sections)}
</div>
</body>
</html>
"""


IXDZS_BOOKS: dict[str, dict[str, object]] = {
    "9001": {
        "id": "9001",
        "title": "測試之書",
        "author": "作者甲",
        "status": "已完结",
        "word_count": "12.34万字",
        "intro": "這是一本用來測試愛下電子書抓取的書。",
        "chapters": (
            ("第1章初見", ("這是一段測試正文。", "窗外下著雨，他翻開書頁。")),
            ("第2章遠行", ("第二章的內容。", "山間的霧氣慢慢散開。")),
            ("第3章終章", ("終章內容。", "旅程在這裡結束。")),
        ),
    },
    "9002": {
        "id": "9002",
        "title": "測試續篇",
        "author": "作者乙",
        "status": "连载中",
        "word_count": "1.5万字",
        "intro": "測試用的第二本書。",
        "chapters": (
            ("第1章新的開始", ("新的開始。", "故事還在繼續。")),
            ("第2章未完", ("這一章還在連載。",)),
        ),
    },
    "9003": {
        "id": "9003",
        "title": "無關之書",
        "author": "作者丙",
        "status": "已完结",
        "word_count": "3万字",
        "intro": "不相關的書。",
        "chapters": (("第1章無關", ("與關鍵詞無關的內容。",)),),
    },
    "9004": {
        "id": "9004",
        "title": "卷章示例",
        "author": "卷君",
        "status": "已完结",
        "word_count": "2万字",
        "intro": "這是一本用來測試卷和章結構的書。",
        "chapters": (),
        "volumes": (
            (
                "楔子",
                (
                    ("楔子一", ("楔子一的正文。",)),
                    ("楔子二", ("楔子二的正文。",)),
                ),
            ),
            (
                "第一卷 風起",
                (
                    ("第一章 起始", ("第一卷第一章正文。",)),
                    ("第二章 發展", ("第一卷第二章正文。",)),
                ),
            ),
            (
                "第二卷 雲湧",
                (("第一章 再起", ("第二卷第一章正文。",)),),
            ),
        ),
    },
}


def render_ixdzs_search(keyword: str, page: int = 1, page_size: int = 2) -> str:
    matches = [
        book
        for book in IXDZS_BOOKS.values()
        if keyword and (keyword in str(book["title"]) or keyword in str(book["author"]))
    ]
    total_pages = max(1, (len(matches) + page_size - 1) // page_size)
    start = (page - 1) * page_size
    shown = matches[start : start + page_size]
    cards = []
    for book in shown:
        status_class = "end" if book["status"] == "已完结" else "lz"
        cards.append(
            f"""
<li class="burl" data-url="/read/{book['id']}/">
  <div class="l-img"><a href="/read/{book['id']}/"><img src="/cover/{book['id']}.jpg" alt="{book['title']}封面" /></a></div>
  <div class="l-text"><div class="l-info">
    <h3 class="bname"><a href="/read/{book['id']}/" title="{book['title']}">{book['title']}</a></h3>
    <p class="l-p1"><span class="bauthor"><a href="/author/{book['author']}">{book['author']}</a></span><span class="size">{book['word_count']}</span><span class="{status_class}">{book['status']}</span></p>
    <p class="l-p2">{book['intro']}</p>
    <p class="l-last"><span class="l-nt">最新:</span><a href="/read/{book['id']}/p1.html"><span class="l-chapter">第1章</span></a></p>
  </div></div>
</li>
"""
        )
    links = []
    for number in range(1, total_pages + 1):
        current = ' current' if number == page else ''
        links.append(
            f'<a href="/bsearch?q={keyword}&page={number}" class="num{current}" '
            f'title="第{number}页">{number}</a>'
        )
    if page < total_pages:
        links.append(
            f'<a href="/bsearch?q={keyword}&page={page + 1}" title="下一页">&raquo;</a>'
        )
    body = "".join(cards) if cards else "<div>沒有找到相關的小說</div>"
    page_html = (
        f'<div class="page"><div class="pagei">{"".join(links)}</div></div>'
        if total_pages > 1
        else ""
    )
    return f"""<!DOCTYPE html>
<html lang="zh-Hans">
<head><meta charset="utf-8" /><title>{keyword}_搜索下载-爱下电子书</title></head>
<body>
<main>
  <ul class="u-list">{body}</ul>
  {page_html}
</main>
</body>
</html>
"""


def render_ixdzs_read(book: dict[str, object], download_url: str) -> str:
    return f"""<!DOCTYPE html>
<html lang="zh-Hans">
<head>
  <meta charset="utf-8" />
  <meta property="og:novel:book_name" content="{book['title']}" />
  <meta property="og:novel:author" content="{book['author']}" />
  <meta property="og:novel:status" content="{book['status']}" />
  <title>{book['title']}－{book['author']}｜TXT下载－爱下电子书</title>
</head>
<body>
<main>
  <div class="novel">
    <div class="n-text">
      <h1>{book['title']}</h1>
      <p>作者：<a href="/author/{book['author']}" class="bauthor">{book['author']}</a></p>
      <p><span class="end">{book['status']}</span><span class="trend nsize">{book['word_count']}</span></p>
    </div>
    <div class="n-btn">
      <span class="btn-normal"><a href="/read/{book['id']}/p1.html">立即阅读</a></span>
      <span class="btn-solid"><a href="{download_url}" rel="nofollow noopener">TXT下载</a></span>
    </div>
  </div>
  <p id="intro" class="pintro">{book['intro']}</p>
</main>
</body>
</html>
"""


def render_ixdzs_txt(book: dict[str, object], *, polluted_chapter: int = 0) -> str:
    lines = [
        f"『{book['title']}/作者:{book['author']}』",
        f"『状态:{book['status']}』",
        "『内容简介:",
        str(book["intro"]) + "』",
        "爱下电子书Txt版阅读,下载和分享更多电子书请访问，简体:https://ixdzs8.com",
        "------章节内容开始-------",
    ]
    entries: list[tuple[str, str, tuple[str, ...]]] = []
    if book.get("volumes"):
        for volume, volume_chapters in book["volumes"]:
            entries.append(("volume", str(volume), ()))
            for title, paragraphs in volume_chapters:
                entries.append(("chapter", str(title), tuple(paragraphs)))
    else:
        for title, paragraphs in book["chapters"]:
            entries.append(("chapter", str(title), tuple(paragraphs)))
    chapter_ordinal = 0
    for kind, title, paragraphs in entries:
        if kind == "volume":
            lines.append(title)
            continue
        chapter_ordinal += 1
        heading = title
        if chapter_ordinal == polluted_chapter:
            lines.append("\u3000\u3000内容还在处理中,请稍后重" + heading)
        else:
            lines.append(heading)
        for paragraph in paragraphs:
            lines.append("\u3000\u3000" + paragraph)
    if book["status"] == "已完结":
        lines.append("=已完结=")
        lines.append("更多电子书请访问爱下电子书,简体:https://ixdzs8.com;繁体:https://ixdzs.tw")
    else:
        lines.append("『还在连载中...』")
        lines.append("更多电子书请访问爱下电子书,简体:https://ixdzs8.com;繁体:https://ixdzs.tw")
    return "\n".join(lines) + "\n"


def render_ixdzs_zip(book: dict[str, object], *, polluted_chapter: int = 0) -> bytes:
    text = render_ixdzs_txt(book, polluted_chapter=polluted_chapter)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(f"{book['title']}.txt", text.encode("gb18030"))
    return buffer.getvalue()


class FixtureState:
    def __init__(
        self,
        fail_once: set[str] | None = None,
        not_ready_once: set[str] | None = None,
    ) -> None:
        self.fail_once = set(fail_once or set())
        self.not_ready_once = set(not_ready_once or set())
        self.status_overrides: dict[str, int] = {}
        self.requests: list[str] = []
        self.lock = threading.Lock()

    def record(self, path: str) -> None:
        with self.lock:
            self.requests.append(path)

    def should_fail(self, chapter_id: str) -> bool:
        with self.lock:
            if chapter_id in self.fail_once:
                self.fail_once.remove(chapter_id)
                return True
            return False

    def should_not_ready(self, chapter_id: str) -> bool:
        with self.lock:
            if chapter_id in self.not_ready_once:
                self.not_ready_once.remove(chapter_id)
                return True
            return False


class FixtureHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], state: FixtureState) -> None:
        self.state = state
        super().__init__(address, FixtureHandler)


class FixtureHandler(BaseHTTPRequestHandler):
    server: FixtureHTTPServer

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        return

    def _send_html(
        self, html: str, status: int = 200, encoding: str = "big5hkscs"
    ) -> None:
        payload = html.encode(encoding)
        self.send_response(status)
        content_type = "text/html; charset=utf-8" if encoding == "utf-8" else "text/html"
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        self.server.state.record(path)
        decoded_path = unquote(path)
        if path == "/bsearch":
            query = parse_qs(urlsplit(self.path).query)
            keyword = (query.get("q") or [""])[0]
            try:
                page = int((query.get("page") or ["1"])[0])
            except (TypeError, ValueError):
                page = 1
            self._send_html(
                render_ixdzs_search(keyword, page), encoding="utf-8"
            )
            return
        ixdzs_zip = re.fullmatch(r"/ixdzs_download/(\d+)\.zip", decoded_path)
        if ixdzs_zip:
            book = IXDZS_BOOKS.get(ixdzs_zip.group(1))
            if book:
                payload = render_ixdzs_zip(
                    book,
                    polluted_chapter={
                        "9001": 2,
                        "9004": 3,
                    }.get(str(book["id"]), 0),
                )
                self.send_response(200)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
        if path == "/down":
            query = parse_qs(urlsplit(self.path).query)
            book_id = (query.get("id") or [""])[0]
            if IXDZS_BOOKS.get(book_id) and (query.get("type") or [""])[0] == "zip":
                host = self.headers.get("Host") or "127.0.0.1"
                self.send_response(302)
                self.send_header(
                    "Location", f"http://{host}/ixdzs_download/{book_id}.zip"
                )
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
        ixdzs_chapter = re.fullmatch(r"/read/(\d+)/p(\d+)\.html", decoded_path)
        if ixdzs_chapter:
            book = IXDZS_BOOKS.get(ixdzs_chapter.group(1))
            if book:
                self._send_html(
                    f"<html><head><meta charset='utf-8'></head><body>{book['title']}</body></html>",
                    encoding="utf-8",
                )
                return
        ixdzs_read = re.fullmatch(r"/read/(\d+)/?", decoded_path)
        if ixdzs_read:
            book = IXDZS_BOOKS.get(ixdzs_read.group(1))
            if book:
                host = self.headers.get("Host") or "127.0.0.1"
                self._send_html(
                    render_ixdzs_read(
                        book, f"http://{host}/down?id={book['id']}&type=zip"
                    ),
                    encoding="utf-8",
                )
                return
        search_match = re.fullmatch(r"/List/(.*)", decoded_path)
        if search_match:
            self._send_html(
                render_hjwzw_search(search_match.group(1)), encoding="utf-8"
            )
            return
        if decoded_path in ("/List", "/List/"):
            self._send_html(render_hjwzw_search(""), encoding="utf-8")
            return
        kanunu_directory = re.fullmatch(r"/book4/(\d+)/(?:index\.html)?/?", decoded_path)
        if kanunu_directory:
            book = BOOKS.get(kanunu_directory.group(1))
            if book:
                self._send_html(render_kanunu_directory(book), encoding="gb18030")
                return
        kanunu_chapter = re.fullmatch(r"/book4/(\d+)/(\d+)\.html", decoded_path)
        if kanunu_chapter:
            book = BOOKS.get(kanunu_chapter.group(1))
            chapter_id = kanunu_chapter.group(2)
            if book and any(chapter.id == chapter_id for chapter in book.chapters):
                self._send_html(
                    render_kanunu_chapter(book, chapter_id), encoding="gb18030"
                )
                return
        kanunu_volume_directory = re.fullmatch(
            r"/book2/(\d+)/(?:index\.html)?/?", decoded_path
        )
        if kanunu_volume_directory:
            if kanunu_volume_directory.group(1) == KANUNU_VOLUME_BOOK.id:
                self._send_html(
                    render_kanunu_volume_directory(KANUNU_VOLUME_BOOK),
                    encoding="gb18030",
                )
                return
        kanunu_volume_chapter = re.fullmatch(
            r"/book2/(\d+)/(\d+)\.html", decoded_path
        )
        if kanunu_volume_chapter:
            if kanunu_volume_chapter.group(1) == KANUNU_VOLUME_BOOK.id:
                chapter_id = kanunu_volume_chapter.group(2)
                if any(
                    chapter.id == chapter_id
                    for chapter in KANUNU_VOLUME_BOOK.chapters
                ):
                    self._send_html(
                        render_kanunu_chapter(KANUNU_VOLUME_BOOK, chapter_id),
                        encoding="gb18030",
                    )
                    return
        hjwzw_directory = re.fullmatch(r"/Book/Chapter/(\d+)", decoded_path)
        if hjwzw_directory:
            book = BOOKS.get(hjwzw_directory.group(1))
            if book:
                self._send_html(render_hjwzw_directory(book), encoding="utf-8")
                return
        hjwzw_read = re.fullmatch(r"/Book/Read/(\d+),(\d+)", decoded_path)
        if hjwzw_read:
            book = BOOKS.get(hjwzw_read.group(1))
            chapter_id = hjwzw_read.group(2)
            if book and any(chapter.id == chapter_id for chapter in book.chapters):
                self._send_html(
                    render_hjwzw_chapter(book, chapter_id), encoding="utf-8"
                )
                return
        hjwzw_detail = re.fullmatch(r"/Book/(\d+)", decoded_path)
        if hjwzw_detail:
            book = BOOKS.get(hjwzw_detail.group(1))
            if book:
                self._send_html(render_hjwzw_detail(book), encoding="utf-8")
                return
        rank_match = re.fullmatch(
            r"/toplist/([a-z]+)(?:_page_(\d+))?\.htm", path
        )
        if rank_match and rank_match.group(1) in RANKINGS:
            rank_id = rank_match.group(1)
            page = int(rank_match.group(2) or "1")
            if page in (1, 2):
                self._send_html(render_rank(rank_id=rank_id, page=page))
                return
        if path == "/toplist/empty.htm":
            self._send_html(
                "<html><head><title>空的排行榜</title></head><body><div>暫無作品</div></body></html>"
            )
            return
        browse_match = re.fullmatch(r"/toplist/class_(all|\d+)(?:_page_(\d+))?\.htm", path)
        if browse_match:
            category_id = browse_match.group(1)
            page = int(browse_match.group(2) or "1")
            if category_id in CATEGORIES and page in (1, 2):
                self._send_html(render_browse_page(category_id, page))
                return

        detail_match = re.fullmatch(r"/book/(\d+)\.html", path)
        if detail_match:
            book = BOOKS.get(detail_match.group(1))
            if book:
                self._send_html(render_detail(book))
                return

        directory_match = re.fullmatch(r"/novel/(\d+)/(\d+)/(?:index\.html)?", path)
        if directory_match:
            book = BOOKS.get(directory_match.group(2))
            if book and book.cat == directory_match.group(1):
                self._send_html(render_directory(book))
                return

        chapter_match = re.fullmatch(r"/novel/(\d+)/(\d+)/(\d+)\.html", path)
        if chapter_match:
            book = BOOKS.get(chapter_match.group(2))
            if book and book.cat == chapter_match.group(1):
                chapter_id = chapter_match.group(3)
                override_status = self.server.state.status_overrides.get(chapter_id)
                if override_status is not None:
                    self._send_html(
                        f"<html><body>模擬 HTTP {override_status}</body></html>",
                        status=override_status,
                    )
                    return
                if self.server.state.should_fail(chapter_id):
                    self._send_html("<html><body>服務暫時不可用</body></html>", status=503)
                    return
                if self.server.state.should_not_ready(chapter_id):
                    self._send_html(render_chapter_shell(book, chapter_id))
                    return
                if any(chapter.id == chapter_id for chapter in book.chapters):
                    self._send_html(render_chapter(book, chapter_id))
                    return

        self._send_html("<html><body>404</body></html>", status=404)


class FixtureSite:
    def __init__(
        self,
        fail_once: set[str] | None = None,
        not_ready_once: set[str] | None = None,
    ) -> None:
        self.state = FixtureState(fail_once=fail_once, not_ready_once=not_ready_once)
        self.server = FixtureHTTPServer(("127.0.0.1", 0), self.state)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}"

    def start(self) -> "FixtureSite":
        self.thread.start()
        return self

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
