"""
SQLite 数据库模块 (V7)
负责无损增量迁移 hotels 表、管理 hotel_preferences（备选/淘汰持久化表）与 flights 机票表，
并提供按最新口径聚合 + 历史最低/上次价格涨跌对比查询。
"""

from datetime import datetime
import logging
import sqlite3
from pathlib import Path
from typing import Optional

logger = logging.getLogger("BookingScraper.DB")

# V7 新增列定义 (column_name, column_type)
HOTEL_V7_COLUMNS: list[tuple[str, str]] = [
    ("location_desc", "TEXT"),
    ("location_score", "TEXT"),
    ("distance_to_centre", "TEXT"),
    ("ai_score", "TEXT"),
    ("checkin", "TEXT"),
    ("checkout", "TEXT"),
    ("schema_version", "INTEGER"),
    ("adults", "INTEGER"),
    ("stay_nights", "INTEGER"),
    ("total_price_cny", "REAL"),
    ("taxes_cny", "REAL"),
    ("final_total_cny", "REAL"),
    ("nightly_price_cny", "REAL"),
    ("per_person_nightly_cny", "REAL"),
    ("accommodation_track", "TEXT"),
    ("property_type", "TEXT"),
    ("private_bathroom", "INTEGER"),
    ("free_cancellation", "INTEGER"),
    ("breakfast_included", "INTEGER"),
    ("review_count", "INTEGER"),
    ("district_name", "TEXT"),
    ("near_subway", "INTEGER"),
    ("lat", "REAL"),
    ("lng", "REAL"),
    ("distance_to_anchor_km", "REAL"),
    ("anchor_name", "TEXT"),
    ("zone_tag", "TEXT"),
    ("has_elevator", "INTEGER"),
    ("has_luggage_storage", "INTEGER"),
    ("cleanliness_score", "REAL"),
    ("sub_scores_json", "TEXT"),
    ("guest_pros_raw", "TEXT"),
    ("guest_cons_raw", "TEXT"),
    ("value_score", "REAL"),
    ("ai_pros", "TEXT"),
    ("ai_cons", "TEXT"),
    ("ai_tag", "TEXT"),
    ("detail_scraped", "INTEGER"),
]


# ==================== 数据库初始化与无损迁移 ====================

