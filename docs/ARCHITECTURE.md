# 架構

`app.py` 是原始碼工作區的相容入口，實際應用程式位於 `src/air_quality_monitor/app.py`。安裝後由 `air-quality-monitor` 呼叫同一個 `main()`。

- `aq_forecast.py` 集中風場與污染傳輸的純計算。
- `aq_schedule.py` 管理排程規則，`aq_schedule_sqlite.py` 管理查詢與交易。
- `web/index.html` 保存地圖頁面，由原 HTTP 路由回傳。CSS 與 JavaScript 仍隨頁面傳送，維持原有載入順序。
- 既有 SQLite 路徑自動沿用。新資料庫預設放入 `var/data/`，也可用 `AIR_QUALITY_DB_PATH` 指定。遷移既有資料庫前應先停機並以隔離路徑驗證一致性備份及還原。
- `releases/rc13/` 保留獨立候選程式及復原手冊。後續發行使用 Git 標籤對應已驗收的提交。

回歸測試使用 `python3 -m unittest discover -s tests`。後續優先分離資料擷取與 HTTP 邊界，再依實際耦合拆分回測及監控。既有 RC13 單檔備份機制須另外驗證多檔程式與網頁資產的復原。
