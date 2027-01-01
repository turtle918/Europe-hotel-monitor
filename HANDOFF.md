# HANDOFF (2027-01-02)
## 最新进展
- 完成 V7 选房决策升级：支持 1人(青旅+独立房)/2人(纯独卫)双口径、¥1000/晚含税上限、5条硬红线与 Top N 详情页深挖。
- 保留旧库 3218 条记录，新增 schema_version=2 字段与 hotel_preferences 备选/淘汰持久化表；升级 Streamlit 6城选房工作台。
- 联调通过 Gemini (`gemini-helium` Interactions API) 同城横向 PK 与 PushPlus 微信简报推送，定时任务改为每周三/日 09:00。
## 修改与新增文件
- 修改: `config.py`, `database.py`, `booking_scraper.py`, `ai_evaluator.py`, `dashboard.py`, `requirements.txt`, `run_scraper.bat`, `.gitignore`, `.github/workflows/schedule.yml`
- 新增: `report_notifier.py`, `.env.example`, `hotel_selection_brief.md`, `PROJECT_MAP.md`
## 未决事项
- 需在 GitHub 仓库 Secrets 中配置 `GEMINI_API_KEY` 与 `PUSHPLUS_TOKEN`，确保云端定时推送生效。
- 本地 IP 此前触发 Booking `chal_t=` 验证挑战自动熔断，待网络冷却或云端定时跑出首轮 V7 房源快照。
## 下一步入口
- 本地单城试抓与简报推送: `python booking_scraper.py --cities "佛罗伦萨" --max-pages 1 --detail-limit 4` → `python ai_evaluator.py` → `python report_notifier.py`
- 启动选房工作台: `streamlit run dashboard.py`
