"""
Streamlit 选房拍板工作台 (V7)
读取 booking_data.db 最新口径 (schema_version >= 2) 数据：
  - 顶部一键切换「👤 1人独行（青旅 vs 独立房）」与「👥 2人结伴（纯独立房 + 独卫）」
  - 实时试算全程 6 城 17 晚含税总预算、单晚均价、人均每晚及备选降价提醒
  - 按行程顺序展示每城 Top 3 横向 PK 决策卡（含税单晚价、距火车站精确距离、电梯/存包/地铁/含早徽章、亮点与排雷）
  - 支持「⭐ 加入备选 / ❌ 淘汰隐藏」持久化标记（跨抓取周期保留）
  - 折叠面板提供帕累托性价比散点图、历史价格走势与明细导出；保留机票监控 Tab
"""

from datetime import datetime
import math
from pathlib import Path
import sqlite3

import pandas as pd
import plotly.express as px
import streamlit as st

from config import ScraperConfig
from database import (
    get_flight_record_count,
    get_latest_flight_prices,
    get_latest_v2_hotels,
    init_db,
    set_hotel_preference,
)

# ==================== 页面配置 & CSS 样式覆写 ====================
st.set_page_config(
    page_title="欧洲6城选房决策工作台",
    page_icon="🏨",
    layout="wide",
    initial_sidebar_state="expanded",
)

st.markdown("""
<style>
    #MainMenu {visibility: hidden;}
    footer {visibility: hidden;}

    [data-testid="stSidebar"] .stExpander {
        margin-bottom: 0.3rem;
    }
    [data-testid="stMetricValue"] {
        font-weight: 700;
    }
    .stContainer {
        margin-bottom: 1.1rem;
    }
    .badge-pill {
        display: inline-block;
        padding: 2px 8px;
        margin: 2px 4px 2px 0;
        border-radius: 12px;
        font-size: 0.78rem;
        font-weight: 600;
        background-color: rgba(49, 130, 206, 0.14);
    }
    .badge-warn {
        background-color: rgba(229, 62, 62, 0.15);
        color: #c53030;
    }
    .badge-good {
        background-color: rgba(56, 161, 105, 0.16);
        color: #276749;
    }
</style>
""", unsafe_allow_html=True)

CFG = ScraperConfig()
DB_PATH = init_db(str(Path(__file__).parent / CFG.db_file))
BRIEF_PATH = Path(__file__).parent / CFG.brief_file


# ==================== 辅助与排序函数 ====================

def _fmt_cny(val) -> str:
    if val is None or pd.isna(val):
        return "N/A"
    return f"¥{float(val):,.0f}"


def _composite_score(rec: dict) -> float:
    """融合 AI 横向评分与客观性价比分"""
    ai_val = None
    try:
        if rec.get("ai_score") not in (None, "N/A", ""):
            ai_val = float(rec["ai_score"])
    except (ValueError, TypeError):
        ai_val = None
    v_sc = float(rec.get("value_score") or 0.0)
    return round(0.55 * ai_val + 0.45 * v_sc, 2) if ai_val is not None else round(v_sc, 2)


def _rank_key(rec: dict) -> float:
    pref_boost = 100.0 if rec.get("pref_status") == "shortlist" else 0.0
    return pref_boost + _composite_score(rec)


def _load_hotel_history(db_path: str, city: str, adults: int, hotel_name: str) -> pd.DataFrame:
    conn = sqlite3.connect(db_path)
    try:
        df_h = pd.read_sql_query(
            """
            SELECT scraped_at, nightly_price_cny, final_total_cny, review_score
            FROM hotels
            WHERE schema_version >= ? AND city = ? AND adults = ? AND hotel_name = ?
            ORDER BY scraped_at ASC
            """,
            conn,
            params=(CFG.SCHEMA_VERSION, city, adults, hotel_name),
        )
        return df_h
    finally:
        conn.close()


def _update_pref_and_notify(city: str, hotel_name: str, new_status: str, msg: str):
    with st.spinner("正在保存选房标记 …"):
        set_hotel_preference(DB_PATH, city, hotel_name, new_status)
    st.toast(msg, icon="✅")
    st.rerun()


# ==================== 数据加载（带 spinner + toast） ====================

city_keys = [t["city"] for t in CFG.CITY_TASKS]
city_cn_map = {
    t["city"]: t.get("city_cn") or CFG.CITY_PROFILES.get(t["city"], {}).get("city_cn", t["city"])
    for t in CFG.CITY_TASKS
}

