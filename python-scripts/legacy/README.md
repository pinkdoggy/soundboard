# ⚠ 已停用的舊腳本（請勿使用）

這裡的腳本是 2026-07 `sounds/` → `voices/` 改版**之前**的匯入流程，已全部被
`discord_fetch.py` + `update_gui.py` + `voices_ingest.py` 取代。保留只為了查閱歷史。

它們仍讀寫已不存在的 `config/sounds.json` 與 `sounds/`，產生 `萬-標題[tag]` 舊檔名格式，
與網站現行的 `voices/` + `config/voices.json`（`阿萬_標題[tag].mp3`、含 `id_old`）完全不相容。

稽核發現、曾造成音效被覆蓋或遺失的問題：

| 腳本 | 問題 |
|---|---|
| 檔名清理.py | 把 `_` 改成 `-`；Discord 會把附件檔名的空白轉成底線，標題因此被切成假的實況主 tag。且直接改原始檔名，無法復原。 |
| JSON生成v3.py | 每次重掃整個輸出資料夾，舊批次會混進來；標題中的 `-` 會被切成 tag；`-o x -i y` 的參數順序會把輸出檔當成輸入而產生空陣列。 |
| 流程2_生成uuid.py | `sounds.json` → `sounds-old.json` 每次覆蓋上一份備份，連跑兩次就沒有原始備份。 |
| 流程1_clean_convert_json.py | 輸出資料夾跨批次沿用（`workflow.ini`），同名新投稿會被略過而沿用舊音檔。 |
| 檢查音效一致性.py | 路徑指向已不存在的 `sounds/`。改用 `python voices_ingest.py verify`。 |

另外舊文件建議的 `ufid64.py --namespace "soundboard"` / `--force` 會讓所有 id 重算，
導致訪客的最愛與分享連結全部失效；實際資料從未使用 namespace。

`轉檔v3.py` 已修正（暫存檔改名、同主檔名偵測、失敗退出碼、支援 .ogg/.opus/.webm/.aac）並保留在上一層使用。
