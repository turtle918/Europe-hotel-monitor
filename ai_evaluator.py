"""
选房性价比与 AI 横向 PK 评估双引擎 (V7)

彻底解决旧版“按城市统一打 10 分、同城酒店毫无区分度”的问题：
  1. 第一层（确定性客观性价比引擎）：
     - 按城市特征动态加权（巴塞/马德里偏向地铁圈 ¥500-750 甜点价；巴黎/阿维尼翁/五渔村/佛罗伦萨加权火车站步行距离与电梯）
     - 青旅床位 (hostel_dorm) 与独立房间 (private_room) 分赛道评估价格甜点度
     - 结合贝叶斯评论数修正口碑、精确锚点距离、推荐/避雷街区、电梯/存包/含早及差评风险扣分，产出 1.0-10.0 的 value_score
     - 自动提炼每家酒店的中文亮点 (ai_pros)、避雷提醒 (ai_cons) 与场景标签 (ai_tag)
  2. 第二层（Gemini 同城横向 PK 参谋）：
     - 当环境变量或 .env 配置了有效 GEMINI_API_KEY 时，按 (城市, 入住人数) 将 Top 10 入围候选打包做同城横向对比
     - 强制拉开分数梯度，输出结合行程动线的大白话推荐理由与排雷建议（密钥通过 HTTP Header 传递，绝不打印或写入日志）
"""

import asyncio
import json
import logging
import os
import sqlite3
import urllib.error
import urllib.request
from pathlib import Path
from typing import Optional

from config import ScraperConfig, load_local_env
from database import init_db

load_local_env()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("AIEvaluator")

GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-helium")
AI_CONCURRENCY = int(os.getenv("AI_CONCURRENCY", "3"))

_PLACEHOLDER_PATTERNS = (
    "your-api-key",
    "your_api_key",
    "your-gemini-key",
    "placeholder",
    "替换为",
)


def _has_valid_gemini_key() -> bool:
    """支持新版 Google AI Studio Authorization Key 与传统 AIza Key"""
    key = os.getenv("GEMINI_API_KEY", "").strip()
    if len(key) < 20:
        return False
    low = key.lower()
    return not any(p in low for p in _PLACEHOLDER_PATTERNS)


def _clamp(val: float, lo: float = 1.0, hi: float = 10.0) -> float:
    return max(lo, min(hi, val))


def _safe_float(val, default: Optional[float] = None) -> Optional[float]:
    if val is None or val == "N/A" or val == "":
        return default
    try:
        return float(str(val).replace(",", "").replace("¥", "").strip())
    except (ValueError, TypeError):
        return default


# ==================== 第一层：确定性客观性价比公式 ====================

