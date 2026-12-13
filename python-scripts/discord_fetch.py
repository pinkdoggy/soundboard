#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Discord 投稿下載（本機一次性指令）
=====================================================
掃描設定的目標（一個論壇頻道，或一個分類底下的所有論壇／文字頻道）中的每個貼文，
從「南的拉線標記：已下載」之後開始下載音檔附件，檢查無誤後在該貼文回覆標記。
論壇內每個貼文（通常一位實況主一個固定貼文）是一個「子頻道」：下載目錄與實況主對應都以貼文標題為準。

  python discord_fetch.py --check     # 診斷（完全唯讀）：bot 身分、intent、權限、每個貼文的標記與樣本
  python discord_fetch.py --check --only 阿萬   # 只看名稱或 ID 符合的頻道／貼文
  python discord_fetch.py --dry-run   # 只列出每個貼文的標記位置與待下載數量
  （預設只略過「已鎖定」的論壇貼文，並在最後列出它們與待下載數量供確認；要納入請加
    --include-locked。「已關閉」照常處理：Discord 會把一段時間沒人回覆的貼文自動關閉，
    API 上與手動關閉無法區分；真的要略過關閉的貼文請加 --skip-closed）
  python discord_fetch.py --no-mark   # 下載＋檢查，但不打標記（首次試跑用）
  python discord_fetch.py             # 下載＋檢查＋打標記

下載結果（一次執行 = 一個批次）：
  <staging>/<時間戳>/raw/<貼文標題>/<訊息ID>_<序號>_<原檔名>   可解碼的音檔
  <staging>/<時間戳>/invalid/<貼文標題>/...                     下載完整但無法解碼為音訊
  <staging>/<時間戳>/manifest.json                              來源清單（投稿者、訊息連結…）
  <staging>/<時間戳>/report.txt
接著用 update_gui.py（或 voices_ingest.py prepare）審核匯入。

標記規則：
  - 標記 = 第一行完全等於 MARKER 的訊息，且作者是 bot 本身或 marker_user_ids 內的帳號
    （其他人貼同樣文字不算數）。
  - bot 打的標記第二行會附「至 <最後處理的訊息連結>」，下次以該訊息為起點，
    因此下載途中有人投稿也不會被標記蓋過而漏掉。手打的標記以標記本身位置為起點。
  - 只有該貼文的所有附件都「完整下載」（位元組數相符）才會打標記；
    下載失敗的貼文不打標記，下次重跑會再抓。
  - 已下載過的附件記錄在 discord_state.json，就算標記沒打成功，重跑也不會重複下載。

