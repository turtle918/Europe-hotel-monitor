"""
Booking.com 选房决策爬虫 (V7 · 双人数模式 · 5大硬红线 · 两段式详情深挖)

核心能力：
  1. 双人数口径：每个城市依次抓取 1 成人（青旅+独立房）与 2 成人（纯独立房+独立卫浴）
  2. URL nflt 硬筛生效：强制空调、免费取消报价、正规酒店/旅馆/青旅（剔除私人公寓）、口碑门槛、2人独卫
  3. 价格口径修正：准确解析多晚总价 + 附加税费 = 真实含税落地总价，按入住晚数折算含税单晚价（≤ ¥1,000/晚）
  4. 脏卡片清理：跳过无房卡片 (#no_availability_msg)，废除误把评论数当价格的兜底正则
  5. 两段式漏斗深挖：列表页快筛出每城每模式 Top N 候选后，自动进入详情页提取经纬度（算距火车站精确距离）、
     电梯/行李寄存/24h前台、分项评分及住客真实好评与差评槽点
  6. 安全红线：遇到登录墙、验证码或风控页立即中止当前模块并如实记录，绝不绕过；单店异常独立捕获不中断主流程

命令行小批量测试示例：
  python booking_scraper.py --cities "Florence Santa Maria Novella" --max-pages 1 --detail-limit 4
"""

import argparse
import asyncio
import csv
import json
import logging
import math
import random
import re
from datetime import datetime
from pathlib import Path
from typing import Optional

from playwright.async_api import async_playwright, Page, Browser, BrowserContext
from playwright.async_api import TimeoutError as PlaywrightTimeout
from playwright_stealth import Stealth

from config import ScraperConfig
from database import init_db, insert_records, get_record_count, get_blacklisted_hotels

# ==================== 日志 ====================
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("BookingScraper")

_db_lock = asyncio.Lock()

# 风控 / 验证码检测关键词（命中即立刻中止当前模块并如实报告）
ANTI_BOT_PATTERNS = (
    "verify you are human",
    "are you a robot",
    "security challenge",
    "press and hold",
    "px-captcha",
    "awswaf",
    "chal_t=",
    "/challenge",
)

# 青旅床位识别关键词
DORM_KEYWORDS = (
    "dormitory",
    "dorm ",
    "bed in ",
    "beds in ",
    "bunk bed",
    "capsule",
    "mixed dorm",
    "female dorm",
    "male dorm",
    "shared room",
)

# 公共卫浴识别关键词
SHARED_BATH_KEYWORDS = (
    "shared bathroom",
    "shared toilet",
    "external shared bathroom",
    "shared shower",
)

# 私人短租公寓识别关键词（无前台风险）
PRIVATE_APARTMENT_KEYWORDS = (
    "entire apartment",
    "one-bedroom apartment",
    "two-bedroom apartment",
    "three-bedroom apartment",
    "1-bedroom apartment",
    "2-bedroom apartment",
    "studio apartment",
    "holiday home",
    "vacation home",
)

# 正规有前台住宿白名单关键词（名称命中时不误判为私人公寓）
HOTEL_BRAND_WHITELIST = (
    "hotel",
    "hôtel",
    "hostel",
    "hostal",
    "aparthotel",
    "apart'hotel",
    "citadines",
    "guesthouse",
    "guest house",
    "b&b",
    "pensione",
    "locanda",
    "residenza",
    "affittacamere",
    "inn",
    "suites",
)


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """计算两点间球面直线距离（公里）"""
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return r * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


