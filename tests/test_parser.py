from __future__ import annotations

import unittest

from ebook_crawler import parser as P
from ebook_crawler.errors import ChapterNotReadyError
from ebook_crawler.fetcher import decode_html
from ebook_crawler.urls import (
    book_scope,
    build_paged_url,
    canonical_book_start_url,
    is_book_detail_url,
    is_book_source_url,
    normalize_user_url,
)
from tests.fixture_site import (
    BOOKS,
    CATEGORIES,
    RANKINGS,
    render_browse_page,
    render_chapter,
    render_chapter_shell,
    render_detail,
    render_directory,
    render_rank,
)


class ParserTests(unittest.TestCase):
    def test_detail_page_has_title_author_and_reading_link(self) -> None:
        html = render_detail(BOOKS["1001"])
        soup = P._make_soup(html)
        self.assertEqual(P.extract_book_title(soup), "測試之書")
        self.assertEqual(P.extract_author(soup), "作者甲")
        self.assertEqual(
            P.find_reading_link(soup, "http://www.b111.net/book/1001.html"),
            "http://www.b111.net/novel/1/1001/index.html",
        )

    def test_directory_is_ordered_and_metadata_is_clean(self) -> None:
        html = render_directory(BOOKS["1001"])
        directory = P.parse_book_directory(
            html, "http://www.b111.net/novel/1/1001/index.html"
        )
        self.assertEqual(directory.title, "測試之書")
        self.assertEqual(directory.author, "作者甲")
        self.assertEqual(
            [chapter.title for chapter in directory.chapters],
            ["第一章 初見", "第二章 遠行", "終章"],
        )
        self.assertEqual(
            [chapter.index for chapter in directory.chapters],
            [1, 2, 3],
        )
        self.assertEqual(
            directory.chapters[0].url,
            "http://www.b111.net/novel/1/1001/10001.html",
        )

    def test_chapter_title_content_and_next_link(self) -> None:
        html = render_chapter(BOOKS["1001"], "10001")
        page = P.parse_chapter(
            html,
            "http://www.b111.net/novel/1/1001/10001.html",
            book_title="測試之書",
            fallback_title="第一章 初見",
        )
        self.assertEqual(page.title, "第一章 初見")
        self.assertEqual(
            page.next_url,
            "http://www.b111.net/novel/1/1001/10002.html",
        )
        self.assertIn("這是一段測試正文。", page.content)
        self.assertIn("窗外下著雨，他翻開書頁。", page.content)
        self.assertNotIn("part1", page.content)
        self.assertNotIn("end`ende", page.content)
        self.assertNotIn("下一頁", page.content)

    def test_last_chapter_does_not_treat_directory_as_next_page(self) -> None:
        html = render_chapter(BOOKS["1001"], "10003")
        page = P.parse_chapter(
            html,
            "http://www.b111.net/novel/1/1001/10003.html",
            book_title="測試之書",
            fallback_title="終章",
        )
        self.assertEqual(page.title, "終章")
        self.assertIsNone(page.next_url)

    def test_chapter_without_next_navigation_is_not_ready(self) -> None:
        html = render_chapter_shell(BOOKS["1001"], "10001")
        with self.assertRaises(ChapterNotReadyError):
            P.parse_chapter(
                html,
                "http://www.b111.net/novel/1/1001/10001.html",
                book_title="測試之書",
                fallback_title="第一章 初見",
            )

    def test_chapter_with_next_navigation_but_empty_content_is_permanent_failure(self) -> None:
        html = render_chapter_shell(BOOKS["1001"], "10001", with_next=True)
        with self.assertRaises(P.ParseError) as context:
            P.parse_chapter(
                html,
                "http://www.b111.net/novel/1/1001/10001.html",
                book_title="測試之書",
                fallback_title="第一章 初見",
            )
        self.assertNotIsInstance(context.exception, ChapterNotReadyError)
        self.assertIn("正文", str(context.exception))

    def test_rank_page_books_and_ignores_chapter_links(self) -> None:
        html = render_rank()
        books = P.parse_book_list(html, "http://www.b111.net/toplist/allvisit.htm")
        self.assertEqual([book.title for book in books], ["測試之書", "雨夜手記"])
        self.assertEqual(
            [book.url for book in books],
            [
                "http://www.b111.net/book/1001.html",
                "http://www.b111.net/book/1002.html",
            ],
        )

    def test_category_names_are_all_present(self) -> None:
        html = render_browse_page("all", 1)
        categories = P.parse_categories(
            html, "http://www.b111.net/toplist/class_all.htm"
        )
        self.assertEqual(
            [category.name for category in categories],
            list(CATEGORIES.values()),
        )
        self.assertEqual(
            [category.id for category in categories],
            list(CATEGORIES.keys()),
        )
        self.assertEqual(
            categories[0].url,
            "http://www.b111.net/toplist/class_all.htm",
        )

    def test_rank_types_are_all_present(self) -> None:
        html = render_rank()
        rankings = P.parse_rank_types(
            html, "http://www.b111.net/toplist/allvisit.htm"
        )
        self.assertEqual(
            [ranking.name for ranking in rankings],
            list(RANKINGS.values()),
        )
        self.assertEqual(
            [ranking.id for ranking in rankings],
            list(RANKINGS.keys()),
        )
        self.assertEqual(
            rankings[0].url,
            "http://www.b111.net/toplist/allvisit.htm",
        )

    def test_ranking_page_books_and_pagination(self) -> None:
        first = P.parse_browse_page(
            render_rank(rank_id="weekvisit", page=1),
            "http://www.b111.net/toplist/weekvisit.htm",
        )
        self.assertEqual(first.page, 1)
        self.assertEqual(first.total_pages, 2)
        self.assertEqual(
            [book.title for book in first.books],
            ["測試之書", "雨夜手記"],
        )
        second = P.parse_browse_page(
            render_rank(rank_id="weekvisit", page=2),
            "http://www.b111.net/toplist/weekvisit_page_2.htm",
        )
        self.assertEqual(second.page, 2)
        self.assertEqual(second.total_pages, 2)
        self.assertEqual([book.title for book in second.books], ["雨夜手記"])

    def test_browse_page_books_info_and_pagination(self) -> None:
        first = P.parse_browse_page(
            render_browse_page("all", 1),
            "http://www.b111.net/toplist/class_all.htm",
        )
        self.assertEqual(first.category_id, "all")
        self.assertEqual(first.page, 1)
        self.assertEqual(first.total_pages, 2)
        self.assertEqual(len(first.books), 1)
        book = first.books[0]
        self.assertEqual(book.title, "測試之書")
        self.assertEqual(book.url, "http://www.b111.net/book/1001.html")
        self.assertEqual(book.latest_chapter, "終章")
        self.assertEqual(
            book.latest_url,
            "http://www.b111.net/novel/1/1001/index.html",
        )
        self.assertEqual(book.author, "作者甲")
        self.assertEqual(book.word_count, "12K")
        self.assertEqual(book.updated, "26-01-01")
        self.assertEqual(book.status, "已完結")

        second = P.parse_browse_page(
            render_browse_page("all", 2),
            "http://www.b111.net/toplist/class_all_page_2.htm",
        )
        self.assertEqual(second.page, 2)
        self.assertEqual(second.total_pages, 2)
        self.assertEqual(second.books[0].title, "雨夜手記")
        self.assertEqual(second.books[0].word_count, "9K")

    def test_latest_chapter_block_is_trimmed_before_full_list(self) -> None:
        chapters = [("1001", "第一章"), ("1002", "第二章"), ("1003", "第三章")]
        latest = "".join(
            f'<dd><a href="{chapter_id}.html">{title}</a></dd>'
            for chapter_id, title in reversed(chapters)
        )
        full = "".join(
            f'<dd><a href="{chapter_id}.html">{title}</a></dd>'
            for chapter_id, title in chapters
        )
        html = f"""
        <html><head><title>測試書_雲台書屋</title></head><body>
        <div id="list"><dl>
          <dt>《測試書》最新章節</dt>{latest}
          <dt>《測試書》正文</dt>{full}
        </dl></div>
        </body></html>
        """
        directory = P.parse_book_directory(
            html, "http://www.b111.net/novel/1/7777/index.html"
        )
        self.assertEqual([chapter.title for chapter in directory.chapters], ["第一章", "第二章", "第三章"])
        self.assertEqual(
            [chapter.url for chapter in directory.chapters],
            [
                "http://www.b111.net/novel/1/7777/1001.html",
                "http://www.b111.net/novel/1/7777/1002.html",
                "http://www.b111.net/novel/1/7777/1003.html",
            ],
        )

    def test_big5_page_decoding(self) -> None:
        raw = render_detail(BOOKS["1001"]).encode("big5hkscs")
        text, encoding = decode_html(raw)
        self.assertEqual(encoding, "big5hkscs")
        self.assertIn("測試之書", text)
        self.assertIn("雲台書屋", text)

    def test_url_helpers(self) -> None:
        self.assertEqual(
            book_scope("http://www.b111.net/novel/9/9337/index.html"),
            "/novel/9/9337/",
        )
        self.assertEqual(
            canonical_book_start_url("http://www.b111.net/novel/9/9337/2414413.html"),
            "http://www.b111.net/novel/9/9337/index.html",
        )
        self.assertTrue(is_book_detail_url("http://www.b111.net/book/9337.html"))
        self.assertTrue(is_book_source_url("http://www.b111.net/book/9337.html"))
        self.assertFalse(is_book_source_url("http://www.b111.net/toplist/allvisit.htm"))
        normalized = normalize_user_url(
            "www.b111.net/novel/9/9337/index.html", ("www.b111.net", "b111.net")
        )
        self.assertEqual(
            normalized, "http://www.b111.net/novel/9/9337/index.html"
        )
        with self.assertRaises(ValueError):
            normalize_user_url("http://example.com/book/1.html", ("www.b111.net", "b111.net"))
        self.assertEqual(
            build_paged_url("http://www.b111.net/toplist/class_all.htm", 1),
            "http://www.b111.net/toplist/class_all.htm",
        )
        self.assertEqual(
            build_paged_url("http://www.b111.net/toplist/class_all.htm", 3),
            "http://www.b111.net/toplist/class_all_page_3.htm",
        )


if __name__ == "__main__":
    unittest.main()