with st.spinner("🔄 正在加载最新选房决策快照与历史价格 …"):
    all_snapshots = get_latest_v2_hotels(
        DB_PATH, cities=city_keys, schema_version=CFG.SCHEMA_VERSION
    )

if "loaded_toast_shown" not in st.session_state:
    st.toast(f"✅ 选房数据已就绪，当前有效入围快照 {len(all_snapshots)} 条", icon="🏨")
    st.session_state["loaded_toast_shown"] = True

# ==================== 侧边栏筛选控制 ====================

with st.sidebar:
    st.header("🎛️ 选房过滤与偏好")

    adults_mode = st.radio(
        "👥 出行人数视角",
        options=[1, 2],
        index=1,
        format_func=lambda x: "👤 1人独行 (青旅 vs 独立房)" if x == 1 else "👥 2人结伴 (纯独立房+独卫)",
    )

    if adults_mode == 1:
        track_filter = st.radio(
            "🛏️ 1人房型赛道",
            options=["all", "private_room", "hostel_dorm"],
            format_func=lambda x: {
                "all": "全部（青旅与独立房同台比价）",
                "private_room": "仅看独立房间（含划算双人房）",
                "hostel_dorm": "仅看青旅床位",
            }[x],
        )
    else:
        track_filter = "private_room"

    max_nightly_slider = st.slider(
        "💰 单晚含税上限 (CNY / 晚)",
        min_value=200,
        max_value=CFG.max_nightly_price_cny,
        value=CFG.max_nightly_price_cny,
        step=50,
        format="¥%d",
    )

    only_elevator = st.checkbox("🛗 仅看明确有电梯房源", value=False)
    show_blacklisted = st.checkbox("🗑️ 显示已淘汰(❌)的房源", value=False)
    keyword_q = st.text_input("🔍 关键词搜索（名称/街区/亮点）", "")

    with st.expander("🏙️ 行程城市筛选", expanded=False):
        selected_city_keys = st.multiselect(
            "选择城市",
            options=city_keys,
            default=city_keys,
            format_func=lambda k: city_cn_map.get(k, k),
            label_visibility="collapsed",
        )

    st.divider()
    st.caption(f"📅 行程周期: `2027-07-20` → `2027-08-06` (17晚)")
    st.caption(f"🛡️ 硬红线已启用: 空调 · 免费取消 · 禁私人公寓 · ≥30评")
    if BRIEF_PATH.exists():
        st.download_button(
            "📥 下载最新《选房推荐简报.md》",
            data=BRIEF_PATH.read_text(encoding="utf-8").encode("utf-8"),
            file_name="hotel_selection_brief.md",
            mime="text/markdown",
            use_container_width=True,
        )

# ==================== 主界面 Tab ====================

tab_hotel, tab_flight = st.tabs(["🏨 6城选房决策台", "✈️ 机票监控"])

