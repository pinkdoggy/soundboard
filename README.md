# 阿萬與動物朋友按鈕

此網站收錄臺灣 VTuber 厭世醫師阿萬與動物朋友們的精彩語音片段。


## 須知
這個網站係由粉絲粉肝們維護與製作，並非由官方運營。其內容皆是粉肝去脈絡化、斷章取義的剪輯，僅供娛樂。本站所有音效檔案，皆屬於原作者厭世醫師阿萬，使用時須遵守厭世醫師阿萬的二次創作條例進行。而本站的原始碼 index-raw.html 屬於粉肝創作，為 GNU GPLv3 授權的自由軟體。 

## 功能特色

- **搜尋與標籤**：快速找到想要的音效，有主播、類型等標籤
- **收藏與排序**：自訂收藏列表，拖曳編輯你的最愛音效排序
- **多軌混音編輯器**：可以把音效混音編排
- **記憶小遊戲**：不知道為什麼會有，覺得有趣就做了
- **本地化儲存**：使用 localStorage 儲存設定跟狀態

## 快速開始

### 本地運行

1. 克隆此專案：
```bash
git clone <repository-url>
cd soundboard
```

2. 使用任何 HTTP 伺服器運行（由於 CORS 限制，需要伺服器環境）：
```bash
# 使用 Python 3
python -3 -m http.server 8000

# 或使用 Node.js 的 http-server
npx http-server
```

3. 開啟瀏覽器訪問 `http://localhost:8000/`

## 專案結構

```
soundboard/
├── index.html                   # 主要網站檔案（部屬用）
├── index-raw.html               # 主要網站檔案（原始碼）
├── config/                      # 配置檔案
│   ├── voices.json              # 音效清單與元數據
│   ├── tags.json                # 標籤定義（主播、類型）
│   └── vote-results.json        # 票選結果資料
├── voices/                      # 音效檔案目錄
├── s/                           # 每條音效的分享頁（gen_og.py 產生）
├── avatars/                     # 主播頭像圖片
├── assets/                      # 其他靜態資源
├── scripts/                     # 外部腳本庫
│   └── Sortable.min.js          # 拖曳排序庫
├── python-scripts/              # 投稿匯入、轉檔與建置腳本（見 doc/scripts-guide.md）
│   ├── discord_fetch.py         # 從 Discord 論壇頻道下載投稿
│   ├── update_gui.py            # 投稿審核 GUI
│   ├── voices_ingest.py         # 前處理 + 安全寫入 voices
│   ├── 轉檔v3.py                # 音訊轉檔與響度標準化
│   ├── fix_voices_naming.py     # 檔名／id 規範校正
│   ├── gen_og.py / build.py     # 建置（由 build.bat 呼叫）
│   └── legacy/                  # 已停用的舊流程（勿用）
├── misc/                        # 雜項檔案
└── doc/                         # 技術文檔
```

## 音效資料管理

### 添加新音效（社群投稿）

```bash
pip install -r requirements.txt               # 另需 ffmpeg / ffprobe、Node.js
python python-scripts/discord_fetch.py        # 1. 下載標記之後的投稿、驗證、打標記
python python-scripts/update_gui.py           # 2. 試聽審核 → 預覽 → 確認寫入 voices
build.bat                                     # 3. 產生分享頁並壓縮網頁
```

檔名格式為 `<實況主>_<實況主>_<標題>[<其他標籤>].mp3`，由審核介面依 title/tags 自動產生，
id 由檔名決定性計算（無 namespace、4 bytes）。詳見 [doc/scripts-guide.md](doc/scripts-guide.md)。

## 架構說明

詳細程式架構說明請參閱 [doc/architecture.md](doc/architecture.md)

