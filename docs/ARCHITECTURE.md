# 架構

Air Quality Monitor 採用 `src/` 配置的模組化單體。根目錄的 `python3 app.py`、安裝後的 `air-quality-monitor` 和開發模式都由同一啟動組裝點提供服務。本機 SQLite 路徑沿用原設定，詳細操作見 [README.md](../README.md)。

## 各層如何合作

| 位置 | 責任 |
| --- | --- |
| `src/air_quality_monitor/app.py`、`legacy_exports.py` | 入口及舊匯入路徑的相容轉接。專案內部向定義所在的模組匯入。 |
| `composition.py`、`bootstrap/`、`runtime.py` | 將 HTTP、CLI 和背景工作接到本機實作，並管理伺服器生命週期。組裝按觀測、模型、區域研究與排程分組。 |
| `adapters/http.py`、`adapters/cli.py` | 解析輸入、檢查來源、轉換錯誤及輸出。以 `HttpOperations` 和 `CliOperations` 接收可呼叫的應用操作。 |
| `application/` | 觀測封存與查詢、預測、回測、模型部署、區域融合及稽核流程。需要外部資料時使用功能所需的 callable 或 `Protocol`。 |
| `domain/`、`aq_forecast.py`、`aq_schedule.py` | 資料驗證、時間刻度、地理查詢、固定研究區取樣、傳輸與融合計算、驗收門檻及租約規則。 |
| `adapters/sqlite/`、`aq_schedule_sqlite.py` | SQLite schema、查詢、寫入交易與唯讀快照。模型部署及評分使用同一交易內的登錄和帳冊；租約領取仍在 `BEGIN IMMEDIATE` 內完成。 |
| `adapters/sources/`、`adapters/files/` | Taichung、WoT、CWA 與區域模式的網路請求及格式轉換，以及離線檔案匯入。區域來源先保存取得憑證，再進行解碼及批次寫入。 |
| `web/index.html`、`adapters/web_assets.py` | 地圖頁面、歷史快取 Worker 與開發模式重載畫面。 |

## 代表性呼叫鏈

| 行為 | 原呼叫鏈 | 現行呼叫鏈與變更範圍 |
| --- | --- | --- |
| 即時預報 | HTTP handler 呼叫同檔的 `local_forecast`，同檔查資料版本、取觀測與風標並執行模型。 | HTTP → `application/forecast.py` → 注入的 `ForecastInputs`。預報快取規則在預報流程內，觀測版本的 SQL 在 `adapters/sqlite/history.py`，欄位與合併方式在應用層。 |
| 區域排程 | `app.py` 的工作執行緒同時協調租約、下載資料與狀態。 | `application/automation.py` → 注入的租約存取與區域擷取。改租約重試規則看 `aq_schedule.py`，改工作表查詢看 `adapters/sqlite/scheduling.py` 與 `aq_schedule_sqlite.py`。提交成功後才發布工作狀態。 |
| 模型部署及前瞻評分 | 路由、資格判斷與登錄表／帳冊讀寫都在 `app.py`。 | HTTP／排程 → `application/registry.py` 或 `application/deployment.py` → 注入的模型登錄快照或交易。資格判定與 SQL 各有單一修改位置。 |
| 固定研究區取樣 | 一般回測與驗收快照各自解碼及篩選裝置。 | 一般回測與 SQLite 重播快照共用 `domain/observations.py` 的 `fixed_region_snapshot`，各自在邊界取得原始小時區塊。 |

新增來源時，在來源轉接層處理 URL、重試所需的錯誤資訊與格式轉換。在組裝點提供擷取或封存所需的操作，讓現有流程沿用同一份資料保全與排程規則。新增預報方式時，先界定預報讀取的資料，再接到現有驗收流程與版本檢查。

## 驗證與保全

`python3 -B -m unittest discover -s tests -v` 可驗證分層依賴、以替身執行的應用流程、SQLite 交易回滾與 CLI 相容性。`--dev` 會監看所有套件內的 Python 原始碼及地圖檔。

`aq_rc11_compat.sha256` 綁定逐檔 SHA-256 摘要的組合。順序為 `app.py`、其他 Python 檔案的相對路徑排序。同一組合沿用既有模型識別值。其他組合依原版本檢查流程處理。

`releases/rc13/` 保留獨立候選程式與歷史復原手冊。現行套件的獨立復原需納入完整 `src/air_quality_monitor/`、地圖檔、入口和套件設定。RC13 單檔備份流程的多檔復原、真實前瞻準確率與長時間運作仍待各自驗收。