設定檔 discord_fetch.ini（勿提交到 git；範本見 discord_fetch.example.ini）。
token 也可用環境變數 DISCORD_BOT_TOKEN 提供。
"""

import argparse
import asyncio
import configparser
import hashlib
import json
import os
import re
import subprocess
import sys
import unicodedata
from datetime import datetime
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
ROOT = SCRIPT_DIR.parent
CONFIG_PATH = SCRIPT_DIR / "discord_fetch.ini"
STATE_PATH = SCRIPT_DIR / "discord_state.json"
TAGS_JSON = ROOT / "config" / "tags.json"

MARKER = "南的拉線標記：已下載"
CURSOR_RE = re.compile(r"至\s*\S*/(\d+)\s*$")
AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".mp4", ".ogg", ".opus", ".flac", ".webm", ".aac", ".mov"}
FORBIDDEN = set('\\/:*?"<>|')
MAX_RETRY = 3


# --------------------------------------------------------------------------- #
#  純邏輯（不依賴 discord，方便測試）
# --------------------------------------------------------------------------- #
def is_marker(msg, allowed_author_ids) -> bool:
    content = (msg.content or "").strip()
    first = content.splitlines()[0].strip() if content else ""
    return first == MARKER and msg.author.id in allowed_author_ids


def marker_cursor(msg):
    """bot 標記第二行「至 <連結>」內的訊息 ID；沒有則回傳 None。"""
    for line in (msg.content or "").splitlines()[1:]:
        m = CURSOR_RE.search(line)
        if m:
            return int(m.group(1))
    return None


def select_new_messages(history_newest_first, allowed_author_ids, bot_id, from_start=False):
    """
    由新到舊走訪訊息，找出「最後一個標記之後」的訊息（回傳由舊到新）。
    回傳 (messages, marker_msg)；找不到標記且未指定 from_start 時 messages 為 None。
    """
    collected = []
    marker = None
    cursor = None
    for m in history_newest_first:
        if marker is None:
            if is_marker(m, allowed_author_ids):
                marker = m
                cursor = marker_cursor(m)
                if cursor is None:
                    break
                continue
            collected.append(m)
        else:
            # bot 標記帶游標：標記之前、游標之後的訊息（下載途中投稿的）也要收
            if m.id <= cursor:
                break
            collected.append(m)
    if marker is None and not from_start:
        return None, None
    collected = [m for m in collected
                 if m.author.id != bot_id and not is_marker(m, allowed_author_ids)]
    collected.sort(key=lambda m: m.id)
    return collected, marker


def original_name(att) -> str:
    """
    投稿者上傳時的原始檔名。Discord API 的 filename 會把中文等非 ASCII 字元刪掉
    （例：「豹-優嘎搭.mp3」→「-.mp3」），原名保存在 title 欄位（不含副檔名）。
    """
    fn = att.filename or ""
    title = (getattr(att, "title", None) or "").strip()
    return title + os.path.splitext(fn)[1] if title else fn


def is_audio_attachment(att) -> bool:
    ext = os.path.splitext(att.filename or "")[1].lower()
    ctype = (att.content_type or "").lower()
    return ext in AUDIO_EXTS or ctype.startswith(("audio/", "video/"))


def safe_component(name: str, max_len=80) -> str:
    """把任意字串變成安全的單一路徑片段（不會產生 .. 或子目錄）。"""
    s = unicodedata.normalize("NFC", name or "")
    s = "".join("_" if (c in FORBIDDEN or ord(c) < 32) else c for c in s)
    s = s.strip().strip(".").strip()
    s = s[:max_len].strip().strip(".")
    return s or "_"


def attachment_filename(msg_id: int, idx: int, original: str) -> str:
    stem, ext = os.path.splitext(original or "")
    ext = ext.lower() if re.fullmatch(r"\.[a-z0-9]{1,5}", ext.lower() or "") else ""
    return f"{msg_id}_{idx}_{safe_component(stem, 60)}{ext}"


def match_streamer(channel_name: str, channel_id: int, mapping: dict, streamers: list):
    """頻道 → 實況主 tag：先看設定檔，再看頻道名是否唯一包含某實況主名。"""
    for k in (str(channel_id), channel_name):
        if k in mapping:
            return mapping[k] or None
    hits = [s for s in streamers if s.casefold() in channel_name.casefold()]
    return hits[0] if len(hits) == 1 else None


def closed_states(ch, unit) -> list:
    """論壇貼文的關閉／鎖定狀態（文字頻道本身沒有這些狀態）。"""
    if unit is ch:
        return []
    return [label for label, on in (("已關閉", getattr(unit, "archived", False)),
                                    ("已鎖定", getattr(unit, "locked", False))) if on]


def skip_reason(args, states: list):
    """
    依旗標決定是否略過；回傳略過原因或 None。
    「已關閉」預設不略過：Discord 會自動關閉一段時間沒人回覆的貼文（實測約 30 天），
    與手動關閉在 API 上是同一個 archived 旗標，略過會漏掉還在用的合集貼文。
    「已鎖定」只有管理員能做，視為刻意停用。
    """
    if "已鎖定" in states and not args.include_locked:
        return "已鎖定"
    if "已關閉" in states and getattr(args, "skip_closed", False):
        return "已關閉"
    return None


def count_pending(msgs, state) -> int:
    return sum(1 for m in msgs or [] for a in m.attachments
               if is_audio_attachment(a) and str(a.id) not in state["attachments"])


def format_skipped(skipped, guild_id) -> list:
    """skipped: [(貼文名, [狀態], 待下載數或 None)]"""
    if not skipped:
        return []
    out = ["", f"== 已略過的貼文（{len(skipped)} 個）=="]
    for name, states, pending, uid in skipped:
        p = "找不到標記" if pending is None else f"待下載 {pending} 個"
        mark = "  ← 有未處理投稿" if pending else ""
        out.append(f"  {'、'.join(states):8} {name}：{p}{mark}")
        out.append(f"           https://discord.com/channels/{guild_id}/{uid}")
    n = sum(p or 0 for _, _, p, _ in skipped)
    if n:
        out.append(f"  共 {n} 個音檔因此未下載。要納入鎖定的貼文請加 --include-locked"
                   f"（並拿掉 --skip-closed），可配合 --only <貼文名> 只納入特定貼文。")
    return out


def group_name(ch, unit) -> str:
    """下載子目錄／審核介面「頻道」欄：論壇貼文用貼文標題，文字頻道用頻道名。"""
    return unit.name if unit is not ch else ch.name


def unit_streamer(ch, unit, mapping: dict, streamers: list):
    """先以貼文（ID／標題）對應實況主，對不到再看所屬頻道。"""
    if unit is not ch:
        s = match_streamer(unit.name, unit.id, mapping, streamers)
        if s:
            return s
    return match_streamer(ch.name, ch.id, mapping, streamers)


def target_channels(all_channels, target_id: int):
    """target_id 可以是分類（取其底下頻道）或單一論壇／文字頻道。回傳 (目標, [頻道])。"""
    target = next((c for c in all_channels if c.id == target_id), None)
    if target is None:
        return None, []
    if type(target).__name__ == "CategoryChannel":
        kids = [c for c in all_channels if c.category_id == target.id]
        return target, sorted(kids, key=lambda c: c.position)
    return target, [target]


# --------------------------------------------------------------------------- #
#  檔案檢查
# --------------------------------------------------------------------------- #
def probe_audio(path: Path):
    """回傳 (valid, duration, reason, decode_warnings)。"""
    try:
        p = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type:format=duration",
             "-of", "json", str(path)],
            capture_output=True, text=True, encoding="utf-8", errors="replace")
    except OSError as e:
        raise RuntimeError(f"無法執行 ffprobe：{e}")
    if p.returncode != 0:
        return False, None, f"ffprobe 失敗：{p.stderr.strip()[:200]}", ""
    info = json.loads(p.stdout or "{}")
    if not any(s.get("codec_type") == "audio" for s in info.get("streams", [])):
        return False, None, "沒有音訊串流", ""
    try:
        dur = float(info.get("format", {}).get("duration") or 0)
    except ValueError:
        dur = 0
    if dur <= 0:
        return False, None, "長度為 0", ""
    d = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-i", str(path), "-vn", "-f", "null", "-"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    if d.returncode != 0:
        return False, dur, f"完整解碼失敗：{d.stderr.strip()[:200]}", ""
    return True, dur, "", d.stderr.strip()[:300]


def load_state():
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    return {"attachments": {}}


def save_json(path: Path, data):
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def load_config(require_users=True):
    if not CONFIG_PATH.exists():
        sys.exit(f"找不到設定檔 {CONFIG_PATH}\n請複製 discord_fetch.example.ini 為 discord_fetch.ini 並填入 token 等設定。")
    cp = configparser.ConfigParser(inline_comment_prefixes=(";", "#"))
    cp.optionxform = str  # 頻道名區分大小寫
    cp.read(CONFIG_PATH, encoding="utf-8")
    d = cp["discord"]
    token = os.environ.get("DISCORD_BOT_TOKEN") or d.get("token", "").strip()
    users = {int(x) for x in re.split(r"[,\s]+", d.get("marker_user_ids", "")) if x.strip()}
    if not token:
        sys.exit("設定檔缺少 token（或設定環境變數 DISCORD_BOT_TOKEN）。")
    if not users and require_users:
        sys.exit("設定檔缺少 marker_user_ids（你的 Discord 使用者 ID），否則無法辨識手打的標記。")
    return {
        "token": token,
        "guild_id": int(d["guild_id"]),
        "category_id": int(d["category_id"]),
        "marker_user_ids": users,
        "staging": Path(cp.get("paths", "staging", fallback=str(Path.home() / "Documents" / "sounds" / "inbox"))),
        "channels": dict(cp["channels"]) if cp.has_section("channels") else {},
    }


# --------------------------------------------------------------------------- #
#  Discord
# --------------------------------------------------------------------------- #
async def fetch_guild_channels(guild, target_id: int, log):
    """
    guild.fetch_channels() 只要遇到一個 discord.py 不認得的頻道類型（例如類型 20）就整批失敗；
    這時改讀原始資料，只略過不認得的那幾個。
    """
    import discord
    from discord.guild import _guild_channel_factory
    try:
        return await guild.fetch_channels()
    except discord.InvalidData:
        pass
    channels = []
    for d in await guild._state.http.get_all_guild_channels(guild.id):
        factory, _ = _guild_channel_factory(d["type"])
        if factory is None:
            inside = target_id in (int(d["id"]), int(d.get("parent_id") or 0))
            log(f"[略過] 不認得的頻道類型 {d['type']}：{d.get('name')}（ID {d['id']}）"
                + ("　← 在投稿目標內，裡面的投稿不會下載" if inside else "　（不在投稿目標內，不影響下載）"))
            continue
        channels.append(factory(guild=guild, state=guild._state, data=d))
    return channels


async def iter_units(client, cfg, log):
    """列出目標下的 (頻道, 貼文或頻道本身)。"""
    import discord
    guild = await client.fetch_guild(cfg["guild_id"])
    target, channels = target_channels(
        await fetch_guild_channels(guild, cfg["category_id"], log), cfg["category_id"])
    if target is None:
        raise RuntimeError(f"找不到目標 {cfg['category_id']}（分類或論壇頻道），或 bot 看不到它")
    active = await guild.active_threads()
    for ch in channels:
        if isinstance(ch, discord.ForumChannel):
            threads = {t.id: t for t in active if t.parent_id == ch.id}
            async for t in ch.archived_threads(limit=None):
                threads.setdefault(t.id, t)
            for t in sorted(threads.values(), key=lambda t: t.id):
                yield ch, t
        elif isinstance(ch, discord.TextChannel):
            yield ch, ch
        else:
            log(f"[略過] 不支援的頻道類型：#{ch.name}（{type(ch).__name__}）")


async def download_attachment(att, dest: Path):
    """下載並確認位元組數；以獨佔模式寫入，不覆蓋任何既有檔。"""
    last = None
    for attempt in range(1, MAX_RETRY + 1):
        try:
            data = await att.read()
            if len(data) != att.size:
                raise IOError(f"大小不符：預期 {att.size}，實得 {len(data)}")
            with open(dest, "xb") as f:
                f.write(data)
            return hashlib.sha256(data).hexdigest()
        except FileExistsError:
            raise
        except Exception as e:  # noqa: BLE001
            last = e
            await asyncio.sleep(2 * attempt)
    raise IOError(f"下載失敗（重試 {MAX_RETRY} 次）：{last}")


async def run(args, cfg, log):
    import discord
    streamers = [t["key"] for t in json.loads(TAGS_JSON.read_text(encoding="utf-8"))
                 if t.get("role") == "streamer"]
    state = load_state()
    batch = cfg["staging"] / datetime.now().strftime("%Y%m%d-%H%M%S")
    manifest = {"batch": batch.name, "created": datetime.now().isoformat(timespec="seconds"),
                "guild_id": cfg["guild_id"], "category_id": cfg["category_id"], "items": []}
    report, failed_units, to_mark, skipped = [], [], [], []
    totals = {"new": 0, "dup": 0, "invalid": 0, "nonaudio": 0}

    client = discord.Client(intents=discord.Intents.none())
    async with client:
        await client.login(cfg["token"])
        bot_id = client.user.id  # login() 會取得 bot 自身帳號
        allowed = set(cfg["marker_user_ids"]) | {bot_id}

        async for ch, unit in iter_units(client, cfg, log):
            if not unit_matches(args.only, ch, unit):
                continue
            streamer = unit_streamer(ch, unit, cfg["channels"], streamers)
            label = f"#{ch.name}" + (f" › {unit.name}" if unit is not ch else "")
            history = [m async for m in unit.history(limit=None)]
            msgs, marker = select_new_messages(history, allowed, bot_id, args.from_start)
            states = closed_states(ch, unit)
            if skip_reason(args, states):
                skipped.append((unit.name, states, None if msgs is None else count_pending(msgs, state), unit.id))
                continue
            if msgs is None:
                report.append(f"{label}：找不到標記，略過（加 --from-start 才會從頭抓）")
                log(report[-1])
                continue

            failed = False
            n_unit = 0
            n_prev = 0  # 標記後、但先前（如 --no-mark）已下載過的音檔
            processed_last = marker.id if marker else 0
            seen_ids = set()
            while True:
                for m in msgs:
                    seen_ids.add(m.id)
                    processed_last = max(processed_last, m.id)
                    for idx, att in enumerate(m.attachments):
                        if not is_audio_attachment(att):
                            totals["nonaudio"] += 1
                            continue
                        if str(att.id) in state["attachments"]:
                            totals["dup"] += 1
                            n_prev += 1
                            continue
                        n_unit += 1
                        if args.dry_run:
                            continue
                        item = await fetch_one(ch, unit, m, idx, att, streamer, batch, log)
                        if item is None:
                            failed = True
                            continue
                        manifest["items"].append(item)
                        state["attachments"][str(att.id)] = {"batch": batch.name, "sha256": item["sha256"]}
                        totals["new" if item["valid"] else "invalid"] += 1
                if args.dry_run or failed:
                    break
                # 處理期間是否有新投稿？有就一併處理，直到沒有為止
                newer = [x async for x in unit.history(after=discord.Object(id=processed_last),
                                                         oldest_first=True, limit=None)]
                msgs = [x for x in newer if x.id not in seen_ids and x.author.id != bot_id
                        and not is_marker(x, allowed)]
                if not msgs:
                    break

            where = f"標記 {marker.jump_url}" if marker else "從頭"
            report.append(f"{label}：自{where}起，{'待下載' if args.dry_run else '下載'} {n_unit} 個音檔"
                          + (f"（另有先前已下載 {n_prev} 個）" if n_prev else "")
                          + ("　[有失敗，不打標記]" if failed else "")
                          + (f"　實況主={streamer}" if streamer else "　[對不到實況主]"))
            log(report[-1])
            if failed:
                failed_units.append(label)
            elif (n_unit or n_prev) and not args.dry_run:
                # 先前 --no-mark 下載過的也要補打標記，否則標記永遠停在舊位置
                to_mark.append((unit, processed_last, label))
            # 每個貼文處理完就存一次，中途當掉也不會重複下載
            if not args.dry_run and manifest["items"]:
                batch.mkdir(parents=True, exist_ok=True)
                save_json(batch / "manifest.json", manifest)
                save_json(STATE_PATH, state)

        # ---- 打標記（全部下載都落地、manifest 與 state 都存好之後）----
        if not args.dry_run and not args.no_mark:
            for unit, last_id, label in to_mark:
                url = f"https://discord.com/channels/{cfg['guild_id']}/{unit.id}/{last_id}"
                try:
                    if getattr(unit, "archived", False) and not getattr(unit, "locked", False):
                        # 自動關閉的貼文：先重新開啟才能回覆（未鎖定時一般成員也能這麼做）
                        await unit.edit(archived=False)
                        log(f"[重新開啟] {label}（已關閉的貼文，打標記前先開啟）")
                    await unit.send(f"{MARKER}\n-# 至 {url}",
                                    allowed_mentions=discord.AllowedMentions.none())
                    log(f"[標記] {label}")
                except Exception as e:  # noqa: BLE001
                    failed_units.append(f"{label}（標記失敗：{e}）")
                    log(f"[標記失敗] {label}：{e}（已下載的檔案記錄在 state，重跑不會重複下載）")

    summary = (f"新下載 {totals['new']}、無法解碼 {totals['invalid']}、先前已下載 {totals['dup']}、"
               f"非音訊附件 {totals['nonaudio']}；失敗 {len(failed_units)} 處；"
               f"略過關閉／鎖定貼文 {len(skipped)} 個")
    for line in format_skipped(skipped, cfg["guild_id"]):
        log(line)
        report.append(line)
    report.append("")
    report.append(summary)
    if failed_units:
        report += ["失敗：" + u for u in failed_units]
    if not args.dry_run and manifest["items"]:
        (batch / "report.txt").write_text("\n".join(report), encoding="utf-8")
        log(f"\n批次資料夾：{batch}")
        log("下一步：python update_gui.py，選這個批次審核匯入。")
    log("\n" + summary)
    return 1 if failed_units else 0


def unit_matches(only, ch, unit) -> bool:
    if not only:
        return True
    o = only.casefold()
    return any(o in str(x).casefold() for x in (ch.id, ch.name, unit.id, unit.name))


async def check(args, cfg, log):
    """
    診斷模式：只讀取，不下載、不發訊息、不寫 state／批次。
    逐項列出 [OK] / [警告] / [錯誤]，最後以錯誤數決定退出碼。
    """
    import discord
    errors, warns, skipped = [], [], []

    def ok(m):
        log("  [OK] " + m)

    def warn(m):
        warns.append(m)
        log("  [警告] " + m)

    def err(m):
        errors.append(m)
        log("  [錯誤] " + m)

    streamers = [t["key"] for t in json.loads(TAGS_JSON.read_text(encoding="utf-8"))
                 if t.get("role") == "streamer"]
    state = load_state()
    client = discord.Client(intents=discord.Intents.none())
    async with client:
        log("== 1. Bot 身分與應用程式設定 ==")
        try:
            await client.login(cfg["token"])
        except discord.LoginFailure:
            err("token 無效（登入失敗）。請重新 Reset Token 並填入 discord_fetch.ini。")
            return 1
        bot_id = client.user.id
        ok(f"登入為 {client.user}（ID {bot_id}）")
        app = await client.application_info()
        if app.flags.gateway_message_content or app.flags.gateway_message_content_limited:
            ok("Message Content Intent 已開啟")
        else:
            err("Message Content Intent 未開啟 → 讀不到訊息內容與附件。請到 Developer Portal → Bot 開啟。")
        if cfg["marker_user_ids"]:
            ok(f"認可的標記作者：{sorted(cfg['marker_user_ids'])} + bot 本身")
        else:
            warn("marker_user_ids 未設定：只會認 bot 自己打的標記，你手打的標記會被忽略。")
        allowed = set(cfg["marker_user_ids"]) | {bot_id}

        log("\n== 2. 伺服器與分類 ==")
        try:
            guild = await client.fetch_guild(cfg["guild_id"])
        except discord.HTTPException as e:
            err(f"讀不到伺服器 {cfg['guild_id']}（bot 可能還沒被邀請進去）：{e}")
            return 1
        ok(f"伺服器：{guild.name}")
        try:
            me = await guild.fetch_member(bot_id)
        except discord.HTTPException as e:
            err(f"讀不到 bot 在伺服器內的成員資料：{e}")
            return 1
        cat, channels = target_channels(
            await fetch_guild_channels(guild, cfg["category_id"], log), cfg["category_id"])
        if cat is None:
            err(f"找不到目標 {cfg['category_id']}（分類或論壇頻道），或 bot 看不到它")
            return 1
        ok(f"目標：{cat.name}（{type(cat).__name__}）")
        if not channels:
            err("分類底下沒有 bot 看得到的頻道（檢查「檢視頻道」權限）")
        active = await guild.active_threads()

        log("\n== 3. 頻道、權限與貼文 ==")
        for ch in channels:
            kind = type(ch).__name__
            log(f"\n# {ch.name}（{kind}，ID {ch.id}）")
            if not isinstance(ch, (discord.ForumChannel, discord.TextChannel)):
                warn(f"#{ch.name} 是 {kind}，不支援，會被略過")
                continue
            perms = ch.permissions_for(me)
            post_perm = "send_messages_in_threads" if isinstance(ch, discord.ForumChannel) else "send_messages"
            for name, label, fatal in (("view_channel", "檢視頻道", True),
                                       ("read_message_history", "讀取訊息紀錄", True),
                                       (post_perm, "發送訊息（打標記用）", False)):
                if getattr(perms, name):
                    ok(label)
                elif fatal:
                    err(f"#{ch.name} 缺少權限：{label}")
                else:
                    warn(f"#{ch.name} 缺少權限：{label}（可下載，但無法打標記）")
            if not (perms.view_channel and perms.read_message_history):
                continue

            if isinstance(ch, discord.ForumChannel):
                units = {t.id: t for t in active if t.parent_id == ch.id}
                try:
                    async for t in ch.archived_threads(limit=None):
                        units.setdefault(t.id, t)
                except discord.HTTPException as e:
                    err(f"#{ch.name} 讀不到已封存貼文：{e}")
                units = sorted(units.values(), key=lambda t: t.id)
                log(f"  貼文 {len(units)} 個")
            else:
                units = [ch]

            for unit in units:
                if not unit_matches(args.only, ch, unit):
                    continue
                streamer = unit_streamer(ch, unit, cfg["channels"], streamers)
                pending = await check_unit(unit, ch, streamer, allowed, bot_id, state, args, log, warn, err)
                states = closed_states(ch, unit)
                if skip_reason(args, states):
                    log(f"    → 一般執行會略過（{'、'.join(states)}）")
                    skipped.append((unit.name, states, pending, unit.id))

    for line in format_skipped(skipped, cfg["guild_id"]):
        log(line)
    log("\n== 結果 ==")
    log(f"錯誤 {len(errors)}、警告 {len(warns)}（診斷模式未下載、未發訊息、未寫入任何檔案）")
    return 1 if errors else 0


async def check_unit(unit, ch, streamer, allowed, bot_id, state, args, log, warn, err):
    import discord
    is_thread = unit is not ch
    head = f"  ▸ {unit.name}（ID {unit.id}）" if is_thread else "  ▸ 頻道本身"
    bits = closed_states(ch, unit)
    log(head + ("［" + "、".join(bits) + "］" if bits else "")
        + f" → 實況主：{streamer or '（對不到）'}")
    if not streamer:
        warn(f"{unit.name} 對不到實況主；可在 discord_fetch.ini [channels] 以貼文標題或 ID 指定（留空＝審核時手動）")
    if is_thread and getattr(unit, "locked", False) and args.include_locked:
        warn(f"{unit.name} 已鎖定，bot 無法在此打標記（需要「管理討論串」權限或解鎖）")
    try:
        history = [m async for m in unit.history(limit=None)]
    except discord.HTTPException as e:
        err(f"{unit.name} 讀取訊息失敗：{e}")
        return None
    others = [m for m in history if m.author.id != bot_id][:50]
    if others and not any((m.content or m.attachments or m.embeds) for m in others):
        err(f"{unit.name}：最近 {len(others)} 則訊息內容全空 → Message Content Intent 可能尚未生效")

    stray = [m for m in history if (m.content or "").strip().splitlines()[:1] == [MARKER]
             and m.author.id not in allowed]
    if stray:
        warn(f"{unit.name}：有 {len(stray)} 則標記的作者不在認可名單（如 {stray[0].author}，"
             f"ID {stray[0].author.id}），已忽略；若那是你，請把 ID 加進 marker_user_ids")

    msgs, marker = select_new_messages(history, allowed, bot_id, from_start=False)
    log(f"    訊息總數 {len(history)}")
    if marker is None:
        all_atts = [a for m in history for a in m.attachments if is_audio_attachment(a)]
        log(f"    標記：找不到（一般執行會略過此貼文；--from-start 會從頭抓 {len(all_atts)} 個音檔）")
        return None
    cur = marker_cursor(marker)
    log(f"    最後標記：{marker.created_at:%Y-%m-%d %H:%M} by {marker.author}"
        + (f"（bot 游標 → 訊息 {cur}）" if cur else "（手打，從標記位置往後）"))
    log(f"    {marker.jump_url}")
    audio, nonaudio, seen = [], 0, 0
    for m in msgs:
        for a in m.attachments:
            if not is_audio_attachment(a):
                nonaudio += 1
            elif str(a.id) in state["attachments"]:
                seen += 1
            else:
                audio.append((m, a))
    log(f"    標記後：訊息 {len(msgs)} 則，待下載音檔 {len(audio)} 個"
        + (f"、先前已下載 {seen}" if seen else "") + (f"、非音訊附件 {nonaudio}" if nonaudio else ""))
    for m, a in audio[:args.sample]:
        log(f"      · {original_name(a)}（{a.size / 1024:.0f} KB，{a.content_type or '?'}）"
            f" by {m.author.display_name} {m.created_at:%m-%d %H:%M}")
    if len(audio) > args.sample:
        log(f"      …另 {len(audio) - args.sample} 個")
    return len(audio)


async def fetch_one(ch, unit, m, idx, att, streamer, batch: Path, log):
    """下載單一附件並檢查；下載失敗回傳 None（該貼文不打標記）。"""
    group = group_name(ch, unit)
    chdir = safe_component(group)
    orig = original_name(att)
    fname = attachment_filename(m.id, idx, orig)
    raw_dir = batch / "raw" / chdir
    raw_dir.mkdir(parents=True, exist_ok=True)
    dest = raw_dir / fname
    try:
        sha = await download_attachment(att, dest)
    except Exception as e:  # noqa: BLE001
        log(f"[下載失敗] {group} {orig}：{e}")
        try:
            if dest.exists() and dest.stat().st_size != att.size:
                dest.unlink()
        except OSError:
            pass
        return None
    valid, dur, reason, warn = probe_audio(dest)
    if not valid:
        inv = batch / "invalid" / chdir
        inv.mkdir(parents=True, exist_ok=True)
        os.replace(dest, inv / fname)
        dest = inv / fname
        log(f"[無法解碼] {group} {orig}：{reason}")
    return {
        "key": f"{m.id}_{idx}",
        "valid": valid,
        "invalid_reason": reason,
        "decode_warnings": warn,
        "path": dest.relative_to(batch).as_posix(),
        "original_filename": orig,
        "discord_filename": att.filename,
        "size": att.size,
        "sha256": sha,
        "duration": dur,
        "content_type": att.content_type,
        "attachment_id": str(att.id),
        "channel": group,
        "parent_channel": ch.name,
        "channel_id": str(ch.id),
        "thread": unit.name if unit is not ch else "",
        "thread_id": str(unit.id),
        "message_id": str(m.id),
        "jump_url": m.jump_url,
        "author": getattr(m.author, "display_name", None) or m.author.name,
        "author_id": str(m.author.id),
        "timestamp": m.created_at.isoformat(),
        "content": m.content or "",
        "streamer": streamer,
    }


def main():
    ap = argparse.ArgumentParser(description="從 Discord 論壇頻道下載投稿音檔")
    ap.add_argument("--dry-run", action="store_true", help="只列出標記位置與待下載數量，不下載、不標記")
    ap.add_argument("--no-mark", action="store_true", help="下載但不打標記")
    ap.add_argument("--from-start", action="store_true", help="找不到標記的貼文從頭下載")
    ap.add_argument("--check", action="store_true",
                    help="診斷模式（完全唯讀）：bot 身分、intent、權限、每個貼文的標記與樣本")
    ap.add_argument("--only", default="", help="只處理名稱或 ID 含此字串的頻道／貼文")
    ap.add_argument("--skip-closed", action="store_true",
                    help="略過「已關閉」的論壇貼文（預設會處理：Discord 會自動關閉沒人回覆的貼文）")
    ap.add_argument("--include-locked", action="store_true",
                    help="也處理「已鎖定」的論壇貼文（bot 通常無法在鎖定貼文打標記）")
    ap.add_argument("--sample", type=int, default=3, help="（--check 用）每個貼文列出幾個待下載樣本")
    args = ap.parse_args()
    cfg = load_config(require_users=not args.check)
    try:
        rc = asyncio.run((check if args.check else run)(args, cfg, print))
    except KeyboardInterrupt:
        print("\n已中斷。已下載的部分記錄在 discord_state.json，未打標記。")
        rc = 130
    sys.exit(rc)


if __name__ == "__main__":
    main()