def compute_objective_evaluation(row: dict, cfg: ScraperConfig) -> dict:
    """计算单家酒店的客观性价比分 (value_score) 并生成规则提炼的亮点/避雷/标签"""
    city = row.get("city", "")
    adults = int(row.get("adults") or 2)
    track = row.get("accommodation_track") or "private_room"
    profile = cfg.CITY_PROFILES.get(city, {})
    transit_mode = profile.get("transit_mode", "metro_sweet_spot")

    nightly = _safe_float(row.get("nightly_price_cny")) or _safe_float(row.get("price_cny"), 850.0)
    rev_score = _safe_float(row.get("review_score"), 8.0)
    rev_count = int(row.get("review_count") or 45)
    loc_score = _safe_float(row.get("location_score"))
    clean_score = _safe_float(row.get("cleanliness_score"))
    dist_km = _safe_float(row.get("distance_to_anchor_km"))

    # 1) 价格甜点分 (1-10)
    if track == "hostel_dorm":
        lo_sweet, hi_sweet = cfg.sweet_spot_hostel_cny  # (180, 420)
        if nightly <= lo_sweet:
            price_score = 9.8
        elif nightly <= hi_sweet:
            price_score = 9.6 - 1.5 * ((nightly - lo_sweet) / max(1, hi_sweet - lo_sweet))
        elif nightly <= 700:
            price_score = 8.1 - 2.3 * ((nightly - hi_sweet) / (700 - hi_sweet))
        else:
            price_score = max(4.2, 5.8 - (nightly - 700) / 150.0)
    else:
        lo_sweet, hi_sweet = cfg.sweet_spot_private_cny  # (480, 750)
        if nightly <= lo_sweet:
            price_score = 9.8
        elif nightly <= hi_sweet:
            price_score = 9.5 - 1.3 * ((nightly - lo_sweet) / max(1, hi_sweet - lo_sweet))
        elif nightly <= cfg.max_nightly_price_cny:
            price_score = 8.2 - 2.4 * (
                (nightly - hi_sweet) / max(1, cfg.max_nightly_price_cny - hi_sweet)
            )
        else:
            price_score = 4.5

    # 2) 贝叶斯评论数修正口碑分 (1-10)
    prior_n, prior_mean = 70.0, 7.9
    bayes = (rev_count * rev_score + prior_n * prior_mean) / (rev_count + prior_n)
    # 将 7.5~9.6 区间拉伸到更有区分度的 6.5~9.8
    rep_score = 6.5 + (bayes - 7.5) * 1.65
    if rev_count >= 1000:
        rep_score += 0.35
    elif rev_count >= 400:
        rep_score += 0.20
    if clean_score is not None:
        rep_score = 0.8 * rep_score + 0.2 * clean_score
    rep_score = _clamp(rep_score)

    # 3) 交通与街区安全分 (1-10)
    ideal_km = profile.get("ideal_walk_km", 1.2)
    max_km = profile.get("max_distance_km", 4.0)
    if dist_km is not None:
        if dist_km <= ideal_km:
            transit_score = 9.6 - 0.5 * (dist_km / max(0.3, ideal_km))
        else:
            ratio = min(1.3, (dist_km - ideal_km) / max(0.5, max_km - ideal_km))
            decay = 3.2 if transit_mode in ("luggage_transit", "luggage_flat") else 2.0
            transit_score = 9.1 - decay * ratio
    elif loc_score is not None:
        transit_score = loc_score - 0.5
    else:
        transit_score = 7.6

    if row.get("near_subway") == 1:
        transit_score += 0.45 if transit_mode == "metro_sweet_spot" else 0.25

    if loc_score is not None:
        transit_score = 0.75 * transit_score + 0.25 * loc_score

    zone_tag = row.get("zone_tag") or "normal"
    if zone_tag == "recommended":
        transit_score += 0.45
    elif zone_tag == "avoid_warning":
        transit_score -= 1.80
    transit_score = _clamp(transit_score)

    # 4) 拖箱与入住省心设施分 (1-10)
    comfort_score = 7.8
    elev = row.get("has_elevator")
    if elev == 1:
        comfort_score += 1.1 if transit_mode in ("luggage_transit", "luggage_flat") else 0.7
    elif elev == 0:
        comfort_score -= 1.5 if transit_mode in ("luggage_transit", "luggage_flat") else 0.9

    if row.get("has_luggage_storage") == 1:
        comfort_score += 0.55
    if row.get("breakfast_included") == 1:
        comfort_score += 0.60
    if adults == 1 and track == "private_room" and row.get("private_bathroom") == 1:
        comfort_score += 0.45

    cons_raw = row.get("guest_cons_raw") or ""
    if "噪音" in cons_raw or "隔音" in cons_raw:
        comfort_score -= 0.45
    if "爬坡" in cons_raw:
        comfort_score -= 0.90
    if "空调" in cons_raw:
        comfort_score -= 0.70
    comfort_score = _clamp(comfort_score)

    # 5) 按城市特征合成总性价比分
    if transit_mode == "metro_sweet_spot":
        # 巴塞罗那 / 马德里：安全地铁圈 + 甜点价格权重更高
        w_price, w_rep, w_tran, w_comf = 0.40, 0.28, 0.22, 0.10
    elif transit_mode == "luggage_flat":
        # 五渔村拉斯佩齐亚：平地近火车站权重最高
        w_price, w_rep, w_tran, w_comf = 0.28, 0.25, 0.35, 0.12
    else:
        # 巴黎(2晚换乘) / 阿维尼翁 / 佛罗伦萨：火车站步行圈与电梯权重并重
        w_price, w_rep, w_tran, w_comf = 0.31, 0.27, 0.30, 0.12

    value_score = round(
        _clamp(
            price_score * w_price
            + rep_score * w_rep
            + transit_score * w_tran
            + comfort_score * w_comf
        ),
        1,
    )

    # ---- 生成清晰易读的规则亮点与避雷提示（作为默认及无 API Key 时的可靠输出） ----
    pros_parts: list[str] = []
    anchor_name = row.get("anchor_name") or profile.get("anchor_name", "核心枢纽")
    if dist_km is not None:
        if dist_km <= 0.6:
            pros_parts.append(f"步行约{int(max(2, round(dist_km * 13)))}分钟直达{anchor_name}({dist_km:.2f}km)")
        else:
            pros_parts.append(f"距{anchor_name} {dist_km:.2f}km")
    elif row.get("district_name") and row.get("district_name") != "N/A":
        pros_parts.append(f"位于{row['district_name']}")

    if zone_tag == "recommended":
        pros_parts.append("核心安全推荐街区")
    if row.get("near_subway") == 1:
        pros_parts.append("近地铁口")
    if elev == 1:
        pros_parts.append("有电梯免扛箱")
    if row.get("has_luggage_storage") == 1:
        pros_parts.append("支持寄存行李/24h前台")
    if row.get("breakfast_included") == 1:
        pros_parts.append("含早餐")
    if adults == 1 and track == "private_room":
        rt = (row.get("room_type") or "").lower()
        if "double" in rt or "twin" in rt or "queen" in rt:
            pros_parts.append("1人独享双人房优惠价")
        elif row.get("private_bathroom") == 1:
            pros_parts.append("1人独立房带独卫")
    pros_parts.append(f"{rev_score:.1f}分/{rev_count}条评价验证")

    cons_parts: list[str] = []
    if cons_raw:
        cons_parts.append(cons_raw)
    if track == "hostel_dorm":
        cons_parts.append("多人间床位（需自备耳塞/挂锁）")
    elif row.get("private_bathroom") == 0:
        cons_parts.append("公共卫浴（非独卫）")
    if elev is None and int(row.get("detail_scraped") or 0) == 1:
        cons_parts.append("详情未明确标注电梯，大件行李建议留言确认楼层")
    if not cons_parts:
        cons_parts.append("未检出明显硬伤，免费取消可先锁房保底")

    # 场景标签
    if zone_tag == "avoid_warning":
        rule_tag = "⚠️ 街区/地形需谨慎"
    elif track == "hostel_dorm" and value_score >= 8.3:
        rule_tag = "🎒 1人青旅高性价比"
    elif adults == 1 and track == "private_room" and nightly <= 720:
        rule_tag = "🛏️ 1人独享房间甜点"
    elif dist_km is not None and dist_km <= 0.75 and elev == 1:
        rule_tag = "🧳 车站拖箱极省心"
    elif nightly <= (cfg.sweet_spot_private_cny[1] if track == "private_room" else cfg.sweet_spot_hostel_cny[1]):
        rule_tag = "💰 甜点价高口碑"
    else:
        rule_tag = "⭐ 稳妥品质备选"

    return {
        "value_score": value_score,
        "rule_pros": " · ".join(pros_parts[:5]),
        "rule_cons": "；".join(cons_parts[:3]),
        "rule_tag": rule_tag,
    }