with tab_hotel:
    # 过滤当前人数视角快照
    mode_records = [
        r for r in all_snapshots
        if int(r.get("adults") or 2) == adults_mode
        and r.get("city") in selected_city_keys
        and (r.get("nightly_price_cny") or 0) <= max_nightly_slider
    ]
    if track_filter != "all":
        mode_records = [r for r in mode_records if r.get("accommodation_track") == track_filter]
    if only_elevator:
        mode_records = [r for r in mode_records if r.get("has_elevator") == 1]
    if not show_blacklisted:
        mode_records = [r for r in mode_records if r.get("pref_status") != "blacklist"]
    if keyword_q:
        q_low = keyword_q.lower()
        mode_records = [
            r for r in mode_records
            if q_low in f"{r.get('hotel_name','')} {r.get('district_name','')} {r.get('ai_pros','')} {r.get('room_type','')}".lower()
        ]

    for r in mode_records:
        r["_comp_score"] = _composite_score(r)

    if not mode_records:
        with st.container(border=True):
            st.info(
                "当前筛选条件下暂无新口径（V7）入围房源。旧库历史数据已安全隔离保留；"
                "请运行 `python booking_scraper.py` + `python ai_evaluator.py` 获取最新精选数据。"
            )
    else:
        # 按城市分组
        by_city: dict[str, list[dict]] = {}
        for r in mode_records:
            by_city.setdefault(r["city"], []).append(r)
        for c_k in by_city:
            by_city[c_k].sort(key=_rank_key, reverse=True)

        # ---- 区块 1: 全程 6 城 17 晚预算试算概览 ----
        covered_cities = 0
        covered_nights = 0
        est_total_cny = 0.0
        shortlist_cnt = 0
        drop_cnt = 0

        for r in mode_records:
            if r.get("pref_status") == "shortlist":
                shortlist_cnt += 1
            if (r.get("price_delta_vs_prev") or 0) <= -20:
                drop_cnt += 1

        for task in CFG.CITY_TASKS:
            c_list = by_city.get(task["city"], [])
            if not c_list:
                continue
            top_pick = c_list[0]
            n_nights = int(top_pick.get("stay_nights") or 1)
            covered_cities += 1
            covered_nights += n_nights
            est_total_cny += float(
                top_pick.get("final_total_cny") or (top_pick.get("nightly_price_cny", 0) * n_nights)
            )

        avg_nightly = est_total_cny / covered_nights if covered_nights else 0.0
        pp_nightly = avg_nightly / adults_mode if covered_nights else 0.0
        saved_vs_cap = (CFG.max_nightly_price_cny - avg_nightly) if covered_nights else 0.0

        with st.container(border=True):
            mode_banner = "👤 1人独行视角" if adults_mode == 1 else "👥 2人结伴视角"
            st.caption(f"💰 全程首选组合预算试算（{mode_banner} · 优先按 ⭐备选 汇总，未选城市取推荐第 1 名）")
            m1, m2, m3, m4, m5 = st.columns(5)
            m1.metric("🌍 已覆盖城市 / 晚数", f"{covered_cities} 城 / {covered_nights} 晚")
            m2.metric("💴 预估含税总花费", _fmt_cny(est_total_cny))
            m3.metric(
                "🏨 平均每晚含税价",
                f"{_fmt_cny(avg_nightly)}/晚",
                delta=f"低于上限 ¥{saved_vs_cap:,.0f}/晚" if saved_vs_cap > 0 else None,
            )
            m4.metric("👤 人均每晚花费", f"{_fmt_cny(pp_nightly)}/人/晚")
            m5.metric("⭐ 已锁备选 / 📉 降价", f"{shortlist_cnt} 家 / {drop_cnt} 条降价")

        # ---- 区块 2: 按行程顺序逐城展示 Top 3 横向 PK 决策卡 ----
        for step_i, task in enumerate(CFG.CITY_TASKS, 1):
            city_key = task["city"]
            if city_key not in by_city:
                continue
            c_candidates = by_city[city_key]
            city_cn = city_cn_map.get(city_key, city_key)
            profile = CFG.CITY_PROFILES.get(city_key, {})

            # 1人模式若选全部赛道，确保 Top 3 同时涵盖最优独立房与最优青旅以便对比
            if adults_mode == 1 and track_filter == "all" and len(c_candidates) > 3:
                privs = [x for x in c_candidates if x.get("accommodation_track") != "hostel_dorm"]
                dorms = [x for x in c_candidates if x.get("accommodation_track") == "hostel_dorm"]
                if privs and dorms:
                    top3 = [privs[0], dorms[0]]
                    for x in c_candidates:
                        if x not in top3 and len(top3) < 3:
                            top3.append(x)
                    top3.sort(key=_rank_key, reverse=True)
                else:
                    top3 = c_candidates[:3]
            else:
                top3 = c_candidates[:3]

            rest_candidates = [x for x in c_candidates if x not in top3]

            with st.container(border=True):
                head_l, head_r = st.columns([3, 2])
                with head_l:
                    st.subheader(
                        f"{step_i}. {city_cn}  `{task['checkin']} → {task['checkout']}` "
                        f"({c_candidates[0].get('stay_nights', '')}晚)"
                    )
                with head_r:
                    st.caption(
                        f"📍 测距基准：**{profile.get('anchor_name', '')}** ｜ "
                        f"入围候选：**{len(c_candidates)} 家** ｜ "
                        f"当前首选：**{top3[0]['hotel_name'][:22]} ({_fmt_cny(top3[0]['nightly_price_cny'])}/晚)**"
                    )

                cols = st.columns(3)
                for c_idx, rec in enumerate(top3):
                    with cols[c_idx]:
                        with st.container(border=True):
                            pref = rec.get("pref_status", "neutral")
                            star_prefix = "⭐【已入备选】" if pref == "shortlist" else (
                                "🗑️【已淘汰】" if pref == "blacklist" else f"TOP {c_idx + 1}"
                            )
                            tag_txt = rec.get("ai_tag") or "⭐ 高性价比"
                            st.markdown(f"**{star_prefix}** · `{tag_txt}`")
                            st.markdown(f"#### {rec['hotel_name']}")
                            st.caption(f"🛏️ 房型：{rec.get('room_type', 'Standard Room')}")

                            k1, k2 = st.columns(2)
                            delta_val = rec.get("price_delta_vs_prev") or 0.0
                            delta_str = (
                                f"{delta_val:+.0f} vs 上次"
                                if rec.get("prev_nightly_cny") is not None and abs(delta_val) >= 1
                                else None
                            )
                            k1.metric(
                                "含税单晚价",
                                f"¥{rec['nightly_price_cny']:,.0f}/晚",
                                delta=delta_str,
                                delta_color="inverse",
                            )
                            k2.metric(
                                "推荐分 / 口碑",
                                f"{rec['_comp_score']:.1f} / 10",
                                delta=f"Booking {rec['review_score']} ({rec.get('review_count') or '?'}评)",
                                delta_color="off",
                            )

                            nights_n = rec.get("stay_nights") or 1
                            tot_cny = rec.get("final_total_cny") or (rec["nightly_price_cny"] * nights_n)
                            pp_cny = rec.get("per_person_nightly_cny") or (rec["nightly_price_cny"] / adults_mode)
                            st.caption(
                                f"💳 {nights_n}晚含税落地共 **¥{tot_cny:,.0f}** "
                                f"（含税费 ¥{rec.get('taxes_cny') or 0:,.0f} ｜ 人均 **¥{pp_cny:,.0f}/晚**）"
                            )

                            # 位置与设施徽章
                            pills: list[str] = []
                            if rec.get("distance_to_anchor_km") is not None:
                                pills.append(
                                    f'<span class="badge-pill">📍 距车站/锚点 {rec["distance_to_anchor_km"]:.2f}km</span>'
                                )
                            elif rec.get("district_name") and rec.get("district_name") != "N/A":
                                pills.append(f'<span class="badge-pill">📍 {rec["district_name"]}</span>')

                            if rec.get("zone_tag") == "recommended":
                                pills.append('<span class="badge-pill badge-good">🛡️ 安全推荐街区</span>')
                            elif rec.get("zone_tag") == "avoid_warning":
                                pills.append('<span class="badge-pill badge-warn">⚠️ 街区需留意</span>')

                            if rec.get("accommodation_track") == "hostel_dorm":
                                pills.append('<span class="badge-pill">🎒 青旅床位</span>')
                            elif rec.get("private_bathroom") == 1:
                                pills.append('<span class="badge-pill badge-good">🚿 独立卫浴</span>')
                            else:
                                pills.append('<span class="badge-pill badge-warn">🚪 公共卫浴</span>')

                            if rec.get("has_elevator") == 1:
                                pills.append('<span class="badge-pill badge-good">🛗 有电梯</span>')
                            elif rec.get("has_elevator") == 0:
                                pills.append('<span class="badge-pill badge-warn">⚠️ 无电梯</span>')

                            if rec.get("has_luggage_storage") == 1:
                                pills.append('<span class="badge-pill">🧳 可存行李</span>')
                            if rec.get("near_subway") == 1:
                                pills.append('<span class="badge-pill">🚇 近地铁</span>')
                            if rec.get("breakfast_included") == 1:
                                pills.append('<span class="badge-pill badge-good">🥐 含早餐</span>')

                            st.markdown("".join(pills), unsafe_allow_html=True)
                            st.markdown(f"👍 **亮点**：{rec.get('ai_pros') or '位置便利，性价比突出'}")
                            st.markdown(f"⚠️ **排雷**：{rec.get('ai_cons') or '未检出明显硬伤'}")

                            b1, b2, b3 = st.columns(3)
                            with b1:
                                if rec.get("detail_link") and rec["detail_link"] != "N/A":
                                    st.link_button("🔗 预订页", rec["detail_link"], use_container_width=True)
                            with b2:
                                is_short = pref == "shortlist"
                                btn_lbl = "🌟 取消备选" if is_short else "⭐ 备选"
                                if st.button(
                                    btn_lbl,
                                    key=f"short_{adults_mode}_{city_key}_{rec['id']}",
                                    use_container_width=True,
                                ):
                                    target_st = "neutral" if is_short else "shortlist"
                                    _update_pref_and_notify(
                                        city_key,
                                        rec["hotel_name"],
                                        target_st,
                                        f"已更新备选状态：{rec['hotel_name']}",
                                    )
                            with b3:
                                is_black = pref == "blacklist"
                                blk_lbl = "↩️ 恢复" if is_black else "❌ 淘汰"
                                if st.button(
                                    blk_lbl,
                                    key=f"blk_{adults_mode}_{city_key}_{rec['id']}",
                                    use_container_width=True,
                                ):
                                    target_st = "neutral" if is_black else "blacklist"
                                    _update_pref_and_notify(
                                        city_key,
                                        rec["hotel_name"],
                                        target_st,
                                        f"已更新淘汰状态：{rec['hotel_name']}",
                                    )

                if rest_candidates:
                    with st.expander(f"➕ 查看 {city_cn} 其余 {len(rest_candidates)} 家入围候选", expanded=False):
                        rest_rows = []
                        for rc in rest_candidates:
                            rest_rows.append({
                                "状态": "⭐备选" if rc.get("pref_status") == "shortlist" else "",
                                "酒店名称": rc["hotel_name"],
                                "标签": rc.get("ai_tag") or "",
                                "含税单晚(¥)": rc.get("nightly_price_cny"),
                                "整段含税(¥)": rc.get("final_total_cny"),
                                "推荐分": rc["_comp_score"],
                                "Booking分": rc.get("review_score"),
                                "评论数": rc.get("review_count"),
                                "距锚点(km)": rc.get("distance_to_anchor_km"),
                                "电梯": "有" if rc.get("has_elevator") == 1 else ("无" if rc.get("has_elevator") == 0 else "未知"),
                                "房型": rc.get("room_type"),
                                "亮点": rc.get("ai_pros"),
                                "排雷": rc.get("ai_cons"),
                                "预订链接": rc.get("detail_link"),
                            })
                        st.dataframe(
                            pd.DataFrame(rest_rows),
                            use_container_width=True,
                            hide_index=True,
                            column_config={
                                "预订链接": st.column_config.LinkColumn(display_text="打开详情"),
                                "含税单晚(¥)": st.column_config.NumberColumn(format="¥%.0f"),
                                "整段含税(¥)": st.column_config.NumberColumn(format="¥%.0f"),
                                "推荐分": st.column_config.NumberColumn(format="%.1f"),
                            },
                        )

        # ---- 区块 3: 折叠进阶分析（散点图 + 历史走势 + 全量导出） ----
        with st.expander("📈 价格 vs 综合推荐度 性价比分布图（越靠左上角越划算）", expanded=False):
            plot_df = pd.DataFrame(mode_records)
            plot_df["city_cn"] = plot_df["city"].map(city_cn_map).fillna(plot_df["city"])
            plot_df["bubble_size"] = plot_df["review_count"].fillna(50).apply(
                lambda c: max(6.0, math.log10(max(10, float(c))) * 6.0)
            )
            fig = px.scatter(
                plot_df,
                x="nightly_price_cny",
                y="_comp_score",
                color="city_cn",
                size="bubble_size",
                symbol="accommodation_track",
                hover_name="hotel_name",
                hover_data={
                    "nightly_price_cny": ":,.0f",
                    "_comp_score": ":.1f",
                    "review_score": True,
                    "review_count": True,
                    "distance_to_anchor_km": True,
                    "ai_tag": True,
                    "bubble_size": False,
                },
                labels={
                    "nightly_price_cny": "含税单晚价 (CNY / 晚)",
                    "_comp_score": "综合推荐分 (1-10)",
                    "city_cn": "城市",
                    "accommodation_track": "赛道",
                },
                height=460,
            )
            fig.update_layout(
                xaxis=dict(tickprefix="¥", tickformat=",d"),
                yaxis=dict(range=[5.5, 10.2]),
                margin=dict(l=30, r=20, t=30, b=30),
            )
            st.plotly_chart(fig, use_container_width=True)

        with st.expander("📉 单家酒店历史价格走势追踪", expanded=False):
            h_options = [(r["city"], r["hotel_name"]) for r in mode_records]
            sel_pair = st.selectbox(
                "选择要查看历史价格波动的酒店",
                options=h_options,
                format_func=lambda p: f"[{city_cn_map.get(p[0], p[0])}] {p[1]}",
            )
            if sel_pair:
                hist_df = _load_hotel_history(DB_PATH, sel_pair[0], adults_mode, sel_pair[1])
                if len(hist_df) <= 1:
                    st.caption("该酒店目前仅有 1 次新口径抓取快照，后续定时任务运行后将自动绘制涨跌曲线。")
                else:
                    fig_h = px.line(
                        hist_df,
                        x="scraped_at",
                        y="nightly_price_cny",
                        markers=True,
                        labels={"scraped_at": "抓取时间", "nightly_price_cny": "含税单晚价 (CNY)"},
                        height=320,
                    )
                    st.plotly_chart(fig_h, use_container_width=True)

        with st.expander("📋 全部入围酒店对比表 & CSV 导出", expanded=False):
            exp_df = pd.DataFrame(mode_records)
            exp_df["city_cn"] = exp_df["city"].map(city_cn_map).fillna(exp_df["city"])
            cols_map = {
                "city_cn": "城市",
                "hotel_name": "酒店名称",
                "ai_tag": "推荐标签",
                "_comp_score": "综合推荐分",
                "nightly_price_cny": "含税单晚(¥)",
                "per_person_nightly_cny": "人均每晚(¥)",
                "final_total_cny": "整段含税(¥)",
                "review_score": "Booking评分",
                "review_count": "评论数",
                "distance_to_anchor_km": "距锚点(km)",
                "district_name": "街区",
                "room_type": "房型",
                "ai_pros": "核心亮点",
                "ai_cons": "排雷提醒",
                "detail_link": "详情链接",
                "scraped_at": "更新时间",
            }
            avail = [c for c in cols_map if c in exp_df.columns]
            show_table = exp_df[avail].rename(columns=cols_map)
            st.dataframe(
                show_table,
                use_container_width=True,
                hide_index=True,
                column_config={
                    "详情链接": st.column_config.LinkColumn(display_text="预订"),
                    "综合推荐分": st.column_config.NumberColumn(format="%.1f"),
                    "含税单晚(¥)": st.column_config.NumberColumn(format="¥%.0f"),
                    "人均每晚(¥)": st.column_config.NumberColumn(format="¥%.0f"),
                    "整段含税(¥)": st.column_config.NumberColumn(format="¥%.0f"),
                },
            )
            st.download_button(
                "📥 导出当前筛选列表为 CSV",
                data=show_table.to_csv(index=False).encode("utf-8-sig"),
                file_name=f"hotel_shortlist_{adults_mode}p_{datetime.now():%Y%m%d}.csv",
                mime="text/csv",
            )

