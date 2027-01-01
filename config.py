"""
欧洲 6 城选酒店与机票监控全局配置 (V7)

核心升级：
  - 单晚含税预算上限：¥1,000 / 晚（按实际入住晚数换算整段上限，修复原总价翻倍误杀问题）
  - 双人数模式：同时抓取 1 成人（含正规青旅 + 划算独立房分赛道对比）与 2 成人（强制独立房 + 独立卫浴）
  - 5 条硬性红线：空调、免费取消报价、评分/评论数门槛（≥8.0 & ≥30条，1人青旅≥7.5）、剔除私人短租公寓、距离红线
  - 两段式漏斗深挖：列表页快筛 → 每城每模式 Top N 进详情页抓含税落地价、经纬度到火车站距离、电梯/存包、分项分与差评槽点
  - 6 城专属交通锚点坐标、换乘/地铁权重模式及推荐/避雷街区字典
"""


import os
from pathlib import Path


def load_local_env(env_file: str = ".env") -> None:
    """从本地 .env 安全加载环境变量（不覆盖已有环境变量，绝不打印凭证值）"""
    path = Path(__file__).resolve().parent / env_file
    if not path.exists():
        return
    try:
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and key not in os.environ and val:
                os.environ[key] = val
    except Exception:
        pass


load_local_env()