# ==================== 第二层：Gemini 同城横向 PK ====================

def _call_gemini_rest_sync(prompt_text: str, system_text: str) -> list[dict]:
    """调用当前官方 Gemini Interactions API (gemini-helium + JSON Schema 结构化输出)。
    密钥仅通过 HTTP Header (x-goog-api-key) 传递，绝不暴露于 URL 或日志。
    """
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    url = "https://generativelanguage.googleapis.com/v1beta/interactions"

    payload = {
        "model": GEMINI_MODEL,
        "system_instruction": system_text,
        "input": prompt_text,
        "store": False,
        "response_format": {
            "type": "text",
            "mime_type": "application/json",
            "schema": {
                "type": "object",
                "properties": {
                    "hotels": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {"type": "integer"},
                                "ai_score": {"type": "number"},
                                "ai_tag": {"type": "string"},
                                "ai_pros": {"type": "string"},
                                "ai_cons": {"type": "string"},
                            },
                            "required": ["id", "ai_score", "ai_tag", "ai_pros", "ai_cons"],
                        },
                    }
                },
                "required": ["hotels"],
            },
        },
    }

    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Api-Revision": "2026-05-20",
            "x-goog-api-key": api_key,
        },
        method="POST",
    )

    with urllib.request.urlopen(req, timeout=60) as resp:
        resp_data = json.loads(resp.read().decode("utf-8"))

    # 从 Interactions API 的 steps[type=='model_output'] 提取最终 JSON 文本
    text_chunks: list[str] = []
    for step in resp_data.get("steps") or []:
        if step.get("type") == "model_output":
            for part in step.get("content") or []:
                if part.get("type") == "text" and part.get("text"):
                    text_chunks.append(part["text"])

    raw_json = "".join(text_chunks).strip()
    if not raw_json and resp_data.get("output_text"):
        raw_json = str(resp_data["output_text"]).strip()
    if not raw_json:
        raise RuntimeError("Interactions API 未返回 model_output 文本")

    parsed = json.loads(raw_json)
    if isinstance(parsed, dict) and "hotels" in parsed:
        return parsed["hotels"]
    if isinstance(parsed, list):
        return parsed
    raise ValueError("Gemini 返回 JSON 结构不符合预期列表")


