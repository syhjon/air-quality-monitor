# Air Quality Monitor

## 快速開始

1. 在專案根目錄開啟終端機，啟動本機伺服器。

   ```bash
   python3 app.py
   ```

2. 保持終端機開啟，在瀏覽器進入 [http://127.0.0.1:8765/](http://127.0.0.1:8765/)。
3. 點選地圖上的感測器圓點查看 PM2.5，或拖曳左下角的「歷史時間軸」切換觀測時間。首次啟動且本機沒有歷史資料時，請等待資料同步。

使用完畢後，在啟動伺服器的終端機按 `Ctrl+C`。開發時可使用 `python3 app.py --dev`，儲存程式後會自動重啟。

## 版本與本機資料

已有根目錄 SQLite 的工作區會繼續使用該資料庫。新工作區預設使用 `var/data/air_quality.sqlite3`。可用環境變數 `AIR_QUALITY_DB_PATH` 指定其他路徑。

正式程式採用 [src 套件配置](docs/ARCHITECTURE.md)。使用 Python 3.12 以上版本，可透過 `python3 -m pip install -e .` 安裝，並以 `air-quality-monitor` 啟動。

候選程式與操作手冊集中在 [releases/rc13/](releases/rc13/README.md)。本機的備份、還原複本與驗收資料放在 Git 排除的 `var/rc13/`。
