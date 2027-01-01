# PROJECT_MAP

## 核心脚本与配置
- `config.py` — 全局配置：6 城 17 晚行程、1人/2人双口径准入规则、¥1,000/晚预算上限、6 城火车站锚点坐标与治安/爬坡避雷字典、本地 `.env` 安全加载器。
- `database.py` — SQLite 数据层：管理 `hotels`（V7 扩展字段）、`hotel_preferences`（`⭐备选 / ❌淘汰` 持久化表）与 `flights` 表，提供最新快照与历史价格涨跌聚合查询。
- `booking_scraper.py` — Booking 两段式漏斗爬虫：Stage 1 列表页 URL `nflt` 硬筛与含税单晚价清洗；Stage 2 Top N 候选详情页深挖（坐标测距、电梯/存包、分项评分、差评槽点）及风控即时熔断。
- `ai_evaluator.py` — 性价比与 AI 双引擎：分城市动态加权的确定性客观性价比公式 + Gemini (`gemini-helium` Interactions API) 同城横向 PK 点评。
- `report_notifier.py` — 简报与微信推送：生成 `hotel_selection_brief.md`（含备选降价置顶提醒与 17 晚总预算试算），通过 PushPlus API 推送至个人微信。
- `dashboard.py` — Streamlit 选房决策工作台：1人/2人视角切换、17 晚预算汇总、每城 Top 3 横向 PK 决策卡、备选/淘汰交互标记、帕累托散点图与机票监控 Tab。
- `flight_scraper.py` — Google Flights 机票价格异步抓取模块。
- `mcp_server.py` — 本地 SQLite 酒店数据只读查询 MCP Server。

## 自动化与环境模板
- `.github/workflows/schedule.yml` — GitHub Actions 定时任务（北京时间每周三、周日 09:00 自动抓取、AI 评估、微信推送并归档）。
- `run_scraper.bat` / `auto_score.bat` — Windows 本地快捷批处理入口。
- `.env.example` — 本地环境变量模板（`GEMINI_API_KEY`、`PUSHPLUS_TOKEN`，真实 `.env` 已被 `.gitignore` 排除）。
