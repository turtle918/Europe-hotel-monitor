"""
选房推荐简报生成器 & PushPlus 微信定时推送模块 (V7)

功能：
  1. 读取 booking_data.db 中最新口径 (schema_version >= 2) 的酒店快照与用户 ⭐备选/❌淘汰 偏好
  2. 自动汇总 6 城 17 晚【1人独行】与【2人结伴】全程预估含税总花费与每晚均价
  3. 检测 ⭐备选房源 价格异动，若较上次明显降价则在简报置顶并在微信推送标题高亮【📉备选降价提醒】
  4. 生成结构化 Markdown 简报 (hotel_selection_brief.md)，按行程顺序展示每城 1人/2人 Top 3 横向对比
  5. 从环境变量 / .env 安全读取 PUSHPLUS_TOKEN 调用 PushPlus API 推送至个人微信（绝不打印任何凭证内容）

用法：
  python report_notifier.py             # 生成简报；若配置了 PUSHPLUS_TOKEN 则自动推送微信
  python report_notifier.py --no-push   # 仅生成本地 hotel_selection_brief.md，不发送微信推送
"""

import argparse
from datetime import datetime
import json
import logging
import os
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse
import urllib.request

from config import ScraperConfig, load_local_env
from database import get_latest_v2_hotels, init_db

load_local_env()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("ReportNotifier")

PUSHPLUS_ENDPOINT = "https://www.pushplus.plus/send"

_KEEP_BOOKING_PARAMS = (
    "checkin",
    "checkout",
    "group_adults",
    "no_rooms",
    "group_children",
    "selected_currency",
)


def _clean_booking_url(raw_url: str | None) -> str:
    """校验并精简 Booking.com 详情页 URL（保留入住日期/人数等核心参数，去掉超长追踪参数）"""
    if not raw_url:
        return ""
    url = str(raw_url).strip()
    if not url or url.upper() == "N/A" or not url.startswith(("http://", "https://")):
        return ""

    parsed = urlparse(url)
    if "booking.com" not in parsed.netloc.lower():
        return url

    qs = parse_qs(parsed.query, keep_blank_values=False)
    kept: dict[str, str] = {}
    for key in _KEEP_BOOKING_PARAMS:
        if key in qs and qs[key]:
            kept[key] = qs[key][0]

    clean_query = urlencode(kept) if kept else ""
    return urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", clean_query, ""))


def _format_hotel_link(rec: dict) -> str:
    """生成推送卡片中的 Booking 酒店详情页直达链接"""
    booking_url = _clean_booking_url(rec.get("detail_link"))
    if booking_url:
        return f"[点击直达 Booking 酒店页面]({booking_url})"
    return "暂无可用链接"


def _effective_rank_score(rec: dict) -> float:
    """综合 AI 评分与客观性价比分用于排序（⭐备选优先置顶）"""
    pref_boost = 100.0 if rec.get("pref_status") == "shortlist" else 0.0
    ai_sc = None
    try:
        if rec.get("ai_score") not in (None, "N/A", ""):
            ai_sc = float(rec["ai_score"])
    except (ValueError, TypeError):
        ai_sc = None
    val_sc = float(rec.get("value_score") or 0.0)
    base = (0.55 * ai_sc + 0.45 * val_sc) if ai_sc is not None else val_sc
    return pref_boost + base


def _format_badges(rec: dict) -> str:
    badges: list[str] = []
    if rec.get("pref_status") == "shortlist":
        badges.append("⭐备选")
    if rec.get("accommodation_track") == "hostel_dorm":
        badges.append("🛏️青旅床位")
    else:
        badges.append("🚿独卫房" if rec.get("private_bathroom") == 1 else "🚪独立房(公卫)")
    if rec.get("has_elevator") == 1:
        badges.append("🛗电梯")
    elif rec.get("has_elevator") == 0:
        badges.append("⚠️无电梯")
    if rec.get("has_luggage_storage") == 1:
        badges.append("🧳存包")
    if rec.get("near_subway") == 1:
        badges.append("🚇近地铁")
    if rec.get("breakfast_included") == 1:
        badges.append("🥐含早")
    return " ".join(badges)


