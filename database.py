# ============================================================
# database.py — SQLite 資料庫初始化與操作
# ============================================================

import json
import sqlite3
import hashlib
from config import DB_PATH
import os

def get_connection():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    return sqlite3.connect(DB_PATH)


def init_db():
    """建立資料表（如果不存在），並執行向下相容 migration"""
    with get_connection() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS articles (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                hash        TEXT UNIQUE,        -- 用來去重
                category    TEXT NOT NULL,
                title       TEXT NOT NULL,
                summary     TEXT,
                url         TEXT NOT NULL,
                source      TEXT,
                published   TEXT,
                created_at  TEXT DEFAULT (datetime('now'))
            )
        """)
        # Migration：為舊資料庫加入 full_text 欄位
        # SQLite 不支援 ADD COLUMN IF NOT EXISTS，用 try/except 處理
        try:
            conn.execute("ALTER TABLE articles ADD COLUMN full_text TEXT")
        except sqlite3.OperationalError:
            pass  # 欄位已存在，略過
        conn.execute("""
            CREATE TABLE IF NOT EXISTS weekly_digests (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                run_date   TEXT NOT NULL,
                category   TEXT NOT NULL,
                trend      TEXT,
                articles   TEXT,
                created_at TEXT DEFAULT (datetime('now'))
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS topic_signals (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                run_date   TEXT NOT NULL,
                topic      TEXT NOT NULL,
                hit_count  INTEGER DEFAULT 0,
                hit_urls   TEXT,
                created_at TEXT DEFAULT (datetime('now'))
            )
        """)
        conn.commit()
    print("✅ 資料庫初始化完成")


def article_exists(url: str) -> bool:
    """檢查文章是否已存在（去重）"""
    h = hashlib.md5(url.encode()).hexdigest()
    with get_connection() as conn:
        row = conn.execute(
            "SELECT 1 FROM articles WHERE hash = ?", (h,)
        ).fetchone()
    return row is not None


def save_article(category: str, title: str, url: str,
                 summary: str = "", source: str = "", published: str = ""):
    """存入一篇文章"""
    h = hashlib.md5(url.encode()).hexdigest()
    with get_connection() as conn:
        try:
            conn.execute("""
                INSERT INTO articles (hash, category, title, summary, url, source, published)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (h, category, title, summary, url, source, published))
            conn.commit()
            return True
        except sqlite3.IntegrityError:
            return False  # 已存在，略過


def update_full_text(url: str, full_text: str) -> None:
    """更新指定文章的全文"""
    h = hashlib.md5(url.encode()).hexdigest()
    with get_connection() as conn:
        conn.execute(
            "UPDATE articles SET full_text = ? WHERE hash = ?",
            (full_text, h)
        )
        conn.commit()


def get_recent_articles(days: int = 7) -> list[dict]:
    """撈最近 N 天的所有文章"""
    with get_connection() as conn:
        rows = conn.execute("""
            SELECT category, title, summary, url, source, published, full_text, created_at
            FROM articles
            WHERE created_at >= datetime('now', ?)
            ORDER BY category, created_at DESC
        """, (f"-{days} days",)).fetchall()

    return [
        {
            "category": r[0], "title": r[1], "summary": r[2],
            "url": r[3], "source": r[4], "published": r[5],
            "full_text": r[6],   # nullable，舊資料為 None
            "created_at": r[7],
        }
        for r in rows
    ]

def save_weekly_digest(run_date: str, category: str, trend: str, articles: list[dict]) -> None:
    """存入本週週報結果（供下週跨週比較使用）"""
    with get_connection() as conn:
        conn.execute("""
            INSERT INTO weekly_digests (run_date, category, trend, articles)
            VALUES (?, ?, ?, ?)
        """, (run_date, category, trend, json.dumps(articles, ensure_ascii=False)))
        conn.commit()


def get_last_weekly_digest(category: str) -> dict | None:
    """
    撈指定分類最近一次的週報結果。
    在 Stage 2 之前呼叫（本週尚未存入），自然取得上週資料。
    回傳 {"run_date", "trend", "articles"} 或 None（無歷史紀錄）
    """
    with get_connection() as conn:
        row = conn.execute("""
            SELECT run_date, trend, articles
            FROM weekly_digests
            WHERE category = ?
            ORDER BY run_date DESC
            LIMIT 1
        """, (category,)).fetchone()

    if row is None:
        return None
    return {
        "run_date": row[0],
        "trend":    row[1],
        "articles": json.loads(row[2]) if row[2] else [],
    }


def save_topic_signal(run_date: str, topic: str, hit_count: int, hit_urls: list[str]) -> None:
    """存入一個主題訊號的偵測結果"""
    with get_connection() as conn:
        conn.execute("""
            INSERT INTO topic_signals (run_date, topic, hit_count, hit_urls)
            VALUES (?, ?, ?, ?)
        """, (run_date, topic, hit_count, json.dumps(hit_urls, ensure_ascii=False)))
        conn.commit()


def get_last_topic_signal(topic: str, before_run_date: str | None = None) -> dict | None:
    """
    撈指定主題最近一次的偵測結果。
    before_run_date：只看這天以前的紀錄（同一週手動重跑時，不會拿本週自己當上週）
    回傳 {"run_date": ..., "hit_count": ...} 或 None（無歷史紀錄）
    """
    with get_connection() as conn:
        row = conn.execute("""
            SELECT run_date, hit_count
            FROM topic_signals
            WHERE topic = ? AND (? IS NULL OR run_date < ?)
            ORDER BY run_date DESC, id DESC
            LIMIT 1
        """, (topic, before_run_date, before_run_date)).fetchone()

    if row is None:
        return None
    return {"run_date": row[0], "hit_count": row[1]}


def get_digest_totals(run_date: str, exclude_categories: tuple[str, ...] = ()) -> dict | None:
    """
    某一期週報存進 weekly_digests 的事件數與文章數（不含 exclude_categories），
    訊號追蹤用來把上週命中數換算成比率。同一天重跑多次時只取每個分類最後一筆。
    回傳 {"events": int, "articles": int}，該期沒有紀錄回傳 None。
    """
    with get_connection() as conn:
        rows = conn.execute("""
            SELECT category, articles FROM weekly_digests
            WHERE id IN (
                SELECT MAX(id) FROM weekly_digests WHERE run_date = ? GROUP BY category
            )
        """, (run_date,)).fetchall()
    if not rows:
        return None
    events = articles = 0
    for category, raw in rows:
        if category in exclude_categories:
            continue
        try:
            items = json.loads(raw) if raw else []
        except (json.JSONDecodeError, TypeError):
            items = []
        for item in items if isinstance(items, list) else []:
            events += 1
            articles += int(item.get("cluster_size") or 1) if isinstance(item, dict) else 1
    return {"events": events, "articles": articles}


def get_last_digest_titles(category: str) -> list[str]:
    """撈上一次 weekly_digest 該分類記錄的所有事件標題，供新舊事件比對。"""
    with get_connection() as conn:
        row = conn.execute("""
            SELECT articles
            FROM weekly_digests
            WHERE category = ?
            ORDER BY run_date DESC
            LIMIT 1
        """, (category,)).fetchone()

    if row is None or not row[0]:
        return []

    try:
        articles = json.loads(row[0])
    except (json.JSONDecodeError, TypeError):
        return []

    if not isinstance(articles, list):
        return []

    titles = []
    for item in articles:
        if isinstance(item, dict) and item.get("title"):
            titles.append(item["title"])
        elif isinstance(item, str):
            titles.append(item)
    return titles


if __name__ == "__main__":
    init_db()