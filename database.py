from contextlib import contextmanager
import os
import re
import sqlite3
import sys
from datetime import datetime, timedelta


def get_base_dir() -> str:
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def _parse_preview_price(text: str) -> int | None:
    if not text:
        return None
    cleaned = re.sub(r"(?:배송비|택배비|배달비|배송료)\s*[\d,]+\s*원", " ", text)
    cleaned = re.sub(r"[\d,]+\s*원\s*(?:배송|택배)", " ", cleaned)
    matches = re.findall(r"([\d,]{3,})\s*원", cleaned)
    for num_str in matches:
        digits = num_str.replace(",", "")
        if digits.isdigit():
            val = int(digits)
            if 100 <= val <= 10_000_000:
                return val
    return None


def detect_mall_name(raw_title: str, purchase_url: str = "") -> str:
    """구매 링크 도메인과 게시글 제목 태그를 기반으로 8대 쇼핑몰 및 기타로 분류"""
    url_lower = (purchase_url or "").lower()
    if url_lower and "arca.live" not in url_lower:
        domain_rules = [
            ("쿠팡", ("coupang.com",)),
            ("지마켓", ("gmarket.co.kr",)),
            ("11번가", ("11st.co.kr",)),
            ("네이버스토어", ("naver.com", "naver.me")),
            ("롯데온", ("lotteon.com",)),
            ("토스쇼핑", ("toss.im",)),
            ("오늘의집", ("ohou.se",)),
            ("톡딜", ("kakao.com",)),
        ]
        for mall, domains in domain_rules:
            if any(d in url_lower for d in domains):
                return mall

    title = raw_title or ""
    brackets = [b.strip().lower() for b in re.findall(r"\[([^\]]+)\]", title) if not b.strip().isdigit()]
    bracket_rules = [
        ("쿠팡", ("쿠팡", "로켓프레시", "로켓직구", "로켓배송")),
        ("지마켓", ("지마켓", "g마켓")),
        ("11번가", ("11번가", "십일번가")),
        ("네이버스토어", ("네이버", "네멤", "스마트스토어", "스스", "브랜드스토어", "네쇼페")),
        ("롯데온", ("롯데온", "롯온")),
        ("토스쇼핑", ("토스", "토스쇼핑")),
        ("오늘의집", ("오늘의집", "오집")),
        ("톡딜", ("톡딜", "카카오", "카카오톡딜", "카카오쇼핑")),
    ]
    for b_text in brackets:
        for mall, keywords in bracket_rules:
            if any(kw in b_text for kw in keywords):
                return mall

    title_lower = re.sub(r"\[\d+\]", " ", title).lower()
    title_rules = [
        ("쿠팡", ("쿠팡", "로켓프레시", "로켓직구")),
        ("지마켓", ("지마켓", "g마켓")),
        ("11번가", ("11번가", "십일번가")),
        ("네이버스토어", ("네이버스토어", "스마트스토어", "네이버멤버십", "네멤", "브랜드스토어")),
        ("롯데온", ("롯데온", "롯온")),
        ("토스쇼핑", ("토스쇼핑", "토스공동구매")),
        ("오늘의집", ("오늘의집",)),
        ("톡딜", ("톡딜", "카카오톡딜", "카카오쇼핑")),
    ]
    for mall, keywords in title_rules:
        if any(kw in title_lower for kw in keywords):
            return mall

    return "기타"


