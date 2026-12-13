# Python 腳本與資料管理指南

本文件說明 `python-scripts/` 與 `config/` 的內容，以及新增社群投稿音效的流程。

## 目錄

- [每批投稿的標準流程](#每批投稿的標準流程)
- [資料格式](#資料格式)
- [腳本說明](#腳本說明)
- [安全設計與注意事項](#安全設計與注意事項)
- [首次設定](#首次設定)
- [常見問題](#常見問題)

---

## 每批投稿的標準流程

```bash
python python-scripts/discord_fetch.py   # 1. 下載標記之後的投稿 → 檢查 → 打標記
python python-scripts/update_gui.py      # 2. 試聽審核 → 預覽寫入 → 確認寫入
build.bat                                # 3. 產生分享頁、壓縮 index.html
```

部署前用 `git diff config/voices.json` 確認只有尾端新增。

第一次使用（或懷疑設定有問題）時，先跑 `discord_fetch.py --dry-run`，再跑 `--no-mark`。

---

## 資料格式

### 目錄

```
config/voices.json      音效清單（網站讀取；網站預設把得獎音效排最前，其餘由陣列尾端往前顯示，即新到舊）
config/tags.json        標籤定義（實況主 role=streamer、分類 role=category）
config/vote-results.json 票選結果（以 id 對應）
voices/                 音檔（扁平，不分子資料夾）
s/<id>.html             每條音效的分享頁（gen_og.py 產生）
```

### voices.json

```json
{
    "file": "阿萬_靠腰喔[髒話].mp3",
    "title": "靠腰喔",
    "tags": ["阿萬", "髒話"],
    "id": "7XPHxw",
    "id_old": "xxxxxx",
    "id_prev": ["yyyyyy"]
}
```

- 檔案編碼 UTF-8、CRLF 換行、縮排 4。
- `id_old` 只存在於 2026-07 改版前就有的音效，網頁用來遷移舊的最愛與舊的分享連結。**永遠不要修改或刪除它。**
- `id_prev` 只存在於改過檔名（例如補標籤）的音效，是改名前用過的 id（清單，舊的在前）。網頁每次載入都會把最愛與多軌編輯器裡的這些 id 換成現行 id，`gen_og.py` 也會為它們保留轉址頁，舊分享連結因此繼續有效。由 `fix_voices_naming.py` 自動維護，這些 id 永不再分配給別的音效。**不要手動修改或刪除。**
- 網站允許 `tags.json` 以外的自由標籤（例如「阿邁」），會以預設樣式顯示。

### 檔名規範

```
<實況主tag>_<實況主tag>_<title>[<其他tag>][<其他tag>].<副檔名>
```

- 實況主 = `tags.json` 中 role=streamer 的 key。tag 的順序沿用該筆資料 `tags` 陣列的順序。
- title 的處理：底線換成空白，Windows 禁用字元換成全形（＼／：＊？＂＜＞｜），去除前後空白。
- 同名時在 title 後加 ` (2)`、` (3)`。
- 實作在 `fix_voices_naming.canonical_name`，所有腳本都共用這一份。

### id

```
ufid64.ufid(file, namespace=None, k, "nfkc", casefold=True, strip=True, nbytes=4)
```

- **不使用 namespace。** 碰撞時 k 從 0 開始遞增。
- id 由檔名決定性計算。檔名變更就必須重算 id，並同步 vote-results、把舊 id 記入 `id_prev`（`fix_voices_naming.py` 會處理）。
- ⚠ 不要執行 `ufid64.py --namespace ...` 或 `--force`。這會讓全部 id 改變，所有訪客的最愛與分享連結都會失效。

---

## 腳本說明

### discord_fetch.py：下載投稿

掃描分類底下的每個論壇頻道（每個頻道對應一位實況主）中的每個貼文，從「南的拉線標記：已下載」之後開始下載音檔附件。

| 參數 | 說明 |
|---|---|
| （無） | 下載、檢查並打標記 |
| `--dry-run` | 只列出每個貼文找到的標記與待下載數量，不下載、不標記 |
| `--no-mark` | 下載並檢查，但不打標記 |
| `--from-start` | 找不到標記的貼文從頭下載（預設略過） |

**標記規則**
- 標記是指第一行完全等於「南的拉線標記：已下載」的訊息，而且作者是 bot 本身或設定檔 `marker_user_ids` 中的帳號。其他人貼同樣的文字不算數。
- 你手打的標記：從標記本身的位置往後抓。
- bot 打的標記：第二行會附上「至 <訊息連結>」，下次從那則訊息之後開始抓。下載途中有人投稿也不會被標記蓋過而漏掉。
- 只有該貼文的所有附件都完整下載（位元組數與 Discord 回報的相符）才會打標記。有下載失敗的貼文不打標記，以非 0 結束，重跑即可。
- 下載完整但無法解碼為音訊的檔案（損毀、非音訊）會放進 `invalid/`，並列在報告裡。這種情況屬於投稿內容的問題，不會擋住標記。
- 已下載過的附件 ID 記錄在 `discord_state.json`。就算標記沒打成功，重跑也不會重複下載。

**產出（一次執行 = 一個批次）**
```
<staging>/<時間戳>/raw/<頻道名>/<訊息ID>_<序號>_<原檔名>   原始音檔（以訊息 ID 前綴，保證不撞名）
<staging>/<時間戳>/invalid/<頻道名>/...                     無法解碼的檔案
<staging>/<時間戳>/manifest.json                            來源：頻道、投稿者、訊息連結、原檔名、sha256…
<staging>/<時間戳>/report.txt
```

### update_gui.py：審核介面

1. 選擇批次（「最新批次」會自動找 staging 底下最新的批次），按「載入／前處理」。
   - 第一次會轉檔，並由檔名產生建議的 title、tags、檔名與 id。
   - 之後再開會直接載入 `review.json`，審核進度不會遺失。
2. 逐筆審核。
   - 空白鍵：試聽。
   - Enter：開啟 Discord 原訊息。
   - A / R / P：收錄 / 退件 / 待審。按完會自動跳到下一筆。
   - 雙擊 title 或 tags 可以修改，寫入檔名與 id 會即時重算，並即時檢查同名衝突。
3. 紅底（⛔）的列必須先處理，例如同名衝突、未轉檔、標題空白。「處理同名衝突…」可以新舊並列試聽，然後選擇：
   - 改名後收錄：自動建議 ` (2)`。
   - 退件。
   - 取代既有音檔：既有音效的 title、tags、id 都不變，只換掉音檔內容；舊音檔會備份。
4. 按「預覽寫入（dry-run）」，再按「確認寫入」。

檔名解析規則：
- 前綴以 `_` 或各式連字號分隔，只有「已知的實況主名稱或縮寫」（萬、貓、狗、豹、瓦、雞、鼠、鈴鼠、謝）會被當成 tag。遇到第一個不認得的片段就停，剩下的全部是標題。
  - Discord 會把檔名中的空白轉成底線，所以「萬_好啦_我錯了」會被解析成「阿萬」＋標題「好啦 我錯了」。
- 尾端的 `[..]` 是分類標籤（`[笑,迷因]`、`[笑_迷因]` 與 `[笑][迷因]` 都可以）。大小寫會對齊 `tags.json`，例如 `sus` 會變成 `SUS`。
- 語言標籤接受縮寫與別名：`[日] [日文]`→日語、`[英] [英文]`→英語、`[法] [法文]`→法語、`[台] [臺] [臺語]`→台語（`voices_ingest.TAG_ALIASES`）。網站從未用過的新標籤會提醒你確認。
- 頻道對應的實況主一定會出現在 tags 裡。檔名中的實況主和頻道不符時會提醒。

### voices_ingest.py：前處理與寫入（GUI 的核心，也可以直接用）

```bash
python voices_ingest.py prepare <批次>             # 轉檔 + 產生 review.json
python voices_ingest.py prepare <批次> --no-convert # 只重算建議
python voices_ingest.py apply   <批次>             # dry-run 報告
python voices_ingest.py apply   <批次> --execute   # 實際寫入
python voices_ingest.py verify                      # 全量檢查 voices/ 與 voices.json
```

`apply --execute` 的步驟：
1. 在 `backup-ingest/<時間戳>/` 備份 `voices.json`、`tags.json`、`vote-results.json`（若有取代，連同舊音檔）。每次執行都是獨立的資料夾，不會互相覆蓋。
2. 以獨佔模式建立新音檔。目標已存在就中止，**絕不覆蓋**。
3. `voices.json` 只在尾端附加。先寫暫存檔再改名，CRLF、縮排 4。
4. 驗證：
   - 既有條目逐筆比對，必須完全不變。
   - 新條目與預期一致。
   - 音檔內容與來源的 sha256 相同。
   - 全量檢查沒有新增問題：JSON 與磁碟對帳、檔名規範、id 可由檔名重算、沒有重複。
5. 任一步失敗就自動還原到寫入前的狀態。
6. 在 `review.json` 標記已寫入的項目（重跑不會重複新增），並寫出 `ingest-log.csv`（file、id、來源訊息、投稿者）。

### 轉檔v3.py：轉檔與響度標準化

- 支援 `.mp4 .mp3 .m4a .wav .flac .ogg .opus .webm .aac`。
- 一律轉成 MP3，使用 EBU R128 loudnorm（I=-14 LUFS、TP=-1.5 dBTP、LRA=11）。預設轉成單聲道、取樣率 32000 Hz。兩段式 loudnorm 失敗時改用單段式後備。
- 先寫到 `<輸出>.part`，成功後才改名為正式檔名。中斷不會留下殘缺的 mp3。
- 多個輸入會產生同一個輸出（例如 `a.m4a` 與 `a.mp4`）時直接中止。
- 有任何一檔失敗就以退出碼 1 結束。
- 通常由 `voices_ingest.py prepare` 呼叫，不需要手動執行。

```bash
python 轉檔v3.py -i <輸入> -o <輸出> [--recursive] [--stereo] [--force] [--dry-run] [--workers N]
```

### fix_voices_naming.py：檔名與 id 規範校正

如果手動改了 `voices.json` 的 title 或 tags，用它把檔名與 id 調回規範（同步 vote-results、舊 id 記入 `id_prev`）。預設 dry-run，加 `--execute` 才會執行。它是冪等的，可以重複執行。每次執行都在 `backup-voices-naming/<時間戳>/` 留一份獨立備份，失敗會自動還原檔名與 config。

### retag_voices.py：替既有音效補標籤

```bash
python retag_voices.py decisions.json            # dry-run
python retag_voices.py decisions.json --execute  # 實際執行，之後跑 build.bat
```

`decisions.json` 的格式是 `{"標籤": ["檔名", ...]}`。標籤必須已存在於 `tags.json`。實際的更名、id 重算、備份、驗證與還原都交給 `fix_voices_naming.py`。

### build.py / gen_og.py：建置

由 `build.bat` 呼叫：產生分享頁 `s/<id>.html` 與 OG 縮圖，再壓縮 `index-raw.html` → `index.html`。音效有增減後一定要重跑。

### legacy/：已停用

舊的 `sounds/` 時代流程（檔名清理、JSON生成v3、流程1/2、檢查音效一致性）。這些腳本與現行格式不相容，而且有會遺失音效的缺陷，詳見 `python-scripts/legacy/README.md`。

---

## 安全設計與注意事項

- 下載暫存區在 repo 外（預設 `C:\Users\h\Documents\sounds\inbox`）。每個批次自成一個資料夾，不會跨批次混用。
- 原始下載檔不會被改名或修改。轉檔輸出放在同一批次的 `converted/`。
- 只有 `voices_ingest.py apply --execute` 會寫入網站資料，GUI 只編輯批次內的 `review.json`。
- `discord_fetch.ini`（含 token）、`discord_state.json`、`backup-ingest/` 都已列入 `.gitignore`。

---

## 首次設定

1. 安裝依賴：`pip install -r requirements.txt`，並確認 `ffmpeg`、`ffprobe`、`ffplay` 都在 PATH 中。
2. 到 [Discord Developer Portal](https://discord.com/developers/applications) 建立應用程式，進入 Bot 頁面：
   - 按 Reset Token 取得 token。
   - **開啟 Message Content Intent。** 沒開的話讀不到訊息內容與附件。
3. 在 OAuth2 → URL Generator 勾選 `bot`，權限勾選：
   - View Channels
   - Read Message History
   - Send Messages in Threads
   
   用產生的網址把 bot 邀請進伺服器。
4. 複製 `python-scripts/discord_fetch.example.ini` 為 `discord_fetch.ini`，填入：
   - token
   - 你的使用者 ID（`marker_user_ids`）
   - 視需要填寫「頻道 → 實況主」對照
5. 試跑：
   - `python discord_fetch.py --dry-run`：核對每個貼文找到的標記與數量。
   - `python discord_fetch.py --no-mark`：核對下載結果。
   - 都沒問題後再正式執行。

---

## 常見問題

**Q：某個貼文顯示「找不到標記，略過」**
該貼文從來沒有被標記過，或標記是別人貼的。可以先在該貼文手動回覆一次標記，或用 `--from-start` 從頭下載。

**Q：寫入時出現「衝突：與既有音效同名」**
投稿的 title 和 tags 跟現有音效完全一樣。用「處理同名衝突…」試聽比較後，選擇改名、退件或取代。

**Q：想撤銷一次寫入**
`backup-ingest/<時間戳>/` 裡有寫入前的 `voices.json`，`ingest-log.csv` 列出了新增的檔名。把 `voices.json` 還原，刪掉列出的音檔，再跑 `python voices_ingest.py verify` 確認。

**Q：檢查整個資料庫是否一致**
`python python-scripts/voices_ingest.py verify`
