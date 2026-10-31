#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
投稿審核 GUI
========================================
搭配 discord_fetch.py 下載的批次資料夾：

  1. 選擇批次 → 「載入／前處理」：轉檔（loudnorm）並由檔名產生建議 title / tags / 檔名 / id
     （已處理過的批次直接載入 review.json，之前的審核進度不會遺失）
  2. 逐筆試聽、雙擊修改 title / tags（檔名與 id 即時重算、即時檢查同名衝突），
     標記「收錄」或「退件」
  3. 「預覽寫入」產生 dry-run 報告 → 「確認寫入」備份後寫入 voices/ 與 config/voices.json
  4. 之後照常執行 build.bat

快捷鍵（清單有焦點時）：A 收錄、R 退件、P 待審、空白鍵 試聽、Enter 開啟原訊息

所有資料寫入都由 voices_ingest.py 負責（只新增、不覆蓋、寫後全量驗證、失敗自動還原），
本介面只編輯批次內的 review.json。
"""

import configparser
import importlib.util
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import webbrowser
from pathlib import Path

import tkinter as tk
from tkinter import ttk, filedialog, messagebox


SCRIPT_DIR = Path(__file__).resolve().parent
CONFIG_FILE = SCRIPT_DIR / "update_gui.json"
FETCH_INI = SCRIPT_DIR / "discord_fetch.ini"

_spec = importlib.util.spec_from_file_location("voices_ingest", SCRIPT_DIR / "voices_ingest.py")
vi = importlib.util.module_from_spec(_spec)
sys.modules["voices_ingest"] = vi
_spec.loader.exec_module(vi)


def load_settings() -> dict:
    if CONFIG_FILE.exists():
        try:
            return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            pass
    return {}


def save_settings(data: dict) -> None:
    try:
        CONFIG_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        print(f"[警告] 無法寫入設定：{e}")


def staging_root() -> Path:
    if FETCH_INI.exists():
        cp = configparser.ConfigParser(inline_comment_prefixes=(";", "#"))
        cp.read(FETCH_INI, encoding="utf-8")
        s = cp.get("paths", "staging", fallback="")
        if s:
            return Path(s)
    return Path.home() / "Documents" / "sounds" / "inbox"


# --------------------------------------------------------------------------- #
#  音效試聽（優先用 ffplay，沒有則退回系統預設播放器）
# --------------------------------------------------------------------------- #
class AudioPlayer:
    def __init__(self):
        self.ffplay = shutil.which("ffplay")
        self.proc: subprocess.Popen | None = None

    def play(self, path: Path):
        path = Path(path)
        if not path.exists():
            raise RuntimeError(f"找不到音檔：{path}")
        self.stop()
        if self.ffplay:
            self.proc = subprocess.Popen(
                [self.ffplay, "-nodisp", "-autoexit", "-loglevel", "quiet", str(path)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        else:
            # 後備：交給作業系統預設播放器（無法由本程式停止）
            try:
                os.startfile(str(path))  # type: ignore[attr-defined]  # Windows
            except AttributeError:
                subprocess.Popen(["xdg-open", str(path)])

    def stop(self):
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.terminate()
            except Exception:  # noqa: BLE001
                pass
        self.proc = None


STATUS_LABEL = {"pending": "待審", "approve": "收錄", "reject": "退件"}


# --------------------------------------------------------------------------- #
#  同名衝突處理對話框
# --------------------------------------------------------------------------- #
class ConflictDialog(tk.Toplevel):
    """新舊並列試聽，選擇：退件／改名後當新音效／取代既有音檔。"""

    def __init__(self, parent, item, lib, review, batch_dir, player):
        super().__init__(parent)
        self.title("處理同名衝突")
        self.geometry("720x380")
        self.transient(parent)
        self.item, self.lib, self.player = item, lib, player
        self.batch_dir = batch_dir
        self.result = None  # ("reject",) / ("rename", title) / ("replace",)

        idx = lib.by_nkey.get(vi.naming.nkey(item["file"]))
        self.existing = lib.voices[idx] if idx is not None else None

        pad = dict(padx=10, pady=4)
        ttk.Label(self, text=f"衝突檔名：{item['file']}", font=("", 10, "bold")).pack(anchor="w", **pad)

        ex = ttk.LabelFrame(self, text="既有音效（voices/）")
        ex.pack(fill="x", **pad)
        if self.existing:
            txt = (f"title：{self.existing['title']}\ntags：{', '.join(self.existing['tags'])}\n"
                   f"id：{self.existing['id']}")
        else:
            txt = "（衝突對象是本批其他投稿，不是既有音效）"
        ttk.Label(ex, text=txt, justify="left").pack(side="left", padx=6, pady=4)
        if self.existing:
            ttk.Button(ex, text="▶ 試聽既有", command=self._play_old).pack(side="right", padx=6)

        nw = ttk.LabelFrame(self, text="本次投稿")
        nw.pack(fill="x", **pad)
        src = item["source"]
        ttk.Label(nw, justify="left", text=(
            f"title：{item['title']}\ntags：{', '.join(item['tags'])}\n"
            f"投稿者：{src.get('author', '')}　原檔名：{src.get('original_filename', '')}")
        ).pack(side="left", padx=6, pady=4)
        ttk.Button(nw, text="▶ 試聽投稿", command=self._play_new).pack(side="right", padx=6)

        rn = ttk.Frame(self)
        rn.pack(fill="x", **pad)
        ttk.Label(rn, text="改名後的新標題：").pack(side="left")
        self.var_title = tk.StringVar(value=vi.suggest_rename_title(item, lib, review))
        ttk.Entry(rn, textvariable=self.var_title).pack(side="left", fill="x", expand=True)

        btm = ttk.Frame(self)
        btm.pack(fill="x", padx=10, pady=10)
        ttk.Button(btm, text="改名後收錄", command=self._rename).pack(side="left")
        ttk.Button(btm, text="退件", command=lambda: self._done(("reject",))).pack(side="left", padx=6)
        if self.existing:
            ttk.Button(btm, text="取代既有音檔…", command=self._replace).pack(side="left")
        ttk.Button(btm, text="取消", command=lambda: self._done(None)).pack(side="right")

        self.protocol("WM_DELETE_WINDOW", lambda: self._done(None))
        self.grab_set()
        self.wait_window()

    def _play_old(self):
        self._safe_play(self.lib.voices_dir / self.existing["file"])

    def _play_new(self):
        if self.item.get("audio"):
            self._safe_play(self.batch_dir / self.item["audio"])

    def _safe_play(self, p):
        try:
            self.player.play(p)
        except Exception as e:  # noqa: BLE001
            messagebox.showwarning("無法試聽", str(e), parent=self)

    def _rename(self):
        t = self.var_title.get().strip()
        if not t:
            messagebox.showwarning("檢查", "新標題不可為空。", parent=self)
            return
        self._done(("rename", t))

    def _replace(self):
        if messagebox.askyesno(
                "確認取代", "確定以這則投稿的音檔取代既有音效嗎？\n\n"
                "既有音效的 title / tags / id 保持不變（訪客的最愛與分享連結不受影響），"
                "只換掉音檔內容；舊音檔會備份到 backup-ingest/。", parent=self):
            self._done(("replace",))

    def _done(self, result):
        self.player.stop()
        self.result = result
        self.destroy()


# --------------------------------------------------------------------------- #
#  GUI
# --------------------------------------------------------------------------- #
class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.settings = load_settings()
        self.log_queue: "queue.Queue[str]" = queue.Queue()
        self.worker: threading.Thread | None = None
        self.player = AudioPlayer()
        self.lib = None
        self.review = None
        self.batch_dir: Path | None = None
        self._editor = None

        root.title("投稿審核 — 下載批次 ▸ 審核 ▸ 寫入 voices")
        root.geometry("1180x760")
        root.minsize(900, 600)

        self.var_batch = tk.StringVar(value=self.settings.get("batch", ""))
        self.var_filter = tk.StringVar(value="全部")
        self._build()
        self.root.after(120, self._drain_log)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    # ---- 版面 ---------------------------------------------------------------- #
    def _build(self):
        top = ttk.LabelFrame(self.root, text="批次")
        top.pack(fill="x", padx=10, pady=(10, 4))
        top.columnconfigure(1, weight=1)
        ttk.Label(top, text="批次資料夾").grid(row=0, column=0, padx=6, pady=4)
        ttk.Entry(top, textvariable=self.var_batch).grid(row=0, column=1, sticky="ew", padx=4)
        ttk.Button(top, text="瀏覽…", command=self._pick_batch).grid(row=0, column=2, padx=2)
        ttk.Button(top, text="最新批次", command=self._latest_batch).grid(row=0, column=3, padx=2)
        self.btn_prepare = ttk.Button(top, text="載入／前處理", command=self.do_prepare)
        self.btn_prepare.grid(row=0, column=4, padx=6)

        bar = ttk.Frame(self.root)
        bar.pack(fill="x", padx=10, pady=2)
        for text, cmd in [("▶ 試聽", self._play_selected), ("■ 停止", self.player.stop),
                          ("開啟原訊息", self._open_source), ("收錄 (A)", lambda: self._set_status("approve")),
                          ("退件 (R)", lambda: self._set_status("reject")),
                          ("待審 (P)", lambda: self._set_status("pending")),
                          ("處理同名衝突…", self._resolve_conflict)]:
            ttk.Button(bar, text=text, command=cmd).pack(side="left", padx=2)
        ttk.Label(bar, text="  顯示：").pack(side="left")
        cb = ttk.Combobox(bar, textvariable=self.var_filter, width=10, state="readonly",
                          values=["全部", "待審", "收錄", "退件", "有問題", "未寫入"])
        cb.pack(side="left")
        cb.bind("<<ComboboxSelected>>", lambda _e: self._refresh())
        self.lbl_count = ttk.Label(bar, text="")
        self.lbl_count.pack(side="right")

        pan = ttk.Panedwindow(self.root, orient="vertical")
        pan.pack(fill="both", expand=True, padx=10, pady=4)

        body = ttk.Frame(pan)
        pan.add(body, weight=4)
        cols = ("status", "flags", "file", "title", "tags", "dur", "channel", "author")
        tv = ttk.Treeview(body, columns=cols, show="headings", selectmode="extended")
        for c, t, w in [("status", "狀態", 60), ("flags", "提醒", 70), ("file", "寫入檔名", 300),
                        ("title", "title（雙擊編輯）", 220), ("tags", "tags（雙擊編輯，逗號分隔）", 170),
                        ("dur", "秒", 45), ("channel", "頻道", 100), ("author", "投稿者", 100)]:
            tv.heading(c, text=t)
            tv.column(c, width=w, stretch=c in ("file", "title"))
        ys = ttk.Scrollbar(body, orient="vertical", command=tv.yview)
        tv.configure(yscrollcommand=ys.set)
        tv.pack(side="left", fill="both", expand=True)
        ys.pack(side="right", fill="y")
        tv.tag_configure("approve", background="#e6ffe6")
        tv.tag_configure("reject", foreground="#999999")
        tv.tag_configure("block", background="#ffe0e0")
        tv.tag_configure("applied", foreground="#3060a0")
        tv.bind("<Double-1>", self._edit_cell)
        tv.bind("<<TreeviewSelect>>", lambda _e: self._show_detail())
        for key, st in (("a", "approve"), ("r", "reject"), ("p", "pending")):
            tv.bind(f"<KeyPress-{key}>", lambda _e, s=st: self._set_status(s))
            tv.bind(f"<KeyPress-{key.upper()}>", lambda _e, s=st: self._set_status(s))
        tv.bind("<space>", lambda _e: self._play_selected())
        tv.bind("<Return>", lambda _e: self._open_source())
        self.tv = tv

        lower = ttk.Panedwindow(pan, orient="horizontal")
        pan.add(lower, weight=2)
        df = ttk.LabelFrame(lower, text="選取項目詳情")
        lower.add(df, weight=1)
        self.detail = tk.Text(df, wrap="word", height=8, state="disabled", font=("", 9))
        self.detail.pack(fill="both", expand=True)
        lf = ttk.LabelFrame(lower, text="執行紀錄")
        lower.add(lf, weight=1)
        self.log_text = tk.Text(lf, wrap="word", height=8, state="disabled", font=("Consolas", 9))
        self.log_text.pack(fill="both", expand=True)

        btm = ttk.Frame(self.root)
        btm.pack(fill="x", padx=10, pady=(4, 10))
        self.btn_preview = ttk.Button(btm, text="預覽寫入（dry-run）", command=lambda: self.do_apply(False))
        self.btn_preview.pack(side="left")
        self.btn_apply = ttk.Button(btm, text="✔ 確認寫入 voices（備份後寫入）", command=lambda: self.do_apply(True))
        self.btn_apply.pack(side="left", padx=6)
        self.status = tk.StringVar(value="就緒")
        ttk.Label(btm, textvariable=self.status).pack(side="right")

    # ---- 路徑 ---------------------------------------------------------------- #
    def _pick_batch(self):
        d = filedialog.askdirectory(title="選擇批次資料夾",
                                    initialdir=self.var_batch.get() or str(staging_root()))
        if d:
            self.var_batch.set(d)

    def _latest_batch(self):
        root = staging_root()
        cands = sorted([p for p in root.glob("*") if (p / "manifest.json").exists()]) if root.exists() else []
        if not cands:
            messagebox.showinfo("找不到", f"{root} 底下沒有批次（含 manifest.json 的資料夾）。")
            return
        self.var_batch.set(str(cands[-1]))

    # ---- log / 執行緒 -------------------------------------------------------- #
    def log(self, msg: str):
        self.log_queue.put(str(msg))

    def _drain_log(self):
        try:
            while True:
                msg = self.log_queue.get_nowait()
                self.log_text.configure(state="normal")
                self.log_text.insert("end", msg + "\n")
                self.log_text.see("end")
                self.log_text.configure(state="disabled")
        except queue.Empty:
            pass
        self.root.after(120, self._drain_log)

    def _set_busy(self, busy: bool):
        st = "disabled" if busy else "normal"
        for b in (self.btn_prepare, self.btn_preview, self.btn_apply):
            b.configure(state=st)
        self.status.set("執行中…" if busy else "就緒")

    def _run_async(self, target, done=None):
        if self.worker and self.worker.is_alive():
            messagebox.showwarning("忙碌中", "有工作正在執行，請稍候。")
            return
        self._set_busy(True)

        def wrapped():
            try:
                target()
            except Exception as e:  # noqa: BLE001
                self.log(f"[錯誤] {e}")
                self.root.after(0, lambda: messagebox.showerror("錯誤", str(e)))
            finally:
                self.root.after(0, lambda: self._set_busy(False))
                if done:
                    self.root.after(0, done)

        self.worker = threading.Thread(target=wrapped, daemon=True)
        self.worker.start()

    # ---- 動作 ---------------------------------------------------------------- #
    def _need_batch(self) -> Path:
        p = Path(self.var_batch.get().strip())
        if not (p / "manifest.json").exists():
            raise RuntimeError(f"不是批次資料夾（找不到 manifest.json）：{p}")
        return p

    def do_prepare(self):
        try:
            batch = self._need_batch()
        except RuntimeError as e:
            messagebox.showerror("錯誤", str(e))
            return
        self.settings["batch"] = str(batch)
        save_settings(self.settings)

        def task():
            self.log(f"\n=== 前處理 {batch.name} ===")
            lib = vi.Library()
            review = vi.prepare(batch, lib, log=self.log)
            self.lib, self.review, self.batch_dir = lib, review, batch

        self._run_async(task, done=self._refresh)

    def do_apply(self, execute: bool):
        if not self.review:
            messagebox.showinfo("尚未載入", "請先載入批次。")
            return
        self._save()
        n = sum(1 for it in self.review["items"] if it.get("status") == "approve" and not it.get("applied"))
        if execute:
            pend = sum(1 for it in self.review["items"] if it.get("status") == "pending")
            if not messagebox.askyesno(
                    "確認寫入", f"將把 {n} 筆「收錄」寫入 voices/ 與 config/voices.json。\n"
                    + (f"另有 {pend} 筆待審不會寫入。\n" if pend else "")
                    + "\n寫入前會自動備份到 backup-ingest/，寫入後全量驗證，失敗會自動還原。\n確定嗎？"):
                return
        batch = self.batch_dir

        def task():
            self.log(f"\n=== {'寫入' if execute else '預覽寫入'} ===")
            lib = vi.Library()
            rc = vi.apply(batch, execute=execute, lib=lib, log=self.log)
            self.lib, self.review = vi.Library(), vi.load_review(batch)
            vi.recompute(self.review, self.lib, batch)
            if execute and rc == 0 and n:
                self.root.after(0, lambda: messagebox.showinfo(
                    "完成", "已寫入並通過驗證。\n請接著執行 build.bat。"))
            elif rc != 0:
                self.root.after(0, lambda: messagebox.showwarning(
                    "無法寫入", "有項目需要先處理（紅底列），詳見執行紀錄。"))

        self._run_async(task, done=self._refresh)

    def _save(self):
        if self.review and self.batch_dir:
            vi.save_review(self.batch_dir, self.review)

    def _changed(self):
        """編輯後：重算檔名/id/旗標、存檔、刷新。"""
        vi.recompute(self.review, self.lib, self.batch_dir)
        self._save()
        self._refresh()

    # ---- 選取 ---------------------------------------------------------------- #
    def _selected_items(self):
        if not self.review:
            return []
        by_key = {it["key"]: it for it in self.review["items"]}
        return [by_key[k] for k in self.tv.selection() if k in by_key]

    def _set_status(self, st):
        items = [it for it in self._selected_items() if not it.get("applied")]
        if not items:
            return
        for it in items:
            if st == "approve" and not it.get("audio"):
                continue  # 沒有可用音檔的不能收錄
            it["status"] = st
        sel = self.tv.selection()
        self._changed()
        # 自動移到下一筆，方便連續審核
        kids = self.tv.get_children()
        if len(sel) == 1 and sel[0] in kids:
            i = kids.index(sel[0])
            nxt = kids[min(i + 1, len(kids) - 1)]
            self.tv.selection_set(nxt)
            self.tv.see(nxt)
        else:
            self.tv.selection_set([k for k in sel if k in kids])
        return "break"

    def _play_selected(self):
        items = self._selected_items()
        if not items:
            return "break"
        it = items[0]
        if not it.get("audio"):
            messagebox.showwarning("無法試聽", "這筆沒有轉檔後的音檔。")
            return "break"
        try:
            self.player.play(self.batch_dir / it["audio"])
            self.status.set(f"試聽：{it['title']}")
        except Exception as e:  # noqa: BLE001
            messagebox.showwarning("無法試聽", str(e))
        return "break"

    def _open_source(self):
        items = self._selected_items()
        if items and items[0]["source"].get("jump_url"):
            webbrowser.open(items[0]["source"]["jump_url"])
        return "break"

    def _resolve_conflict(self):
        items = self._selected_items()
        if not items:
            return
        it = items[0]
        if it.get("applied") or not any(f.startswith("衝突") for f in it.get("flags", [])):
            messagebox.showinfo("無衝突", "選取的項目沒有同名衝突。")
            return
        dlg = ConflictDialog(self.root, it, self.lib, self.review, self.batch_dir, self.player)
        if not dlg.result:
            return
        kind = dlg.result[0]
        if kind == "reject":
            it["status"] = "reject"
        elif kind == "rename":
            it["title"], it["action"] = dlg.result[1], "add"
            it["status"] = "approve"
        elif kind == "replace":
            it["action"], it["status"] = "replace", "approve"
        self.log(f"[衝突] {it['key']} → {kind}")
        self._changed()

    # ---- 行內編輯 ------------------------------------------------------------ #
    def _edit_cell(self, event):
        tv = self.tv
        self._destroy_editor()
        if tv.identify_region(event.x, event.y) != "cell":
            return
        row, col = tv.identify_row(event.y), tv.identify_column(event.x)
        col_name = tv["columns"][int(col[1:]) - 1]
        if col_name not in ("title", "tags"):
            if col_name in ("status", "flags", "file"):
                self._play_selected()
            return
        it = next((x for x in self.review["items"] if x["key"] == row), None)
        if not it or it.get("applied"):
            return
        x, y, w, h = tv.bbox(row, col)
        ed = tk.Entry(tv)
        ed.insert(0, it["title"] if col_name == "title" else ", ".join(it["tags"]))
        ed.select_range(0, "end")
        ed.focus_set()
        ed.place(x=x, y=y, width=max(w, 200), height=h)
        self._editor = ed

        def commit(_=None):
            if self._editor is None:
                return
            val = ed.get()
            self._destroy_editor()
            if col_name == "title":
                it["title"] = val.strip()
            else:
                parts = [t.strip() for t in val.replace("，", ",").replace("、", ",").split(",")]
                it["tags"] = [self.lib.alias.get(vi.nfc(t).casefold(), t) for t in parts if t]
            self.log(f"[編輯] {it['key']} {col_name} → {val}")
            self._changed()
            self.tv.selection_set(row)

        ed.bind("<Return>", commit)
        ed.bind("<FocusOut>", commit)
        ed.bind("<Escape>", lambda _e: self._destroy_editor())

    def _destroy_editor(self):
        if self._editor is not None:
            self._editor.destroy()
            self._editor = None

    # ---- 刷新 ---------------------------------------------------------------- #
    def _refresh(self):
        tv = self.tv
        self._destroy_editor()
        sel = tv.selection()
        tv.delete(*tv.get_children())
        if not self.review:
            return
        f = self.var_filter.get()
        cnt = {"pending": 0, "approve": 0, "reject": 0, "applied": 0, "block": 0}
        for it in self.review["items"]:
            block = bool(vi.blocking_flags(it)) and it.get("status") != "reject"
            cnt["applied" if it.get("applied") else it.get("status", "pending")] += 1
            cnt["block"] += block
            show = (f == "全部" or (f == "待審" and it["status"] == "pending")
                    or (f == "收錄" and it["status"] == "approve")
                    or (f == "退件" and it["status"] == "reject")
                    or (f == "有問題" and (it.get("flags") or it.get("notes")) and it["status"] != "reject")
                    or (f == "未寫入" and not it.get("applied")))
            if not show:
                continue
            n_warn = len(it.get("flags", [])) + len(it.get("notes", []))
            src = it["source"]
            tag = ("applied" if it.get("applied") else "block" if block
                   else it.get("status", "pending"))
            status = "已寫入" if it.get("applied") else STATUS_LABEL.get(it["status"], it["status"])
            if it.get("action") == "replace" and not it.get("applied"):
                status += "(取代)"
            dur = it.get("duration")
            tv.insert("", "end", iid=it["key"], tags=(tag,), values=(
                status, ("⛔" if block else "⚠") + str(n_warn) if n_warn else "",
                it.get("file", ""), it["title"], ", ".join(it["tags"]),
                f"{dur:.1f}" if dur else "", src.get("channel", ""), src.get("author", "")))
        tv.selection_set([k for k in sel if tv.exists(k)])
        self.lbl_count.configure(text=(
            f"共 {len(self.review['items'])}：待審 {cnt['pending']}、收錄 {cnt['approve']}、"
            f"退件 {cnt['reject']}、已寫入 {cnt['applied']}、需處理 {cnt['block']}"))
        self._show_detail()

    def _show_detail(self):
        items = self._selected_items()
        lines = []
        if items:
            it = items[0]
            src = it["source"]
            lines += [f"寫入檔名：{it.get('file', '')}　id：{it.get('id', '')}",
                      f"原檔名：{src.get('original_filename', '')}",
                      f"頻道：{src.get('channel', '')}　投稿者：{src.get('author', '')}"
                      f"　時間：{src.get('timestamp', '')[:19]}",
                      f"訊息：{src.get('content', '') or '（無文字）'}", ""]
            for fl in it.get("flags", []):
                lines.append(("⛔ " if fl.startswith(vi.BLOCKING) else "⚠ ") + fl)
            for n in it.get("notes", []):
                lines.append("⚠ " + n)
            if src.get("decode_warnings"):
                lines.append("⚠ 解碼警告：" + src["decode_warnings"])
        self.detail.configure(state="normal")
        self.detail.delete("1.0", "end")
        self.detail.insert("end", "\n".join(lines))
        self.detail.configure(state="disabled")

    def _on_close(self):
        try:
            self.player.stop()
            self._save()
            save_settings(self.settings)
        finally:
            self.root.destroy()


def main():
    root = tk.Tk()
    try:
        ttk.Style().theme_use("vista")  # Windows 預設較美觀
    except tk.TclError:
        pass
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
