#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
投稿批次匯入 voices（前處理 + 安全寫入）
=====================================================
搭配 discord_fetch.py 下載的批次資料夾使用：

  <批次>/manifest.json        discord_fetch 產生的來源清單
  <批次>/raw/<頻道>/...        下載的原始音檔
  <批次>/converted/<頻道>/...  本腳本轉檔後的 mp3（loudnorm，見 轉檔v3.py）
  <批次>/review.json          審核清單（update_gui.py 編輯；也可手動改）

指令：
  python voices_ingest.py prepare <批次>            # 轉檔 + 由檔名產生建議 title/tags/檔名/id
  python voices_ingest.py apply   <批次>            # dry-run：只出報告
  python voices_ingest.py apply   <批次> --execute  # 備份後寫入 voices/ 與 config/voices.json

安全原則：
  - 只「新增」檔案，以獨佔模式建立，目標已存在即中止，絕不覆蓋既有音效；
    唯有明確標為 replace 的項目會先備份舊音檔再取代（metadata 與 id 不變）。
  - voices.json 只在尾端附加，既有條目逐筆比對必須完全不變。
  - 寫入後重讀磁碟全量驗證；任何失敗自動還原到寫入前狀態。
  - 每次執行都建立帶時間戳的獨立備份（backup-ingest/<時間戳>/），不會互相覆蓋。
  - file / id 在每次 apply 時依 title/tags 重新計算，不信任 review.json 內存的值。