def init_db(db_path: str = "booking_data.db") -> str:
    """初始化 SQLite 数据库，保留全部旧数据并增量添加新列，返回数据库绝对路径"""
    abs_path = str(Path(db_path).resolve())

    conn = sqlite3.connect(abs_path)
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS hotels (
                id                 INTEGER PRIMARY KEY AUTOINCREMENT,
                hotel_name         TEXT    NOT NULL,
                price_cny          TEXT,
                room_type          TEXT,
                review_score       TEXT,
                detail_link        TEXT,
                location_desc      TEXT,
                location_score     TEXT,
                distance_to_centre TEXT,
                ai_score           TEXT,
                city               TEXT,
                checkin            TEXT,
                checkout           TEXT,
                scraped_at         TEXT    NOT NULL
            )
        """)

        # price_usd → price_cny 列重命名（向前兼容旧数据库）
        _migrate_rename_column(conn, "hotels", "price_usd", "price_cny")

        # 增量添加全部 V7 精细化选房字段（不破坏既有 506 条历史数据）
        for col_name, col_type in HOTEL_V7_COLUMNS:
            _migrate_add_column(conn, "hotels", col_name, col_type)

        # 用户选房偏好持久化表（⭐备选 shortlist / ❌淘汰 blacklist）
        conn.execute("""
            CREATE TABLE IF NOT EXISTS hotel_preferences (
                city       TEXT NOT NULL,
                hotel_name TEXT NOT NULL,
                status     TEXT NOT NULL,
                note       TEXT,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (city, hotel_name)
            )
        """)

        # 常用查询索引
        conn.execute("CREATE INDEX IF NOT EXISTS idx_scraped_at ON hotels(scraped_at)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_hotel_name ON hotels(hotel_name)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_city_checkin ON hotels(city, checkin)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_checkin_checkout ON hotels(checkin, checkout)")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_v7_lookup "
            "ON hotels(schema_version, city, adults, hotel_name)"
        )
        conn.commit()
        logger.info(f"✓ 数据库已就绪: {abs_path}")
    finally:
        conn.close()

    # 确保 flights 表结构一致（CI 合并机票库时需要 booking_link 列）
    init_flights_table(abs_path)

    return abs_path


def _migrate_add_column(conn: sqlite3.Connection, table: str,
                        column: str, col_type: str):
    """如果列不存在则添加（向前兼容旧数据库）"""
    cursor = conn.execute(f"PRAGMA table_info({table})")
    existing = {row[1] for row in cursor.fetchall()}
    if column not in existing:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_type}")
        logger.info(f"⚡ 数据库迁移：新增 {table}.{column} 列")


def _migrate_rename_column(conn: sqlite3.Connection, table: str,
                           old_name: str, new_name: str):
    """如果旧列名存在且新列名不存在，则重命名列（SQLite 3.25+）"""
    cursor = conn.execute(f"PRAGMA table_info({table})")
    columns = {row[1] for row in cursor.fetchall()}
    if old_name in columns and new_name not in columns:
        conn.execute(
            f"ALTER TABLE {table} RENAME COLUMN {old_name} TO {new_name}"
        )
        logger.info(f"⚡ 数据库迁移：{old_name} → {new_name}")


# ==================== 酒店数据写入 ====================

HOTEL_INSERT_FIELDS: list[str] = [
    "hotel_name", "price_cny", "room_type", "review_score",
    "detail_link", "location_desc", "location_score", "distance_to_centre",
    "city", "checkin", "checkout", "scraped_at",
    "schema_version", "adults", "stay_nights",
    "total_price_cny", "taxes_cny", "final_total_cny",
    "nightly_price_cny", "per_person_nightly_cny",
    "accommodation_track", "property_type",
    "private_bathroom", "free_cancellation", "breakfast_included",
    "review_count", "district_name", "near_subway",
    "lat", "lng", "distance_to_anchor_km", "anchor_name", "zone_tag",
    "has_elevator", "has_luggage_storage", "cleanliness_score",
    "sub_scores_json", "guest_pros_raw", "guest_cons_raw",
    "value_score", "ai_score", "ai_pros", "ai_cons", "ai_tag", "detail_scraped",
]


def insert_records(db_path: str, records: list[dict]) -> int:
    """批量插入爬取记录（兼容旧字段字典与 V7 全字段字典），返回插入条数"""
    if not records:
        return 0

    normalized = []
    for rec in records:
        row = {field: rec.get(field) for field in HOTEL_INSERT_FIELDS}
        normalized.append(row)

    cols_sql = ", ".join(HOTEL_INSERT_FIELDS)
    vals_sql = ", ".join(f":{f}" for f in HOTEL_INSERT_FIELDS)

    conn = sqlite3.connect(db_path)
    try:
        sql = f"INSERT INTO hotels ({cols_sql}) VALUES ({vals_sql})"
        conn.executemany(sql, normalized)
        conn.commit()
        count = len(normalized)
        logger.info(f"✓ 已写入数据库 {count} 条记录")
        return count
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ==================== 用户偏好管理（备选 / 淘汰） ====================

def set_hotel_preference(
    db_path: str,
    city: str,
    hotel_name: str,
    status: str,
    note: str = "",
) -> None:
    """设置或清除酒店人工标记：status 可为 'shortlist' | 'blacklist' | 'neutral'"""
    conn = sqlite3.connect(db_path)
    try:
        if status == "neutral" or not status:
            conn.execute(
                "DELETE FROM hotel_preferences WHERE city = ? AND hotel_name = ?",
                (city, hotel_name),
            )
        else:
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            conn.execute(
                """
                INSERT INTO hotel_preferences (city, hotel_name, status, note, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(city, hotel_name) DO UPDATE SET
                    status = excluded.status,
                    note = excluded.note,
                    updated_at = excluded.updated_at
                """,
                (city, hotel_name, status, note, now_str),
            )
        conn.commit()
    finally:
        conn.close()


def get_hotel_preferences(db_path: str) -> dict[tuple[str, str], dict]:
    """返回 {(city, hotel_name): {'status': ..., 'note': ..., 'updated_at': ...}}"""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        cur = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='hotel_preferences'"
        )
        if cur.fetchone() is None:
            return {}
        rows = conn.execute("SELECT * FROM hotel_preferences").fetchall()
        return {(r["city"], r["hotel_name"]): dict(r) for r in rows}
    finally:
        conn.close()


def get_blacklisted_hotels(db_path: str, city: Optional[str] = None) -> set[str]:
    """获取指定城市（或全部）已被标记为淘汰拉黑的酒店名称集合"""
    prefs = get_hotel_preferences(db_path)
    result = set()
    for (p_city, h_name), info in prefs.items():
        if info.get("status") == "blacklist":
            if city is None or p_city == city:
                result.add(h_name)
    return result


# ==================== V7 选房快照与历史涨跌聚合查询 ====================

def get_latest_v2_hotels(
    db_path: str,
    cities: Optional[list[str]] = None,
    adults: Optional[int] = None,
    schema_version: int = 2,
) -> list[dict]:
    """查询最新口径下每家酒店（按 city + adults + hotel_name 去重取最新一次抓取）的快照，
    并自动附带历史最低单晚价、上一次单晚价、价格涨跌差额与用户备选/淘汰状态。
    """
    if not Path(db_path).exists():
        return []

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        where_clauses = ["schema_version >= ?"]
        params: list = [schema_version]

        if cities:
            placeholders = ",".join("?" for _ in cities)
            where_clauses.append(f"city IN ({placeholders})")
            params.extend(cities)

        if adults is not None:
            where_clauses.append("adults = ?")
            params.append(adults)

        where_sql = " AND ".join(where_clauses)
        rows = conn.execute(
            f"SELECT * FROM hotels WHERE {where_sql} ORDER BY scraped_at DESC, id DESC",
            params,
        ).fetchall()
    finally:
        conn.close()

    prefs = get_hotel_preferences(db_path)

    # 按 (city, adults, hotel_name) 聚合：第一条为最新快照，其余为历史记录计算涨跌
    grouped: dict[tuple[str, int, str], list[dict]] = {}
    for r in rows:
        d = dict(r)
        key = (d.get("city") or "", int(d.get("adults") or 2), d.get("hotel_name") or "")
        grouped.setdefault(key, []).append(d)

    snapshots: list[dict] = []
    for (city, ad, h_name), history in grouped.items():
        latest = dict(history[0])
        curr_nightly = latest.get("nightly_price_cny")

        prev_prices = [
            h["nightly_price_cny"]
            for h in history[1:]
            if h.get("nightly_price_cny") is not None
        ]
        all_prices = [
            h["nightly_price_cny"]
            for h in history
            if h.get("nightly_price_cny") is not None
        ]

        latest["history_runs"] = len(history)
        latest["hist_min_nightly_cny"] = min(all_prices) if all_prices else curr_nightly
        latest["prev_nightly_cny"] = prev_prices[0] if prev_prices else None

        if curr_nightly is not None and latest["prev_nightly_cny"] is not None:
            latest["price_delta_vs_prev"] = round(curr_nightly - latest["prev_nightly_cny"], 1)
        else:
            latest["price_delta_vs_prev"] = 0.0

        pref = prefs.get((city, h_name), {})
        latest["pref_status"] = pref.get("status", "neutral")
        latest["pref_note"] = pref.get("note", "")
        snapshots.append(latest)

    return snapshots


# ==================== 基础数据查询 ====================

def get_record_count(db_path: str) -> int:
    """查询数据库中的总记录数"""
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute("SELECT COUNT(*) FROM hotels").fetchone()
        return row[0] if row else 0
    finally:
        conn.close()


def get_latest_scrape_time(db_path: str) -> Optional[str]:
    """查询最近一次抓取的时间"""
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute("SELECT MAX(scraped_at) FROM hotels").fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def get_all_records(db_path: str, limit: int = 100) -> list[dict]:
    """查询最近抓取的所有记录"""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT * FROM hotels ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


# ==================== 机票数据表（保持既有接口完全兼容） ====================

def init_flights_table(db_path: str = "booking_data.db") -> str:
    """初始化 flights 数据表（与 hotels 同库），返回数据库绝对路径"""
    abs_path = str(Path(db_path).resolve())

    conn = sqlite3.connect(abs_path)
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS flights (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                origin          TEXT    NOT NULL,
                destination     TEXT    NOT NULL,
                flight_date     TEXT    NOT NULL,
                price_cny       TEXT,
                price_num       REAL,
                airline_info    TEXT,
                booking_link    TEXT,
                cabin_class     TEXT,
                adults          INTEGER,
                scraped_at      TEXT    NOT NULL
            )
        """)

        _migrate_add_column(conn, "flights", "price_num", "REAL")
        _migrate_add_column(conn, "flights", "airline_info", "TEXT")
        _migrate_add_column(conn, "flights", "booking_link", "TEXT")
        _migrate_add_column(conn, "flights", "cabin_class", "TEXT")
        _migrate_add_column(conn, "flights", "adults", "INTEGER")

        conn.execute("CREATE INDEX IF NOT EXISTS idx_flight_scraped_at ON flights(scraped_at)")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_flight_route "
            "ON flights(origin, destination, flight_date)"
        )
        conn.commit()
        logger.info(f"✓ 机票数据表已就绪: {abs_path}")
    finally:
        conn.close()

    return abs_path