def _format_price_trend(rec: dict) -> str:
    delta = rec.get("price_delta_vs_prev") or 0.0
    if delta <= -10:
        return f" *(📉降¥{abs(delta):.0f}/晚)*"
    if delta >= 15:
        return f" *(📈涨¥{delta:.0f}/晚)*"
    return ""


def _pick_top_for_1p(candidates: list[dict], top_k: int = 3) -> list[dict]:
    """1人模式精选：确保同时覆盖最优独立房与最优青旅（若两者皆有），方便直观对比差价"""
    ranked = sorted(candidates, key=_effective_rank_score, reverse=True)
    if len(ranked) <= top_k:
        return ranked

    privates = [r for r in ranked if r.get("accommodation_track") != "hostel_dorm"]
    dorms = [r for r in ranked if r.get("accommodation_track") == "hostel_dorm"]

    selected: list[dict] = []
    if privates and dorms:
        # 保证至少有 1 家最优独立房和 1 家最优青旅进入 Top 3 同台比价
        selected.append(privates[0])
        selected.append(dorms[0])
        for r in ranked:
            if r not in selected and len(selected) < top_k:
                selected.append(r)
        selected.sort(key=_effective_rank_score, reverse=True)
        return selected
    return ranked[:top_k]


def build_brief_markdown(db_path: str, cfg: ScraperConfig) -> tuple[str, str, list[dict]]:
    """生成 Markdown 简报内容，返回 (push_title, markdown_body, price_drop_alerts)"""
    cities_cfg = cfg.CITY_TASKS
    city_keys = [c["city"] for c in cities_cfg]
    all_snaps = get_latest_v2_hotels(db_path, cities=city_keys, schema_version=cfg.SCHEMA_VERSION)

    # 排除用户已拉黑房源
    valid_snaps = [r for r in all_snaps if r.get("pref_status") != "blacklist"]

    # 检测 ⭐备选房源 明显降价（降幅 >= ¥40/晚 或 >= 5%）
    drop_alerts: list[dict] = []
    for r in valid_snaps:
        if r.get("pref_status") == "shortlist":
            delta = r.get("price_delta_vs_prev") or 0.0
            prev = r.get("prev_nightly_cny")
            if prev and (delta <= -40 or (prev > 0 and abs(delta) / prev >= 0.05 and delta < 0)):
                drop_alerts.append(r)

    # 按 (city, adults) 分组
    grouped: dict[tuple[str, int], list[dict]] = {}
    for r in valid_snaps:
        grouped.setdefault((r["city"], int(r.get("adults") or 2)), []).append(r)

    # 计算 1人 与 2人 全程预算汇总（有数据城市累加）
    budget_summary: dict[int, dict] = {}
    for ad in (1, 2):
        covered_nights = 0
        covered_cities = 0
        total_cost = 0.0
        for task in cities_cfg:
            c_list = grouped.get((task["city"], ad), [])
            if not c_list:
                continue
            best = sorted(c_list, key=_effective_rank_score, reverse=True)[0]
            nights = int(best.get("stay_nights") or 1)
            covered_cities += 1
            covered_nights += nights
            total_cost += float(best.get("final_total_cny") or (best.get("nightly_price_cny", 0) * nights))
        budget_summary[ad] = {
            "cities": covered_cities,
            "nights": covered_nights,
            "total_cny": round(total_cost),
            "avg_nightly": round(total_cost / covered_nights) if covered_nights else 0,
            "per_person_nightly": round((total_cost / covered_nights) / ad) if covered_nights else 0,
        }

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    if drop_alerts:
        title = f"【📉备选降价提醒】欧洲选房简报 ({now_str[:10]})"
    else:
        b2 = budget_summary[2]
        b1 = budget_summary[1]
        if b2["cities"] > 0:
            title = f"🏨 欧洲选房简报｜1人均¥{b1['avg_nightly']}/晚 · 2人总均¥{b2['avg_nightly']}/晚"
        else:
            title = f"🏨 欧洲6城选房监控简报 ({now_str[:10]})"

    lines: list[str] = [
        f"# 🏨 欧洲行程选酒店参考简报",
        f"> 生成时间：`{now_str}` ｜ 价格口径：**含税费真实落地价（免费取消 + 空调硬筛）**",
        "",
    ]

    if not valid_snaps:
        lines.append("⚠️ 当前暂无符合新口径（V7）的酒店抓取记录，请先运行 `python booking_scraper.py`。")
        return title, "\n".join(lines), drop_alerts

    # 1) 置顶备选降价提醒
    if drop_alerts:
        lines.append("## 📉 备选池降价提醒")
        for a in drop_alerts:
            city_cn = cfg.CITY_PROFILES.get(a["city"], {}).get("city_cn", a["city"])
            booking_url = _clean_booking_url(a.get("detail_link"))
            hotel_label = f"[{a['hotel_name']}]({booking_url})" if booking_url else a["hotel_name"]
            nav_suffix = f" 👉 [直达酒店页面]({booking_url})" if booking_url else ""
            lines.append(
                f"- **{city_cn} · {hotel_label}** ({a['adults']}人)："
                f"现含税 **¥{a['nightly_price_cny']:.0f}/晚** "
                f"（较上次 **¥{a['prev_nightly_cny']:.0f}** 立降 **¥{abs(a['price_delta_vs_prev']):.0f}/晚**）"
                f"{nav_suffix}"
            )
        lines.append("")

    # 2) 全程预算试算总览表
    lines.extend([
        "## 💰 全程首选组合预算试算（优先按⭐备选汇总，未选城市取第1名）",
        "",
        "| 出行方案 | 已覆盖城市/晚数 | 含税总花费 | 平均每晚总价 | 人均每晚花费 |",
        "| :--- | :--- | :--- | :--- | :--- |",
    ])
    for ad, label in ((1, "👤 1人独行（含青旅/划算独立房）"), (2, "👥 2人结伴（纯独立房+独卫）")):
        b = budget_summary[ad]
        if b["cities"] > 0:
            lines.append(
                f"| {label} | {b['cities']} 城 / {b['nights']} 晚 | **¥{b['total_cny']:,}** | "
                f"¥{b['avg_nightly']:,}/晚 | **¥{b['per_person_nightly']:,}/人/晚** |"
            )
    lines.append("")

    # 3) 按行程顺序输出各城市 Top 3 横向对比
    for idx, task in enumerate(cities_cfg, 1):
        city = task["city"]
        city_cn = task.get("city_cn") or cfg.CITY_PROFILES.get(city, {}).get("city_cn", city)
        c_1p = grouped.get((city, 1), [])
        c_2p = grouped.get((city, 2), [])
        if not c_1p and not c_2p:
            continue

        anchor_label = cfg.CITY_PROFILES.get(city, {}).get("anchor_name", "核心锚点")
        lines.extend([
            "---",
            f"## {idx}. {city_cn}（`{task['checkin']}` → `{task['checkout']}`）",
            f"📍 测距锚点：**{anchor_label}**",
            "",
        ])

        for ad, mode_title, picker in (
            (1, "### 👤 1人独行 Top 3（青旅 vs 划算独立房同台比价）", lambda xs: _pick_top_for_1p(xs, 3)),
            (2, "### 👥 2人结伴 Top 3（纯独立房间 + 独立卫浴）", lambda xs: sorted(xs, key=_effective_rank_score, reverse=True)[:3]),
        ):
            pool = grouped.get((city, ad), [])
            if not pool:
                continue
            top_list = picker(pool)
            lines.append(mode_title)
            lines.append("")
            for rank_i, r in enumerate(top_list, 1):
                nightly = r.get("nightly_price_cny") or 0
                total_stay = r.get("final_total_cny") or 0
                pp = r.get("per_person_nightly_cny") or nightly
                dist_str = (
                    f"距锚点 {r['distance_to_anchor_km']:.2f}km"
                    if r.get("distance_to_anchor_km") is not None
                    else (r.get("district_name") or "市区")
                )
                rev_cnt_str = f"{r['review_count']}评" if r.get("review_count") else "多评"
                tag = r.get("ai_tag") or "⭐优选"
                sc_disp = r.get("ai_score") or r.get("value_score") or "-"
                price_extra = f"（人均¥{pp:.0f}/晚，{r.get('stay_nights', '')}晚含税共¥{total_stay:,.0f}）" if ad == 2 else f"（{r.get('stay_nights', '')}晚含税共¥{total_stay:,.0f}）"

                booking_url = _clean_booking_url(r.get("detail_link"))
                title_name = f"[{r['hotel_name']}]({booking_url})" if booking_url else r["hotel_name"]

                lines.extend([
                    f"**TOP {rank_i}｜{title_name}** `{tag}`",
                    f"- **价格**：**¥{nightly:,.0f}/晚**{ _format_price_trend(r) } {price_extra}",
                    f"- **口碑与位置**：综合 **{r['review_score']}分** ({rev_cnt_str}) ｜ 推荐度 **{sc_disp}/10** ｜ {dist_str} ｜ {_format_badges(r)}",
                    f"- **房型**：`{r.get('room_type', 'Standard')}`",
                    f"- **👍 亮点**：{r.get('ai_pros') or '位置便利，性价比突出'}",
                    f"- **⚠️ 排雷**：{r.get('ai_cons') or '未检出明显硬伤'}",
                    f"- **🔗 直达链接**：{_format_hotel_link(r)}",
                    "",
                ])

    return title, "\n".join(lines), drop_alerts


