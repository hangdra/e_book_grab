from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator

from .narration import SCHEMA as NARRATION_SCHEMA


def now_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


_PRECISE_TIME_LOCK = threading.Lock()
_LAST_PRECISE_TIME: datetime | None = None


def now_utc_precise() -> str:
    """微秒级 UTC 时间，用于章节「最后修改时间」和脚本「最后执行时间」。

    这些时间要按字符串直接比较大小，所以同一进程里连续取时间时保证严格
    递增（同一微秒内取两次就往后加 1 微秒），避免「刚执行完脚本」和「刚
    修改完章节」落在同一秒 / 同一微秒而比较错误。
    """
    global _LAST_PRECISE_TIME
    with _PRECISE_TIME_LOCK:
        current = datetime.now(timezone.utc)
        if _LAST_PRECISE_TIME is not None and current <= _LAST_PRECISE_TIME:
            current = _LAST_PRECISE_TIME + timedelta(microseconds=1)
        _LAST_PRECISE_TIME = current
        return current.isoformat(timespec="microseconds")


def utc_minus(**kwargs: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(**kwargs)).isoformat(timespec="seconds")


_BOOK_FIELDS = {
    "source_url",
    "directory_url",
    "title",
    "author",
    "intro",
    "published_at",
    "status",
    "total_chapters",
    "crawled_chapters",
    "word_count",
    "original_file",
    "simplified_file",
    "simplified_status",
    "simplified_error",
    "simplified_progress",
    "simplified_provider",
    "original_simplified",
    "serial_status",
    "error",
    "completed_at",
}
_TASK_FIELDS = {
    "kind",
    "status",
    "book_id",
    "source_url",
    "title",
    "serial_status",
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

    def _migrate_chapter_storage(self, connection: sqlite3.Connection) -> None:
        """把旧的「卷 / 章混在一张表里」的结构迁到分表结构。

        旧表用 (book_id, idx) 作为主键，卷也占 idx；新表把卷放进 volumes，
        章放进 chapters（seq 是 1..N 的章节序号），正文放进 chapter_contents。
        legacy_idx 保留给现有 API 调用方当稳定定位号，不再在页面上显示成序号。
        这个迁移只做一次：已有 seq 列就跳过。
        """
        columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(chapters)").fetchall()
        }
        if not columns or "seq" in columns:
            return
        if not connection.in_transaction:
            connection.execute("BEGIN IMMEDIATE")
        if "kind" not in columns:
            connection.execute(
                "ALTER TABLE chapters ADD COLUMN kind TEXT NOT NULL DEFAULT 'chapter'"
            )
        if "volume_title_override" not in columns:
            connection.execute(
                "ALTER TABLE chapters ADD COLUMN volume_title_override TEXT"
            )
        keyword_rows: list[tuple[str, int, str]] = []
        tables = {
            row["name"]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        if "chapter_keyword_applications" in tables:
            keyword_columns = {
                row["name"]
                for row in connection.execute(
                    "PRAGMA table_info(chapter_keyword_applications)"
                ).fetchall()
            }
            if "book_id" in keyword_columns and "idx" in keyword_columns:
                keyword_rows = [
                    (str(row["book_id"]), int(row["idx"]), str(row["applied_at"]))
                    for row in connection.execute(
                        "SELECT book_id, idx, applied_at FROM chapter_keyword_applications"
                    ).fetchall()
                ]
        old_rows = [
            dict(row)
            for row in connection.execute(
                """
                SELECT book_id, idx, title, url, COALESCE(kind, 'chapter') AS kind,
                       content, word_count, crawled_at, volume_title_override
                  FROM chapters
                 ORDER BY book_id, idx
                """
            ).fetchall()
        ]
        connection.execute("DROP INDEX IF EXISTS idx_chapters_book_idx")
        connection.execute("DROP TABLE IF EXISTS chapter_keyword_applications")
        connection.execute("ALTER TABLE chapters RENAME TO chapters_legacy_v1")
        for statement in (
            """
            CREATE TABLE volumes (
                id INTEGER PRIMARY KEY,
                book_id TEXT NOT NULL,
                legacy_idx INTEGER NOT NULL,
                seq INTEGER NOT NULL,
                title TEXT NOT NULL,
                url TEXT NOT NULL DEFAULT '',
                crawled_at TEXT,
                title_updated_at TEXT,
                UNIQUE (book_id, legacy_idx),
                UNIQUE (book_id, seq),
                FOREIGN KEY (book_id) REFERENCES books(id) ON DELETE CASCADE
            )
            """,
            """
            CREATE TABLE chapters (
                id INTEGER PRIMARY KEY,
                book_id TEXT NOT NULL,
                legacy_idx INTEGER NOT NULL,
                seq INTEGER NOT NULL,
                volume_id INTEGER,
                title TEXT NOT NULL,
                url TEXT NOT NULL,
                word_count INTEGER NOT NULL DEFAULT 0,
                crawled_at TEXT,
                volume_title_override TEXT,
                title_updated_at TEXT,
                content_updated_at TEXT,
                UNIQUE (book_id, legacy_idx),
                UNIQUE (book_id, seq),
                UNIQUE (book_id, url),
                FOREIGN KEY (book_id) REFERENCES books(id) ON DELETE CASCADE,
                FOREIGN KEY (volume_id) REFERENCES volumes(id) ON DELETE SET NULL
            )
            """,
            """
            CREATE TABLE chapter_contents (
                chapter_id INTEGER PRIMARY KEY,
                content TEXT NOT NULL,
                simplified TEXT,
                simplified_at TEXT,
                FOREIGN KEY (chapter_id) REFERENCES chapters(id) ON DELETE CASCADE
            )
            """,
            """
            CREATE TABLE chapter_keyword_applications (
                chapter_id INTEGER PRIMARY KEY,
                applied_at TEXT NOT NULL,
                FOREIGN KEY (chapter_id) REFERENCES chapters(id) ON DELETE CASCADE
            )
            """,
            "CREATE INDEX idx_chapters_book_seq ON chapters(book_id, seq)",
        ):
            connection.execute(statement)
        volume_seq: dict[str, int] = {}
        chapter_seq: dict[str, int] = {}
        current_volume: dict[str, int | None] = {}
        chapter_ids: dict[tuple[str, int], int] = {}
        for row in old_rows:
            book_id = str(row["book_id"])
            old_idx = int(row["idx"])
            if row["kind"] == "volume":
                next_seq = volume_seq.get(book_id, 0) + 1
                volume_seq[book_id] = next_seq
                cursor = connection.execute(
                    """
                    INSERT INTO volumes (
                        book_id, legacy_idx, seq, title, url, crawled_at,
                        title_updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        book_id,
                        old_idx,
                        next_seq,
                        row["title"],
                        row["url"] or "",
                        row["crawled_at"],
                        row["crawled_at"],
                    ),
                )
                current_volume[book_id] = int(cursor.lastrowid)
                continue
            next_seq = chapter_seq.get(book_id, 0) + 1
            chapter_seq[book_id] = next_seq
            cursor = connection.execute(
                """
                INSERT INTO chapters (
                    book_id, legacy_idx, seq, volume_id, title, url,
                    word_count, crawled_at, volume_title_override,
                    title_updated_at, content_updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    book_id,
                    old_idx,
                    next_seq,
                    current_volume.get(book_id),
                    row["title"],
                    row["url"],
                    int(row["word_count"] or 0),
                    row["crawled_at"],
                    row["volume_title_override"],
                    row["crawled_at"],
                    row["crawled_at"],
                ),
            )
            chapter_id = int(cursor.lastrowid)
            chapter_ids[(book_id, old_idx)] = chapter_id
            if row["content"] is not None:
                connection.execute(
                    "INSERT INTO chapter_contents (chapter_id, content) VALUES (?, ?)",
                    (chapter_id, row["content"]),
                )
        for book_id, old_idx, applied_at in keyword_rows:
            chapter_id = chapter_ids.get((book_id, old_idx))
            if chapter_id is None:
                continue
            connection.execute(
                """
                INSERT OR IGNORE INTO chapter_keyword_applications
                    (chapter_id, applied_at)
                VALUES (?, ?)
                """,
                (chapter_id, applied_at),
            )
        connection.execute("DROP TABLE chapters_legacy_v1")

    def _initialize(self) -> None:
        with self._connection() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("PRAGMA synchronous = NORMAL")
            self._migrate_chapter_storage(connection)
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS replacement_history (
                    id INTEGER PRIMARY KEY, mode TEXT NOT NULL, pattern TEXT NOT NULL,
                    replacement TEXT NOT NULL, note TEXT NOT NULL DEFAULT '',
                    last_used TEXT NOT NULL, use_seq INTEGER NOT NULL UNIQUE,
                    UNIQUE(mode, pattern, replacement)
                );
                CREATE TABLE IF NOT EXISTS books (
                    id TEXT PRIMARY KEY,
                    source_url TEXT NOT NULL,
                    directory_url TEXT NOT NULL UNIQUE,
                    title TEXT NOT NULL,
                    author TEXT NOT NULL DEFAULT '',
                    intro TEXT NOT NULL DEFAULT '',
                    published_at TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    total_chapters INTEGER NOT NULL DEFAULT 0,
                    crawled_chapters INTEGER NOT NULL DEFAULT 0,
                    word_count INTEGER NOT NULL DEFAULT 0,
                    original_file TEXT,
                    simplified_file TEXT,
                    simplified_status TEXT NOT NULL DEFAULT 'none',
                    simplified_error TEXT,
                    simplified_progress REAL NOT NULL DEFAULT 0,
                    simplified_provider TEXT,
                    original_simplified INTEGER NOT NULL DEFAULT 0,
                    serial_status TEXT NOT NULL DEFAULT 'unknown',
                    error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT
                );

                CREATE TABLE IF NOT EXISTS volumes (
                    id INTEGER PRIMARY KEY,
                    book_id TEXT NOT NULL,
                    legacy_idx INTEGER NOT NULL,
                    seq INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    url TEXT NOT NULL DEFAULT '',
                    crawled_at TEXT,
                    title_updated_at TEXT,
                    UNIQUE (book_id, legacy_idx),
                    UNIQUE (book_id, seq),
                    FOREIGN KEY (book_id) REFERENCES books(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS chapters (
                    id INTEGER PRIMARY KEY,
                    book_id TEXT NOT NULL,
                    legacy_idx INTEGER NOT NULL,
                    seq INTEGER NOT NULL,
                    volume_id INTEGER,
                    title TEXT NOT NULL,
                    url TEXT NOT NULL,
                    word_count INTEGER NOT NULL DEFAULT 0,
                    crawled_at TEXT,
                    volume_title_override TEXT,
                    simplified_title TEXT,
                    title_updated_at TEXT,
                    content_updated_at TEXT,
                    UNIQUE (book_id, legacy_idx),
                    UNIQUE (book_id, seq),
                    UNIQUE (book_id, url),
                    FOREIGN KEY (book_id) REFERENCES books(id) ON DELETE CASCADE,
                    FOREIGN KEY (volume_id) REFERENCES volumes(id) ON DELETE SET NULL
                );

                CREATE TABLE IF NOT EXISTS chapter_contents (
                    chapter_id INTEGER PRIMARY KEY,
                    content TEXT NOT NULL,
                    simplified TEXT,
                    simplified_at TEXT,
                    FOREIGN KEY (chapter_id) REFERENCES chapters(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS canonical_aliases (
                    alias TEXT PRIMARY KEY, work_id TEXT NOT NULL, source TEXT NOT NULL,
                    FOREIGN KEY (work_id) REFERENCES books(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS canonical_identity (
                    work_id TEXT PRIMARY KEY, book_md5 TEXT NOT NULL, revision TEXT NOT NULL,
                    file_md5 TEXT NOT NULL, text_md5 TEXT NOT NULL, size INTEGER NOT NULL,
                    algorithm TEXT NOT NULL,
                    FOREIGN KEY (work_id) REFERENCES books(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS canonical_split_overrides (
                    work_id TEXT PRIMARY KEY, proof TEXT NOT NULL, contract TEXT NOT NULL, remote_revision TEXT NOT NULL,
                    FOREIGN KEY (work_id) REFERENCES canonical_identity(work_id) ON DELETE CASCADE
                );
                -- A body change invalidates the current identity in this same
                -- transaction. Existing precisely bound TTS works also receive
                -- one durable, coalescing registration request. No network or
                -- old-version mutation is performed inside a SQLite trigger.
                CREATE INDEX IF NOT EXISTS canonical_alias_work_source ON canonical_aliases(work_id,source);
                CREATE TABLE IF NOT EXISTS canonical_tts_sync (
                    work_id TEXT PRIMARY KEY, generation INTEGER NOT NULL,
                    previous_md5 TEXT NOT NULL, previous_revision TEXT NOT NULL,
                    requested_at REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                    retry_at REAL NOT NULL DEFAULT 0, last_error TEXT,
                    FOREIGN KEY (work_id) REFERENCES books(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS canonical_tts_sync_due ON canonical_tts_sync(retry_at,requested_at);
                CREATE TRIGGER IF NOT EXISTS canonical_tts_identity_invalidated
                   AFTER DELETE ON canonical_identity
                   WHEN EXISTS(SELECT 1 FROM books WHERE id=OLD.work_id)
                    AND EXISTS(SELECT 1 FROM canonical_aliases WHERE work_id=OLD.work_id AND source='tts' AND substr(alias,1,7)='tts:bk_' AND length(alias)=39 AND substr(alias,8) NOT GLOB '*[^0-9a-f]*')
                   BEGIN
                     INSERT INTO canonical_tts_sync(work_id,generation,previous_md5,previous_revision,requested_at,attempts,retry_at,last_error)
                       VALUES(OLD.work_id,1,OLD.book_md5,OLD.revision,CAST(strftime('%s','now') AS REAL),0,0,NULL)
                       ON CONFLICT(work_id) DO UPDATE SET generation=canonical_tts_sync.generation+1,
                         requested_at=excluded.requested_at,attempts=0,retry_at=0,last_error=NULL;
                   END;
                CREATE TRIGGER IF NOT EXISTS canonical_books_title
                   AFTER UPDATE OF title ON books WHEN OLD.title IS NOT NEW.title
                   BEGIN DELETE FROM canonical_identity WHERE work_id = NEW.id; END;
                CREATE TRIGGER IF NOT EXISTS canonical_chapters_insert
                   AFTER INSERT ON chapters
                   BEGIN DELETE FROM canonical_identity WHERE work_id = NEW.book_id; END;
                CREATE TRIGGER IF NOT EXISTS canonical_chapters_update
                   AFTER UPDATE ON chapters WHEN OLD.title IS NOT NEW.title OR OLD.legacy_idx IS NOT NEW.legacy_idx OR OLD.volume_id IS NOT NEW.volume_id OR OLD.volume_title_override IS NOT NEW.volume_title_override OR OLD.seq IS NOT NEW.seq
                   BEGIN DELETE FROM canonical_identity WHERE work_id = NEW.book_id; END;
                CREATE TRIGGER IF NOT EXISTS canonical_chapters_delete
                   AFTER DELETE ON chapters
                   BEGIN DELETE FROM canonical_identity WHERE work_id = OLD.book_id; END;
                CREATE TRIGGER IF NOT EXISTS canonical_volumes_insert
                   AFTER INSERT ON volumes
                   BEGIN DELETE FROM canonical_identity WHERE work_id = NEW.book_id; END;
                CREATE TRIGGER IF NOT EXISTS canonical_volumes_update
                   AFTER UPDATE ON volumes WHEN OLD.title IS NOT NEW.title OR OLD.legacy_idx IS NOT NEW.legacy_idx OR OLD.seq IS NOT NEW.seq
                   BEGIN DELETE FROM canonical_identity WHERE work_id = NEW.book_id; END;
                CREATE TRIGGER IF NOT EXISTS canonical_volumes_delete
                   AFTER DELETE ON volumes
                   BEGIN DELETE FROM canonical_identity WHERE work_id = OLD.book_id; END;
                CREATE TRIGGER IF NOT EXISTS canonical_chapter_contents_insert
                   AFTER INSERT ON chapter_contents
                   BEGIN DELETE FROM canonical_identity WHERE work_id = (SELECT book_id FROM chapters WHERE id = NEW.chapter_id); END;
                CREATE TRIGGER IF NOT EXISTS canonical_chapter_contents_update
                   AFTER UPDATE ON chapter_contents WHEN OLD.content IS NOT NEW.content
                   BEGIN DELETE FROM canonical_identity WHERE work_id = (SELECT book_id FROM chapters WHERE id = NEW.chapter_id); END;
                CREATE TRIGGER IF NOT EXISTS canonical_chapter_contents_delete
                   AFTER DELETE ON chapter_contents
                   BEGIN DELETE FROM canonical_identity WHERE work_id = (SELECT book_id FROM chapters WHERE id = OLD.chapter_id); END;
                -- 简体转换的断点也放在数据库里，不再把转换到一半的正文写进
                -- books/<id>/.simplified.partial.txt 这类临时 TXT 文件。
                CREATE TABLE IF NOT EXISTS simplified_checkpoints (
                    book_id TEXT PRIMARY KEY,
                    source_digest TEXT NOT NULL,
                    source_chars INTEGER NOT NULL,
                    segment_count INTEGER NOT NULL,
                    next_segment INTEGER NOT NULL,
                    converted_chars INTEGER NOT NULL,
                    provider_chars TEXT NOT NULL DEFAULT '{}',
                    partial_text TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY (book_id) REFERENCES books(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    status TEXT NOT NULL,
                    book_id TEXT,
                    source_url TEXT,
                    title TEXT,
                    serial_status TEXT,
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
                    chapter_id INTEGER PRIMARY KEY,
                    applied_at TEXT NOT NULL,
                    FOREIGN KEY (chapter_id)
                        REFERENCES chapters(id) ON DELETE CASCADE
                );

                -- 正文脚本在每一章上的最后执行时间。章节正文 / 标题真正修改
                -- 时 chapters.content_updated_at / title_updated_at 会更新，
                -- 执行时间比对应更新时间新，就跳过这个脚本（已是最新结果）。
                CREATE TABLE IF NOT EXISTS chapter_content_script_runs (
                    chapter_id INTEGER NOT NULL,
                    script_name TEXT NOT NULL,
                    last_run_at TEXT NOT NULL,
                    PRIMARY KEY (chapter_id, script_name),
                    FOREIGN KEY (chapter_id)
                        REFERENCES chapters(id) ON DELETE CASCADE
                );

                -- 卷章标题脚本一次处理整本书的全部标题，所以最后执行时间按书
                -- 记录。比较的是书里所有章节名 / 卷名里最新的 title_updated_at。
                CREATE TABLE IF NOT EXISTS book_title_script_runs (
                    book_id TEXT NOT NULL,
                    script_name TEXT NOT NULL,
                    last_run_at TEXT NOT NULL,
                    PRIMARY KEY (book_id, script_name),
                    FOREIGN KEY (book_id) REFERENCES books(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_chapters_book_seq
                    ON chapters(book_id, seq);
                CREATE INDEX IF NOT EXISTS idx_tasks_status_created
                    ON tasks(status, created_at);
                CREATE INDEX IF NOT EXISTS idx_tasks_book
                    ON tasks(book_id, created_at);

                CREATE VIEW IF NOT EXISTS book_stats AS
                SELECT b.id AS book_id,
                       COUNT(c.id) AS total_chapters,
                       COUNT(cc.chapter_id) AS crawled_chapters,
                       COALESCE(SUM(c.word_count), 0) AS word_count
                  FROM books b
                  LEFT JOIN chapters c ON c.book_id = b.id
                  LEFT JOIN chapter_contents cc ON cc.chapter_id = c.id
                 GROUP BY b.id;
                """
            )
            # 旧版数据库没有记录简体版使用的翻译接口；补列后旧书留空，
            # 前端会把空值当作「与当前默认翻译相同」处理。
            book_columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(books)").fetchall()
            }
            if "simplified_provider" not in book_columns:
                connection.execute(
                    "ALTER TABLE books ADD COLUMN simplified_provider TEXT"
                )
            # 原文是否本身就是简体：下载完成后由服务判断，命中时跳过翻译。
            if "original_simplified" not in book_columns:
                connection.execute(
                    "ALTER TABLE books ADD COLUMN original_simplified INTEGER NOT NULL DEFAULT 0"
                )
            # 连载状态：unknown / ongoing / completed，可由用户手动修改。
            if "serial_status" not in book_columns:
                connection.execute(
                    "ALTER TABLE books ADD COLUMN serial_status TEXT NOT NULL DEFAULT 'unknown'"
                )
            # 作品简介和站点显示的发布时间（例如努努书坊目录页的「内容简介」「发布时间」）。
            if "intro" not in book_columns:
                connection.execute(
                    "ALTER TABLE books ADD COLUMN intro TEXT NOT NULL DEFAULT ''"
                )
            if "published_at" not in book_columns:
                connection.execute(
                    "ALTER TABLE books ADD COLUMN published_at TEXT NOT NULL DEFAULT ''"
                )
            task_columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(tasks)").fetchall()
            }
            if "title" not in task_columns:
                connection.execute("ALTER TABLE tasks ADD COLUMN title TEXT")
            if "serial_status" not in task_columns:
                connection.execute("ALTER TABLE tasks ADD COLUMN serial_status TEXT")
            chapter_columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(chapters)").fetchall()
            }
            # 给没有卷条目的书单独填写卷名：只覆盖这一章的卷名，不改其它章节。
            if "volume_title_override" not in chapter_columns:
                connection.execute(
                    "ALTER TABLE chapters ADD COLUMN volume_title_override TEXT"
                )
            # 简体转换时翻译接口给出的章节标题，供简体下载按原样组装。
            if "simplified_title" not in chapter_columns:
                connection.execute(
                    "ALTER TABLE chapters ADD COLUMN simplified_title TEXT"
                )
            # 「电子书章节的最后更新时间」按 正文 / 章节名 / 卷名 分别记录；
            # 只有对应内容真的变化时才写入，单纯执行脚本、重新保存相同内容
            # 都不算修改。
            if "title_updated_at" not in chapter_columns:
                connection.execute(
                    "ALTER TABLE chapters ADD COLUMN title_updated_at TEXT"
                )
            if "content_updated_at" not in chapter_columns:
                connection.execute(
                    "ALTER TABLE chapters ADD COLUMN content_updated_at TEXT"
                )
            volume_columns = {
                row["name"]
                for row in connection.execute(
                    "PRAGMA table_info(volumes)"
                ).fetchall()
            }
            if "title_updated_at" not in volume_columns:
                connection.execute(
                    "ALTER TABLE volumes ADD COLUMN title_updated_at TEXT"
                )
            # 旧数据库没有更新时间：用已知的最后保存时间 / 建书时间补一个
            # 初始值，而不是把迁移这一刻记成「刚修改」。
            connection.execute(
                """
                UPDATE chapters
                   SET title_updated_at = COALESCE(
                           title_updated_at, crawled_at,
                           (SELECT created_at FROM books
                             WHERE books.id = chapters.book_id)
                       ),
                       content_updated_at = COALESCE(
                           content_updated_at, crawled_at,
                           (SELECT created_at FROM books
                             WHERE books.id = chapters.book_id)
                       )
                """
            )
            connection.execute(
                """
                UPDATE volumes
                   SET title_updated_at = COALESCE(
                           title_updated_at, crawled_at,
                           (SELECT created_at FROM books
                             WHERE books.id = volumes.book_id)
                       )
                """
            )
            content_columns = {
                row["name"]
                for row in connection.execute(
                    "PRAGMA table_info(chapter_contents)"
                ).fetchall()
            }
            if "simplified" not in content_columns:
                connection.execute(
                    "ALTER TABLE chapter_contents ADD COLUMN simplified TEXT"
                )
            if "simplified_at" not in content_columns:
                connection.execute(
                    "ALTER TABLE chapter_contents ADD COLUMN simplified_at TEXT"
                )
            connection.executescript(NARRATION_SCHEMA)
            # 旧版本把卷条目也算进了 total_chapters / crawled_chapters，而
            # 目录接口和页面只把真正的章节当章。这里按同一口径重算已有书，
            # 避免书卡片上的总数和章节管理里的数量不一致。
            connection.execute(
                """
                UPDATE books
                   SET total_chapters = (
                           SELECT COUNT(*) FROM chapters c
                            WHERE c.book_id = books.id
                       ),
                       crawled_chapters = (
                           SELECT COUNT(*) FROM chapters c
                            WHERE c.book_id = books.id
                              AND EXISTS (
                                  SELECT 1 FROM chapter_contents cc
                                   WHERE cc.chapter_id = c.id
                              )
                       ),
                       word_count = (
                           SELECT COALESCE(SUM(c.word_count), 0) FROM chapters c
                            WHERE c.book_id = books.id
                       )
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
                           updated_at = ?
                     WHERE id = ?
                    """,
                    (
                        "上次转换被中断，已完成的章节会保留，请点击「重试转换」继续。",
                        now,
                        book["id"],
                    ),
                )

    # ------------------------------------------------------------------ 任务
    def create_task(
        self,
        kind: str,
        *,
        book_id: str | None = None,
        source_url: str | None = None,
        title: str | None = None,
        serial_status: str | None = None,
        message: str = "已加入队列",
    ) -> dict[str, Any]:
        task_id = uuid.uuid4().hex
        now = now_utc()
        with self._connection() as connection:
            connection.execute(
                """
                INSERT INTO tasks (id, kind, status, book_id, source_url, progress,
                                   title, serial_status, message, error, created_at, updated_at,
                                   finished_at)
                VALUES (?, ?, 'queued', ?, ?, 0, ?, ?, ?, NULL, ?, ?, NULL)
                """,
                (
                    task_id,
                    kind,
                    book_id,
                    source_url,
                    title,
                    serial_status,
                    message,
                    now,
                    now,
                ),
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
        """列出未结束任务，并保持固定的创建顺序。

        暂停/继续只改 status，不改 created_at；如果排序里带 status，任务就会
        在「进行中 / 排队中 / 已暂停」之间来回跳到列表后面。这里始终按创建
        先后排序，rowid 用来兜底同一秒内创建的任务。
        """
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT * FROM tasks
                 WHERE status IN ('queued', 'running', 'paused')
                 ORDER BY created_at ASC, rowid ASC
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

    def original_revisions(self) -> dict[str, list]:
        """只读取版本信息，不加载章节正文。章节修改时间精确到微秒。"""
        with self._connection() as connection:
            rows = connection.execute("""
                SELECT b.id, b.updated_at, b.crawled_chapters, b.word_count,
                       COUNT(c.id), MAX(c.title_updated_at), MAX(c.content_updated_at),
                       (SELECT MAX(v.title_updated_at) FROM volumes v WHERE v.book_id=b.id)
                  FROM books b JOIN chapters c ON c.book_id=b.id
                 WHERE b.crawled_chapters > 0
                 GROUP BY b.id
            """).fetchall()
        return {row[0]: list(row[1:]) for row in rows}

    def list_books(self) -> list[dict[str, Any]]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT * FROM books ORDER BY created_at DESC, id DESC"
            ).fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def _insert_catalog_rows(
        connection: sqlite3.Connection,
        book_id: str,
        chapters: list[dict[str, Any]],
    ) -> int:
        """把旧的扁平「卷 / 章条目」列表写入分表结构。

        入参保留 idx（或 index）/kind/title/url/content 的旧形状，供解析器、
        预处理和现有调用方继续使用。数据库里：
        - 卷进 volumes，用下一个 volumes.seq；
        - 真正的章节进 chapters，seq 从 1 连续编号；
        - 章节归到它前面最近的那条卷（volume_id，无卷为 NULL）；
        - 有正文的章节把正文写入 chapter_contents。
        返回新增的真正章节数。
        """
        now = now_utc_precise()
        chapter_seq_row = connection.execute(
            "SELECT COALESCE(MAX(seq), 0) AS seq FROM chapters WHERE book_id = ?",
            (book_id,),
        ).fetchone()
        volume_seq_row = connection.execute(
            "SELECT COALESCE(MAX(seq), 0) AS seq FROM volumes WHERE book_id = ?",
            (book_id,),
        ).fetchone()
        chapter_seq = int(chapter_seq_row["seq"] or 0)
        volume_seq = int(volume_seq_row["seq"] or 0)
        last_volume_row = connection.execute(
            """
            SELECT id FROM volumes
             WHERE book_id = ?
             ORDER BY legacy_idx DESC
             LIMIT 1
            """,
            (book_id,),
        ).fetchone()
        current_volume_id = (
            int(last_volume_row["id"]) if last_volume_row is not None else None
        )
        added_chapters = 0
        for chapter in chapters:
            idx_value = chapter.get("idx")
            if idx_value is None:
                idx_value = chapter.get("index")
            legacy_idx = int(idx_value)
            kind = chapter.get("kind") or "chapter"
            if kind == "volume":
                volume_seq += 1
                volume_columns = [
                    "book_id",
                    "legacy_idx",
                    "seq",
                    "title",
                    "url",
                    "crawled_at",
                    "title_updated_at",
                ]
                volume_values: list[Any] = [
                    book_id,
                    legacy_idx,
                    volume_seq,
                    chapter.get("title") or "",
                    chapter.get("url") or "",
                    chapter.get("crawled_at"),
                    chapter.get("title_updated_at") or now,
                ]
                # 预处理清洗 / 重新保存时行里带着原 id：沿用原 id，脚本的最后
                # 执行记录才不会因为整表重建而丢失；新行没有 id 时自动分配。
                if chapter.get("id") is not None:
                    volume_columns.insert(0, "id")
                    volume_values.insert(0, int(chapter["id"]))
                cursor = connection.execute(
                    f"INSERT INTO volumes ({', '.join(volume_columns)}) "
                    f"VALUES ({', '.join('?' for _ in volume_columns)})",
                    volume_values,
                )
                current_volume_id = int(cursor.lastrowid)
                continue
            chapter_seq += 1
            added_chapters += 1
            chapter_columns = [
                "book_id",
                "legacy_idx",
                "seq",
                "volume_id",
                "title",
                "url",
                "word_count",
                "crawled_at",
                "volume_title_override",
                "title_updated_at",
                "content_updated_at",
            ]
            chapter_values: list[Any] = [
                book_id,
                legacy_idx,
                chapter_seq,
                current_volume_id,
                chapter.get("title") or "",
                chapter.get("url") or "",
                int(chapter.get("word_count") or 0),
                chapter.get("crawled_at"),
                chapter.get("volume_title_override"),
                chapter.get("title_updated_at") or now,
                chapter.get("content_updated_at") or now,
            ]
            if chapter.get("id") is not None:
                chapter_columns.insert(0, "id")
                chapter_values.insert(0, int(chapter["id"]))
            cursor = connection.execute(
                f"INSERT INTO chapters ({', '.join(chapter_columns)}) "
                f"VALUES ({', '.join('?' for _ in chapter_columns)})",
                chapter_values,
            )
            content = chapter.get("content")
            if content is not None:
                connection.execute(
                    """
                    INSERT INTO chapter_contents (chapter_id, content)
                    VALUES (?, ?)
                    """,
                    (int(cursor.lastrowid), content),
                )
        return added_chapters

    def create_book(
        self,
        *,
        book_id: str,
        source_url: str,
        directory_url: str,
        title: str,
        author: str,
        status: str,
        original_file: str | None = None,
        chapters: list[dict[str, Any]],
        serial_status: str = "unknown",
        intro: str = "",
        published_at: str = "",
        complete_snapshot: bool = False,
    ) -> dict[str, Any]:
        now = now_utc()
        with self._connection() as connection:
            connection.execute(
                """
                INSERT INTO books (
                    id, source_url, directory_url, title, author, intro, published_at, status,
                    total_chapters, crawled_chapters, word_count,
                    original_file, simplified_file, simplified_status,
                    simplified_error, simplified_progress, serial_status, error,
                    created_at, updated_at, completed_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, NULL, 'none', NULL, 0, ?, NULL, ?, ?, NULL)
                """,
                (
                    book_id,
                    source_url,
                    directory_url,
                    title,
                    author,
                    intro or "",
                    published_at or "",
                    status,
                    sum(
                        1
                        for chapter in chapters
                        if (chapter.get("kind") or "chapter") != "volume"
                    ),
                    original_file,
                    serial_status or "unknown",
                    now,
                    now,
                ),
            )
            self._insert_catalog_rows(connection, book_id, chapters)
            if complete_snapshot:
                self._refresh_book_counts(connection, book_id)
                connection.execute("UPDATE books SET completed_at = ? WHERE id = ?", (now, book_id))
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

    @staticmethod
    def _refresh_book_counts(
        connection: sqlite3.Connection, book_id: str
    ) -> tuple[int, int]:
        """按 chapters + chapter_contents 重算书级计数，返回 (已爬取, 总字数)。"""
        row = connection.execute(
            """
            SELECT COUNT(*) AS total,
                   COALESCE(SUM(c.word_count), 0) AS words
              FROM chapters c
             WHERE c.book_id = ?
            """,
            (book_id,),
        ).fetchone()
        crawled = connection.execute(
            """
            SELECT COUNT(*) AS count
              FROM chapters c
              JOIN chapter_contents cc ON cc.chapter_id = c.id
             WHERE c.book_id = ?
            """,
            (book_id,),
        ).fetchone()["count"]
        crawled_count = int(crawled or 0)
        connection.execute(
            """
            UPDATE books
               SET total_chapters = ?,
                   crawled_chapters = ?,
                   word_count = ?
             WHERE id = ?
            """,
            (int(row["total"] or 0), crawled_count, int(row["words"] or 0), book_id),
        )
        return crawled_count, int(row["words"] or 0)

    def insert_chapter_entries(
        self,
        book_id: str,
        anchor_idx: int,
        position: str,
        entries: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """在目录中间插入卷 / 章，只新增记录，不删除已有的卷或章节。

        ``entries`` 按顺序描述要插入的内容：
        - 卷条目：``{"kind": "volume", "title": ..., "key": ...}``；
        - 章节条目：``{"kind": "chapter", "title": ..., "content": ...,
          "url": ..., "word_count": ..., "crawled_at": ...,
          "volume_key": ... | "volume_id": ... |
          "volume_title_override": ...}``。

        ``volume_key`` 引用同一次插入里前面卷条目的 ``key``。插入完成后按
        整本书的目录顺序重排 ``legacy_idx``（页面的定位号）和章节 / 卷的
        ``seq``，已有的章节 id、正文和关键词记录都不动。
        返回新插入的章节列表（idx 为插入完成后的定位号）。
        """
        if position not in ("before", "after"):
            raise ValueError("position 只能是 before 或 after")
        if not entries:
            raise ValueError("没有要插入的条目")
        now = now_utc()
        ts = now_utc_precise()
        with self._connection() as connection:
            anchor = connection.execute(
                "SELECT id FROM chapters WHERE book_id = ? AND legacy_idx = ?",
                (book_id, anchor_idx),
            ).fetchone()
            if anchor is None:
                raise ValueError("插入位置不存在")
            chapter_rows = connection.execute(
                "SELECT id, legacy_idx FROM chapters WHERE book_id = ? ORDER BY legacy_idx",
                (book_id,),
            ).fetchall()
            volume_rows = connection.execute(
                "SELECT id, legacy_idx FROM volumes WHERE book_id = ? ORDER BY legacy_idx",
                (book_id,),
            ).fetchall()
            existing = sorted(
                [
                    {
                        "kind": "chapter",
                        "id": int(row["id"]),
                        "legacy_idx": int(row["legacy_idx"]),
                    }
                    for row in chapter_rows
                ]
                + [
                    {
                        "kind": "volume",
                        "id": int(row["id"]),
                        "legacy_idx": int(row["legacy_idx"]),
                    }
                    for row in volume_rows
                ],
                key=lambda item: item["legacy_idx"],
            )
            anchor_at = next(
                (
                    index
                    for index, item in enumerate(existing)
                    if item["kind"] == "chapter"
                    and item["id"] == int(anchor["id"])
                ),
                None,
            )
            if anchor_at is None:
                raise ValueError("插入位置不存在")
            insert_at = anchor_at if position == "before" else anchor_at + 1
            ordered: list[dict[str, Any]] = []
            for item in existing[:insert_at]:
                ordered.append({"existing": True, **item})
            for entry in entries:
                ordered.append({"existing": False, "entry": dict(entry)})
            for item in existing[insert_at:]:
                ordered.append({"existing": True, **item})

            # 先挪到临时编号，再统一编号，避免轮换时撞上 legacy_idx / seq 的
            # UNIQUE 约束（这里不用 DELETE，也不碰已有章节的 id / 正文）。
            shift = len(ordered) + 1_000_000
            connection.execute(
                "UPDATE chapters SET legacy_idx = legacy_idx + ?, seq = seq + ? "
                "WHERE book_id = ?",
                (shift, shift, book_id),
            )
            connection.execute(
                "UPDATE volumes SET legacy_idx = legacy_idx + ?, seq = seq + ? "
                "WHERE book_id = ?",
                (shift, shift, book_id),
            )
            chapter_seq = 0
            volume_seq = 0
            key_ids: dict[str, int] = {}
            inserted: list[dict[str, Any]] = []
            first_inserted_chapter_seq: int | None = None
            for pos, item in enumerate(ordered, start=1):
                if item["existing"]:
                    if item["kind"] == "chapter":
                        chapter_seq += 1
                        connection.execute(
                            "UPDATE chapters SET legacy_idx = ?, seq = ? WHERE id = ?",
                            (pos, chapter_seq, item["id"]),
                        )
                    else:
                        volume_seq += 1
                        connection.execute(
                            "UPDATE volumes SET legacy_idx = ?, seq = ? WHERE id = ?",
                            (pos, volume_seq, item["id"]),
                        )
                    continue
                entry = item["entry"]
                if (entry.get("kind") or "chapter") == "volume":
                    volume_seq += 1
                    cursor = connection.execute(
                        """
                        INSERT INTO volumes
                            (book_id, legacy_idx, seq, title, url, crawled_at,
                             title_updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            book_id,
                            pos,
                            volume_seq,
                            str(entry.get("title") or ""),
                            str(entry.get("url") or ""),
                            entry.get("crawled_at") or now,
                            ts,
                        ),
                    )
                    key = entry.get("key")
                    if key:
                        key_ids[str(key)] = int(cursor.lastrowid)
                    continue
                chapter_seq += 1
                if first_inserted_chapter_seq is None:
                    first_inserted_chapter_seq = chapter_seq
                volume_id: int | None = None
                if entry.get("volume_key") is not None:
                    volume_id = key_ids.get(str(entry["volume_key"]))
                elif entry.get("volume_id") is not None:
                    volume_id = int(entry["volume_id"])
                cursor = connection.execute(
                    """
                    INSERT INTO chapters
                        (book_id, legacy_idx, seq, volume_id, title, url,
                         word_count, crawled_at, volume_title_override,
                         title_updated_at, content_updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        book_id,
                        pos,
                        chapter_seq,
                        volume_id,
                        str(entry.get("title") or ""),
                        str(entry.get("url") or ""),
                        int(entry.get("word_count") or 0),
                        entry.get("crawled_at"),
                        entry.get("volume_title_override"),
                        ts,
                        ts,
                    ),
                )
                chapter_id = int(cursor.lastrowid)
                content = entry.get("content")
                if content is not None:
                    connection.execute(
                        "INSERT INTO chapter_contents (chapter_id, content) "
                        "VALUES (?, ?)",
                        (chapter_id, content),
                    )
                inserted.append(
                    {
                        "id": chapter_id,
                        "idx": pos,
                        "title": str(entry.get("title") or ""),
                        "kind": "chapter",
                        "volume_title_override": entry.get(
                            "volume_title_override"
                        ),
                    }
                )
            if first_inserted_chapter_seq is not None:
                # 从新增的第一章开始（含）后面的序号都变了：清掉这一段的
                # 正文脚本记录和整本书的标题脚本记录，下次清洗会重新执行。
                self._clear_script_runs_from(
                    connection, book_id, first_inserted_chapter_seq
                )
            self._refresh_book_counts(connection, book_id)
            connection.execute(
                "UPDATE books SET updated_at = ? WHERE id = ?", (now, book_id)
            )
            return inserted

    def add_chapters(self, book_id: str, chapters: list[dict[str, Any]]) -> int:
        """只追加新章节，保留已有章节和正文；返回实际新增数量。"""
        if not chapters:
            return 0
        now = now_utc()
        with self._connection() as connection:
            existing_urls = {
                str(row["url"])
                for row in connection.execute(
                    "SELECT url FROM chapters WHERE book_id = ?", (book_id,)
                )
            }
            existing_indexes = {
                int(row[0])
                for row in connection.execute(
                    """
                    SELECT legacy_idx FROM chapters WHERE book_id = ?
                    UNION
                    SELECT legacy_idx FROM volumes WHERE book_id = ?
                    """,
                    (book_id, book_id),
                )
            }
            usable: list[dict[str, Any]] = []
            for chapter in chapters:
                idx = int(chapter["idx"])
                kind = chapter.get("kind") or "chapter"
                if idx in existing_indexes:
                    continue
                if kind != "volume" and str(chapter.get("url") or "") in existing_urls:
                    continue
                usable.append(chapter)
                existing_indexes.add(idx)
            if not usable:
                return 0
            added = self._insert_catalog_rows(connection, book_id, usable)
            self._refresh_book_counts(connection, book_id)
            connection.execute(
                "UPDATE books SET updated_at = ? WHERE id = ?", (now, book_id)
            )
        return added

    def replace_chapters(
        self, book_id: str, chapters: list[dict[str, Any]]
    ) -> None:
        """按新的卷 / 章结构整体重建一本书的章节（调用方负责保留正文）。

        预处理清洗传进来的章节行带着原来的 ``id``（从 get_all_chapters 读出）：
        重建时沿用这些 id，并把 ``chapter_content_script_runs`` 里原来的最后
        执行时间接回同一个 chapter_id。否则 DELETE 的级联会把「脚本已经执行
        过」的记录一起删掉，下一次清洗就会把全部脚本再重复执行一遍。
        没有带 id 的行（例如新书导入 / 旧结构重建）照常分配新 id。
        """
        now = now_utc()
        with self._connection() as connection:
            incoming_chapter_ids = {
                int(row["id"])
                for row in chapters
                if row.get("id") is not None
                and (row.get("kind") or "chapter") != "volume"
            }
            previous_runs = connection.execute(
                """
                SELECT r.chapter_id, r.script_name, r.last_run_at
                  FROM chapter_content_script_runs r
                  JOIN chapters c ON c.id = r.chapter_id
                 WHERE c.book_id = ?
                """,
                (book_id,),
            ).fetchall()
            connection.execute(
                """
                DELETE FROM chapter_keyword_applications
                 WHERE chapter_id IN (
                       SELECT id FROM chapters WHERE book_id = ?
                 )
                """,
                (book_id,),
            )
            connection.execute(
                "DELETE FROM chapters WHERE book_id = ?", (book_id,)
            )
            connection.execute(
                "DELETE FROM volumes WHERE book_id = ?", (book_id,)
            )
            self._insert_catalog_rows(connection, book_id, chapters)
            restored = [
                (
                    int(row["chapter_id"]),
                    str(row["script_name"]),
                    str(row["last_run_at"]),
                )
                for row in previous_runs
                if int(row["chapter_id"]) in incoming_chapter_ids
            ]
            if restored:
                connection.executemany(
                    """
                    INSERT OR IGNORE INTO chapter_content_script_runs
                        (chapter_id, script_name, last_run_at)
                    SELECT ?, ?, ?
                     WHERE EXISTS (SELECT 1 FROM chapters WHERE id = ?)
                    """,
                    [
                        (chapter_id, script_name, last_run_at, chapter_id)
                        for chapter_id, script_name, last_run_at in restored
                    ],
                )
            self._refresh_book_counts(connection, book_id)
            connection.execute(
                "UPDATE books SET updated_at = ? WHERE id = ?", (now, book_id)
            )

    # ------------------------------------------------------------------ 脚本执行记录
    def get_title_script_runs(self, book_id: str) -> dict[str, str]:
        """这本书的卷章标题脚本最后执行时间：{script_name: last_run_at}。"""
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT script_name, last_run_at
                  FROM book_title_script_runs
                 WHERE book_id = ?
                """,
                (book_id,),
            ).fetchall()
        return {
            str(row["script_name"]): str(row["last_run_at"]) for row in rows
        }

    def get_content_script_runs(self, book_id: str) -> dict[int, dict[str, str]]:
        """这本书每章正文脚本的最后执行时间。

        返回 ``{chapter_id: {script_name: last_run_at}}``；没有执行记录的章节
        不在返回值里（调用方按「从未执行」处理）。
        """
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT r.chapter_id, r.script_name, r.last_run_at
                  FROM chapter_content_script_runs r
                  JOIN chapters c ON c.id = r.chapter_id
                 WHERE c.book_id = ?
                """,
                (book_id,),
            ).fetchall()
        result: dict[int, dict[str, str]] = {}
        for row in rows:
            result.setdefault(int(row["chapter_id"]), {})[
                str(row["script_name"])
            ] = str(row["last_run_at"])
        return result

    def save_title_script_runs(
        self, book_id: str, runs: dict[str, str]
    ) -> None:
        """保存若干卷章标题脚本的最后执行时间（按书）。"""
        if not runs:
            return
        with self._connection() as connection:
            connection.executemany(
                """
                INSERT INTO book_title_script_runs
                    (book_id, script_name, last_run_at)
                VALUES (?, ?, ?)
                ON CONFLICT(book_id, script_name)
                DO UPDATE SET last_run_at = excluded.last_run_at
                """,
                [
                    (book_id, str(name), str(last_run_at))
                    for name, last_run_at in runs.items()
                ],
            )

    def save_content_script_runs(
        self, runs: Iterable[tuple[int, str, str]]
    ) -> None:
        """保存若干 (chapter_id, script_name, last_run_at) 正文脚本执行记录。"""
        entries = [
            (int(chapter_id), str(name), str(last_run_at))
            for chapter_id, name, last_run_at in runs
        ]
        if not entries:
            return
        with self._connection() as connection:
            connection.executemany(
                """
                INSERT INTO chapter_content_script_runs
                    (chapter_id, script_name, last_run_at)
                VALUES (?, ?, ?)
                ON CONFLICT(chapter_id, script_name)
                DO UPDATE SET last_run_at = excluded.last_run_at
                """,
                entries,
            )

    def get_preprocess_script_usage(self) -> dict[str, dict[str, Any]]:
        """每个预处理脚本的最近使用时间和使用次数（设置页按使用情况排序）。"""
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT script_name,
                       MAX(last_run_at) AS last_used_at,
                       COUNT(*) AS usage_count
                  FROM (
                        SELECT script_name, last_run_at
                          FROM book_title_script_runs
                        UNION ALL
                        SELECT script_name, last_run_at
                          FROM chapter_content_script_runs
                  )
                 GROUP BY script_name
                """
            ).fetchall()
        return {
            str(row["script_name"]): {
                "last_used_at": str(row["last_used_at"] or ""),
                "usage_count": int(row["usage_count"] or 0),
            }
            for row in rows
        }

    @staticmethod
    def _clear_script_runs_from(
        connection: sqlite3.Connection, book_id: str, seq: int
    ) -> tuple[int, int]:
        """清空 seq 及之后章节的正文脚本记录 + 整本书的标题脚本记录。

        新增 / 删除章节后，这一位置及之后的章节序号都会变，原来跑过的清洗
        结果不再可信（例如 renumber_chapters 的编号），要重新执行。
        """
        content_cleared = connection.execute(
            """
            DELETE FROM chapter_content_script_runs
             WHERE chapter_id IN (
                   SELECT id FROM chapters WHERE book_id = ? AND seq >= ?
             )
            """,
            (book_id, seq),
        ).rowcount
        title_cleared = connection.execute(
            "DELETE FROM book_title_script_runs WHERE book_id = ?", (book_id,)
        ).rowcount
        return int(content_cleared or 0), int(title_cleared or 0)

    def get_pending_chapters(self, book_id: str) -> list[dict[str, Any]]:
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT c.legacy_idx AS idx, c.title, c.url
                  FROM chapters c
                  LEFT JOIN chapter_contents cc ON cc.chapter_id = c.id
                 WHERE c.book_id = ? AND cc.chapter_id IS NULL
                 ORDER BY c.legacy_idx ASC
                """,
                (book_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def last_listened(self, book_id: str) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute(
                """SELECT c.legacy_idx AS idx, c.title, m.edition
                   FROM reading_marks m JOIN chapters c ON c.id=m.chapter_id
                   JOIN chapter_contents cc ON cc.chapter_id=c.id
                   WHERE c.book_id=? ORDER BY m.rowid DESC LIMIT 1""",
                (book_id,),
            ).fetchone()
        return dict(row) if row else None

    def get_chapter_by_url(self, book_id: str, url: str) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT c.legacy_idx AS idx, c.title, c.url,
                       EXISTS (
                           SELECT 1 FROM chapter_contents cc
                            WHERE cc.chapter_id = c.id
                       ) AS crawled
                  FROM chapters c
                 WHERE c.book_id = ? AND c.url = ?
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
        with self._connection() as connection:
            row = connection.execute(
                f"""
                SELECT c.id, c.legacy_idx AS idx, c.seq AS ordinal, c.title,
                       c.url, 'chapter' AS kind, c.word_count, c.crawled_at,
                       CASE WHEN cc.chapter_id IS NULL THEN 0 ELSE 1 END AS crawled,
                       c.volume_title_override,
                       c.simplified_title,
                       c.title_updated_at, c.content_updated_at,
                       c.volume_id, COALESCE(v.title, '') AS volume_title,
                       v.seq AS volume_seq
                       {', cc.content AS content' if include_content else ''}
                  FROM chapters c
                  LEFT JOIN chapter_contents cc ON cc.chapter_id = c.id
                  LEFT JOIN volumes v ON v.id = c.volume_id
                 WHERE c.book_id = ? AND c.legacy_idx = ?
                """,
                (book_id, idx),
            ).fetchone()
            if row is None:
                row = connection.execute(
                    f"""
                    SELECT id, legacy_idx AS idx, NULL AS ordinal, title, url,
                           'volume' AS kind, 0 AS word_count, crawled_at,
                           1 AS crawled, NULL AS volume_title_override,
                           NULL AS simplified_title,
                           title_updated_at, NULL AS content_updated_at
                           {", '' AS content" if include_content else ''}
                      FROM volumes
                     WHERE book_id = ? AND legacy_idx = ?
                    """,
                    (book_id, idx),
                ).fetchone()
        return dict(row) if row else None

    def get_all_chapters(self, book_id: str, *, include_content: bool = True, connection=None) -> list[dict[str, Any]]:
        from contextlib import nullcontext
        with (self._connection() if connection is None else nullcontext(connection)) as connection:
            chapter_rows = connection.execute(
                f"""
                SELECT c.id, c.legacy_idx AS idx, c.seq AS ordinal, c.title,
                       c.url, 'chapter' AS kind, c.word_count, c.crawled_at,
                       CASE WHEN cc.chapter_id IS NULL THEN 0 ELSE 1 END AS crawled,
                       c.volume_title_override,
                       c.simplified_title,
                       c.title_updated_at, c.content_updated_at,
                       c.volume_id, COALESCE(v.title, '') AS volume_title,
                       v.seq AS volume_seq
                       {', cc.content AS content' if include_content else ''}
                  FROM chapters c
                  LEFT JOIN chapter_contents cc ON cc.chapter_id = c.id
                  LEFT JOIN volumes v ON v.id = c.volume_id
                 WHERE c.book_id = ?
                """,
                (book_id,),
            ).fetchall()
            volume_rows = connection.execute(
                f"""
                SELECT id, legacy_idx AS idx, NULL AS ordinal, title, url,
                       'volume' AS kind, 0 AS word_count, crawled_at,
                       1 AS crawled, NULL AS volume_title_override,
                       NULL AS simplified_title,
                       title_updated_at, NULL AS content_updated_at
                       {", '' AS content" if include_content else ''}
                  FROM volumes
                 WHERE book_id = ?
                """,
                (book_id,),
            ).fetchall()
        rows = [dict(row) for row in chapter_rows] + [
            dict(row) for row in volume_rows
        ]
        rows.sort(key=lambda row: int(row["idx"]))
        return rows

    def get_last_crawled_at(self, book_id: str) -> str | None:
        """最近一次成功保存章节正文的时间（用于书库「查看」里的爬取时间）。"""
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT MAX(c.crawled_at) AS last_crawled_at
                  FROM chapters c
                 WHERE c.book_id = ?
                   AND EXISTS (
                       SELECT 1 FROM chapter_contents cc
                        WHERE cc.chapter_id = c.id
                   )
                """,
                (book_id,),
            ).fetchone()
        return row["last_crawled_at"] if row and row["last_crawled_at"] else None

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
        """保存一章正文，并返回 (已爬取章节数, 总字数)。

        只有标题 / 正文和数据库里已有内容不同时，才更新对应的
        ``title_updated_at`` / ``content_updated_at``；重复保存同样的内容
        不算一次修改。
        """
        now = now_utc()
        ts = now_utc_precise()
        with self._connection() as connection:
            chapter_row = connection.execute(
                """
                SELECT c.id, c.title, c.title_updated_at,
                       c.content_updated_at, cc.content AS content
                  FROM chapters c
                  LEFT JOIN chapter_contents cc ON cc.chapter_id = c.id
                 WHERE c.book_id = ? AND c.legacy_idx = ?
                """,
                (book_id, idx),
            ).fetchone()
            if chapter_row is None:
                return self._refresh_book_counts(connection, book_id)
            chapter_id = int(chapter_row["id"])
            title_changed = str(chapter_row["title"] or "") != title
            content_changed = chapter_row["content"] != content
            connection.execute(
                """
                UPDATE chapters
                   SET title = ?, word_count = ?, crawled_at = ?,
                       simplified_title = NULL,
                       title_updated_at = ?, content_updated_at = ?
                 WHERE id = ?
                """,
                (
                    title,
                    word_count,
                    now,
                    ts if title_changed else chapter_row["title_updated_at"],
                    ts if content_changed else chapter_row["content_updated_at"],
                    chapter_id,
                ),
            )
            connection.execute(
                """
                INSERT INTO chapter_contents (chapter_id, content)
                VALUES (?, ?)
                ON CONFLICT(chapter_id)
                DO UPDATE SET content = excluded.content,
                              simplified = NULL, simplified_at = NULL
                """,
                (chapter_id, content),
            )
            crawled, words = self._refresh_book_counts(connection, book_id)
            connection.execute(
                "UPDATE books SET updated_at = ? WHERE id = ?", (now, book_id)
            )
            if keyword_applied:
                connection.execute(
                    """
                    INSERT INTO chapter_keyword_applications
                        (chapter_id, applied_at)
                    VALUES (?, ?)
                    ON CONFLICT(chapter_id)
                    DO UPDATE SET applied_at = excluded.applied_at
                    """,
                    (chapter_id, now),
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

    def clear_chapter(self, book_id: str, idx: int) -> tuple[int, int]:
        """清空一章已保存的正文，并返回 (已爬取章节数, 总字数)。

        章节记录本身（序号、标题、目录链接）会保留，清空后这一章会回到
        「失败章节」状态，可以重新爬取或手动补救。已经记录过的屏蔽词
        应用标记也会一起移除，重新下载时仍会应用当前的屏蔽词。
        """
        now = now_utc()
        ts = now_utc_precise()
        with self._connection() as connection:
            chapter_row = connection.execute(
                "SELECT id FROM chapters WHERE book_id = ? AND legacy_idx = ?",
                (book_id, idx),
            ).fetchone()
            if chapter_row is None:
                return self._refresh_book_counts(connection, book_id)
            chapter_id = int(chapter_row["id"])
            has_content = connection.execute(
                "SELECT 1 FROM chapter_contents WHERE chapter_id = ?",
                (chapter_id,),
            ).fetchone() is not None
            connection.execute(
                """
                UPDATE chapters
                   SET word_count = 0, crawled_at = NULL, simplified_title = NULL,
                       content_updated_at = CASE WHEN ? THEN ? ELSE content_updated_at END
                 WHERE id = ?
                """,
                (1 if has_content else 0, ts, chapter_id),
            )
            connection.execute(
                "DELETE FROM chapter_contents WHERE chapter_id = ?",
                (chapter_id,),
            )
            connection.execute(
                """
                DELETE FROM chapter_keyword_applications
                 WHERE chapter_id = ?
                """,
                (chapter_id,),
            )
            crawled, words = self._refresh_book_counts(connection, book_id)
            connection.execute(
                "UPDATE books SET updated_at = ? WHERE id = ?", (now, book_id)
            )
        return crawled, words

    def delete_chapter(self, book_id: str, idx: int) -> dict[str, Any] | None:
        """真正删除一章：chapters 行、正文、关键词和脚本执行记录一起删掉。

        删完按目录顺序重排 ``legacy_idx`` / ``seq``；从被删章节原来的位置
        （排在最前的受影响章节）开始，清掉后续章节的正文脚本执行记录，并
        清掉整本书的标题脚本执行记录（例如 renumber_chapters 需要重新跑）。
        返回被删章节的信息；章节不存在返回 None。
        """
        now = now_utc()
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT id, seq, title, word_count
                  FROM chapters WHERE book_id = ? AND legacy_idx = ?
                """,
                (book_id, idx),
            ).fetchone()
            if row is None:
                return None
            chapter_id = int(row["id"])
            deleted_seq = int(row["seq"])
            deleted = {
                "idx": idx,
                "title": str(row["title"] or ""),
                "word_count": int(row["word_count"] or 0),
                "ordinal": deleted_seq,
            }
            connection.execute(
                "DELETE FROM chapters WHERE id = ?", (chapter_id,)
            )
            chapter_rows = connection.execute(
                "SELECT id, legacy_idx FROM chapters WHERE book_id = ? "
                "ORDER BY legacy_idx",
                (book_id,),
            ).fetchall()
            volume_rows = connection.execute(
                "SELECT id, legacy_idx FROM volumes WHERE book_id = ? "
                "ORDER BY legacy_idx",
                (book_id,),
            ).fetchall()
            existing = sorted(
                [
                    {"kind": "chapter", "id": int(r["id"]), "legacy_idx": int(r["legacy_idx"])}
                    for r in chapter_rows
                ]
                + [
                    {"kind": "volume", "id": int(r["id"]), "legacy_idx": int(r["legacy_idx"])}
                    for r in volume_rows
                ],
                key=lambda item: item["legacy_idx"],
            )
            # 先挪到临时编号，再统一编号，避免轮换时撞上 UNIQUE 约束。
            shift = len(existing) + 1_000_000
            connection.execute(
                "UPDATE chapters SET legacy_idx = legacy_idx + ?, seq = seq + ? "
                "WHERE book_id = ?",
                (shift, shift, book_id),
            )
            connection.execute(
                "UPDATE volumes SET legacy_idx = legacy_idx + ?, seq = seq + ? "
                "WHERE book_id = ?",
                (shift, shift, book_id),
            )
            chapter_seq = 0
            volume_seq = 0
            for pos, item in enumerate(existing, start=1):
                if item["kind"] == "chapter":
                    chapter_seq += 1
                    connection.execute(
                        "UPDATE chapters SET legacy_idx = ?, seq = ? WHERE id = ?",
                        (pos, chapter_seq, item["id"]),
                    )
                else:
                    volume_seq += 1
                    connection.execute(
                        "UPDATE volumes SET legacy_idx = ?, seq = ? WHERE id = ?",
                        (pos, volume_seq, item["id"]),
                    )
            cleared_content, cleared_title = self._clear_script_runs_from(
                connection, book_id, deleted_seq
            )
            deleted["cleared_content_script_runs"] = cleared_content
            deleted["cleared_title_script_runs"] = cleared_title
            crawled, words = self._refresh_book_counts(connection, book_id)
            connection.execute(
                "UPDATE books SET updated_at = ? WHERE id = ?", (now, book_id)
            )
        return {
            "chapter": deleted,
            "crawled_chapters": crawled,
            "word_count": words,
        }

    def get_chapter_simplified_content(
        self, book_id: str, idx: int
    ) -> str | None:
        """返回这一章已存数据库的简体正文；没有就返回 None。"""
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT cc.simplified
                  FROM chapters c
                  JOIN chapter_contents cc ON cc.chapter_id = c.id
                 WHERE c.book_id = ? AND c.legacy_idx = ?
                """,
                (book_id, idx),
            ).fetchone()
        if row is None:
            return None
        return row["simplified"]

    def save_simplified_contents(
        self, book_id: str, contents: dict[int, str]
    ) -> int:
        """逐章保存简体正文，按 legacy idx 查章节。

        原文已是简体的书平时不需要再存一份；只有在用户明确重新转换时才会
        调用这里保存译文，因此不再按 original_simplified 拒绝写入。
        """
        if not contents:
            return 0
        now = now_utc()
        with self._connection() as connection:
            id_by_idx = {
                int(row["legacy_idx"]): int(row["id"])
                for row in connection.execute(
                    "SELECT id, legacy_idx FROM chapters WHERE book_id = ?",
                    (book_id,),
                )
            }
            saved = 0
            for idx, text in contents.items():
                chapter_id = id_by_idx.get(int(idx))
                if chapter_id is None or text is None:
                    continue
                cursor = connection.execute(
                    """
                    UPDATE chapter_contents
                       SET simplified = ?, simplified_at = ?
                     WHERE chapter_id = ?
                    """,
                    (text, now, chapter_id),
                )
                saved += cursor.rowcount
            return saved

    def clear_simplified_contents(self, book_id: str) -> None:
        """原文有改动 / 旧简体版失效时，清掉所有逐章简体正文。"""
        with self._connection() as connection:
            connection.execute(
                """
                UPDATE chapter_contents
                   SET simplified = NULL, simplified_at = NULL
                 WHERE chapter_id IN (
                       SELECT id FROM chapters WHERE book_id = ?
                 )
                """,
                (book_id,),
            )
            connection.execute(
                "UPDATE chapters SET simplified_title = NULL WHERE book_id = ?",
                (book_id,),
            )

    def save_simplified_titles(
        self, book_id: str, titles: dict[int, str]
    ) -> int:
        """保存转换接口给出的简体章节标题（用于简体下载原样组装）。"""
        if not titles:
            return 0
        saved = 0
        with self._connection() as connection:
            for idx, title in titles.items():
                cursor = connection.execute(
                    """
                    UPDATE chapters
                       SET simplified_title = ?
                     WHERE book_id = ? AND legacy_idx = ?
                    """,
                    (str(title or ""), book_id, int(idx)),
                )
                saved += cursor.rowcount
        return saved

    def count_simplified_contents(self, book_id: str) -> int:
        """已存入数据库的逐章简体正文条数。"""
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT COUNT(*) AS count
                  FROM chapter_contents cc
                  JOIN chapters c ON c.id = cc.chapter_id
                 WHERE c.book_id = ? AND cc.simplified IS NOT NULL
                """,
                (book_id,),
            ).fetchone()
        return int(row["count"] or 0)

    def get_simplified_contents(self, book_id: str) -> dict[int, str]:
        """整本书的逐章简体正文：{legacy idx: simplified}。"""
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT c.legacy_idx AS idx, cc.simplified AS simplified
                  FROM chapters c
                  JOIN chapter_contents cc ON cc.chapter_id = c.id
                 WHERE c.book_id = ? AND cc.simplified IS NOT NULL
                 ORDER BY c.legacy_idx ASC
                """,
                (book_id,),
            ).fetchall()
        return {
            int(row["idx"]): str(row["simplified"]) for row in rows
        }

    def get_simplified_checkpoint(self, book_id: str) -> dict[str, Any] | None:
        """读取简体转换断点；没有断点时返回 None。"""
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM simplified_checkpoints WHERE book_id = ?",
                (book_id,),
            ).fetchone()
        if row is None:
            return None
        data = dict(row)
        try:
            parsed = json.loads(data.get("provider_chars") or "{}")
        except (TypeError, ValueError):
            parsed = {}
        provider_chars: dict[str, int] = {}
        if isinstance(parsed, dict):
            for name, count in parsed.items():
                if (
                    isinstance(name, str)
                    and type(count) is int
                    and count > 0
                ):
                    provider_chars[name] = count
        data["provider_chars"] = provider_chars
        return data

    def save_simplified_checkpoint(
        self,
        book_id: str,
        *,
        source_digest: str,
        source_chars: int,
        segment_count: int,
        next_segment: int,
        converted_chars: int,
        provider_chars: dict[str, int],
        partial_text: str | None = None,
    ) -> None:
        """保存（或更新）简体转换断点。

        ``partial_text`` 传 None 时保留数据库里已有的半成品正文；初始化新
        断点时传空字符串即可。
        """
        now = now_utc()
        encoded = json.dumps(provider_chars, ensure_ascii=False)
        with self._connection() as connection:
            existing = connection.execute(
                "SELECT partial_text FROM simplified_checkpoints WHERE book_id = ?",
                (book_id,),
            ).fetchone()
            if existing is None or partial_text is not None:
                text = partial_text or ""
                connection.execute(
                    """
                    INSERT INTO simplified_checkpoints (
                        book_id, source_digest, source_chars, segment_count,
                        next_segment, converted_chars, provider_chars,
                        partial_text, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(book_id) DO UPDATE SET
                        source_digest = excluded.source_digest,
                        source_chars = excluded.source_chars,
                        segment_count = excluded.segment_count,
                        next_segment = excluded.next_segment,
                        converted_chars = excluded.converted_chars,
                        provider_chars = excluded.provider_chars,
                        partial_text = excluded.partial_text,
                        updated_at = excluded.updated_at
                    """,
                    (
                        book_id,
                        source_digest,
                        source_chars,
                        segment_count,
                        next_segment,
                        converted_chars,
                        encoded,
                        text,
                        now,
                    ),
                )
            else:
                connection.execute(
                    """
                    UPDATE simplified_checkpoints
                       SET source_digest = ?,
                           source_chars = ?,
                           segment_count = ?,
                           next_segment = ?,
                           converted_chars = ?,
                           provider_chars = ?,
                           updated_at = ?
                     WHERE book_id = ?
                    """,
                    (
                        source_digest,
                        source_chars,
                        segment_count,
                        next_segment,
                        converted_chars,
                        encoded,
                        now,
                        book_id,
                    ),
                )

    def append_simplified_checkpoint_text(self, book_id: str, text: str) -> None:
        """把刚转换完的一段追加到数据库断点的半成品正文里。"""
        if not text:
            return
        with self._connection() as connection:
            connection.execute(
                """
                UPDATE simplified_checkpoints
                   SET partial_text = partial_text || ?, updated_at = ?
                 WHERE book_id = ?
                """,
                (text, now_utc(), book_id),
            )

    def truncate_simplified_checkpoint_text(self, book_id: str, length: int) -> None:
        """把数据库断点的半成品正文截到已提交的长度。"""
        with self._connection() as connection:
            connection.execute(
                """
                UPDATE simplified_checkpoints
                   SET partial_text = substr(partial_text, 1, ?), updated_at = ?
                 WHERE book_id = ?
                """,
                (max(0, int(length)), now_utc(), book_id),
            )

    def clear_simplified_checkpoint(self, book_id: str) -> None:
        with self._connection() as connection:
            connection.execute(
                "DELETE FROM simplified_checkpoints WHERE book_id = ?",
                (book_id,),
            )

    def update_chapter_title(self, book_id: str, idx: int, title: str) -> None:
        """只修改一个章节（或卷）的标题，不改动正文、字数和爬取时间。

        标题真的变了才更新 ``title_updated_at``（卷名用 volumes.title_updated_at）。
        """
        ts = now_utc_precise()
        with self._connection() as connection:
            chapter = connection.execute(
                "SELECT title FROM chapters WHERE book_id = ? AND legacy_idx = ?",
                (book_id, idx),
            ).fetchone()
            if chapter is not None:
                changed = str(chapter["title"] or "") != title
                connection.execute(
                    "UPDATE chapters SET title = ?, simplified_title = NULL"
                    + (", title_updated_at = ?" if changed else "")
                    + " WHERE book_id = ? AND legacy_idx = ?",
                    (title, ts, book_id, idx) if changed else (title, book_id, idx),
                )
            else:
                volume = connection.execute(
                    "SELECT title FROM volumes WHERE book_id = ? AND legacy_idx = ?",
                    (book_id, idx),
                ).fetchone()
                if volume is not None:
                    changed = str(volume["title"] or "") != title
                    connection.execute(
                        "UPDATE volumes SET title = ?"
                        + (", title_updated_at = ?" if changed else "")
                        + " WHERE book_id = ? AND legacy_idx = ?",
                        (title, ts, book_id, idx)
                        if changed
                        else (title, book_id, idx),
                    )
            connection.execute(
                "UPDATE books SET updated_at = ? WHERE id = ?",
                (now_utc(), book_id),
            )

    def update_chapter_volume_override(
        self, book_id: str, idx: int, volume_title: str | None
    ) -> None:
        """只修改这一章自己的卷名（用于没有卷条目的书）。"""
        with self._connection() as connection:
            connection.execute(
                "UPDATE chapters SET volume_title_override = ? "
                "WHERE book_id = ? AND legacy_idx = ?",
                (volume_title, book_id, idx),
            )
            connection.execute(
                "UPDATE books SET updated_at = ? WHERE id = ?",
                (now_utc(), book_id),
            )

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
            row = connection.execute(
                "SELECT id FROM chapters WHERE book_id = ? AND legacy_idx = ?",
                (book_id, idx),
            ).fetchone()
            if row is not None:
                connection.execute(
                    """
                    INSERT INTO chapter_keyword_applications
                        (chapter_id, applied_at)
                    VALUES (?, ?)
                    ON CONFLICT(chapter_id)
                    DO UPDATE SET applied_at = excluded.applied_at
                    """,
                    (int(row["id"]), now),
                )

    def get_applied_keyword_chapter_indexes(self, book_id: str) -> set[int]:
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT c.legacy_idx AS idx
                  FROM chapter_keyword_applications a
                  JOIN chapters c ON c.id = a.chapter_id
                 WHERE c.book_id = ?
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
        ts = now_utc_precise()
        with self._connection() as connection:
            id_by_idx = {
                int(row["legacy_idx"]): int(row["id"])
                for row in connection.execute(
                    "SELECT id, legacy_idx FROM chapters WHERE book_id = ?",
                    (book_id,),
                )
            }
            old_contents = {
                int(row["chapter_id"]): row["content"]
                for row in connection.execute(
                    """
                    SELECT cc.chapter_id, cc.content
                      FROM chapter_contents cc
                      JOIN chapters c ON c.id = cc.chapter_id
                     WHERE c.book_id = ?
                    """,
                    (book_id,),
                )
            }
            if changes:
                for idx, content, word_count in changes:
                    chapter_id = id_by_idx.get(int(idx))
                    if chapter_id is None:
                        continue
                    content_changed = old_contents.get(chapter_id) != content
                    connection.execute(
                        "UPDATE chapters SET word_count = ?"
                        + (", content_updated_at = ?" if content_changed else "")
                        + " WHERE id = ?",
                        (word_count, ts, chapter_id)
                        if content_changed
                        else (word_count, chapter_id),
                    )
                    connection.execute(
                        """
                        INSERT INTO chapter_contents (chapter_id, content)
                        VALUES (?, ?)
                        ON CONFLICT(chapter_id)
                        DO UPDATE SET content = excluded.content,
                                      simplified = NULL, simplified_at = NULL
                        """,
                        (chapter_id, content),
                    )
            if processed_indexes:
                for idx in processed_indexes:
                    chapter_id = id_by_idx.get(int(idx))
                    if chapter_id is None:
                        continue
                    connection.execute(
                        """
                        INSERT INTO chapter_keyword_applications
                            (chapter_id, applied_at)
                        VALUES (?, ?)
                        ON CONFLICT(chapter_id)
                        DO UPDATE SET applied_at = excluded.applied_at
                        """,
                        (chapter_id, now),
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
            crawled, words = self._refresh_book_counts(connection, book_id)
            if changes:
                connection.execute(
                    "UPDATE books SET updated_at = ? WHERE id = ?", (now, book_id)
                )
        return crawled, words

    def replacement_history_page(self, before=None):
        with self._connection() as connection:
            query = "SELECT * FROM replacement_history"
            args = ()
            if before is not None:
                query += " WHERE use_seq < ?"
                args = (before,)
            rows = connection.execute(query + " ORDER BY use_seq DESC LIMIT 51", args).fetchall()
        return {"items": [dict(row) for row in rows[:50]], "next": rows[49]["use_seq"] if len(rows) > 50 else None}

    def update_replacement_note(self, rule_id, note):
        with self._connection() as connection:
            return connection.execute("UPDATE replacement_history SET note = ? WHERE id = ?",
                                      (note, rule_id)).rowcount == 1

    def save_chapter_cleaning_results(
        self,
        book_id: str,
        changes: list[tuple[int, str, int]],
        *, history_rule: tuple[str, str, str] | None = None,
    ) -> tuple[int, int]:
        """批量保存正文清洗结果，并同步这本书的已爬取章节数和总字数。

        清洗只改正文内容，不写入屏蔽词的处理记录，也不改 crawled_at。
        """
        if not changes:
            return 0, 0
        now = now_utc()
        ts = now_utc_precise()
        with self._connection() as connection:
            id_by_idx = {
                int(row["legacy_idx"]): int(row["id"])
                for row in connection.execute(
                    "SELECT id, legacy_idx FROM chapters WHERE book_id = ?",
                    (book_id,),
                )
            }
            old_contents = {
                int(row["chapter_id"]): row["content"]
                for row in connection.execute(
                    """
                    SELECT cc.chapter_id, cc.content
                      FROM chapter_contents cc
                      JOIN chapters c ON c.id = cc.chapter_id
                     WHERE c.book_id = ?
                    """,
                    (book_id,),
                )
            }
            for idx, content, word_count in changes:
                chapter_id = id_by_idx.get(int(idx))
                if chapter_id is None:
                    continue
                content_changed = old_contents.get(chapter_id) != content
                connection.execute(
                    "UPDATE chapters SET word_count = ?"
                    + (", content_updated_at = ?" if content_changed else "")
                    + " WHERE id = ?",
                    (word_count, ts, chapter_id)
                    if content_changed
                    else (word_count, chapter_id),
                )
                connection.execute(
                    """
                    INSERT INTO chapter_contents (chapter_id, content)
                    VALUES (?, ?)
                    ON CONFLICT(chapter_id)
                    DO UPDATE SET content = excluded.content,
                                  simplified = NULL, simplified_at = NULL
                    """,
                    (chapter_id, content),
                )
            crawled, words = self._refresh_book_counts(connection, book_id)
            connection.execute(
                "UPDATE books SET updated_at = ? WHERE id = ?", (now, book_id)
            )
            if history_rule is not None:
                connection.execute("""
                    INSERT INTO replacement_history(mode,pattern,replacement,last_used,use_seq)
                    VALUES (?,?,?,?,(SELECT COALESCE(MAX(use_seq),0)+1 FROM replacement_history))
                    ON CONFLICT(mode,pattern,replacement) DO UPDATE SET
                      last_used=excluded.last_used, use_seq=excluded.use_seq
                """, (*history_rule, ts))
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

    def delete_book(self, book_id: str, *, connection=None) -> bool:
        if connection is None:
            with self._connection() as own:
                return self.delete_book(book_id, connection=own)
        cursor = connection.execute("DELETE FROM main.books WHERE id = ?", (book_id,))
        connection.execute("DELETE FROM main.tasks WHERE book_id = ?", (book_id,))
        return cursor.rowcount > 0
