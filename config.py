"""
Booking.com 爬虫配置文件
修改此文件中的参数来定制爬取行为

核心改动（V6）：
  - 默认搜索参数：2 成人（不含儿童）
  - 更新 EUROPE_TRIP_CITIES 欧洲多城市旅行计划模板（6 个城市，共 17 晚）
  - 移除 price_per_score（性价比）逻辑
  - 新增 location_score（位置评分）和 distance_to_centre（距市中心距离）字段
  - 放宽住宿类型限制，支持旅舍（Hostel）与经济型住宿
  - 五渔村区域搜索关键词固定为火车枢纽 La Spezia（避免村内旺季房源稀少且价格偏高）
  - 城市间随机休眠 15-30 秒，防止触发反爬
  - 新增 FLIGHT_ROUTES 机票价格抓取航线配置
  - 日期范围限制：仅抓取 2027-07-01 至 2027-08-15 期间的酒店和机票
"""


class ScraperConfig:
    """爬虫全局配置"""

    # ==================== 搜索人数默认参数 ====================
    # 这些是全局默认值，CITY_TASKS 中每个任务可以单独覆盖

    default_adults: int = 2
    default_rooms: int = 1

    # ==================== 抓取日期范围 ====================
    # 程序只抓取此范围内的酒店入住/退房和航班起飞日期
    SCRAPE_DATE_MIN: str = "2027-07-01"
    SCRAPE_DATE_MAX: str = "2027-08-15"

    # ==================== 欧洲多城市旅行计划模板 ====================
    # EUROPE_TRIP_CITIES：完整的欧洲旅行城市清单
    # 这是一个清晰的字典数组结构，方便你填入整个旅行计划的所有城市
    # 每个城市的字段说明：
    #   city          - 城市/区域名称（Booking.com 搜索关键词，含具体位置）
    #   checkin       - 入住日期 (YYYY-MM-DD)
    #   checkout      - 退房日期 (YYYY-MM-DD)
    #   adults        - 成人数量（默认 2）
    #   rooms         - 房间数（默认 1）
    #   max_price_cny - 整个入住期间的总预算（人民币），null 表示不过滤
    #   notes         - 备注（记录住宿种类 / 具体位置，不影响爬虫）

    # max_price_cny 现在是整个入住期间的总预算（沿用每晚上限 ¥1,500 × 入住天数）
    # 共 6 城 17 晚，覆盖 2027-07-20 至 2027-08-06
    EUROPE_TRIP_CITIES: list[dict] = [
        {
            "city": "Paris Chatelet",
            "checkin": "2027-07-20",
            "checkout": "2027-07-22",
            "adults": 2,
            "rooms": 1,
            "max_price_cny": 3000,
            "notes": "法国 · 巴黎市区交通便利位置（Paris Chatelet，2 晚），方便前往埃菲尔铁塔、卢浮宫、奥赛博物馆和乘 TGV 高铁；以旅舍/经济型住宿为主",
        },
        {
            "city": "Avignon City Centre",
            "checkin": "2027-07-22",
            "checkout": "2027-07-25",
            "adults": 2,
            "rooms": 1,
            "max_price_cny": 4500,
            "notes": "法国 · 阿维尼翁古城或市区（Avignon City Centre，3 晚），方便乘高铁到达和参加索村薰衣草小巴团；以旅舍/经济型住宿为主",
        },
        {
            "city": "La Spezia",
            "checkin": "2027-07-25",
            "checkout": "2027-07-28",
            "adults": 2,
            "rooms": 1,
            "max_price_cny": 4500,
            "notes": "意大利 · 五渔村区域火车枢纽拉斯佩齐亚（La Spezia，3 晚；因直搜 Cinque Terre 旺季村内房源少且偏贵，固定搜索 La Spezia），方便乘区域火车游览五渔村各村落；以旅舍/经济型住宿为主",
        },
        {
            "city": "Florence Santa Maria Novella",
            "checkin": "2027-07-28",
            "checkout": "2027-07-31",
            "adults": 2,
            "rooms": 1,
            "max_price_cny": 4500,
            "notes": "意大利 · 佛罗伦萨新圣母玛利亚火车站附近（Florence Santa Maria Novella，3 晚），方便乘火车到达和游览市区；以旅舍/经济型住宿为主",
        },
        {
            "city": "Barcelona City Centre",
            "checkin": "2027-07-31",
            "checkout": "2027-08-03",
            "adults": 2,
            "rooms": 1,
            "max_price_cny": 4500,
            "notes": "西班牙 · 巴塞罗那市区（Barcelona City Centre，3 晚），方便游览圣家堂、博盖利亚市场和海滩；以旅舍/经济型住宿为主",
        },
        {
            "city": "Madrid City Centre",
            "checkin": "2027-08-03",
            "checkout": "2027-08-06",
            "adults": 2,
            "rooms": 1,
            "max_price_cny": 4500,
            "notes": "西班牙 · 马德里市区（Madrid City Centre，3 晚），方便前往伯纳乌球场、市区集市和马德里机场；以旅舍/经济型住宿为主",
        },
    ]

    # ==================== 城市任务列表（实际执行） ====================
    # 程序会按列表顺序依次搜索每个城市
    # 默认使用 EUROPE_TRIP_CITIES 作为数据源
    # 如需快速测试，可以只保留前几个城市，其余注释掉

    CITY_TASKS: list[dict] = EUROPE_TRIP_CITIES

    # ==================== 筛选开关 ====================
    # 三个独立开关，设为 True 启用对应筛选条件

    # 三人间 / 家庭房：默认关闭，避免误排旅舍（Hostel）与经济型双人房
    # （注：booking_scraper.py 当前 _build_search_url 未附加 nflt，不会过滤旅舍）
    filter_triple_or_family: bool = False

    # 免费取消：Booking.com 的 "Free cancellation" 筛选
    filter_free_cancellation: bool = True

    # 空调：设施代码 hotelfacility=11
    filter_air_conditioning: bool = True

    # ==================== 房型 / 设施筛选代码 ====================
    # 以下为 Booking.com nflt 参数中使用的筛选代码
    # 格式：key%3Dvalue，多个以 %3B 连接

    # 房型筛选：留空表示不限制住宿类型，包含旅舍（Hostel）、经济型酒店、公寓等
    # 其他可选参考：201=Apartments, 203=Hostels, 204=Hotels, 220=Holiday homes
    property_type_filter: str = ""

    # 基础设施：洗衣机  facility=46
    facility_washing_machine: str = "hotelfacility%3D46"

    # 空调  facility=11
    facility_air_conditioning: str = "hotelfacility%3D11"

    # 免费取消（nflt 参数中的表示）
    filter_free_cancellation_code: str = "fc%3D2"

    # ==================== 城市间休眠 ====================
    # 为防止触发反爬虫，每个城市任务之间强制随机休眠
    inter_city_delay_min: float = 15.0   # 15 秒
    inter_city_delay_max: float = 30.0   # 30 秒

    # ==================== 爬虫行为 ====================
    headless: bool = False          # 无头模式（True = 后台运行，不显示浏览器窗口）
    max_pages: int = 3              # 每个城市最多爬取的页数
    min_delay: float = 1.0          # 页面操作最小间隔（秒）
    max_delay: float = 3.0          # 页面操作最大间隔（秒）
    page_timeout: int = 60_000      # 页面加载超时（毫秒）
    scroll_times: int = 3           # 每页滚动次数（加载懒加载内容）

    # ==================== 异步并发配置 ====================
    # 城市爬取并发度：1 = 顺序（与之前行为一致），N = 同时爬取 N 个城市
    # 每个并发城市拥有独立的浏览器上下文，共享浏览器实例
    booking_concurrency: int = 1

    # 航线爬取并发度：1 = 顺序，N = 同时爬取 N 条航线
    flight_concurrency: int = 1

    # 智能等待超时（毫秒），用于 wait_for_selector / wait_for_load_state
    smart_wait_timeout: int = 15_000

    # ==================== 输出 ====================
    db_file: str = "booking_data.db"
    output_file: str = "booking_results.csv"
    output_format: str = "csv"              # csv 或 json
    save_to_csv: bool = True
    debug_screenshots: bool = True

    # ==================== 浏览器伪装 ====================
    browser_locale: str = "en-US"
    viewport_width: int = 1920
    viewport_height: int = 1080
    use_local_chrome: bool = True

    # ==================== 代理（可选） ====================
    proxy_server: str = ""          # 例如 "http://127.0.0.1:7890"

    # ==================== 机票价格抓取 ====================
    # 航线列表：按旅行计划抓取各航段的机票价格
    # 每条航线字段说明：
    #   origin        - 出发城市/机场代码（Google Flights / Skyscanner 搜索关键词）
    #   destination   - 到达城市/机场代码
    #   date          - 出发日期 (YYYY-MM-DD)
    #   adults        - 成人数量
    #   cabin_class   - 舱位：economy / premium_economy / business / first
    #   notes         - 备注

    # 去程（香港 → 法兰克福）覆盖出发区间 2027-07-20 至 2027-07-25，便于对比多日票价
    FLIGHT_ROUTES: list[dict] = [
        {
            "origin": "Hong Kong HKG",
            "destination": "Frankfurt FRA",
            "date": "2027-07-20",
            "adults": 2,
            "cabin_class": "economy",
            "notes": "香港 → 法兰克福（去程区间 07-20）",
        },
        {
            "origin": "Hong Kong HKG",
            "destination": "Frankfurt FRA",
            "date": "2027-07-21",
            "adults": 2,
            "cabin_class": "economy",
            "notes": "香港 → 法兰克福（去程区间 07-21）",
        },
        {
            "origin": "Hong Kong HKG",
            "destination": "Frankfurt FRA",
            "date": "2027-07-22",
            "adults": 2,
            "cabin_class": "economy",
            "notes": "香港 → 法兰克福（去程区间 07-22）",
        },
        {
            "origin": "Hong Kong HKG",
            "destination": "Frankfurt FRA",
            "date": "2027-07-23",
            "adults": 2,
            "cabin_class": "economy",
            "notes": "香港 → 法兰克福（去程区间 07-23）",
        },
        {
            "origin": "Hong Kong HKG",
            "destination": "Frankfurt FRA",
            "date": "2027-07-24",
            "adults": 2,
            "cabin_class": "economy",
            "notes": "香港 → 法兰克福（去程区间 07-24）",
        },
        {
            "origin": "Hong Kong HKG",
            "destination": "Frankfurt FRA",
            "date": "2027-07-25",
            "adults": 2,
            "cabin_class": "economy",
            "notes": "香港 → 法兰克福（去程区间 07-25）",
        },
        {
            "origin": "Florence FLR",
            "destination": "Barcelona BCN",
            "date": "2027-07-31",
            "adults": 2,
            "cabin_class": "economy",
            "notes": "佛罗伦萨 → 巴塞罗那（衔接 07-31 退房/入住）",
        },
        {
            "origin": "Pisa PSA",
            "destination": "Barcelona BCN",
            "date": "2027-07-31",
            "adults": 2,
            "cabin_class": "economy",
            "notes": "比萨 → 巴塞罗那（备选，衔接 07-31 退房/入住）",
        },
        {
            "origin": "Madrid MAD",
            "destination": "Hong Kong HKG",
            "date": "2027-08-06",
            "adults": 2,
            "cabin_class": "economy",
            "notes": "马德里 → 香港（衔接 08-06 马德里退房返程）",
        },
    ]

    # 机票抓取设置
    flight_scrape_enabled: bool = True
    flight_db_file: str = "booking_data.db"      # 与酒店共用数据库
    flight_search_source: str = "google_flights"  # 搜索来源：google_flights / skyscanner
    flight_currency: str = "CNY"
    flight_max_price_cny: int = 30000             # 单程每人最高价格 (CNY)，超过则高亮提醒
