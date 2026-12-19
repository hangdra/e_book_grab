from __future__ import annotations

import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator


def now_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def utc_minus(**kwargs: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(**kwargs)).isoformat(timespec="seconds")


_BOOK_FIELDS = {
    "source_url",
    "directory_url",
    "title",
    "author",
    "status",
    "total_chapters",
    "crawled_chapters",
    "word_count",
    "original_file",
    "simplified_file",
    "simplified_status",
    "simplified_error",
    "simplified_progress",
    "error",
    "completed_at",
}
_TASK_FIELDS = {
    "kind",
    "status",
    "book_id",
    "source_url",
    "progress",
    "message",
    "error",
    "finished_at",
}


class Database:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=15.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 15000")
        return connection

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        connection = self._connect()
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _initialize(self) -> None:
        with self._connection() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("PRAGMA synchronous = NORMAL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS books (
                    id TEXT PRIMARY KEY,
                    source_url TEXT NOT NULL,
                    directory_url TEXT NOT NULL UNIQUE,
                    title TEXT NOT NULL,
                    author TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    total_chapters INTEGER NOT NULL DEFAULT 0,
                    crawled_chapters INTEGER NOT NULL DEFAULT 0,
                    word_count INTEGER NOT NULL DEFAULT 0,
                    original_file TEXT,
                    simplified_file TEXT,
                    simplified_status TEXT NOT NULL DEFAULT 'none',
                    simplified_error TEXT,
                    simplified_progress REAL NOT NULL DEFAULT 0,
                    error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT
                );

                CREATE TABLE IF NOT EXISTS chapters (
                    book_id TEXT NOT NULL,
                    idx INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    url TEXT NOT NULL,
                    content TEXT,
                    word_count INTEGER NOT NULL DEFAULT 0,
                    crawled_at TEXT,
                    PRIMARY KEY (book_id, idx),
                    UNIQUE (book_id, url),
                    FOREIGN KEY (book_id) REFERENCES books(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    status TEXT NOT NULL,
                    book_id TEXT,
                    source_url TEXT,
                    progress REAL NOT NULL DEFAULT 0,
                    message TEXT NOT NULL DEFAULT '',
                    error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    finished_at TEXT
                );

                CREATE TABLE IF NOT EXISTS blocked_keywords (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    keyword TEXT NOT NULL UNIQUE,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS keyword_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS app_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS book_keyword_applications (
                    book_id TEXT PRIMARY KEY,
                    applied_at TEXT NOT NULL,
                    FOREIGN KEY (book_id) REFERENCES books(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS chapter_keyword_applications (
                    book_id TEXT NOT NULL,
                    idx INTEGER NOT NULL,
                    applied_at TEXT NOT NULL,
                    PRIMARY KEY (book_id, idx),
                    FOREIGN KEY (book_id, idx)
                        REFERENCES chapters(book_id, idx) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_chapters_book_idx
                    ON chapters(book_id, idx);
                CREATE INDEX IF NOT EXISTS idx_tasks_status_created
                    ON tasks(status, created_at);
                CREATE INDEX IF NOT EXISTS idx_tasks_book
                    ON tasks(book_id, created_at);
                """
            )

    # ------------------------------------------------------------------ 恢复
    def recover_interrupted(self) -> None:
        now = now_utc()
        with self._connection() as connection:
            active_tasks = connection.execute(
                "SELECT id, book_id FROM tasks WHERE status IN ('queued', 'running')"
            ).fetchall()
            if active_tasks:
                connection.execute(
                    """
                    UPDATE tasks
                       SET status = 'failed',
                           error = ?,
                           message = ?,
                           finished_at = ?,
                           updated_at = ?
                     WHERE status IN ('queued', 'running')
                    """,
                    (
                        "服务重启，任务已中断。",
                        "服务重启，任务已中断",
                        now,
                        now,
                    ),
                )

            books = connection.execute(
                "SELECT id, total_chapters, crawled_chapters FROM books "
                "WHERE status IN ('queued', 'crawling')"
            ).fetchall()
            paused_crawl_books = {
                row["book_id"]
                for row in connection.execute(
                    """
                    SELECT DISTINCT book_id FROM tasks
                     WHERE status = 'paused' AND kind = 'crawl'
                       AND book_id IS NOT NULL
                    """
                ).fetchall()
            }
            for book in books:
                if book["id"] in paused_crawl_books:
                    # 用户主动暂停的任务跨重启仍保持暂停，交给用户决定何时继续。
                    connection.execute(
                        "UPDATE books SET status = 'paused', updated_at = ? WHERE id = ?",
                        (now, book["id"]),
                    )
                    continue
                total = int(book["total_chapters"] or 0)
                crawled = int(book["crawled_chapters"] or 0)
                if total > 0 and crawled >= total:
                    connection.execute(
                        """
                        UPDATE books
                           SET status = 'completed', error = NULL,
                               completed_at = COALESCE(completed_at, ?), updated_at = ?
                         WHERE id = ?
                        """,
                        (now, now, book["id"]),
                    )
                else:
                    connection.execute(
                        """
                        UPDATE books
                           SET status = ?, error = ?, updated_at = ?
                         WHERE id = ?
                        """,
                        (
                            "partial" if crawled > 0 else "failed",
                            "上次爬取被中断，可点击「继续爬取」补齐章节。",
                            now,
                            book["id"],
                        ),
                    )

            paused_convert_books = {
                row["book_id"]
                for row in connection.execute(
                    """
                    SELECT DISTINCT book_id FROM tasks
                     WHERE status = 'paused' AND kind = 'convert'
                       AND book_id IS NOT NULL
                    """
                ).fetchall()
            }
            converting = connection.execute(
                "SELECT id FROM books WHERE simplified_status = 'converting'"
            ).fetchall()
            for book in converting:
                if book["id"] in paused_convert_books:
                    connection.execute(
                        """
                        UPDATE books
                           SET simplified_status = 'paused', updated_at = ?
                         WHERE id = ?
                        """,
                        (now, book["id"]),
                    )
                    continue
                connection.execute(
                    """
                    UPDATE books
                       SET simplified_status = 'failed',
                           simplified_error = COALESCE(simplified_error, ?),
                           simplified_progress = 0,
                           updated_at = ?
                     WHERE id = ?
                    """,
                    ("上次转换被中断，请重试。", now, book["id"]),
                )

    # ------------------------------------------------------------------ 任务
    def create_task(
        self,
        kind: str,
        *,
        book_id: str | None = None,
        source_url: str | None = None,
        message: str = "已加入队列",
    ) -> dict[str, Any]:
        task_id = uuid.uuid4().hex
        now = now_utc()
        with self._connection() as connection:
            connection.execute(
                """
                INSERT INTO tasks (id, kind, status, book_id, source_url, progress,
                                   message, error, created_at, updated_at, finished_at)
                VALUES (?, ?, 'queued', ?, ?, 0, ?, NULL, ?, ?, NULL)
                """,
                (task_id, kind, book_id, source_url, message, now, now),
            )
        return self.get_task(task_id)

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return dict(row) if row else None

    def update_task(self, task_id: str, **fields: Any) -> None:
        values = {key: value for key, value in fields.items() if key in _TASK_FIELDS}
        if not values:
            return
        values["updated_at"] = now_utc()
        assignments = ", ".join(f"{key} = ?" for key in values)
        with self._connection() as connection:
            connection.execute(
                f"UPDATE tasks SET {assignments} WHERE id = ?",
                [*values.values(), task_id],
            )

    def set_task_running(self, task_id: str, message: str = "正在执行") -> None:
        self.update_task(task_id, status="running", message=message)

    def claim_task(self, task_id: str, message: str = "正在执行") -> bool:
        """原子地把排队任务领为运行中；重复入队或已暂停/停止的任务会领取失败。"""
        now = now_utc()
        with self._connection() as connection:
            cursor = connection.execute(
                """
                UPDATE tasks
                   SET status = 'running', message = ?, updated_at = ?
                 WHERE id = ? AND status = 'queued'
                """,
                (message, now, task_id),
            )
            return cursor.rowcount > 0

    def finish_task(self, task_id: str, *, status: str, message: str, error: str | None = None) -> None:
        self.update_task(
            task_id,
            status=status,
            message=message,
            error=error,
            finished_at=now_utc(),
        )

    def list_active_tasks(self) -> list[dict[str, Any]]:
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT * FROM tasks
                 WHERE status IN ('queued', 'running', 'paused')
                 ORDER BY CASE status
                            WHEN 'running' THEN 0
                            WHEN 'queued' THEN 1
                            ELSE 2
                          END, created_at ASC
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def list_recent_tasks(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT * FROM tasks ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(row) for row in rows]

    def list_failed_tasks_since(self, since_iso: str, limit: int = 50) -> list[dict[str, Any]]:
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT * FROM tasks
                 WHERE status = 'failed'
                   AND COALESCE(finished_at, updated_at, created_at) >= ?
                 ORDER BY created_at DESC
                 LIMIT ?
                """,
                (since_iso, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def active_tasks_for_book(self, book_id: str) -> list[dict[str, Any]]:
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT * FROM tasks
                 WHERE book_id = ? AND status IN ('queued', 'running', 'paused')
                 ORDER BY created_at ASC
                """,
                (book_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def active_tasks_for_source(self, source_url: str) -> list[dict[str, Any]]:
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT * FROM tasks
                 WHERE source_url = ? AND status IN ('queued', 'running', 'paused')
                 ORDER BY created_at ASC
                """,
                (source_url,),
            ).fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------------------------ 书籍
    def find_book_by_source(self, source_url: str) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM books WHERE source_url = ? LIMIT 1", (source_url,)
            ).fetchone()
        return dict(row) if row else None

    def find_book_by_directory(self, directory_url: str) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM books WHERE directory_url = ? LIMIT 1", (directory_url,)
            ).fetchone()
        return dict(row) if row else None

    def get_book(self, book_id: str) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
        return dict(row) if row else None

    def list_books(self) -> list[dict[str, Any]]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT * FROM books ORDER BY created_at DESC, id DESC"
            ).fetchall()
        return [dict(row) for row in rows]

    def create_book(
        self,
        *,
        book_id: str,
        source_url: str,
        directory_url: str,
        title: str,
        author: str,
        status: str,
        original_file: str | None,
        chapters: list[dict[str, Any]],
    ) -> dict[str, Any]:
        now = now_utc()
        with self._connection() as connection:
            connection.execute(
                """
                INSERT INTO books (
                    id, source_url, directory_url, title, author, status,
                    total_chapters, crawled_chapters, word_count,
                    original_file, simplified_file, simplified_status,
                    simplified_error, simplified_progress, error,
                    created_at, updated_at, completed_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, 0, 0, ?, NULL, 'none', NULL, 0, NULL, ?, ?, NULL)
                """,
                (
                    book_id,
                    source_url,
                    directory_url,
                    title,
                    author,
                    status,
                    len(chapters),
                    original_file,
                    now,
                    now,
                ),
            )
            connection.executemany(
                """
                INSERT INTO chapters (book_id, idx, title, url, content, word_count, crawled_at)
                VALUES (?, ?, ?, ?, NULL, 0, NULL)
                """,
                [
                    (book_id, int(chapter["index"]), chapter["title"], chapter["url"])
                    for chapter in chapters
                ],
            )
        book = self.get_book(book_id)
        assert book is not None
        return book

    def update_book(self, book_id: str, **fields: Any) -> None:
        values = {key: value for key, value in fields.items() if key in _BOOK_FIELDS}
        if not values:
            return
        values["updated_at"] = now_utc()
        assignments = ", ".join(f"{key} = ?" for key in values)
        with self._connection() as connection:
            connection.execute(
                f"UPDATE books SET {assignments} WHERE id = ?",
                [*values.values(), book_id],
            )

    def add_chapters(self, book_id: str, chapters: list[dict[str, Any]]) -> int:
        """只追加新章节，保留已有章节和正文；返回实际新增数量。"""
        if not chapters:
            return 0
        now = now_utc()
        with self._connection() as connection:
            before = connection.execute(
                "SELECT COUNT(*) AS count FROM chapters WHERE book_id = ?",
                (book_id,),
            ).fetchone()["count"]
            connection.executemany(
                """
                INSERT OR IGNORE INTO chapters
                    (book_id, idx, title, url, content, word_count, crawled_at)
                VALUES (?, ?, ?, ?, NULL, 0, NULL)
                """,
                [
                    (book_id, int(chapter["idx"]), chapter["title"], chapter["url"])
                    for chapter in chapters
                ],
            )
            after = connection.execute(
                "SELECT COUNT(*) AS count FROM chapters WHERE book_id = ?",
                (book_id,),
            ).fetchone()["count"]
            if int(after) != int(before):
                connection.execute(
                    "UPDATE books SET total_chapters = ?, updated_at = ? WHERE id = ?",
                    (int(after), now, book_id),
                )
        return int(after) - int(before)

    def get_pending_chapters(self, book_id: str) -> list[dict[str, Any]]:
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT idx, title, url FROM chapters
                 WHERE book_id = ? AND content IS NULL
                 ORDER BY idx ASC
                """,
                (book_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def get_chapter_by_url(self, book_id: str, url: str) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT idx, title, url, content IS NOT NULL AS crawled
                  FROM chapters WHERE book_id = ? AND url = ?
                """,
                (book_id, url),
            ).fetchone()
        return dict(row) if row else None

    def get_chapter(
        self,
        book_id: str,
        idx: int,
        *,
        include_content: bool = False,
    ) -> dict[str, Any] | None:
        columns = (
            "idx, title, url, word_count, crawled_at, "
            "CASE WHEN content IS NOT NULL THEN 1 ELSE 0 END AS crawled"
        )
        if include_content:
            columns += ", content"
        with self._connection() as connection:
            row = connection.execute(
                f"SELECT {columns} FROM chapters WHERE book_id = ? AND idx = ?",
                (book_id, idx),
            ).fetchone()
        return dict(row) if row else None

    def get_all_chapters(self, book_id: str, *, include_content: bool = True) -> list[dict[str, Any]]:
        columns = (
            "idx, title, url, word_count, crawled_at, "
            "CASE WHEN content IS NOT NULL THEN 1 ELSE 0 END AS crawled"
        )
        if include_content:
            columns += ", content"
        with self._connection() as connection:
            rows = connection.execute(
                f"SELECT {columns} FROM chapters WHERE book_id = ? ORDER BY idx ASC",
                (book_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def save_chapter(
        self,
        book_id: str,
        idx: int,
        *,
        title: str,
        content: str,
        word_count: int,
        keyword_applied: bool = False,
    ) -> tuple[int, int]:
        """保存一章正文，并返回 (已爬取章节数, 总字数)。"""
        now = now_utc()
        with self._connection() as connection:
            connection.execute(
                """
                UPDATE chapters
                   SET title = ?, content = ?, word_count = ?, crawled_at = ?
                 WHERE book_id = ? AND idx = ?
                """,
                (title, content, word_count, now, book_id, idx),
            )
            row = connection.execute(
                """
                SELECT COALESCE(SUM(CASE WHEN content IS NOT NULL THEN 1 ELSE 0 END), 0) AS crawled,
                       COALESCE(SUM(CASE WHEN content IS NOT NULL THEN word_count ELSE 0 END), 0) AS words
                  FROM chapters WHERE book_id = ?
                """,
                (book_id,),
            ).fetchone()
            crawled = int(row["crawled"] or 0)
            words = int(row["words"] or 0)
            connection.execute(
                """
                UPDATE books
                   SET crawled_chapters = ?, word_count = ?, updated_at = ?
                 WHERE id = ?
                """,
                (crawled, words, now, book_id),
            )
            if keyword_applied:
                connection.execute(
                    """
                    INSERT INTO chapter_keyword_applications
                        (book_id, idx, applied_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(book_id, idx)
                    DO UPDATE SET applied_at = excluded.applied_at
                    """,
                    (book_id, idx, now),
                )
                connection.execute(
                    """
                    INSERT INTO book_keyword_applications (book_id, applied_at)
                    VALUES (?, ?)
                    ON CONFLICT(book_id)
                    DO UPDATE SET applied_at = excluded.applied_at
                    """,
                    (book_id, now),
                )
        return crawled, words

    # ------------------------------------------------------------------ 屏蔽关键词
    def list_keywords(self) -> list[dict[str, Any]]:
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT id, keyword, created_at
                  FROM blocked_keywords
                 ORDER BY id ASC
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def list_keyword_strings(self) -> list[str]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT keyword FROM blocked_keywords ORDER BY id ASC"
            ).fetchall()
        return [str(row["keyword"]) for row in rows]

    def find_keyword(self, keyword: str) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT id, keyword, created_at
                  FROM blocked_keywords
                 WHERE keyword = ?
                 LIMIT 1
                """,
                (keyword,),
            ).fetchone()
        return dict(row) if row else None

    def add_keyword(self, keyword: str) -> dict[str, Any]:
        now = now_utc()
        with self._connection() as connection:
            cursor = connection.execute(
                """
                INSERT INTO blocked_keywords (keyword, created_at)
                VALUES (?, ?)
                """,
                (keyword, now),
            )
            keyword_id = int(cursor.lastrowid)
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT id, keyword, created_at
                  FROM blocked_keywords
                 WHERE id = ?
                """,
                (keyword_id,),
            ).fetchone()
        assert row is not None
        return dict(row)

    def delete_keyword(self, keyword_id: int) -> bool:
        with self._connection() as connection:
            cursor = connection.execute(
                "DELETE FROM blocked_keywords WHERE id = ?",
                (keyword_id,),
            )
            return cursor.rowcount > 0

    def get_keyword_download_enabled(self) -> bool:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT value FROM keyword_settings WHERE key = ?",
                ("download_enabled",),
            ).fetchone()
        return bool(row and row["value"] == "1")

    def get_app_setting(self, key: str) -> str | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT value FROM app_settings WHERE key = ?",
                (key,),
            ).fetchone()
        return str(row["value"]) if row else None

    def set_app_setting(self, key: str, value: str) -> None:
        with self._connection() as connection:
            connection.execute(
                """
                INSERT INTO app_settings (key, value)
                VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, value),
            )

    def set_keyword_download_enabled(self, enabled: bool) -> None:
        with self._connection() as connection:
            connection.execute(
                """
                INSERT INTO keyword_settings (key, value)
                VALUES ('download_enabled', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                ("1" if enabled else "0",),
            )

    def keyword_application_counts(self) -> dict[str, int]:
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT
                    (SELECT COUNT(*) FROM book_keyword_applications) AS applied_books,
                    (SELECT COUNT(*) FROM chapter_keyword_applications) AS applied_chapters
                """
            ).fetchone()
        return {
            "applied_books": int(row["applied_books"] or 0),
            "applied_chapters": int(row["applied_chapters"] or 0),
        }

    def keyword_filter_context(self, book_id: str) -> tuple[list[str], bool]:
        """返回当前关键词，以及这篇文章是否需要继续应用屏蔽词。"""
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT keyword FROM blocked_keywords ORDER BY id ASC"
            ).fetchall()
            keywords = [str(row["keyword"]) for row in rows]
            if not keywords:
                return [], False
            setting = connection.execute(
                "SELECT value FROM keyword_settings WHERE key = ?",
                ("download_enabled",),
            ).fetchone()
            book_row = connection.execute(
                "SELECT 1 FROM book_keyword_applications WHERE book_id = ?",
                (book_id,),
            ).fetchone()
        enabled = bool(
            (setting and setting["value"] == "1") or book_row is not None
        )
        return keywords, enabled

    def mark_book_keyword_applied(self, book_id: str) -> None:
        now = now_utc()
        with self._connection() as connection:
            connection.execute(
                """
                INSERT INTO book_keyword_applications (book_id, applied_at)
                VALUES (?, ?)
                ON CONFLICT(book_id)
                DO UPDATE SET applied_at = excluded.applied_at
                """,
                (book_id, now),
            )

    def mark_chapter_keyword_applied(self, book_id: str, idx: int) -> None:
        now = now_utc()
        with self._connection() as connection:
            connection.execute(
                """
                INSERT INTO chapter_keyword_applications
                    (book_id, idx, applied_at)
                VALUES (?, ?, ?)
                ON CONFLICT(book_id, idx)
                DO UPDATE SET applied_at = excluded.applied_at
                """,
                (book_id, idx, now),
            )

    def get_applied_keyword_chapter_indexes(self, book_id: str) -> set[int]:
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT idx
                  FROM chapter_keyword_applications
                 WHERE book_id = ?
                """,
                (book_id,),
            ).fetchall()
        return {int(row["idx"]) for row in rows}

    def save_keyword_filter_results(
        self,
        book_id: str,
        changes: list[tuple[int, str, int]],
        processed_indexes: list[int],
    ) -> tuple[int, int]:
        """批量保存过滤结果，并记录已经处理过的章节和书籍。"""
        if not changes and not processed_indexes:
            return 0, 0
        now = now_utc()
        with self._connection() as connection:
            if changes:
                connection.executemany(
                    """
                    UPDATE chapters
                       SET content = ?, word_count = ?
                     WHERE book_id = ? AND idx = ?
                    """,
                    [
                        (content, word_count, book_id, idx)
                        for idx, content, word_count in changes
                    ],
                )
            if processed_indexes:
                connection.executemany(
                    """
                    INSERT INTO chapter_keyword_applications
                        (book_id, idx, applied_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(book_id, idx)
                    DO UPDATE SET applied_at = excluded.applied_at
                    """,
                    [(book_id, idx, now) for idx in processed_indexes],
                )
                connection.execute(
                    """
                    INSERT INTO book_keyword_applications (book_id, applied_at)
                    VALUES (?, ?)
                    ON CONFLICT(book_id)
                    DO UPDATE SET applied_at = excluded.applied_at
                    """,
                    (book_id, now),
                )
            row = connection.execute(
                """
                SELECT COALESCE(SUM(CASE WHEN content IS NOT NULL THEN 1 ELSE 0 END), 0) AS crawled,
                       COALESCE(SUM(CASE WHEN content IS NOT NULL THEN word_count ELSE 0 END), 0) AS words
                  FROM chapters WHERE book_id = ?
                """,
                (book_id,),
            ).fetchone()
            crawled = int(row["crawled"] or 0)
            words = int(row["words"] or 0)
            if changes:
                connection.execute(
                    """
                    UPDATE books
                       SET crawled_chapters = ?, word_count = ?, updated_at = ?
                     WHERE id = ?
                    """,
                    (crawled, words, now, book_id),
                )
        return crawled, words

    def stats(self) -> dict[str, int]:
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT COUNT(*) AS book_count,
                       COALESCE(SUM(crawled_chapters), 0) AS chapters,
                       COALESCE(SUM(word_count), 0) AS words,
                       COALESCE(SUM(CASE WHEN simplified_status = 'done' THEN 1 ELSE 0 END), 0) AS simplified,
                       COALESCE(SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END), 0) AS completed,
                       COALESCE(SUM(CASE WHEN status IN ('queued', 'crawling') THEN 1 ELSE 0 END), 0) AS processing
                  FROM books
                """
            ).fetchone()
        return {key: int(row[key] or 0) for key in row.keys()}

    def delete_book(self, book_id: str) -> bool:
        with self._connection() as connection:
            cursor = connection.execute("DELETE FROM books WHERE id = ?", (book_id,))
            connection.execute("DELETE FROM tasks WHERE book_id = ?", (book_id,))
            return cursor.rowcount > 0