PK_SYSTEM_PROMPT = (
    "你是一位严苛、务实的欧洲自由行选酒店参谋。用户正在挑选2027年7-8月欧洲6城17晚住宿，"
    "预算上限¥1000/晚，核心诉求是【高性价比甜点优先 + 安全便利不踩雷】。"
    "你会收到同一城市、同一入住人数下的候选酒店真实档案列表。"
    "请对它们做【同城横向对比】，必须拉开分数梯度（禁止全部打9-10分，推荐区间 6.2~9.5，精确到小数点后1位）："
    "1) 巴黎/阿维尼翁/五渔村拉斯佩齐亚/佛罗伦萨需重点考量距火车站拖箱距离、有无电梯、是否爬坡；"
    "2) 巴塞罗那/马德里只要街区安全且近地铁，优先奖励 ¥500-750/晚的高口碑甜点房；"
    "3) 1人模式下若独立单/双人间只比青旅床位贵一点但体验大幅跃升，请明确指出；"
    "4) 严禁编造输入中不存在的设施或距离数据。"
    "请严格输出 JSON 数组，每个元素格式为："
    '{"id": 整数ID, "ai_score": 浮点数(6.0-9.6), "ai_tag": "不超过9字标签(带emoji)", '
    '"ai_pros": "35字内核心推荐亮点", "ai_cons": "35字内真实避雷点或注意事项"}'
)


async def _evaluate_group_gemini(
    city: str,
    adults: int,
    candidates: list[dict],
    cfg: ScraperConfig,
    sem: asyncio.Semaphore,
) -> dict[int, dict]:
    """对同城同人数模式的 Top 候选执行一次 Gemini 横向对比，返回 {row_id: eval_dict}"""
    profile = cfg.CITY_PROFILES.get(city, {})
    items_for_prompt = []
    for r in candidates:
        items_for_prompt.append({
            "id": r["id"],
            "hotel_name": r["hotel_name"],
            "track": "青旅床位" if r.get("accommodation_track") == "hostel_dorm" else "独立房间",
            "room_type": r.get("room_type"),
            "private_bathroom": bool(r.get("private_bathroom")),
            "nightly_price_cny_tax_incl": r.get("nightly_price_cny"),
            "review_score": r.get("review_score"),
            "review_count": r.get("review_count"),
            "cleanliness_score": r.get("cleanliness_score"),
            "district": r.get("district_name"),
            "zone_safety": r.get("zone_tag"),
            "distance_to_anchor_km": r.get("distance_to_anchor_km"),
            "anchor_name": r.get("anchor_name"),
            "near_subway": bool(r.get("near_subway")),
            "has_elevator": r.get("has_elevator"),
            "has_luggage_storage": r.get("has_luggage_storage"),
            "breakfast_included": bool(r.get("breakfast_included")),
            "objective_value_score": r.get("value_score"),
            "guest_review_notes": (r.get("guest_pros_raw") or "")[:220],
            "detected_risks": r.get("guest_cons_raw") or "无",
        })

    user_prompt = (
        f"城市: {profile.get('city_cn', city)} ({city}) | 入住人数: {adults} 成人\n"
        f"城市交通锚点: {profile.get('anchor_name', '')} | 模式特征: {profile.get('transit_mode', '')}\n"
        f"候选酒店列表 ({len(items_for_prompt)} 家):\n"
        f"{json.dumps(items_for_prompt, ensure_ascii=False, indent=2)}"
    )

    async with sem:
        for attempt in range(1, 3):
            try:
                res_list = await asyncio.to_thread(
                    _call_gemini_rest_sync, user_prompt, PK_SYSTEM_PROMPT
                )
                mapped: dict[int, dict] = {}
                for item in res_list:
                    rid = item.get("id")
                    sc = _safe_float(item.get("ai_score"))
                    if rid is not None and sc is not None:
                        mapped[int(rid)] = {
                            "ai_score": f"{_clamp(sc):.1f}",
                            "ai_tag": str(item.get("ai_tag") or "").strip()[:24],
                            "ai_pros": str(item.get("ai_pros") or "").strip()[:140],
                            "ai_cons": str(item.get("ai_cons") or "").strip()[:140],
                        }
                logger.info(f"  ✓ Gemini 横向 PK 完成: {city} ({adults}成人) → {len(mapped)} 家获差异化点评")
                return mapped
            except urllib.error.HTTPError as e:
                logger.warning(f"  ⚠ Gemini HTTP {e.code} ({city}·{adults}人, 第{attempt}次)")
                if e.code in (429, 500, 503) and attempt < 2:
                    await asyncio.sleep(3)
                    continue
                break
            except Exception as e:
                logger.warning(f"  ⚠ Gemini 调用失败 ({city}·{adults}人): {type(e).__name__}")
                break
    return {}