class DatabaseManager:
    def __init__(self, db_name: str = "hotdeals.db"):
        self.db_path = os.path.join(get_base_dir(), db_name)
        self._init_db()

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 10000;")
        try:
            yield conn
        finally:
            conn.close()

    def _init_db(self):
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS hotdeals (
                    post_id TEXT PRIMARY KEY,
                    post_url TEXT,
                    raw_title TEXT,
                    body_text TEXT,
                    key_summary TEXT,
                    comments_text TEXT,
                    comment_count INTEGER DEFAULT 0,
                    comment_summary TEXT DEFAULT '',
                    comment_sentiment TEXT DEFAULT '',
                    deal_alert TEXT DEFAULT '',
                    product_name TEXT,
                    mall_name TEXT DEFAULT '기타',
                    preview_price INTEGER,
                    sale_price INTEGER,
                    shipping_fee TEXT DEFAULT '',
                    purchase_condition TEXT DEFAULT '',
                    reward_benefit TEXT DEFAULT '',
                    discount_rate INTEGER,
                    discount_text TEXT,
                    total_amount INTEGER,
                    unit_type TEXT,
                    unit_price_100 INTEGER,
                    unit_price_text TEXT,
                    purchase_url TEXT,
                    nutrition_status TEXT DEFAULT '준비중',
                    nutrition_info TEXT DEFAULT '',
                    is_analyzed INTEGER DEFAULT 0,
                    is_ended INTEGER DEFAULT 0,
                    created_at TEXT
                )
            """)
            existing_cols = {
                row["name"] for row in conn.execute("PRAGMA table_info(hotdeals)").fetchall()
            }
            migrations = {
                "post_url": "TEXT",
                "is_analyzed": "INTEGER DEFAULT 1",
                "key_summary": "TEXT",
                "comments_text": "TEXT",
                "comment_count": "INTEGER DEFAULT 0",
                "comment_summary": "TEXT DEFAULT ''",
                "comment_sentiment": "TEXT DEFAULT ''",
                "deal_alert": "TEXT DEFAULT ''",
                "mall_name": "TEXT DEFAULT '기타'",
                "preview_price": "INTEGER",
                "shipping_fee": "TEXT DEFAULT ''",
                "purchase_condition": "TEXT DEFAULT ''",
                "reward_benefit": "TEXT DEFAULT ''",
                "nutrition_info": "TEXT DEFAULT ''",
                "is_ended": "INTEGER DEFAULT 0",
            }
            for col_name, col_type in migrations.items():
                if col_name not in existing_cols:
                    conn.execute(f"ALTER TABLE hotdeals ADD COLUMN {col_name} {col_type}")

            unanalyzed_rows = conn.execute(
                "SELECT post_id, raw_title FROM hotdeals WHERE is_analyzed = 0 AND preview_price IS NULL"
            ).fetchall()
            for r in unanalyzed_rows:
                parsed = _parse_preview_price(r["raw_title"])
                if parsed is not None:
                    conn.execute(
                        "UPDATE hotdeals SET preview_price = ?, sale_price = NULL WHERE post_id = ?",
                        (parsed, r["post_id"]),
                    )

            unknown_mall_rows = conn.execute(
                "SELECT post_id, raw_title, purchase_url FROM hotdeals WHERE mall_name IS NULL OR mall_name = '' OR mall_name = '기타'"
            ).fetchall()
            for r in unknown_mall_rows:
                mall = detect_mall_name(r["raw_title"] or "", r["purchase_url"] or "")
                if mall != "기타":
                    conn.execute(
                        "UPDATE hotdeals SET mall_name = ? WHERE post_id = ?",
                        (mall, r["post_id"]),
                    )
            conn.commit()

    def exists(self, post_id: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute("SELECT 1 FROM hotdeals WHERE post_id = ?", (post_id,))
            return cur.fetchone() is not None

    def insert_stub_post(self, post: dict):
        preview_price = post.get("preview_price") or _parse_preview_price(post.get("raw_title", ""))
        store_hint = (post.get("store_hint") or "").strip()
        title_for_mall = f"[{store_hint}] {post.get('raw_title', '')}" if store_hint else post.get("raw_title", "")
        mall_name = detect_mall_name(title_for_mall, post.get("post_url", ""))
        is_ended = 1 if post.get("is_ended") else 0

        with self._connect() as conn:
            conn.execute("""
                INSERT OR IGNORE INTO hotdeals (
                    post_id, post_url, raw_title, product_name, mall_name,
                    preview_price, sale_price, discount_text, unit_price_text, purchase_url,
                    nutrition_status, is_analyzed, is_ended, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, 0, ?, ?)
            """, (
                post["post_id"],
                post["post_url"],
                post["raw_title"],
                post["raw_title"],
                mall_name,
                preview_price,
                "클릭 시 분석",
                "클릭 시 분석",
                post["post_url"],
                "준비중",
                is_ended,
                datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            ))
            conn.execute("""
                UPDATE hotdeals SET
                    raw_title = ?,
                    product_name = ?,
                    mall_name = CASE WHEN ? != '기타' THEN ? ELSE mall_name END,
                    preview_price = COALESCE(?, preview_price),
                    is_ended = ?
                WHERE post_id = ? AND is_analyzed = 0
            """, (post["raw_title"], post["raw_title"], mall_name, mall_name, preview_price, is_ended, post["post_id"]))

            conn.execute("""
                UPDATE hotdeals SET
                    raw_title = ?,
                    mall_name = CASE WHEN (mall_name IS NULL OR mall_name = '' OR mall_name = '기타') AND ? != '기타' THEN ? ELSE mall_name END,
                    is_ended = CASE WHEN ? = 1 THEN 1 ELSE is_ended END
                WHERE post_id = ? AND is_analyzed = 1
            """, (post["raw_title"], mall_name, mall_name, is_ended, post["post_id"]))
            conn.commit()

    def update_analyzed_deal(self, deal: dict):
        mall_name = deal.get("mall_name") or detect_mall_name(
            deal.get("raw_title", ""), deal.get("purchase_url", "")
        )
        is_ended = 1 if deal.get("is_ended") else 0
        with self._connect() as conn:
            conn.execute("""
                UPDATE hotdeals SET
                    body_text = ?,
                    key_summary = ?,
                    comments_text = ?,
                    comment_count = ?,
                    comment_summary = ?,
                    comment_sentiment = ?,
                    deal_alert = ?,
                    product_name = ?,
                    mall_name = ?,
                    sale_price = ?,
                    shipping_fee = ?,
                    purchase_condition = ?,
                    reward_benefit = ?,
                    discount_rate = ?,
                    discount_text = ?,
                    total_amount = ?,
                    unit_type = ?,
                    unit_price_100 = ?,
                    unit_price_text = ?,
                    purchase_url = ?,
                    nutrition_info = ?,
                    is_ended = ?,
                    is_analyzed = 1
                WHERE post_id = ?
            """, (
                deal["body_text"],
                deal.get("key_summary", ""),
                deal.get("comments_text", ""),
                deal.get("comment_count", 0),
                deal.get("comment_summary", ""),
                deal.get("comment_sentiment", ""),
                deal.get("deal_alert", ""),
                deal["product_name"],
                mall_name,
                deal["sale_price"],
                deal.get("shipping_fee", "미표기"),
                deal.get("purchase_condition", "조건 없음"),
                deal.get("reward_benefit", "없음"),
                deal["discount_rate"],
                deal["discount_text"],
                deal["total_amount"],
                deal["unit_type"],
                deal["unit_price_100"],
                deal["unit_price_text"],
                deal["purchase_url"],
                deal.get("nutrition_info", ""),
                is_ended,
                deal["post_id"],
            ))
            conn.commit()

    def set_deal_ended(self, post_id: str, is_ended: bool):
        with self._connect() as conn:
            conn.execute(
                "UPDATE hotdeals SET is_ended = ? WHERE post_id = ?",
                (1 if is_ended else 0, post_id),
            )
            conn.commit()

    def delete_deals_by_ids(self, post_ids: list[str]) -> int:
        clean_ids = [pid for pid in dict.fromkeys(post_ids) if pid]
        if not clean_ids:
            return 0
        placeholders = ",".join("?" for _ in clean_ids)
        with self._connect() as conn:
            cur = conn.execute(
                f"DELETE FROM hotdeals WHERE post_id IN ({placeholders})",
                clean_ids,
            )
            conn.commit()
            return cur.rowcount

    def delete_ended_deals(self) -> int:
        with self._connect() as conn:
            rows = conn.execute("SELECT post_id, is_ended, deal_alert FROM hotdeals").fetchall()
            target_ids = []
            for r in rows:
                alert = (r["deal_alert"] or "").strip()
                is_full_alert = (
                    any(k in alert for k in ("품절", "매진", "종료", "마감"))
                    and "일부" not in alert
                )
                if r["is_ended"] or is_full_alert:
                    target_ids.append(r["post_id"])
            if not target_ids:
                return 0
            placeholders = ",".join("?" for _ in target_ids)
            cur = conn.execute(
                f"DELETE FROM hotdeals WHERE post_id IN ({placeholders})",
                target_ids,
            )
            conn.commit()
            return cur.rowcount

    def delete_older_than_days(self, days: int) -> int:
        cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM hotdeals WHERE created_at IS NOT NULL AND created_at != '' AND created_at < ?",
                (cutoff,),
            )
            conn.commit()
            return cur.rowcount

    def update_comment_summary(
        self,
        post_id: str,
        comment_summary: str,
        comment_sentiment: str,
        deal_alert: str,
    ):
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE hotdeals SET
                    comment_summary = ?,
                    comment_sentiment = ?,
                    deal_alert = ?
                WHERE post_id = ?
                """,
                (comment_summary, comment_sentiment, deal_alert, post_id),
            )
            conn.commit()

    def get_all_deals(self) -> list[dict]:
        with self._connect() as conn:
            cur = conn.execute("SELECT * FROM hotdeals ORDER BY CAST(post_id AS INTEGER) DESC")
            return [dict(row) for row in cur.fetchall()]

    def get_deal_by_id(self, post_id: str) -> dict | None:
        with self._connect() as conn:
            cur = conn.execute("SELECT * FROM hotdeals WHERE post_id = ?", (post_id,))
            row = cur.fetchone()
            return dict(row) if row else None