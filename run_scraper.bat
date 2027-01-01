@echo off
cd /d D:\europe-hotel-monitor
rem 凭证从本地 .env 或系统环境变量读取（GEMINI_API_KEY / PUSHPLUS_TOKEN）
python booking_scraper.py
python ai_evaluator.py
python report_notifier.py
