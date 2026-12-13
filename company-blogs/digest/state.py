from __future__ import annotations

import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


@dataclass
class ArticleRow:
    source_id: str
    url: str
    title: str
    published: str
    hint_kind: str
    status: str
    attempts: int
    filepath: str
    error: str
    translated: int = 1


class State:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self._lock = threading.Lock()
        self._init()

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    def _init(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS sources (
                id TEXT PRIMARY KEY,
                bootstrapped INTEGER NOT NULL DEFAULT 0,
                last_run_at TEXT,
                last_error TEXT,
                watermark TEXT
            );
            CREATE TABLE IF NOT EXISTS articles (
                source_id TEXT NOT NULL,
                url TEXT NOT NULL,
                title TEXT NOT NULL DEFAULT '',
                published TEXT NOT NULL DEFAULT '',
                hint_kind TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                filepath TEXT NOT NULL DEFAULT '',
                error TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL,
                PRIMARY KEY (source_id, url)
            );
            """
        )
        cols = {row[1] for row in self.conn.execute("PRAGMA table_info(articles)")}
        # 旧数据默认视为已翻译，避免全量重译；新爬取的文章 mark_saved 时会置 0
        if "translated" not in cols:
            self.conn.execute(
                "ALTER TABLE articles ADD COLUMN translated INTEGER NOT NULL DEFAULT 1"
            )
        self.conn.commit()

    def ensure_source(self, source_id: str) -> None:
        with self._lock:
            self.conn.execute(
                "INSERT OR IGNORE INTO sources (id, bootstrapped) VALUES (?, 0)",
                (source_id,),
            )
            self.conn.commit()

    def note_discovered(
        self,
        source_id: str,
        url: str,
        title: str = "",
        published: str = "",
        hint_kind: str = "",
    ) -> None:
        with self._lock:
            existing = self.conn.execute(
                "SELECT status, title, published, hint_kind FROM articles WHERE source_id = ? AND url = ?",
                (source_id, url),
            ).fetchone()
            now = utc_now()
            if existing is None:
                self.conn.execute(
                    """
                    INSERT INTO articles (
                        source_id, url, title, published, hint_kind, status, attempts, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 'pending', 0, ?)
                    """,
                    (source_id, url, title, published, hint_kind, now),
                )
                return
            if existing["status"] == "saved":
                return
            self.conn.execute(
                """
                UPDATE articles
                SET title = CASE WHEN ? != '' THEN ? ELSE title END,
                    published = CASE WHEN ? != '' THEN ? ELSE published END,
                    hint_kind = CASE WHEN ? != '' THEN ? ELSE hint_kind END,
                    updated_at = ?
                WHERE source_id = ? AND url = ? AND status != 'saved'
                """,
                (title, title, published, published, hint_kind, hint_kind, now, source_id, url),
            )

    def commit(self) -> None:
        with self._lock:
            self.conn.commit()

    def pending(self, source_id: str, max_attempts: int, limit: int | None) -> list[ArticleRow]:
        sql = """
            SELECT * FROM articles
            WHERE source_id = ?
              AND status IN ('pending', 'failed')
              AND attempts < ?
            ORDER BY CASE WHEN published = '' THEN 1 ELSE 0 END, published DESC, url
        """
        params: list[object] = [source_id, max_attempts]
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        with self._lock:
            rows = self.conn.execute(sql, params).fetchall()
        return [self._article(row) for row in rows]

    def mark_saved(
        self,
        source_id: str,
        url: str,
        title: str,
        published: str,
        filepath: str,
    ) -> None:
        with self._lock:
            self.conn.execute(
                """
                UPDATE articles
                SET status = 'saved', title = ?, published = ?, filepath = ?, error = '',
                    translated = 0, attempts = attempts + 1, updated_at = ?
                WHERE source_id = ? AND url = ?
                """,
                (title, published, filepath, utc_now(), source_id, url),
            )
            self.conn.execute(
                """
                UPDATE sources
                SET watermark = CASE
                    WHEN ? = '' THEN watermark
                    WHEN watermark IS NULL OR watermark = '' OR watermark < ? THEN ?
                    ELSE watermark
                END
                WHERE id = ?
                """,
                (published, published, published, source_id),
            )
            self.conn.commit()

    def mark_translated(
        self,
        source_id: str,
        url: str,
        *,
        title: str = "",
        filepath: str = "",
    ) -> None:
        with self._lock:
            self.conn.execute(
                """
                UPDATE articles
                SET translated = 1, error = '',
                    title = CASE WHEN ? != '' THEN ? ELSE title END,
                    filepath = CASE WHEN ? != '' THEN ? ELSE filepath END,
                    updated_at = ?
                WHERE source_id = ? AND url = ?
                """,
                (title, title, filepath, filepath, utc_now(), source_id, url),
            )
            self.conn.commit()

    def mark_untranslated(
        self,
        source_id: str,
        url: str,
        error: str = "",
        *,
        title: str = "",
        filepath: str = "",
    ) -> None:
        """翻译失败保留原文时记为未译，下次启动可再进 needs_translate。"""
        with self._lock:
            self.conn.execute(
                """
                UPDATE articles
                SET translated = 0, error = ?,
                    title = CASE WHEN ? != '' THEN ? ELSE title END,
                    filepath = CASE WHEN ? != '' THEN ? ELSE filepath END,
                    updated_at = ?
                WHERE source_id = ? AND url = ?
                """,
                (
                    (error or "")[:500],
                    title,
                    title,
                    filepath,
                    filepath,
                    utc_now(),
                    source_id,
                    url,
                ),
            )
            self.conn.commit()

    def rename_saved(self, url: str, title: str, filepath: str) -> None:
        """只改已保存文章的标题和路径，不改变是否已翻译。"""
        if not url:
            return
        with self._lock:
            self.conn.execute(
                """
                UPDATE articles
                SET title = ?, filepath = ?, updated_at = ?
                WHERE url = ?
                """,
                (title, filepath, utc_now(), url),
            )
            self.conn.commit()

    def library_counts(self, source_ids: list[str]) -> tuple[int, int, int]:
        """已启用源在库中的 (已爬取, 已翻译, 未翻译)。"""
        if not source_ids:
            return 0, 0, 0
        marks = ",".join("?" * len(source_ids))
        with self._lock:
            row = self.conn.execute(
                f"""
                SELECT
                    SUM(CASE WHEN status = 'saved' THEN 1 ELSE 0 END) AS saved,
                    SUM(CASE WHEN status = 'saved' AND translated = 1 THEN 1 ELSE 0 END) AS translated,
                    SUM(CASE WHEN status = 'saved' AND translated = 0 THEN 1 ELSE 0 END) AS untranslated
                FROM articles
                WHERE source_id IN ({marks})
                """,
                source_ids,
            ).fetchone()
        return int(row["saved"] or 0), int(row["translated"] or 0), int(row["untranslated"] or 0)

    def needs_translate(self, limit: int | None = None) -> list[ArticleRow]:
        """已落盘但尚未翻译的文章（供翻译子任务消费）。"""
        sql = """
            SELECT * FROM articles
            WHERE status = 'saved'
              AND translated = 0
              AND filepath != ''
            ORDER BY updated_at ASC, url
        """
        params: list[object] = []
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        with self._lock:
            rows = self.conn.execute(sql, params).fetchall()
        return [self._article(row) for row in rows]

    def skip(self, source_id: str, url: str, reason: str) -> None:
        """不再抓取的地址（例如只做跳转的短链接）。"""
        with self._lock:
            self.conn.execute(
                """
                UPDATE articles
                SET status = 'skipped', error = ?, updated_at = ?
                WHERE source_id = ? AND url = ? AND status != 'saved'
                """,
                (reason[:500], utc_now(), source_id, url),
            )
            self.conn.commit()

    def mark_failed(self, source_id: str, url: str, error: str) -> None:
        with self._lock:
            self.conn.execute(
                """
                UPDATE articles
                SET status = 'failed', error = ?, attempts = attempts + 1, updated_at = ?
                WHERE source_id = ? AND url = ?
                """,
                (error[:500], utc_now(), source_id, url),
            )
            self.conn.commit()

    def reset_retryable_failures(self, needles: list[str]) -> int:
        """把已知可恢复的失败改回 pending，清零 attempts，便于修复后重爬。"""
        if not needles:
            return 0
        clauses = " OR ".join("error LIKE ?" for _ in needles)
        params = [f"%{needle}%" for needle in needles]
        with self._lock:
            cur = self.conn.execute(
                f"""
                UPDATE articles
                SET status = 'pending', attempts = 0, error = '', updated_at = ?
                WHERE status = 'failed' AND ({clauses})
                """,
                [utc_now(), *params],
            )
            self.conn.commit()
            return int(cur.rowcount or 0)

    def open_failures(self, source_id: str | None = None) -> list[ArticleRow]:
        """尚未放弃的失败/待抓记录，供启动时清理伪链接。"""
        sql = """
            SELECT * FROM articles
            WHERE status IN ('pending', 'failed')
        """
        params: list[object] = []
        if source_id:
            sql += " AND source_id = ?"
            params.append(source_id)
        with self._lock:
            rows = self.conn.execute(sql, params).fetchall()
        return [self._article(row) for row in rows]

    def finish_source(self, source_id: str, bootstrapped: bool, error: str = "") -> None:
        with self._lock:
            self.conn.execute(
                """
                UPDATE sources
                SET bootstrapped = CASE WHEN ? THEN 1 ELSE bootstrapped END,
                    last_run_at = ?,
                    last_error = ?
                WHERE id = ?
                """,
                (1 if bootstrapped else 0, utc_now(), error[:500], source_id),
            )
            self.conn.commit()

    def summary(self) -> list[sqlite3.Row]:
        with self._lock:
            return self.conn.execute(
                """
                SELECT
                    s.id,
                    s.bootstrapped,
                    s.watermark,
                    s.last_run_at,
                    s.last_error,
                    SUM(CASE WHEN a.status = 'saved' THEN 1 ELSE 0 END) AS saved,
                    SUM(CASE WHEN a.status = 'pending' THEN 1 ELSE 0 END) AS pending,
                    SUM(CASE WHEN a.status = 'failed' THEN 1 ELSE 0 END) AS failed,
                    SUM(CASE WHEN a.status = 'saved' AND a.translated = 0 THEN 1 ELSE 0 END) AS untranslated
                FROM sources s
                LEFT JOIN articles a ON a.source_id = s.id
                GROUP BY s.id
                ORDER BY s.id
                """
            ).fetchall()

    @staticmethod
    def _article(row: sqlite3.Row) -> ArticleRow:
        keys = row.keys()
        return ArticleRow(
            source_id=row["source_id"],
            url=row["url"],
            title=row["title"],
            published=row["published"],
            hint_kind=row["hint_kind"],
            status=row["status"],
            attempts=row["attempts"],
            filepath=row["filepath"],
            error=row["error"],
            translated=int(row["translated"]) if "translated" in keys else 1,
        )