class ScraperConfig:
    """爬虫与选房决策全局配置"""

    # ==================== 数据协议版本 ====================
    # schema_version = 2 标识新口径数据（看板与简报据此过滤旧错误口径历史记录，旧数据保留在库中不删除）
    SCHEMA_VERSION: int = 2

    # ==================== 搜索人数与预算参数 ====================
    default_adults: int = 2
    default_rooms: int = 1

    # 同时抓取的人数模式：1 人独行 & 2 人结伴
    OCCUPANCY_MODES: list[int] = [1, 2]

    # 单晚含税预算硬上限（CNY / 晚）
    max_nightly_price_cny: int = 1000

    # 性价比甜点价格区间（CNY / 晚，用于客观性价比公式加权）
    sweet_spot_private_cny: tuple[int, int] = (480, 750)
    sweet_spot_hostel_cny: tuple[int, int] = (180, 420)

    # 各人数模式的准入规则
    # Booking ht_id: 204=Hotels(酒店), 216=Guesthouses(旅馆/客栈), 203=Hostels(青旅)
    # 故意排除 201=Apartments / 220=Holiday homes（剔除无前台、难存行李的私人短租公寓）
    OCCUPANCY_RULES: dict[int, dict] = {
        1: {
            "label": "1人独行（青旅 & 划算独立房）",
            "property_type_ids": [204, 216, 203],
            "require_private_bathroom": False,
            "min_score_private": 8.0,
            "min_score_hostel": 7.5,
            "min_review_count": 30,
            "url_review_score_code": "review_score%3D70",
        },
        2: {
            "label": "2人结伴（独立房间 + 独立卫浴）",
            "property_type_ids": [204, 216],
            "require_private_bathroom": True,
            "min_score_private": 8.0,
            "min_score_hostel": 8.0,
            "min_review_count": 30,
            "url_review_score_code": "review_score%3D80",
        },
    }

    # ==================== 抓取日期范围 ====================
    SCRAPE_DATE_MIN: str = "2027-07-01"
    SCRAPE_DATE_MAX: str = "2027-08-15"

    # ==================== 欧洲 6 城 17 晚旅行计划 ====================
    # max_price_cny 按单晚上限 ¥1,000 × 入住晚数设定
    EUROPE_TRIP_CITIES: list[dict] = [
        {
            "city": "Paris Chatelet",
            "city_cn": "巴黎",
            "checkin": "2027-07-20",
            "checkout": "2027-07-22",
            "rooms": 1,
            "max_nightly_cny": 1000,
            "max_price_cny": 2000,
            "notes": "法国 · 巴黎市区核心换乘圈（2 晚），兼顾卢浮宫/奥赛/铁塔游览与前往 Gare de Lyon 乘 TGV 南下阿维尼翁",
        },
        {
            "city": "Avignon City Centre",
            "city_cn": "阿维尼翁",
            "checkin": "2027-07-22",
            "checkout": "2027-07-25",
            "rooms": 1,
            "max_nightly_cny": 1000,
            "max_price_cny": 3000,
            "notes": "法国 · 阿维尼翁老城/火车站周边（3 晚），方便高铁到达换乘、古城步行及参加索村薰衣草小巴团",
        },
        {
            "city": "La Spezia",
            "city_cn": "五渔村（拉斯佩齐亚）",
            "checkin": "2027-07-25",
            "checkout": "2027-07-28",
            "rooms": 1,
            "max_nightly_cny": 1000,
            "max_price_cny": 3000,
            "notes": "意大利 · 五渔村火车枢纽拉斯佩齐亚（3 晚），重点靠近 La Spezia Centrale 火车站平地步行圈，避开半山爬坡",
        },
        {
            "city": "Florence Santa Maria Novella",
            "city_cn": "佛罗伦萨",
            "checkin": "2027-07-28",
            "checkout": "2027-07-31",
            "rooms": 1,
            "max_nightly_cny": 1000,
            "max_price_cny": 3000,
            "notes": "意大利 · 佛罗伦萨 SMN 火车站及历史中心圈（3 晚），石板路拖箱不宜过远，重点关注火车站步行距离与电梯",
        },
        {
            "city": "Barcelona City Centre",
            "city_cn": "巴塞罗那",
            "checkin": "2027-07-31",
            "checkout": "2027-08-03",
            "rooms": 1,
            "max_nightly_cny": 1000,
            "max_price_cny": 3000,
            "notes": "西班牙 · 巴塞罗那扩展区/加泰广场安全地铁圈（3 晚），地铁直达圣家堂与海滩，避开 Raval 南段治安乱区",
        },
        {
            "city": "Madrid City Centre",
            "city_cn": "马德里",
            "checkin": "2027-08-03",
            "checkout": "2027-08-06",
            "rooms": 1,
            "max_nightly_cny": 1000,
            "max_price_cny": 3000,
            "notes": "西班牙 · 马德里核心安全地铁圈（3 晚），方便前往伯纳乌、集市与机场快线，严防混入远郊卫星城",
        },
    ]

    CITY_TASKS: list[dict] = EUROPE_TRIP_CITIES

    # ==================== 6 城空间锚点与治安/地形规则 ====================
    # transit_mode:
    #   - "luggage_transit": 换乘紧凑或石板路城市，火车站/核心锚点步行圈与电梯权重更高
    #   - "luggage_flat":    五渔村枢纽，极度看重距中央火车站平地距离，严防半山爬坡
    #   - "metro_sweet_spot": 地铁发达大城市，安全街区 + 地铁可达即可，优先倾向 ¥500-750 甜点价
    CITY_PROFILES: dict[str, dict] = {
        "Paris Chatelet": {
            "city_cn": "巴黎",
            "anchor_name": "Châtelet-Les Halles / 里昂站枢纽",
            "anchors": [
                {"name": "Châtelet-Les Halles", "lat": 48.8619, "lng": 2.3470},
                {"name": "Gare de Lyon (TGV)", "lat": 48.8443, "lng": 2.3744},
            ],
            "max_distance_km": 4.2,
            "ideal_walk_km": 1.2,
            "transit_mode": "luggage_transit",
            "climb_sensitive": False,
            "recommended_keywords": [
                "1st arr", "2nd arr", "3rd arr", "4th arr", "5th arr", "6th arr",
                "12th arr", "le marais", "marais", "châtelet", "chatelet", "halles",
                "louvre", "opéra", "opera", "latin quarter", "saint-germain",
                "bastille", "gare de lyon", "bercy",
            ],
            "avoid_keywords": [
                "18th arr", "19th arr", "barbès", "barbes", "goutte d'or",
                "la chapelle", "stalingrad", "jaurès", "jaures", "saint-denis",
                "aubervilliers", "pantin", "clichy", "porte de clignancourt",
            ],
        },
        "Avignon City Centre": {
            "city_cn": "阿维尼翁",
            "anchor_name": "Avignon Centre 火车站",
            "anchors": [
                {"name": "Avignon Centre 火车站", "lat": 43.9419, "lng": 4.8055},
                {"name": "教皇宫老城中心", "lat": 43.9508, "lng": 4.8075},
            ],
            "max_distance_km": 2.5,
            "ideal_walk_km": 0.9,
            "transit_mode": "luggage_transit",
            "climb_sensitive": False,
            "recommended_keywords": [
                "avignon city centre", "centre", "intra-muros", "république",
                "republique", "horloge", "gare",
            ],
            "avoid_keywords": [
                "le pontet", "les angles", "monclar", "saint-chamand", "sorgues",
            ],
        },
        "La Spezia": {
            "city_cn": "五渔村（拉斯佩齐亚）",
            "anchor_name": "La Spezia Centrale 火车站",
            "anchors": [
                {"name": "La Spezia Centrale 火车站", "lat": 44.1107, "lng": 9.8142},
            ],
            "max_distance_km": 2.0,
            "ideal_walk_km": 0.8,
            "transit_mode": "luggage_flat",
            "climb_sensitive": True,
            "recommended_keywords": [
                "centrale", "prione", "garibaldi", "saint bon", "centro",
                "city centre", "train station",
            ],
            "avoid_keywords": [
                "marinasco", "biassa", "pitelli", "san venerio", "lerici",
                "portovenere", "porto venere", "sarzana", "arcola",
            ],
        },
        "Florence Santa Maria Novella": {
            "city_cn": "佛罗伦萨",
            "anchor_name": "Firenze SMN 火车站",
            "anchors": [
                {"name": "Firenze S.M.N. 火车站", "lat": 43.7764, "lng": 11.2479},
            ],
            "max_distance_km": 2.5,
            "ideal_walk_km": 0.9,
            "transit_mode": "luggage_transit",
            "climb_sensitive": True,
            "recommended_keywords": [
                "santa maria novella", "historic centre", "centro storico",
                "duomo", "san lorenzo", "san marco", "tornabuoni", "repubblica",
            ],
            "avoid_keywords": [
                "novoli", "rifredi", "isolotto", "gavinana", "scandicci",
                "sesto fiorentino", "campi bisenzio", "peretola",
            ],
        },
        "Barcelona City Centre": {
            "city_cn": "巴塞罗那",
            "anchor_name": "加泰罗尼亚广场 / 格拉西亚大道",
            "anchors": [
                {"name": "Plaça de Catalunya", "lat": 41.3870, "lng": 2.1700},
                {"name": "Passeig de Gràcia", "lat": 41.3916, "lng": 2.1649},
            ],
            "max_distance_km": 4.0,
            "ideal_walk_km": 1.5,
            "transit_mode": "metro_sweet_spot",
            "climb_sensitive": False,
            "recommended_keywords": [
                "eixample", "sant antoni", "gràcia", "gracia", "catalunya",
                "passeig de gràcia", "passeig de gracia", "dreta", "esquerra",
                "el born", "born",
            ],
            "avoid_keywords": [
                "el raval", "raval", "la mina", "besòs", "besos", "zona franca",
                "hospitalet", "l'hospitalet", "badalona", "santa coloma",
            ],
        },
        "Madrid City Centre": {
            "city_cn": "马德里",
            "anchor_name": "太阳门广场 / Atocha 枢纽",
            "anchors": [
                {"name": "Puerta del Sol", "lat": 40.4169, "lng": -3.7035},
                {"name": "Atocha 火车站", "lat": 40.4065, "lng": -3.6896},
            ],
            "max_distance_km": 4.0,
            "ideal_walk_km": 1.5,
            "transit_mode": "metro_sweet_spot",
            "climb_sensitive": False,
            "recommended_keywords": [
                "centro", "madrid city center", "madrid city centre", "sol",
                "gran via", "gran vía", "cortes", "huertas", "justicia",
                "salamanca", "recoletos", "chamberí", "chamberi", "retiro",
                "atocha", "opera", "ópera",
            ],
            "avoid_keywords": [
                "torrejón", "torrejon", "usera", "villaverde", "vallecas",
                "carabanchel", "getafe", "leganés", "leganes", "alcorcón",
                "fuenlabrada", "coslada", "alcobendas", "san sebastián de los reyes",
                "rivas", "arganda",
            ],
        },
    }

    # ==================== 硬性筛选开关与 Booking nflt 代码 ====================
    filter_triple_or_family: bool = False
    filter_free_cancellation: bool = True
    filter_air_conditioning: bool = True
    exclude_private_apartments: bool = True

    property_type_filter: str = ""
    facility_washing_machine: str = "hotelfacility%3D46"
    facility_air_conditioning: str = "hotelfacility%3D11"
    room_private_bathroom_code: str = "roomfacility%3D38"
    filter_free_cancellation_code: str = "fc%3D2"

    # ==================== 两段式漏斗深挖配置 ====================
    enable_detail_scrape: bool = True
    detail_top_n: int = 8               # 每城每人数模式进入详情页深挖的候选上限
    detail_page_timeout: int = 35_000   # 详情页加载超时（毫秒）

    # ==================== 城市间与模式间休眠 ====================
    inter_city_delay_min: float = 10.0
    inter_city_delay_max: float = 20.0
    inter_mode_delay_min: float = 4.0
    inter_mode_delay_max: float = 8.0

    # ==================== 爬虫行为 ====================
    headless: bool = False
    max_pages: int = 2                  # 有了精准 nflt 硬筛后，前 2 页（约 50 家）已是高匹配房源
    min_delay: float = 1.0
    max_delay: float = 2.5
    page_timeout: int = 60_000
    scroll_times: int = 3
    booking_concurrency: int = 1
    flight_concurrency: int = 1
    smart_wait_timeout: int = 15_000

    # ==================== 输出与简报 ====================
    db_file: str = "booking_data.db"
    output_file: str = "booking_results.csv"
    brief_file: str = "hotel_selection_brief.md"
    output_format: str = "csv"
    save_to_csv: bool = True
    debug_screenshots: bool = False

    # ==================== 浏览器伪装 ====================
    browser_locale: str = "en-US"
    viewport_width: int = 1920
    viewport_height: int = 1080
    use_local_chrome: bool = True
    proxy_server: str = ""

    # ==================== 机票价格抓取（保持既有配置不变） ====================
    FLIGHT_ROUTES: list[dict] = [
        {
            "origin": "Hong Kong HKG",
            "destination": "Frankfurt FRA",
            "date": "2027-07-25",
            "adults": 2,
            "cabin_class": "economy",
            "notes": "香港 → 法兰克福",
        },
        {
            "origin": "Florence FLR",
            "destination": "Barcelona BCN",
            "date": "2027-08-08",
            "adults": 2,
            "cabin_class": "economy",
            "notes": "佛罗伦萨 → 巴塞罗那",
        },
        {
            "origin": "Pisa PSA",
            "destination": "Barcelona BCN",
            "date": "2027-08-08",
            "adults": 2,
            "cabin_class": "economy",
            "notes": "比萨 → 巴塞罗那（备选）",
        },
        {
            "origin": "Madrid MAD",
            "destination": "Hong Kong HKG",
            "date": "2027-08-15",
            "adults": 2,
            "cabin_class": "economy",
            "notes": "马德里 → 香港",
        },
    ]

    flight_scrape_enabled: bool = True
    flight_db_file: str = "booking_data.db"
    flight_search_source: str = "google_flights"
    flight_currency: str = "CNY"
    flight_max_price_cny: int = 30000