# ==================== 主评估流水线 ====================

async def evaluate_all_v2_records(db_path: str, cfg: ScraperConfig) -> tuple[int, int]:
    """对所有 V7 记录计算客观性价比分，并对每城每人数最新 Top 10 执行 AI/规则点评"""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM hotels WHERE schema_version >= ?", (cfg.SCHEMA_VERSION,)
            ).fetchall()
        ]
    finally:
        conn.close()

    if not rows:
        logger.info("当前数据库中尚无新口径 (schema_version >= 2) 的酒店记录。")
        return 0, 0

    # Step 1: 计算全部记录的确定性客观性价比分与规则点评
    updates: dict[int, dict] = {}
    for r in rows:
        obj = compute_objective_evaluation(r, cfg)
        r["value_score"] = obj["value_score"]
        updates[r["id"]] = {
            "value_score": obj["value_score"],
            "ai_score": f"{obj['value_score']:.1f}",
            "ai_pros": obj["rule_pros"],
            "ai_cons": obj["rule_cons"],
            "ai_tag": obj["rule_tag"],
        }

    # Step 2: 抽取每个 (city, adults) 的最新去重 Top 10，若配置了 GEMINI_API_KEY 则做横向 PK
    gemini_count = 0
    if _has_valid_gemini_key():
        logger.info(f"🤖 检测到有效 GEMINI_API_KEY，启用 Gemini ({GEMINI_MODEL}) 同城横向 PK …")
        # 按 (city, adults, hotel_name) 取最新一条
        latest_by_hotel: dict[tuple[str, int, str], dict] = {}
        for r in sorted(rows, key=lambda x: (x.get("scraped_at") or "", x["id"]), reverse=True):
            k = (r["city"], int(r.get("adults") or 2), r["hotel_name"])
            if k not in latest_by_hotel:
                latest_by_hotel[k] = r

        grouped: dict[tuple[str, int], list[dict]] = {}
        for (city, ad, _), rec in latest_by_hotel.items():
            grouped.setdefault((city, ad), []).append(rec)

        sem = asyncio.Semaphore(AI_CONCURRENCY)
        tasks = []
        for (city, ad), recs in grouped.items():
            top10 = sorted(recs, key=lambda x: x.get("value_score") or 0.0, reverse=True)[:10]
            tasks.append(_evaluate_group_gemini(city, ad, top10, cfg, sem))

        pk_results = await asyncio.gather(*tasks)
        for group_map in pk_results:
            for rid, ai_info in group_map.items():
                if rid in updates:
                    if ai_info.get("ai_score"):
                        updates[rid]["ai_score"] = ai_info["ai_score"]
                    if ai_info.get("ai_pros"):
                        updates[rid]["ai_pros"] = ai_info["ai_pros"]
                    if ai_info.get("ai_cons"):
                        updates[rid]["ai_cons"] = ai_info["ai_cons"]
                    if ai_info.get("ai_tag"):
                        updates[rid]["ai_tag"] = ai_info["ai_tag"]
                    gemini_count += 1
    else:
        logger.info("📐 本地未配置 GEMINI_API_KEY，已由【确定性客观性价比公式 + 详情规则提炼引擎】生成差异化评分与点评。")

    # Step 3: 批量写回 SQLite
    conn = sqlite3.connect(db_path)
    try:
        conn.executemany(
            """
            UPDATE hotels
            SET value_score = :value_score,
                ai_score    = :ai_score,
                ai_pros     = :ai_pros,
                ai_cons     = :ai_cons,
                ai_tag      = :ai_tag
            WHERE id = :id
            """,
            [{"id": rid, **vals} for rid, vals in updates.items()],
        )
        conn.commit()
    finally:
        conn.close()

    logger.info(f"✅ 评估完成：更新 {len(updates)} 条记录 (其中 Gemini 横向精评 {gemini_count} 条)")
    return len(updates), gemini_count


def main():
    cfg = ScraperConfig()
    db_path = init_db(cfg.db_file)
    asyncio.run(evaluate_all_v2_records(db_path, cfg))


if __name__ == "__main__":
    main()