def push_to_wechat_pushplus(title: str, markdown_content: str) -> bool:
    """通过 PushPlus API 推送简报至微信（凭证仅从环境变量读取，严禁打印 Token）"""
    token = os.getenv("PUSHPLUS_TOKEN", "").strip()
    if not token:
        logger.info("ℹ 未检测到环境变量 PUSHPLUS_TOKEN，本次仅保存本地 Markdown 简报，跳过微信推送。")
        return False

    payload = {
        "token": token,
        "title": title[:95],
        "content": markdown_content,
        "template": "markdown",
    }

    try:
        req = urllib.request.Request(
            PUSHPLUS_ENDPOINT,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=25) as resp:
            res = json.loads(resp.read().decode("utf-8"))

        code = res.get("code")
        msg = res.get("msg", "")
        if code == 200:
            logger.info("✅ PushPlus 微信简报推送成功！")
            return True
        else:
            logger.error(f"✗ PushPlus 接口返回非成功状态: code={code}, msg={msg}")
            return False
    except Exception as e:
        logger.error(f"✗ PushPlus 微信推送请求异常（不影响本地简报与数据库）: {type(e).__name__}")
        return False


def main():
    parser = argparse.ArgumentParser(description="生成选房推荐简报并通过 PushPlus 推送微信")
    parser.add_argument("--no-push", action="store_true", help="仅生成本地简报文件，不调用 PushPlus 推送")
    args = parser.parse_args()

    cfg = ScraperConfig()
    db_path = init_db(cfg.db_file)

    title, md_body, drops = build_brief_markdown(db_path, cfg)
    out_path = Path(cfg.brief_file).resolve()
    out_path.write_text(md_body, encoding="utf-8")
    logger.info(f"✓ 选房推荐简报已生成 → {out_path} (备选降价提醒: {len(drops)} 条)")

    if not args.no_push:
        push_to_wechat_pushplus(title, md_body)


if __name__ == "__main__":
    main()