"""

import argparse
import csv
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import unicodedata
from datetime import datetime
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_ROOT = SCRIPT_DIR.parent

REVIEW_VERSION = 1
MIN_DURATION = 0.3   # 秒；過短可能是誤傳
MAX_DURATION = 30.0  # 秒；過長可能整段直播片段

# 實況主縮寫（沿用舊 JSON生成v3.py 的對照；只保留 tags.json 內存在的實況主）
ABBR_TO_TAG = {
    "貓": "貓下去",
    "狗": "Matsuko",
    "萬": "阿萬",
    "瓦": "瓦哈",
    "豹": "豹子頭",
    "雞": "花雕雞",
    "鼠": "鼠ki雅",
    "鈴鼠": "馬鈴鼠",
    "謝": "帝王謝",
}

# 投稿者常用的分類標籤別名（[日] [日文] → 日語…）；只在目標存在於 tags.json 時生效
TAG_ALIASES = {
    "日": "日語", "日文": "日語",
    "英": "英語", "英文": "英語",
    "法": "法語", "法文": "法語",
    "台": "台語", "臺": "台語", "臺語": "台語",
}

# 檔名前綴中視為「實況主分隔」的字元（空白不算：標題內常有空白，如「花雕雞_阿萬 下去~」）
PREFIX_SEP_RE = re.compile(r"[_\-‐‑‒–—―－]")
# 尾端分類標籤：[笑][迷因] 或 [笑,迷因]，含全形括弧
TRAILING_TAG_RE = re.compile(r"[\[［〔]([^\]］〕\[［〔]*)[\]］〕]\s*$")
TAG_SPLIT_RE = re.compile(r"[,，、;；_]")  # 方括弧內的底線也視為標籤分隔：[叫_怪聲]


def _load(filename, alias):
    spec = importlib.util.spec_from_file_location(alias, SCRIPT_DIR / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


naming = _load("fix_voices_naming.py", "fix_voices_naming")  # canonical_name / nkey / valid_ids_for
ufid64 = naming.ufid64
UA = naming.UA
MAX_K = naming.MAX_K


# --------------------------------------------------------------------------- #
#  小工具
# --------------------------------------------------------------------------- #
def now_stamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def write_json_atomic(path: Path, data, indent=2, crlf=False):
    """先寫暫存檔再 os.replace，避免寫到一半留下壞檔。"""
    text = json.dumps(data, ensure_ascii=False, indent=indent) + "\n"
    if crlf:
        text = text.replace("\r\n", "\n").replace("\n", "\r\n")
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(text.encode("utf-8"))
    os.replace(tmp, path)


def ffprobe_duration(path: Path):
    try:
        p = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", str(path)],
            capture_output=True, text=True, encoding="utf-8", errors="replace")
        return float(p.stdout.strip()) if p.returncode == 0 and p.stdout.strip() else None
    except (OSError, ValueError):
        return None


# --------------------------------------------------------------------------- #
#  網站資料（voices.json / tags.json / voices/）
# --------------------------------------------------------------------------- #
class Library:
    def __init__(self, root: Path = DEFAULT_ROOT):
        self.root = Path(root)
        self.voices_dir = self.root / "voices"
        self.voices_json = self.root / "config" / "voices.json"
        self.tags_json = self.root / "config" / "tags.json"
        self.votes_json = self.root / "config" / "vote-results.json"
        self.reload()

    def reload(self):
        self.voices = json.loads(self.voices_json.read_text(encoding="utf-8"))
        self.tags_def = json.loads(self.tags_json.read_text(encoding="utf-8"))
        self.streamers = [t["key"] for t in self.tags_def if t.get("role") == "streamer"]
        self.categories = [t["key"] for t in self.tags_def if t.get("role") != "streamer"]
        # 網站允許 tags.json 以外的自由標籤（如「阿邁」），已在 voices.json 用過的都算已知
        self.used_tags = {t for e in self.voices for t in e["tags"]}
        self.known_tags = set(self.streamers) | set(self.categories) | self.used_tags
        # 名稱 / 縮寫 → key（tags.json 優先，例如 sus → SUS）
        self.alias = {}
        for t in sorted(self.used_tags):
            self.alias.setdefault(nfc(t).casefold(), t)
        for t in self.tags_def:
            self.alias[nfc(t["key"]).casefold()] = t["key"]
            if t.get("name"):
                self.alias[nfc(t["name"]).casefold()] = t["key"]
        tag_keys = {t["key"] for t in self.tags_def}
        for ab, key in TAG_ALIASES.items():
            if key in tag_keys:
                self.alias[nfc(ab).casefold()] = key
        self.streamer_alias = {k: v for k, v in self.alias.items() if v in self.streamers}
        for ab, key in ABBR_TO_TAG.items():
            if key in self.streamers:
                self.streamer_alias.setdefault(ab.casefold(), key)
        self.by_nkey = {naming.nkey(e["file"]): i for i, e in enumerate(self.voices)}
        # 現行 id ＋ 改名前用過的 id（id_prev，網頁靠它轉址舊最愛／舊連結）都不可再分配
        self.ids = {e["id"] for e in self.voices} | {x for e in self.voices for x in e.get("id_prev", [])}

    def canonical(self, tags, title, ext=".mp3") -> str:
        return naming.canonical_name(tags, title, ext, set(self.streamers))

    def disk_files(self):
        return sorted(p.name for p in self.voices_dir.iterdir()
                      if p.is_file() and not p.name.startswith(".")
                      and p.name.lower() != "desktop.ini")


def nfc(s: str) -> str:
    return unicodedata.normalize("NFC", s)


def verify_library(lib: Library) -> list:
    """全量檢查網站資料，回傳錯誤字串清單（空 = 通過）。"""
    lib.reload()
    errors = []
    files = [e["file"] for e in lib.voices]
    ids = [e["id"] for e in lib.voices]
    seen = {}
    for f in files:
        k = naming.nkey(f)
        if k in seen:
            errors.append(f"voices.json 檔名重複：{f!r}")
        seen[k] = f
    if len(set(ids)) != len(ids):
        dup = sorted({i for i in ids if ids.count(i) > 1})
        errors.append(f"voices.json id 重複：{dup}")
    disk = set(lib.disk_files())
    for f in sorted(set(files) - disk):
        errors.append(f"JSON 有但 voices/ 沒有：{f!r}")
    for f in sorted(disk - set(files)):
        errors.append(f"voices/ 有但 JSON 沒有：{f!r}")
    for e in lib.voices:
        want = lib.canonical(e["tags"], e["title"], os.path.splitext(e["file"])[1])
        if want != e["file"]:
            errors.append(f"檔名不符規範：{e['file']!r} 應為 {want!r}")
        if e["id"] not in naming.valid_ids_for(e["file"]):
            errors.append(f"id 無法由檔名重算：{e['file']!r}")
    prevs = [x for e in lib.voices for x in e.get("id_prev", [])]
    if len(set(prevs)) != len(prevs):
        errors.append("id_prev 有重複")
    if set(prevs) & set(ids):
        errors.append(f"id_prev 與現行 id 重疊：{sorted(set(prevs) & set(ids))[:5]}")
    return errors


# --------------------------------------------------------------------------- #
#  由投稿檔名產生建議值
# --------------------------------------------------------------------------- #
def split_streamer_head(head: str, lib: Library):
    """
    「萬」「阿萬」→ [阿萬]；連寫的縮寫「狗豹」→ [Matsuko, 豹子頭]（長的縮寫優先，如「鈴鼠」先於「鼠」）。
    整段都必須能拆成已知實況主，否則回傳 None。
    """
    h = head.strip().casefold()
    if not h:
        return None
    if h in lib.streamer_alias:
        return [lib.streamer_alias[h]]
    aliases = sorted(lib.streamer_alias, key=len, reverse=True)
    out = []
    while h:
        a = next((a for a in aliases if h.startswith(a)), None)
        if a is None:
            return None
        out.append(lib.streamer_alias[a])
        h = h[len(a):]
    return out


def suggest_from_filename(original_name: str, channel_streamer, lib: Library) -> dict:
    """
    回傳 {"title", "tags", "notes"}。原則：
      - 前綴以 _ 或各式連字號分隔，只要是「已知實況主（名稱／縮寫）」就吃掉當 tag；
        遇到第一個不認得的片段就停，剩下的全是標題（Discord 會把空白轉成底線，
        舊流程把底線當分隔會把標題切碎成假 tag）。
      - 尾端 [..] 的標籤保留；網站從未用過的新標籤會列入 notes 提醒審核。
      - 頻道對應的實況主一定會在 tags 內；檔名裡的實況主與頻道不符時列入 notes。
    """
    notes = []
    stem = nfc(os.path.splitext(original_name)[0]).strip()

    # 1) 尾端分類標籤（可連續多個）
    bracket_tags = []
    while True:
        m = TRAILING_TAG_RE.search(stem)
        if not m:
            break
        tokens = [t.strip() for t in TAG_SPLIT_RE.split(m.group(1)) if t.strip()]
        bracket_tags = tokens + bracket_tags
        stem = stem[:m.start()].rstrip()

    # 2) 前綴實況主
    name_streamers = []
    rest = stem
    while True:
        m = PREFIX_SEP_RE.search(rest)
        if not m:
            break
        head = rest[:m.start()].strip()
        keys = split_streamer_head(head, lib)
        if not keys:
            break
        for key in keys:
            if key not in name_streamers:
                name_streamers.append(key)
        rest = rest[m.end():]
    title = rest.replace("_", " ").strip()

    # 3) 組 tags
    tags = []
    if channel_streamer:
        if name_streamers and channel_streamer not in name_streamers:
            notes.append(f"檔名實況主 {'/'.join(name_streamers)} 與頻道（{channel_streamer}）不符")
            tags.append(channel_streamer)
        elif not name_streamers:
            tags.append(channel_streamer)
    for s in name_streamers:
        if s not in tags:
            tags.append(s)
    for t in bracket_tags:
        key = lib.alias.get(nfc(t).casefold(), t)
        if key not in tags:
            tags.append(key)
    if not any(t in lib.streamers for t in tags):
        notes.append("沒有實況主 tag")
    if not title:
        notes.append("檔名解析不出標題")
    return {"title": title, "tags": tags, "notes": notes}


# --------------------------------------------------------------------------- #
#  review.json：重新計算 file / id / 旗標
# --------------------------------------------------------------------------- #
BLOCKING = ("衝突", "未轉檔", "標題空白", "取代目標", "id 解碰失敗", "無 tag")


def is_active(it) -> bool:
    return it.get("status") != "reject" and not it.get("applied")


def recompute(review: dict, lib: Library, batch_dir: Path) -> None:
    """依目前的 title/tags/status 重新計算每筆的 file、id 與動態旗標（就地修改）。"""
    taken_ids = set(lib.ids)
    batch_names = {}
    for it in review["items"]:
        if it.get("applied"):
            continue
        flags = []
        it["title"] = (it.get("title") or "").strip()
        it["tags"] = [t for t in (it.get("tags") or []) if t]
        if it.get("status") == "reject":
            it["file"], it["id"], it["flags"] = "", "", []
            continue

        audio = batch_dir / it["audio"] if it.get("audio") else None
        if not audio or not audio.is_file():
            flags.append("未轉檔：找不到轉檔後的音檔")
        if not it["title"]:
            flags.append("標題空白")
        if not it["tags"]:
            flags.append("無 tag")
        unknown = [t for t in it["tags"] if t not in lib.known_tags]
        if unknown:
            flags.append(f"新標籤：{', '.join(unknown)}（網站從未使用過，請確認不是錯字或惡意內容）")
        if len(set(it["tags"])) != len(it["tags"]):
            it["tags"] = list(dict.fromkeys(it["tags"]))

        f = lib.canonical(it["tags"], it["title"], ".mp3") if it["title"] else ""
        k = naming.nkey(f)
        it["file"] = f

        if it.get("action") == "replace":
            idx = lib.by_nkey.get(k)
            if idx is None:
                flags.append("取代目標不存在：目前的 title/tags 對不到既有音效")
                it["id"] = ""
            else:
                ex = lib.voices[idx]
                it["file"], it["id"] = ex["file"], ex["id"]
        else:
            it["action"] = "add"
            if f and k in lib.by_nkey:
                flags.append(f"衝突：與既有音效同名 {lib.voices[lib.by_nkey[k]]['file']!r}")
            it["id"] = ""
            if f:
                for kk in range(MAX_K):
                    cand = ufid64.ufid(f, **UA, k=kk)
                    if cand not in taken_ids:
                        it["id"] = cand
                        taken_ids.add(cand)
                        break
                else:
                    flags.append("id 解碰失敗")
        if f:
            if k in batch_names:
                flags.append(f"衝突：與本批 {batch_names[k]} 同名")
            else:
                batch_names[k] = it["key"]
        it["flags"] = flags


def blocking_flags(it) -> list:
    return [f for f in it.get("flags", []) if f.startswith(BLOCKING)]


def load_review(batch_dir: Path) -> dict:
    return json.loads((batch_dir / "review.json").read_text(encoding="utf-8"))


def save_review(batch_dir: Path, review: dict) -> None:
    write_json_atomic(batch_dir / "review.json", review)


def suggest_rename_title(it, lib: Library, review: dict) -> str:
    """為同名衝突建議新標題：依現行規範加上 (2)、(3)…"""
    others = {naming.nkey(x["file"]) for x in review["items"]
              if x is not it and is_active(x) and x.get("file")}
    base = re.sub(r"\s*\(\d+\)$", "", it["title"])
    n = 2
    while True:
        t = f"{base} ({n})"
        k = naming.nkey(lib.canonical(it["tags"], t))
        if k not in lib.by_nkey and k not in others:
            return t
        n += 1


# --------------------------------------------------------------------------- #
#  prepare
# --------------------------------------------------------------------------- #
def converted_rel(raw_rel: str) -> str:
    p = Path(raw_rel)
    parts = p.parts
    assert parts[0] == "raw", raw_rel
    return Path("converted", *parts[1:-1], p.stem + ".mp3").as_posix()


def run_convert(batch_dir: Path, log=print) -> int:
    raw = batch_dir / "raw"
    if not raw.is_dir():
        log("（沒有 raw/ 資料夾，略過轉檔）")
        return 0
    cmd = [sys.executable, str(SCRIPT_DIR / "轉檔v3.py"),
           "-i", str(raw), "-o", str(batch_dir / "converted"), "--recursive"]
    env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="UTF-8")
    log("執行轉檔：" + " ".join(cmd))
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env,
                            text=True, encoding="utf-8", errors="replace", bufsize=1)
    for line in proc.stdout:
        log(line.rstrip("\n"))
    proc.wait()
    return proc.returncode


def prepare(batch_dir: Path, lib: Library = None, log=print, convert=True) -> dict:
    batch_dir = Path(batch_dir)
    lib = lib or Library()
    manifest = json.loads((batch_dir / "manifest.json").read_text(encoding="utf-8"))

    if convert:
        rc = run_convert(batch_dir, log)
        if rc != 0:
            log(f"[警告] 轉檔有失敗項目（結束碼 {rc}），這些項目會標記為「未轉檔」。")

    review_path = batch_dir / "review.json"
    review = load_review(batch_dir) if review_path.exists() else {
        "version": REVIEW_VERSION, "batch": batch_dir.name,
        "created": datetime.now().isoformat(timespec="seconds"), "items": []}
    have = {it["key"]: it for it in review["items"]}

    added = 0
    for m in manifest["items"]:
        key = m["key"]
        if key in have:
            it = have[key]
        else:
            if m.get("valid"):
                sug = suggest_from_filename(m["original_filename"], m.get("streamer"), lib)
            else:
                sug = {"title": "", "tags": [], "notes": []}
            it = {"key": key, "source": m, "audio": None, "duration": None,
                  "title": sug["title"], "tags": sug["tags"], "notes": sug["notes"],
                  "status": "pending" if m.get("valid") else "reject",
                  "action": "add", "file": "", "id": "", "flags": []}
            if not m.get("valid"):
                it["notes"].append(f"下載的檔案無法解碼為音訊：{m.get('invalid_reason', '')}")
            review["items"].append(it)
            have[key] = it
            added += 1
        if m.get("valid") and m.get("path"):
            rel = converted_rel(m["path"])
            if (batch_dir / rel).is_file():
                it["audio"] = rel
                if it.get("duration") is None:
                    it["duration"] = ffprobe_duration(batch_dir / rel)

    # 靜態備註：長度、本批重複音訊
    by_sha = {}
    for it in review["items"]:
        sha = it["source"].get("sha256")
        if sha and it["source"].get("valid"):
            by_sha.setdefault(sha, []).append(it["key"])
    for it in review["items"]:
        notes = [n for n in it.get("notes", []) if not n.startswith(("長度", "與本批"))]
        d = it.get("duration")
        if d is not None and d < MIN_DURATION:
            notes.append(f"長度過短（{d:.2f} 秒）")
        if d is not None and d > MAX_DURATION:
            notes.append(f"長度過長（{d:.1f} 秒）")
        dups = [k for k in by_sha.get(it["source"].get("sha256"), []) if k != it["key"]]
        if dups:
            notes.append(f"與本批 {', '.join(dups)} 音檔完全相同")
        it["notes"] = notes

    recompute(review, lib, batch_dir)
    save_review(batch_dir, review)
    n_items = len(review["items"])
    n_conv = sum(1 for it in review["items"] if it.get("audio"))
    log(f"[前處理] 共 {n_items} 筆（本次新增 {added} 筆），已轉檔 {n_conv} 筆。")
    return review


# --------------------------------------------------------------------------- #
#  apply
# --------------------------------------------------------------------------- #
class ApplyError(Exception):
    pass


def plan_apply(batch_dir: Path, lib: Library):
    review = load_review(batch_dir)
    recompute(review, lib, batch_dir)
    approved = [it for it in review["items"] if it.get("status") == "approve" and not it.get("applied")]
    pending = [it for it in review["items"] if it.get("status") == "pending" and not it.get("applied")]
    rejected = [it for it in review["items"] if it.get("status") == "reject"]
    applied = [it for it in review["items"] if it.get("applied")]
    problems = []
    for it in approved:
        for f in blocking_flags(it):
            problems.append(f"{it['key']}（{it.get('file') or it['title']}）：{f}")
    disk = {naming.nkey(n) for n in lib.disk_files()}
    for it in approved:
        if it.get("action") == "add" and it.get("file") and naming.nkey(it["file"]) in disk:
            problems.append(f"{it['key']}：voices/ 已存在同名實體檔 {it['file']!r}")
    return review, approved, pending, rejected, applied, problems


def apply_report(lib, approved, pending, rejected, applied, problems, execute) -> str:
    L = [f"時間：{datetime.now().isoformat(timespec='seconds')}　模式：{'執行' if execute else 'dry-run'}",
         f"voices.json 現有 {len(lib.voices)} 筆",
         f"本次寫入 {len(approved)} 筆（新增 {sum(1 for i in approved if i['action'] == 'add')}、"
         f"取代音檔 {sum(1 for i in approved if i['action'] == 'replace')}）；"
         f"待審未處理 {len(pending)}、退件 {len(rejected)}、先前已寫入 {len(applied)}", ""]
    if problems:
        L.append("=== 無法寫入（請先在審核介面處理） ===")
        L += ["  " + p for p in problems] + [""]
    for it in approved:
        src = it["source"]
        tag = "取代" if it["action"] == "replace" else "新增"
        L.append(f"[{tag}] {it['file']}  id={it['id']}")
        L.append(f"       來源：{src.get('channel')} / {src.get('author')} / {src.get('original_filename')}")
    return "\n".join(L)


def apply(batch_dir: Path, execute=False, lib: Library = None, log=print) -> int:
    batch_dir = Path(batch_dir)
    lib = lib or Library()
    review, approved, pending, rejected, applied, problems = plan_apply(batch_dir, lib)
    text = apply_report(lib, approved, pending, rejected, applied, problems, execute)
    (batch_dir / f"apply-report-{'execute' if execute else 'dryrun'}.txt").write_text(text, encoding="utf-8")
    log(text)
    if problems:
        log("\n[中止] 有無法寫入的項目，未變更任何檔案。")
        return 1
    if not approved:
        log("\n沒有標記為「收錄」的項目，未變更任何檔案。")
        return 0
    if not execute:
        log("\ndry-run 完成，未變更任何檔案。")
        return 0
    _execute(batch_dir, review, approved, lib, log)
    return 0


def _execute(batch_dir: Path, review: dict, approved: list, lib: Library, log):
    errors_before = set(verify_library(lib))
    old_voices = json.loads(json.dumps(lib.voices))
    old_json_bytes = lib.voices_json.read_bytes()

    backup = lib.root / "backup-ingest" / now_stamp()
    (backup / "voices").mkdir(parents=True, exist_ok=False)
    for f in (lib.voices_json, lib.tags_json, lib.votes_json):
        shutil.copy2(f, backup / f.name)
    log(f"[備份] {backup}")

    created, replaced = [], []
    try:
        new_entries = []
        for it in approved:
            src = batch_dir / it["audio"]
            dst = lib.voices_dir / it["file"]
            if it["action"] == "replace":
                shutil.copy2(dst, backup / "voices" / dst.name)
                tmp = dst.with_name(dst.name + ".ingest-tmp")
                shutil.copyfile(src, tmp)
                os.replace(tmp, dst)
                replaced.append(dst)
                log(f"[取代] {dst.name}（舊檔已備份）")
            else:
                with open(src, "rb") as fi, open(dst, "xb") as fo:  # 已存在即 FileExistsError
                    created.append(dst)
                    shutil.copyfileobj(fi, fo)
                new_entries.append({"file": it["file"], "title": it["title"],
                                    "tags": list(it["tags"]), "id": it["id"]})
                log(f"[新增] {dst.name}")

        merged = old_voices + new_entries
        write_json_atomic(lib.voices_json, merged, indent=4, crlf=True)
        log(f"[寫出] voices.json：{len(old_voices)} → {len(merged)} 筆")

        # ---- 驗證 ----
        lib.reload()
        if lib.voices[:len(old_voices)] != old_voices:
            raise ApplyError("驗證失敗：既有條目被改動")
        if lib.voices[len(old_voices):] != new_entries:
            raise ApplyError("驗證失敗：新增條目與預期不符")
        for it in approved:
            if sha256_file(lib.voices_dir / it["file"]) != sha256_file(batch_dir / it["audio"]):
                raise ApplyError(f"驗證失敗：{it['file']} 內容與來源不一致")
        new_errors = [e for e in verify_library(lib) if e not in errors_before]
        if new_errors:
            raise ApplyError("驗證失敗：\n  " + "\n  ".join(new_errors[:20]))
    except BaseException as e:
        log(f"[錯誤] {e}\n[還原] 正在回復到寫入前狀態…")
        for p in created:
            try:
                p.unlink()
            except OSError:
                pass
        for p in replaced:
            shutil.copy2(backup / "voices" / p.name, p)
        lib.voices_json.write_bytes(old_json_bytes)
        lib.reload()
        log("[還原] 完成，voices/ 與 voices.json 已回到寫入前狀態。備份保留於 " + str(backup))
        raise

    stamp = datetime.now().isoformat(timespec="seconds")
    for it in approved:
        it["applied"] = stamp
    save_review(batch_dir, review)

    rows = [[it["action"], it["file"], it["id"], it["title"], ",".join(it["tags"]),
             it["source"].get("jump_url", ""), it["source"].get("author", ""),
             it["source"].get("original_filename", "")] for it in approved]
    header = ["action", "file", "id", "title", "tags", "jump_url", "author", "original_filename"]
    for path in (backup / "ingest-log.csv", batch_dir / "ingest-log.csv"):
        new = not path.exists()
        with open(path, "a", encoding="utf-8-sig" if new else "utf-8", newline="") as f:
            w = csv.writer(f)
            if new:
                w.writerow(header)
            w.writerows(rows)
    log(f"[驗證] 通過：既有 {len(old_voices)} 筆完全未變，新增 {len(new_entries)} 筆，"
        f"取代音檔 {len(replaced)} 筆。")
    log("[完成] 請接著執行 build.bat 產生分享頁並壓縮網頁。")


# --------------------------------------------------------------------------- #
def main():
    ap = argparse.ArgumentParser(description="投稿批次匯入 voices")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p1 = sub.add_parser("prepare", help="轉檔並產生 review.json")
    p1.add_argument("batch")
    p1.add_argument("--no-convert", action="store_true", help="略過轉檔（只重算建議）")
    p2 = sub.add_parser("apply", help="把審核通過的項目寫入 voices（預設 dry-run）")
    p2.add_argument("batch")
    p2.add_argument("--execute", action="store_true")
    p3 = sub.add_parser("verify", help="全量檢查 voices/ 與 voices.json")
    args = ap.parse_args()

    if args.cmd == "prepare":
        prepare(Path(args.batch), convert=not args.no_convert)
        return 0
    if args.cmd == "apply":
        try:
            return apply(Path(args.batch), execute=args.execute)
        except Exception:
            return 1
    if args.cmd == "verify":
        errs = verify_library(Library())
        for e in errs:
            print("[問題] " + e)
        print("通過" if not errs else f"共 {len(errs)} 項問題")
        return 1 if errs else 0


if __name__ == "__main__":
    sys.exit(main())