class BookingScraper:
    """Booking.com 两段式漏斗选房爬虫 V7"""

    BASE_URL = "https://www.booking.com"

    SELECTORS = {
        "cookie_accept": [
            'button[id="onetrust-accept-btn-handler"]',
            'button:has-text("Accept all")',
            'button:has-text("Accept")',
            'button[data-testid="cookie-consent-accept"]',
        ],
        "dismiss_popup": [
            'button[aria-label="Dismiss sign-in info."]',
            'button[aria-label="Dismiss"]',
            'button[aria-label="Close"]',
            'button:has-text("Maybe later")',
        ],
        "property_card": [
            '[data-testid="property-card"]',
            'div[data-testid="property-card"]',
        ],
        "card_title": [
            '[data-testid="title"]',
            'a[data-testid="title-link"] [data-testid="title"]',
            'h3 [data-testid="title"]',
            'h3',
        ],
        "next_page_btn": [
            'button[aria-label="Next page"]',
            'a[data-testid="pagination-next"]',
        ],
    }

    def __init__(
        self,
        config: ScraperConfig,
        only_cities: Optional[list[str]] = None,
        only_adults: Optional[list[int]] = None,
        detail_limit_override: Optional[int] = None,
    ):
        self.cfg = config
        self.only_cities = only_cities
        self.only_adults = only_adults
        self.detail_limit = (
            detail_limit_override
            if detail_limit_override is not None
            else config.detail_top_n
        )
        self.pw = None
        self.browser: Optional[Browser] = None
        self.context: Optional[BrowserContext] = None
        self.page: Optional[Page] = None
        self.results: list[dict] = []
        self.anti_bot_triggered: bool = False
        self.anti_bot_reason: str = ""
        self._start_time: str = ""

    # ==================== 工具与反风控检测 ====================

    async def _rand_delay(self, lo: float = None, hi: float = None):
        await asyncio.sleep(random.uniform(
            lo if lo is not None else self.cfg.min_delay,
            hi if hi is not None else self.cfg.max_delay,
        ))

    async def _check_anti_bot(self, page: Page, stage_label: str) -> bool:
        """检测是否遇到验证码或风控拦截页；若命中立即记录并返回 True（严禁绕过）"""
        try:
            url_low = (page.url or "").lower()
            title_low = (await page.title() or "").lower()
            body_head = ""
            try:
                body_head = (await page.inner_text("body"))[:1200].lower()
            except Exception:
                pass
            combined = f"{url_low} | {title_low} | {body_head}"
            for pat in ANTI_BOT_PATTERNS:
                if pat in combined:
                    self.anti_bot_triggered = True
                    self.anti_bot_reason = f"[{stage_label}] 检测到平台验证/风控页 (特征: {pat})"
                    logger.error(f"🛑 {self.anti_bot_reason}，按安全规范立即中止该模块！")
                    return True
        except Exception:
            pass
        return False

    async def _safe_click_first(self, page: Page, selectors: list[str], timeout: int = 2_500) -> bool:
        for sel in selectors:
            try:
                el = await page.wait_for_selector(sel, state="visible", timeout=timeout)
                if el:
                    await el.click()
                    return True
            except Exception:
                continue
        return False

    async def _dismiss_overlays(self, page: Page):
        await self._safe_click_first(page, self.SELECTORS["cookie_accept"], timeout=2_000)
        await self._rand_delay(0.2, 0.5)
        await self._safe_click_first(page, self.SELECTORS["dismiss_popup"], timeout=2_000)
        try:
            await page.evaluate("""
                document.querySelectorAll(
                    '[role="dialog"] button[aria-label*="Dismiss" i], '
                    + '[role="dialog"] button[aria-label*="Close" i]'
                ).forEach(b => b.click());
            """)
        except Exception:
            pass

    # ==================== 数值与分类辅助 ====================

    @staticmethod
    def _calc_nights(task: dict) -> int:
        try:
            ci = datetime.strptime(task["checkin"], "%Y-%m-%d")
            co = datetime.strptime(task["checkout"], "%Y-%m-%d")
            return max((co - ci).days, 1)
        except Exception:
            return 1

    @staticmethod
    def _parse_money(text: str) -> Optional[float]:
        if not text or text == "N/A":
            return None
        m = re.search(r'(?:CN¥|¥|CNY|RMB)\s*([\d,]+(?:\.\d{1,2})?)', text, re.I)
        if m:
            return float(m.group(1).replace(",", ""))
        clean = text.replace(",", "").strip()
        m2 = re.search(r'^(\d+(?:\.\d{1,2})?)$', clean)
        if m2:
            return float(m2.group(1))
        return None

    @staticmethod
    def _parse_distance_km(dist_str: str) -> Optional[float]:
        """将卡片距离文字统一转换为公里（km）"""
        if not dist_str or dist_str == "N/A":
            return None
        s = dist_str.lower()
        m = re.search(r'([\d.]+)\s*miles?', s)
        if m:
            return round(float(m.group(1)) * 1.60934, 2)
        m = re.search(r'([\d.]+)\s*(?:km|kilometres?|kilometers?)', s)
        if m:
            return round(float(m.group(1)), 2)
        m = re.search(r'([\d,]+)\s*(?:m|metres?|meters?|feet|ft)\b', s)
        if m:
            val = float(m.group(1).replace(",", ""))
            if "feet" in s or "ft" in s:
                return round(val * 0.0003048, 2)
            return round(val / 1000.0, 2)
        return None

    def _classify_zone(self, city: str, text_blob: str) -> str:
        """根据城市配置识别推荐街区 / 常规街区 / 避雷预警街区"""
        profile = self.cfg.CITY_PROFILES.get(city, {})
        low = (text_blob or "").lower()
        for kw in profile.get("avoid_keywords", []):
            if kw.lower() in low:
                return "avoid_warning"
        for kw in profile.get("recommended_keywords", []):
            if kw.lower() in low:
                return "recommended"
        return "normal"

    @staticmethod
    def _classify_track_and_type(hotel_name: str, room_type: str, card_text: str) -> tuple[str, str, int]:
        """返回 (accommodation_track, property_type, private_bathroom)"""
        combined = f"{hotel_name} | {room_type}".lower()
        full_low = f"{combined} | {card_text}".lower()

        is_dorm = any(k in combined for k in DORM_KEYWORDS)
        has_shared_bath = any(k in full_low for k in SHARED_BATH_KEYWORDS)

        if is_dorm:
            track = "hostel_dorm"
            prop_type = "hostel"
            priv_bath = 0 if has_shared_bath else 0
        else:
            track = "private_room"
            if "hostel" in hotel_name.lower():
                prop_type = "hostel"
            elif any(k in hotel_name.lower() for k in ("guest house", "guesthouse", "b&b", "hostal", "pensione", "affittacamere")):
                prop_type = "guesthouse"
            else:
                prop_type = "hotel"
            priv_bath = 0 if has_shared_bath else 1

        return track, prop_type, priv_bath

    def _is_unwanted_private_apartment(self, hotel_name: str, room_type: str) -> bool:
        """二次校验：拦截混入结果的无前台私人短租公寓"""
        if not self.cfg.exclude_private_apartments:
            return False
        name_low = hotel_name.lower()
        room_low = room_type.lower()
        if any(w in name_low for w in HOTEL_BRAND_WHITELIST):
            return False
        if any(k in room_low or k in name_low for k in PRIVATE_APARTMENT_KEYWORDS):
            return True
        if "appartement" in name_low or "apartamento" in name_low or "appartamento" in name_low:
            return True
        return False

    # ==================== 浏览器启动 ====================

    def _build_context_kwargs(self) -> dict:
        kwargs: dict = {
            "viewport": {
                "width": self.cfg.viewport_width,
                "height": self.cfg.viewport_height,
            },
            "locale": self.cfg.browser_locale,
            "timezone_id": "Europe/Paris",
            "user_agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
        }
        if self.cfg.proxy_server:
            kwargs["proxy"] = {"server": self.cfg.proxy_server}
        return kwargs

    async def _launch_browser(self):
        logger.info("▸ 启动浏览器 …")
        launch_kwargs: dict = {
            "headless": self.cfg.headless,
            "args": [
                "--disable-blink-features=AutomationControlled",
                "--disable-infobars",
                "--no-sandbox",
                "--disable-dev-shm-usage",
            ],
        }
        if self.cfg.use_local_chrome:
            launch_kwargs["channel"] = "msedge"

        try:
            self.browser = await self.pw.chromium.launch(**launch_kwargs)
        except Exception:
            launch_kwargs.pop("channel", None)
            self.browser = await self.pw.chromium.launch(**launch_kwargs)

        self.context = await self.browser.new_context(**self._build_context_kwargs())
        self.page = await self.context.new_page()
        await Stealth().apply_stealth_async(self.context)

    # ==================== 构建带硬红线的搜索 URL ====================

    def _build_search_url(self, task: dict, adults: int) -> str:
        """构建带完整 nflt 筛选条件与性价比排序的 Booking 搜索 URL"""
        rooms = task.get("rooms", self.cfg.default_rooms)
        rule = self.cfg.OCCUPANCY_RULES.get(adults, self.cfg.OCCUPANCY_RULES[2])

        nflt_parts: list[str] = []

        # 1) 空调硬筛
        if self.cfg.filter_air_conditioning:
            nflt_parts.append(self.cfg.facility_air_conditioning)

        # 2) 免费取消硬筛
        if self.cfg.filter_free_cancellation:
            nflt_parts.append(self.cfg.filter_free_cancellation_code)

        # 3) 住宿类型硬筛（剔除私人公寓，只看酒店/旅馆/1人青旅）
        for ht_id in rule.get("property_type_ids", []):
            nflt_parts.append(f"ht_id%3D{ht_id}")

        # 4) 2人强制独立卫浴
        if rule.get("require_private_bathroom"):
            nflt_parts.append(self.cfg.room_private_bathroom_code)

        # 5) 评分底线
        if rule.get("url_review_score_code"):
            nflt_parts.append(rule["url_review_score_code"])

        params = [
            f"ss={task['city'].replace(' ', '+')}",
            f"checkin={task['checkin']}",
            f"checkout={task['checkout']}",
            f"group_adults={adults}",
            f"no_rooms={rooms}",
            "group_children=0",
            "selected_currency=CNY",
            "lang=en-us",
            "order=review_score_and_price",  # 优先拉取高分低价性价比房源
        ]
        if nflt_parts:
            params.append(f"nflt={'%3B'.join(nflt_parts)}")

        return f"{self.BASE_URL}/searchresults.html?{'&'.join(params)}"

    # ==================== Stage 1: 列表页卡片精细解析 ====================

    async def _extract_cards_stage1(
        self, page: Page, task: dict, adults: int
    ) -> list[dict]:
        """从搜索结果页提取卡片，直接清洗掉无房卡片并计算真实含税单晚价"""
        nights = self._calc_nights(task)
        cards = await page.query_selector_all(self.SELECTORS["property_card"][0])
        if not cards:
            logger.warning("  ⚠ 当前页未检测到任何 property-card")
            return []

        logger.info(f"  检测到 {len(cards)} 张卡片，开始精细解析 …")
        extracted: list[dict] = []

        for card in cards:
            try:
                card_text = (await card.inner_text()).strip()
                card_low = card_text.lower()

                # 1) 过滤无房脏卡片
                link_el = await card.query_selector('a[data-testid="title-link"]') or await card.query_selector('a[href*="/hotel/"]')
                href = (await link_el.get_attribute("href")) if link_el else ""
                if href and not href.startswith("http"):
                    href = self.BASE_URL + href

                if (
                    "no_availability_msg" in (href or "")
                    or "unavailable on our site" in card_low
                    or "sold out" in card_low
                ):
                    continue

                # 2) 酒店名称
                title_el = await card.query_selector('[data-testid="title"]')
                name = (await title_el.inner_text()).strip() if title_el else "N/A"
                if not name or name == "N/A":
                    continue
                name = re.sub(r'\s+Opens in new window.*$', '', name, flags=re.I).strip()

                # 3) 提取牌价总价与附加税费（绝不盲扫评论数）
                price_el = await card.query_selector('[data-testid="price-and-discounted-price"]')
                price_raw_text = (await price_el.inner_text()).strip() if price_el else ""
                base_total = self._parse_money(price_raw_text)
                if base_total is None:
                    # 备用选择器
                    alt_price_el = await card.query_selector('[data-testid="price-for-x-nights"]')
                    if alt_price_el:
                        base_total = self._parse_money(await alt_price_el.inner_text())
                if base_total is None or base_total <= 0:
                    continue

                taxes_el = await card.query_selector('[data-testid="taxes-and-charges"]')
                taxes_text = (await taxes_el.inner_text()).strip() if taxes_el else ""
                taxes_cny = 0.0
                if taxes_text and "includes taxes" not in taxes_text.lower():
                    parsed_tax = self._parse_money(taxes_text)
                    if parsed_tax is not None:
                        taxes_cny = parsed_tax

                final_total = round(base_total + taxes_cny, 1)
                nightly_cny = round(final_total / nights, 1)
                per_person_nightly = round(nightly_cny / adults, 1)

                # 4) 房型、免费取消、含早、近地铁标签
                room_el = (
                    await card.query_selector('[data-testid="recommended-units"] h4')
                    or await card.query_selector('h4')
                )
                room_type = (await room_el.inner_text()).strip() if room_el else "Standard Room"

                free_cancel = 1 if ("free cancellation" in card_low or self.cfg.filter_free_cancellation) else 0
                breakfast_inc = 1 if ("breakfast included" in card_low) else 0
                near_subway = 1 if ("subway access" in card_low or "metro access" in card_low) else 0

                # 5) 街区名与距离描述（兼容新版 address-link）
                addr_el = (
                    await card.query_selector('[data-testid="address-link"]')
                    or await card.query_selector('[data-testid="address"]')
                )
                district_name = (await addr_el.inner_text()).strip() if addr_el else "N/A"
                district_name = district_name.replace("Show on map", "").strip(" ,·") or "N/A"

                dist_el = await card.query_selector('[data-testid="distance"]')
                distance_to_centre = (await dist_el.inner_text()).strip() if dist_el else "N/A"
                location_desc = (
                    f"{district_name} ({distance_to_centre})"
                    if district_name != "N/A" and distance_to_centre != "N/A"
                    else (district_name if district_name != "N/A" else distance_to_centre)
                )

                # 6) 综合评分、评论人数、位置评分
                review_score = "N/A"
                review_count: Optional[int] = None
                location_score = "N/A"

                score_box = await card.query_selector('[data-testid="review-score"]')
                if score_box:
                    s_text = (await score_box.inner_text()).strip()
                    m_sc = re.search(r'(?:Scored\s*)?(\d(?:\.\d)?|10(?:\.0)?)\b', s_text)
                    if m_sc:
                        val = float(m_sc.group(1))
                        if 1.0 <= val <= 10.0:
                            review_score = f"{val:.1f}" if val < 10 else "10"
                    m_cnt = re.search(r'([\d,]+)\s+reviews?', s_text, re.I)
                    if m_cnt:
                        review_count = int(m_cnt.group(1).replace(",", ""))

                m_loc = re.search(r'Location\s*(?:score|rating)?\s*[:·]?\s*(\d\.\d|10(?:\.0)?)', card_text, re.I)
                if m_loc:
                    location_score = m_loc.group(1)

                # 7) 赛道、住宿类型与独立卫浴判定
                track, prop_type, priv_bath = self._classify_track_and_type(name, room_type, card_text)
                zone_tag = self._classify_zone(task["city"], f"{name} {district_name} {location_desc}")
                parsed_dist_km = self._parse_distance_km(distance_to_centre)

                rec = {
                    "hotel_name": name,
                    "price_cny": f"{nightly_cny:.0f}",  # 统一存储含税单晚均价字符串，消除旧版总价/单晚价歧义
                    "room_type": room_type,
                    "review_score": review_score,
                    "detail_link": href or "N/A",
                    "location_desc": location_desc,
                    "location_score": location_score,
                    "distance_to_centre": distance_to_centre,
                    "city": task["city"],
                    "checkin": task["checkin"],
                    "checkout": task["checkout"],
                    "scraped_at": self._start_time,
                    "schema_version": self.cfg.SCHEMA_VERSION,
                    "adults": adults,
                    "stay_nights": nights,
                    "total_price_cny": base_total,
                    "taxes_cny": taxes_cny,
                    "final_total_cny": final_total,
                    "nightly_price_cny": nightly_cny,
                    "per_person_nightly_cny": per_person_nightly,
                    "accommodation_track": track,
                    "property_type": prop_type,
                    "private_bathroom": priv_bath,
                    "free_cancellation": free_cancel,
                    "breakfast_included": breakfast_inc,
                    "review_count": review_count,
                    "district_name": district_name,
                    "near_subway": near_subway,
                    "lat": None,
                    "lng": None,
                    "distance_to_anchor_km": parsed_dist_km,
                    "anchor_name": self.cfg.CITY_PROFILES.get(task["city"], {}).get("anchor_name", "市中心"),
                    "zone_tag": zone_tag,
                    "has_elevator": None,
                    "has_luggage_storage": None,
                    "cleanliness_score": None,
                    "sub_scores_json": None,
                    "guest_pros_raw": None,
                    "guest_cons_raw": None,
                    "value_score": None,
                    "ai_score": None,
                    "ai_pros": None,
                    "ai_cons": None,
                    "ai_tag": None,
                    "detail_scraped": 0,
                }
                extracted.append(rec)
            except Exception as e:
                logger.debug(f"    解析单张卡片异常: {e}")
                continue

        return extracted

    # ==================== Stage 1 硬红线过滤与初筛排序 ====================

    def _filter_stage1_records(self, records: list[dict], task: dict, adults: int) -> list[dict]:
        """严格执行 5 条硬红线过滤（预算、口碑+评论数、房型卫浴、私人公寓、远郊距离）"""
        city = task["city"]
        max_nightly = task.get("max_nightly_cny", self.cfg.max_nightly_price_cny)
        rule = self.cfg.OCCUPANCY_RULES.get(adults, self.cfg.OCCUPANCY_RULES[2])
        profile = self.cfg.CITY_PROFILES.get(city, {})
        max_dist_km = profile.get("max_distance_km", 4.0)

        passed: list[dict] = []
        stats = {"price": 0, "score_reviews": 0, "room_privacy": 0, "apartment": 0, "distance": 0}

        for r in records:
            # 1) 预算红线（含税单晚价 ≤ ¥1,000）
            nightly = r.get("nightly_price_cny")
            if nightly is None or nightly > max_nightly:
                stats["price"] += 1
                continue

            # 2) 房型与卫浴隐私红线（2人严禁青旅床位与公共卫浴）
            if adults >= 2 or rule.get("require_private_bathroom"):
                if r["accommodation_track"] == "hostel_dorm" or r["private_bathroom"] == 0:
                    stats["room_privacy"] += 1
                    continue

            # 3) 私人短租公寓剔除
            if self._is_unwanted_private_apartment(r["hotel_name"], r["room_type"]):
                stats["apartment"] += 1
                continue

            # 4) 口碑与评论数红线
            try:
                sc = float(r["review_score"])
            except (ValueError, TypeError):
                stats["score_reviews"] += 1
                continue

            min_sc = (
                rule["min_score_hostel"]
                if r["accommodation_track"] == "hostel_dorm"
                else rule["min_score_private"]
            )
            rev_cnt = r.get("review_count")
            if sc < min_sc or (rev_cnt is not None and rev_cnt < rule["min_review_count"]):
                stats["score_reviews"] += 1
                continue

            # 5) 初步距离与远郊卫星城红线
            dist_km = r.get("distance_to_anchor_km")
            if dist_km is not None and dist_km > max_dist_km * 1.25:
                stats["distance"] += 1
                continue

            # 远郊卫星城硬拦截（如马德里 Torrejón / Getafe，巴黎 Saint-Denis 等城外市镇）
            addr_low = f"{r['hotel_name']} {r['district_name']}".lower()
            outer_towns = (
                "torrejón", "torrejon", "getafe", "leganés", "alcorcón", "fuenlabrada",
                "coslada", "alcobendas", "saint-denis", "aubervilliers", "scandicci",
                "sesto fiorentino", "hospitalet", "badalona", "le pontet", "sarzana", "lerici",
            )
            if any(t in addr_low for t in outer_towns):
                stats["distance"] += 1
                continue

            passed.append(r)

        logger.info(
            f"  🔍 初筛结果: 保留 {len(passed)}/{len(records)} 条 "
            f"(剔除: 超预算={stats['price']}, 口碑/评论不足={stats['score_reviews']}, "
            f"卫浴/床位不符={stats['room_privacy']}, 私人公寓={stats['apartment']}, 远郊={stats['distance']})"
        )
        return passed

    def _prelim_rank_key(self, r: dict) -> float:
        """列表页初筛排序分（挑选最值得进入 Stage 2 详情深挖的 Top N 候选）"""
        try:
            sc = float(r.get("review_score") or 8.0)
        except ValueError:
            sc = 8.0
        rev_cnt = r.get("review_count") or 50
        # 贝叶斯置信度微调
        adj_sc = (sc * rev_cnt + 7.8 * 40) / (rev_cnt + 40)

        nightly = r.get("nightly_price_cny") or 800.0
        price_bonus = max(0.0, (1000.0 - nightly) / 250.0)  # 越便宜加分越多（最多+4分）

        zone_bonus = 0.6 if r.get("zone_tag") == "recommended" else (-1.2 if r.get("zone_tag") == "avoid_warning" else 0.0)
        subway_bonus = 0.3 if r.get("near_subway") else 0.0
        dist_km = r.get("distance_to_anchor_km")
        dist_bonus = max(-1.0, (2.0 - dist_km) * 0.4) if dist_km is not None else 0.0

        return adj_sc + price_bonus + zone_bonus + subway_bonus + dist_bonus

    # ==================== Stage 2: Top 候选详情页深挖 ====================

    async def _enrich_single_hotel_detail(self, detail_page: Page, rec: dict) -> bool:
        """访问单家候选酒店详情页，提取精确坐标、车站距离、电梯/存包、分项分与真实差评槽点。
        返回 True 表示保留，False 表示详情核验后触发硬红线（如实际坐标超距或2人公卫）需剔除。
        """
        url = rec.get("detail_link", "")
        if not url or url == "N/A":
            return True

        city = rec["city"]
        profile = self.cfg.CITY_PROFILES.get(city, {})

        await detail_page.goto(
            url, wait_until="domcontentloaded", timeout=self.cfg.detail_page_timeout
        )
        await self._rand_delay(1.0, 2.0)

        if await self._check_anti_bot(detail_page, f"详情页-{rec['hotel_name'][:20]}"):
            return True

        html = await detail_page.content()
        body_text = ""
        try:
            body_text = await detail_page.inner_text("body")
        except Exception:
            pass
        body_low = body_text.lower()

        # 1) 提取精确经纬度并计算到核心交通锚点距离
        lat, lng = None, None
        m_latlng = re.search(r'data-atlas-latlng="([-\d.]+),([-\d.]+)"', html)
        if m_latlng:
            lat, lng = float(m_latlng.group(1)), float(m_latlng.group(2))
        else:
            m_lat = re.search(r'"latitude"\s*:\s*([-\d.]+)', html)
            m_lng = re.search(r'"longitude"\s*:\s*([-\d.]+)', html)
            if m_lat and m_lng:
                lat, lng = float(m_lat.group(1)), float(m_lng.group(1))

        if lat is not None and lng is not None:
            rec["lat"] = round(lat, 6)
            rec["lng"] = round(lng, 6)
            anchors = profile.get("anchors", [])
            if anchors:
                dists = [
                    (round(haversine_km(lat, lng, a["lat"], a["lng"]), 2), a["name"])
                    for a in anchors
                ]
                dists.sort(key=lambda x: x[0])
                best_km, best_name = dists[0]
                rec["distance_to_anchor_km"] = best_km
                rec["anchor_name"] = best_name

                # 精确坐标距离红线校验：剔除假市区远郊店
                max_km = profile.get("max_distance_km", 4.0)
                if best_km > max_km:
                    logger.info(
                        f"      ✗ 详情坐标超距剔除: {rec['hotel_name'][:35]} "
                        f"(距 {best_name} {best_km:.2f}km > 红线 {max_km}km)"
                    )
                    return False

        # 2) 提取核心设施：电梯、行李寄存/24h前台、空调确认
        fac_text = ""
        for sel in [
            '[data-testid="property-most-popular-facilities-wrapper"]',
            '#hp_facilities_box',
            '[data-testid="facility-group-container"]',
        ]:
            try:
                els = await detail_page.query_selector_all(sel)
                if els:
                    chunks = [await e.inner_text() for e in els]
                    fac_text += "\n" + "\n".join(chunks)
            except Exception:
                continue

        fac_low = (fac_text or body_low[:20000]).lower()

        if "upper floors accessible by stairs only" in fac_low or "no elevator" in fac_low or "no lift" in fac_low:
            rec["has_elevator"] = 0
        elif "elevator" in fac_low or re.search(r'\blift\b', fac_low):
            rec["has_elevator"] = 1

        if (
            "luggage storage" in fac_low
            or "baggage storage" in fac_low
            or "24-hour front desk" in fac_low
        ):
            rec["has_luggage_storage"] = 1
        else:
            rec["has_luggage_storage"] = 0

        if "subway" in fac_low or "metro" in fac_low:
            rec["near_subway"] = max(rec.get("near_subway") or 0, 1)

        # 3) 提取分项评分（清洁度、位置、舒适度、性价比等）
        sub_scores: dict[str, float] = {}
        try:
            sub_els = await detail_page.query_selector_all('[data-testid="review-subscore"]')
            for el in sub_els:
                t = (await el.inner_text()).strip()
                m_sub = re.search(
                    r'(Cleanliness|Comfort|Location|Facilities|Staff|Value for money|Free WiFi)\s*(\d(?:\.\d)?|10(?:\.0)?)',
                    t,
                    re.I,
                )
                if m_sub:
                    k = m_sub.group(1).strip().lower()
                    v = float(m_sub.group(2))
                    sub_scores[k] = v
        except Exception:
            pass

        if "cleanliness" in sub_scores:
            rec["cleanliness_score"] = sub_scores["cleanliness"]
        if "location" in sub_scores and rec.get("location_score") in (None, "N/A"):
            rec["location_score"] = f"{sub_scores['location']:.1f}"
        if sub_scores:
            rec["sub_scores_json"] = json.dumps(sub_scores, ensure_ascii=False)

        # 4) 提取精选住客评价与避雷风险信号（隔音、爬坡、无电梯、空调弱、治安）
        review_snippets: list[str] = []
        for r_sel in [
            '[data-testid="ai-reviews-summary"]',
            '[data-testid="featuredreview-text"]',
            '[data-testid="featuredreview"]',
            '[data-testid="review-card"]',
        ]:
            try:
                r_els = await detail_page.query_selector_all(r_sel)
                for r_el in r_els[:6]:
                    txt = re.sub(r'\s+', ' ', (await r_el.inner_text()).strip())
                    if 15 < len(txt) < 500 and txt not in review_snippets:
                        review_snippets.append(txt)
            except Exception:
                continue

        joined_reviews = " | ".join(review_snippets)
        rec["guest_pros_raw"] = joined_reviews[:600] if joined_reviews else None

        # 扫描详情页与评价中的关键风险点
        risk_flags: list[str] = []
        scan_target = f"{joined_reviews} {fac_low[:4000]}".lower()
        if rec.get("has_elevator") == 0 or any(w in scan_target for w in ("no elevator", "no lift", "many stairs", "steep stairs", "4th floor without")):
            risk_flags.append("无电梯或需爬楼梯")
        if profile.get("climb_sensitive") and any(w in scan_target for w in ("uphill", "steep hill", "lots of steps", "climb")):
            risk_flags.append("可能有爬坡/台阶路段")
        if any(w in scan_target for w in ("noisy", "street noise", "thin walls", "poor soundproof", "loud at night")):
            risk_flags.append("住客提及隔音一般或临街噪音")
        if any(w in scan_target for w in ("small room", "tiny room", "cramped")):
            risk_flags.append("房间面积偏紧凑")
        if any(w in scan_target for w in ("ac didn't work", "air conditioning weak", "hot room", "no air con")):
            risk_flags.append("需留意空调制冷评价")
        if rec.get("zone_tag") == "avoid_warning":
            risk_flags.append("位于需留意夜间治安/外围街区")

        rec["guest_cons_raw"] = "；".join(risk_flags) if risk_flags else None
        rec["detail_scraped"] = 1
        return True

    async def _run_stage2_funnel(
        self, city_ctx: BrowserContext, candidates: list[dict], db_path: str, city: str, adults: int
    ) -> list[dict]:
        """按初筛分排序去重，对前 detail_limit 家候选执行详情页深挖"""
        if not candidates:
            return []

        # 同一城市+人数下按酒店名去重（保留单晚价最低/初筛分最优的一条）
        dedup: dict[str, dict] = {}
        for r in candidates:
            key = r["hotel_name"].strip().lower()
            if key not in dedup or self._prelim_rank_key(r) > self._prelim_rank_key(dedup[key]):
                dedup[key] = r

        ranked = sorted(dedup.values(), key=self._prelim_rank_key, reverse=True)

        if not self.cfg.enable_detail_scrape or self.detail_limit <= 0:
            return ranked

        blacklisted = {h.lower() for h in get_blacklisted_hotels(db_path, city)}
        eligible_for_detail = [
            r for r in ranked if r["hotel_name"].strip().lower() not in blacklisted
        ]
        top_targets = eligible_for_detail[: self.detail_limit]
        rest_targets = [r for r in ranked if r not in top_targets]

        logger.info(
            f"  🔎 Stage 2 详情深挖: 选取 Top {len(top_targets)}/{len(ranked)} 家入围房源 ({city} · {adults}成人)"
        )

        detail_page = await city_ctx.new_page()
        kept_top: list[dict] = []
        try:
            for idx, rec in enumerate(top_targets, 1):
                if self.anti_bot_triggered:
                    kept_top.append(rec)
                    continue
                try:
                    keep = await self._enrich_single_hotel_detail(detail_page, rec)
                    if keep:
                        kept_top.append(rec)
                        dist_tag = (
                            f"距{rec['anchor_name']} {rec['distance_to_anchor_km']}km"
                            if rec.get("distance_to_anchor_km") is not None
                            else "距离未知"
                        )
                        elev_tag = (
                            "🛗有电梯"
                            if rec.get("has_elevator") == 1
                            else ("⚠️无电梯" if rec.get("has_elevator") == 0 else "电梯未知")
                        )
                        bag_tag = "🧳可存包" if rec.get("has_luggage_storage") == 1 else ""
                        logger.info(
                            f"    [{idx}/{len(top_targets)}] ✓ {rec['hotel_name'][:34]} | "
                            f"¥{rec['nightly_price_cny']:.0f}/晚(含税) | ⭐{rec['review_score']}({rec.get('review_count') or '?'}评) | "
                            f"{dist_tag} | {elev_tag} {bag_tag}"
                        )
                except Exception as e:
                    logger.warning(f"    [{idx}/{len(top_targets)}] ⚠ 详情页超时/异常（保留列表页数据）: {rec['hotel_name'][:30]} ({e})")
                    kept_top.append(rec)

                await self._rand_delay(1.2, 2.5)
        finally:
            await detail_page.close()

        return kept_top + rest_targets

    # ==================== 翻页与滚动 ====================

    async def _scroll_to_load(self, page: Page):
        for _ in range(self.cfg.scroll_times):
            await page.evaluate("window.scrollBy(0, window.innerHeight * 0.85)")
            await self._rand_delay(0.6, 1.2)
        await page.evaluate("window.scrollTo(0, 0)")
        await self._rand_delay(0.2, 0.4)

    async def _go_next_page(self, page: Page) -> bool:
        for sel in self.SELECTORS["next_page_btn"]:
            try:
                btn = await page.query_selector(sel)
                if btn and await btn.is_enabled():
                    await btn.click()
                    await self._rand_delay(2.0, 3.5)
                    try:
                        await page.wait_for_selector(
                            self.SELECTORS["property_card"][0], state="attached", timeout=10_000
                        )
                    except PlaywrightTimeout:
                        await asyncio.sleep(2.0)
                    return True
            except Exception:
                continue
        return False

    # ==================== 单城市 × 双人数抓取流程 ====================

    async def _scrape_city_mode(
        self, city_ctx: BrowserContext, task: dict, adults: int, db_path: str
    ) -> list[dict]:
        """抓取单个城市在指定成人人数下的房源（Stage 1 + Stage 2）"""
        city = task["city"]
        nights = self._calc_nights(task)
        rule_label = self.cfg.OCCUPANCY_RULES.get(adults, {}).get("label", f"{adults}成人")

        logger.info(
            f"\n  ── 👥 模式: {adults} 成人 [{rule_label}] | "
            f"{task['checkin']}→{task['checkout']} ({nights}晚) | 上限 ¥{self.cfg.max_nightly_price_cny}/晚 ──"
        )

        page = await city_ctx.new_page()
        try:
            search_url = self._build_search_url(task, adults)
            logger.info(f"  搜索 URL: {search_url}")

            await page.goto(search_url, wait_until="domcontentloaded", timeout=self.cfg.page_timeout)
            try:
                await page.wait_for_load_state("networkidle", timeout=self.cfg.smart_wait_timeout)
            except PlaywrightTimeout:
                pass

            if await self._check_anti_bot(page, f"搜索页-{city}-{adults}人"):
                return []

            try:
                await page.wait_for_selector(
                    self.SELECTORS["property_card"][0], state="attached", timeout=10_000
                )
            except PlaywrightTimeout:
                await asyncio.sleep(2.5)

            stage1_candidates: list[dict] = []
            for page_num in range(1, self.cfg.max_pages + 1):
                logger.info(f"  📄 列表第 {page_num}/{self.cfg.max_pages} 页")
                await self._dismiss_overlays(page)
                await self._scroll_to_load(page)

                raw_cards = await self._extract_cards_stage1(page, task, adults)
                filtered_cards = self._filter_stage1_records(raw_cards, task, adults)
                stage1_candidates.extend(filtered_cards)

                if page_num < self.cfg.max_pages:
                    if not await self._go_next_page(page):
                        break
        finally:
            await page.close()

        # Stage 2: 详情页漏斗深挖
        final_records = await self._run_stage2_funnel(
            city_ctx, stage1_candidates, db_path, city, adults
        )

        if final_records:
            async with _db_lock:
                insert_records(db_path, final_records)

        return final_records

    async def _scrape_city_all_modes(
        self, task: dict, modes: list[int], db_path: str, idx: int, total: int
    ) -> list[dict]:
        city = task["city"]
        city_cn = task.get("city_cn", city)
        logger.info(f"\n{'=' * 64}")
        logger.info(f"  🌍 城市 {idx + 1}/{total}: {city_cn} ({city})")
        logger.info(f"     入住: {task['checkin']} → {task['checkout']} | 模式: {modes} 成人")
        logger.info(f"{'=' * 64}")

        city_ctx = await self.browser.new_context(**self._build_context_kwargs())
        await Stealth().apply_stealth_async(city_ctx)

        city_all: list[dict] = []
        try:
            for m_idx, adults in enumerate(modes):
                if self.anti_bot_triggered:
                    break
                try:
                    mode_recs = await self._scrape_city_mode(city_ctx, task, adults, db_path)
                    city_all.extend(mode_recs)
                except Exception as e:
                    logger.error(f"  ✗ {city} ({adults}成人) 抓取异常（不中断其他任务）: {e}", exc_info=True)

                if m_idx < len(modes) - 1 and not self.anti_bot_triggered:
                    await self._rand_delay(self.cfg.inter_mode_delay_min, self.cfg.inter_mode_delay_max)
        finally:
            await city_ctx.close()

        return city_all

    # ==================== 导出与主流程 ====================

    def _save_csv(self):
        if not self.results or not self.cfg.save_to_csv:
            return
        path = Path(self.cfg.output_file)
        fields = [
            "city", "adults", "accommodation_track", "hotel_name",
            "nightly_price_cny", "per_person_nightly_cny", "final_total_cny", "taxes_cny",
            "review_score", "review_count", "distance_to_anchor_km", "anchor_name",
            "district_name", "zone_tag", "has_elevator", "has_luggage_storage",
            "near_subway", "breakfast_included", "private_bathroom", "free_cancellation",
            "room_type", "guest_cons_raw", "detail_scraped", "detail_link",
            "checkin", "checkout", "scraped_at",
        ]
        with open(path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
            w.writeheader()
            w.writerows(self.results)
        logger.info(f"✓ 已导出 CSV → {path.resolve()}")

    async def run(self):
        self._start_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        db_path = init_db(self.cfg.db_file)

        tasks = [
            t for t in self.cfg.CITY_TASKS
            if self.cfg.SCRAPE_DATE_MIN <= t.get("checkin", "") and t.get("checkout", "") <= self.cfg.SCRAPE_DATE_MAX
        ]
        if self.only_cities:
            wanted = {c.strip().lower() for c in self.only_cities}
            tasks = [
                t for t in tasks
                if t["city"].lower() in wanted or t.get("city_cn", "").lower() in wanted
            ]

        modes = self.only_adults if self.only_adults else list(self.cfg.OCCUPANCY_MODES)

        if not tasks:
            logger.warning("⚠ 没有匹配的城市任务可执行")
            return

        logger.info(f"\n{'=' * 64}")
        logger.info(f"  欧洲选房决策爬虫 V7 启动")
        logger.info(f"  目标城市: {len(tasks)} 个 | 人数模式: {modes} | 每模式最多 {self.cfg.max_pages} 页")
        logger.info(f"  单晚含税上限: ¥{self.cfg.max_nightly_price_cny} | 详情深挖 Top N: {self.detail_limit}")
        logger.info(f"{'=' * 64}")

        async with async_playwright() as p:
            self.pw = p
            try:
                await self._launch_browser()
                for idx, task in enumerate(tasks):
                    if self.anti_bot_triggered:
                        break
                    recs = await self._scrape_city_all_modes(task, modes, db_path, idx, len(tasks))
                    self.results.extend(recs)
                    if idx < len(tasks) - 1 and not self.anti_bot_triggered:
                        delay = random.uniform(self.cfg.inter_city_delay_min, self.cfg.inter_city_delay_max)
                        logger.info(f"\n⏳ 城市间休眠 {delay:.0f} 秒 …")
                        await asyncio.sleep(delay)

                self._save_csv()
                logger.info(f"\n{'=' * 64}")
                if self.anti_bot_triggered:
                    logger.warning(f"  ⚠ 抓取因平台风控提前中止: {self.anti_bot_reason}")
                else:
                    logger.info("  ✅ 抓取流程全部完成！")
                logger.info(f"  本次入库有效候选: {len(self.results)} 条 | 数据库总计: {get_record_count(db_path)} 条")
                logger.info(f"{'=' * 64}")
            finally:
                for obj in [self.page, self.context, self.browser]:
                    try:
                        if obj:
                            await obj.close()
                    except Exception:
                        pass


def parse_args():
    parser = argparse.ArgumentParser(description="欧洲 6 城两段式选房决策爬虫 V7")
    parser.add_argument(
        "--cities",
        type=str,
        default="",
        help="仅抓取指定城市（逗号分隔，支持英文或中文名，如 'Florence Santa Maria Novella' 或 '佛罗伦萨'）",
    )
    parser.add_argument(
        "--adults",
        type=str,
        default="",
        help="仅抓取指定人数模式（逗号分隔，如 '1' 或 '1,2'）",
    )
    parser.add_argument("--max-pages", type=int, default=None, help="覆盖列表页最大翻页数")
    parser.add_argument("--detail-limit", type=int, default=None, help="覆盖每模式详情页深挖数量")
    parser.add_argument("--headless", action="store_true", help="强制无头后台运行")
    return parser.parse_args()


def main():
    args = parse_args()
    cfg = ScraperConfig()
    if args.max_pages is not None:
        cfg.max_pages = args.max_pages
    if args.headless:
        cfg.headless = True

    only_cities = [c.strip() for c in args.cities.split(",") if c.strip()] if args.cities else None
    only_adults = [int(a.strip()) for a in args.adults.split(",") if a.strip()] if args.adults else None

    scraper = BookingScraper(
        cfg,
        only_cities=only_cities,
        only_adults=only_adults,
        detail_limit_override=args.detail_limit,
    )
    asyncio.run(scraper.run())


if __name__ == "__main__":
    main()
