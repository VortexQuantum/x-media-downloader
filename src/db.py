"""SQLite database for tracking downloaded media."""

import sqlite3
import os


class DownloadDB:
    def __init__(self, db_path: str):
        db_dir = os.path.dirname(db_path)
        if db_dir:
            os.makedirs(db_dir, exist_ok=True)
        self.conn = sqlite3.connect(db_path)
        self.conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self):
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS downloads (
                tweet_id TEXT NOT NULL,
                media_url TEXT NOT NULL,
                file_path TEXT NOT NULL,
                media_type TEXT NOT NULL,
                downloaded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (tweet_id, media_url)
            )
        """)
        self.conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_downloaded_at
            ON downloads(downloaded_at)
        """)
        self.conn.commit()

    def is_downloaded(self, tweet_id: str, media_url: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM downloads WHERE tweet_id = ? AND media_url = ?",
            (tweet_id, media_url)
        ).fetchone()
        return row is not None

    def are_all_downloaded(self, tweet_ids: list) -> bool:
        """检查这批推文是否已经全部下载过（按 tweet_id 粗粒度）。"""
        if not tweet_ids:
            return True
        unique_ids = list(set(tweet_ids))
        placeholders = ",".join("?" * len(unique_ids))
        count = self.conn.execute(
            f"SELECT COUNT(DISTINCT tweet_id) FROM downloads WHERE tweet_id IN ({placeholders})",
            unique_ids
        ).fetchone()[0]
        return count >= len(unique_ids)

    def are_all_media_downloaded(self, media_items: list) -> bool:
        """检查这批媒体条目是否全部已下载（精确到 (tweet_id, media_url)）。"""
        if not media_items:
            return True
        required = {
            (item["tweet_id"], item["media_url"])
            if isinstance(item, dict)
            else (item[0], item[1])
            for item in media_items
        }
        tweet_ids = list({pair[0] for pair in required})
        existing = set()
        chunk_size = 500
        for i in range(0, len(tweet_ids), chunk_size):
            chunk = tweet_ids[i:i + chunk_size]
            placeholders = ",".join("?" * len(chunk))
            rows = self.conn.execute(
                f"SELECT tweet_id, media_url FROM downloads WHERE tweet_id IN ({placeholders})",
                chunk
            ).fetchall()
            for row in rows:
                existing.add((row["tweet_id"], row["media_url"]))
        return required.issubset(existing)

    def mark_downloaded(self, tweet_id: str, media_url: str,
                        file_path: str, media_type: str):
        self.conn.execute(
            """INSERT OR IGNORE INTO downloads
               (tweet_id, media_url, file_path, media_type)
               VALUES (?, ?, ?, ?)""",
            (tweet_id, media_url, file_path, media_type)
        )
        self.conn.commit()

    def get_stats(self) -> dict:
        total = self.conn.execute(
            "SELECT COUNT(*) FROM downloads"
        ).fetchone()[0]
        by_type = {}
        for row in self.conn.execute(
            "SELECT media_type, COUNT(*) as cnt FROM downloads GROUP BY media_type"
        ):
            by_type[row[0]] = row[1]
        unique_tweets = self.conn.execute(
            "SELECT COUNT(DISTINCT tweet_id) FROM downloads"
        ).fetchone()[0]
        return {"total": total, "by_type": by_type, "unique_tweets": unique_tweets}

    def close(self):
        self.conn.close()