# ==================== Tab 2: 机票监控（保持原有能力） ====================

with tab_flight:
    with st.spinner("🔄 正在加载机票数据 …"):
        try:
            flight_records = get_latest_flight_prices(DB_PATH)
        except Exception:
            flight_records = []

    if not flight_records:
        with st.container(border=True):
            st.info("暂无机票数据，请运行 `flight_scraper.py` 抓取机票价格。")
    else:
        flight_df = pd.DataFrame(flight_records)
        with st.container(border=True):
            st.caption("✈️ 机票核心指标")
            fc1, fc2, fc3, fc4, fc5 = st.columns(5)
            n_routes = flight_df[["origin", "destination"]].drop_duplicates().shape[0]
            min_p = flight_df["price_num"].min() if "price_num" in flight_df.columns else None
            max_p = flight_df["price_num"].max() if "price_num" in flight_df.columns else None
            total_f = get_flight_record_count(DB_PATH)

            fc1.metric("✈️ 航线数量", str(n_routes))
            fc2.metric("💰 最低票价", _fmt_cny(min_p))
            fc3.metric("💸 最高票价", _fmt_cny(max_p))
            fc4.metric("📊 总抓取记录", f"{total_f:,}")
            fc5.metric("🌐 数据来源", "Google Flights")

        with st.container(border=True):
            st.caption("📊 各航线最低票价对比")
            if {"price_num", "origin", "destination"}.issubset(flight_df.columns):
                route_min = (
                    flight_df.groupby(["origin", "destination"], as_index=False)
                    .agg(price_num=("price_num", "min"))
                    .sort_values("price_num", ascending=True)
                )
                route_min["route_label"] = route_min["origin"] + " → " + route_min["destination"]
                fig_f = px.bar(
                    route_min,
                    x="route_label",
                    y="price_num",
                    color="route_label",
                    text_auto=".0f",
                    height=380,
                )
                fig_f.update_layout(
                    yaxis=dict(tickprefix="¥", tickformat=",d", title="最低票价 (CNY)"),
                    xaxis=dict(title=None),
                    showlegend=False,
                )
                st.plotly_chart(fig_f, use_container_width=True)

        with st.expander("📋 机票数据明细", expanded=False):
            st.dataframe(flight_df, use_container_width=True, hide_index=True)