def insert_flight_records(db_path: str, records: list[dict]) -> int:
    """批量插入机票记录，返回插入条数"""
    if not records:
        return 0

    conn = sqlite3.connect(db_path)
    try:
        sql = """
            INSERT INTO flights
                (origin, destination, flight_date, price_cny, price_num,
                 airline_info, booking_link, cabin_class, adults, scraped_at)
            VALUES
                (:origin, :destination, :flight_date, :price_cny, :price_num,
                 :airline_info, :booking_link, :cabin_class, :adults, :scraped_at)
        """
        conn.executemany(sql, records)
        conn.commit()
        count = conn.total_changes
        logger.info(f"✓ 已写入机票数据库 {count} 条记录")
        return count
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_flight_record_count(db_path: str) -> int:
    """查询机票数据库中的总记录数"""
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute("SELECT COUNT(*) FROM flights").fetchone()
        return row[0] if row else 0
    finally:
        conn.close()


def get_all_flight_records(db_path: str, limit: int = 100) -> list[dict]:
    """查询最近抓取的所有机票记录"""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT * FROM flights ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def get_latest_flight_prices(db_path: str) -> list[dict]:
    """获取每个航线的最新价格（去重：同一航线取最新抓取的一条）"""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute("""
            SELECT f.* FROM flights f
            INNER JOIN (
                SELECT origin, destination, flight_date, MAX(scraped_at) AS max_ts
                FROM flights
                GROUP BY origin, destination, flight_date
            ) latest
            ON f.origin = latest.origin
               AND f.destination = latest.destination
               AND f.flight_date = latest.flight_date
               AND f.scraped_at = latest.max_ts
            ORDER BY f.flight_date ASC, f.id ASC
        """).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()
