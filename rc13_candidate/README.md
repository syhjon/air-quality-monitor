# Air Quality Monitor V2.0.0 RC13 候選版

本目錄的 [app.py](app.py) 是完整單檔程式，以交接包 RC12 為基準。本機專案根目錄的 `app.py` 經核對為 RC11，正式資料庫及啟動入口仍留在原位置。以下指令從專案根目錄執行。

## 驗證與還原本次備份

本次 RC13 從 P0 的真實資料庫複本建立備份，隨附當時本機的 RC11 程式。這樣可用與來源資料配對的程式進行災難復原。

```bash
python3 rc13_candidate/app.py --rc13-help

python3 rc13_candidate/app.py --rc13-verify rc13_artifacts/rc13_backup \
  --rc13-expect-sha c81bddcbe645f3bca1034a21cffe9f36915588ef7c8946689f20403162375ea4

python3 rc13_candidate/app.py --rc13-restore rc13_artifacts/rc13_backup \
  --rc13-restore-to rc13_artifacts/manual_restore \
  --rc13-expect-sha c81bddcbe645f3bca1034a21cffe9f36915588ef7c8946689f20403162375ea4
```

`manual_restore` 必須是新目錄，父目錄須已存在。還原只建立檔案。啟動還原後的程式前先確認資料與設定。正常啟動會使用該目錄的 SQLite，且既有臺灣資料擷取可能發出外部請求。若需要再驗證原始還原內容，請另建可寫的工作複本來啟動程式。工作複本一旦新增資料，就會有不同的資料庫雜湊。

## 建立手動備份與實驗快照

```bash
python3 rc13_candidate/app.py --rc13-backup rc13_artifacts/manual_backup \
  --rc13-db rc13_artifacts/p0_baseline/air_quality.sqlite3 \
  --rc13-code rc13_artifacts/p0_baseline/app.py

python3 rc13_candidate/app.py --rc13-snapshot rc13_artifacts/manual_model_store \
  --rc13-db rc13_artifacts/p0_baseline/air_quality.sqlite3 \
  --rc13-code rc13_artifacts/p0_baseline/app.py
```

- 要凍結一組回測輸入，先建立快照，再從快照還原至研究目錄，讓既有離線 CLI 使用該資料庫。加上 `--rc13-report` 可隨包保全已有的報告原檔。若封存已登錄的驗收，`--rc13-model-id` 會核對驗收紀錄與封存的程式 SHA-256。每份快照包含整份 SQLite，因此也保留當下存在的 PM、風標與目錄、網格、氣象、環境、區域原始檔與標準化資料、收件紀錄、驗收和前瞻評分。快照時間以前已覆寫的資料只有在另有較早快照時才可復原。事後建立的快照只能證明擷取當時的內容。
- `--rc13-snapshot` 回傳 `snapshots` 下可獨立使用的快照目錄。快照內同 SHA-256 的資料庫、程式或報告，以同一檔案系統的唯讀硬連結去重。資料庫內容有變動時會保存一份新的完整資料庫。快照的唯讀權限是作業系統檔案權限，完整性仍須以 SHA-256 驗證。還原會複製為獨立檔案供工作使用。
- 輸出包含 `manifest.json` 與其 SHA-256、資料庫與程式的 SHA-256、結構與筆數、關鍵資料來源和模型識別欄位摘要，以及 SQLite 檢查結果。把 manifest SHA-256 另外保管，可用 `--rc13-expect-sha` 驗證。將已驗證的備份複製到另一顆磁碟，才能涵蓋本機磁碟故障。
- 操作預設保留 64 MiB 磁碟空間，預設作業時限 300 秒，可用 `--rc13-min-free-mib` 與 `--rc13-timeout` 調整。暫存與目的地在同一檔案系統，發布使用拒絕覆寫的原子重新命名。發生中斷時可用 stderr 的 `.rc13-partial-*` 路徑診斷。作業時限在備份回呼、SQLite 查詢和檔案區塊之間檢查。
- 備份會對來源建立一段唯讀 SQLite 交易。活躍的 WAL 資料庫仍由 SQLite 協調 `-wal` 與 `-shm`，備份期間可能延後 WAL 回收。正式資料庫的讀寫期間、磁碟空間及備份位置應納入長時間運作驗收。 [SQLite 線上備份文件](https://www.sqlite.org/backup.html) · [SQLite WAL 文件](https://sqlite.org/wal.html)

實機驗收環境為 macOS APFS。Linux 有支援排他發布的程式分支，仍需在目標檔案系統驗證。備份與還原採手動 CLI，執行伺服器時不會自動觸發。完整驗收矩陣、原始測試日誌與復原演練在 [RC13 驗收報告](../rc13_evidence/FINAL_REPORT.md)。
