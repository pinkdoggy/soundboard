#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
替既有音效補標籤（預設 dry-run）
=====================================================
輸入：{"標籤": ["檔名", ...], ...} 的 JSON（例如審核頁匯出的 retag-decisions.json）。

標籤是檔名的一部分，所以補標籤＝改檔名＝改 id。實際的更名、id 重算、
vote-results 同步、備份、驗證與失敗還原全部交給 fix_voices_naming.py；
換掉的舊 id 記在 id_prev，網頁與分享頁靠它讓舊最愛／舊連結繼續有效。

用法：
  python retag_voices.py decisions.json            # dry-run，只印報告
  python retag_voices.py decisions.json --execute  # 實際執行
完成後請執行 build.bat（重建 index.html 與分享頁）。
"""

import argparse
import json
import sys
from pathlib import Path

import fix_voices_naming as naming


def apply_decisions(voices, decisions, tag_keys):
    """就地把標籤加進 voices；回傳 (加了幾個標籤, 錯誤清單)。"""
    by_file = {e["file"]: e for e in voices}
    added, errors = 0, []
    for tag, files in decisions.items():
        if tag not in tag_keys:
            errors.append(f"tags.json 沒有這個標籤：{tag!r}")
            continue
        for f in files:
            e = by_file.get(f)
            if e is None:
                errors.append(f"voices.json 找不到：{f!r}")
            elif tag not in e["tags"]:
                e["tags"].append(tag)
                added += 1
    return added, errors


def main():
    ap = argparse.ArgumentParser(description="替既有音效補標籤（預設 dry-run）")
    ap.add_argument("decisions", type=Path, help='{"標籤": ["檔名", ...]} 的 JSON')
    ap.add_argument("--execute", action="store_true", help="實際執行")
    args = ap.parse_args()

    decisions = json.loads(args.decisions.read_text(encoding="utf-8"))
    voices = json.loads(naming.VOICES_JSON.read_text(encoding="utf-8"))
    tag_keys = {t["key"] for t in json.loads(naming.TAGS_JSON.read_text(encoding="utf-8"))}

    added, errors = apply_decisions(voices, decisions, tag_keys)
    if errors:
        print("\n".join(errors))
        sys.exit(1)

    voices, plan, changes, renames, fatal = naming.build_plan(voices)
    print(naming.report(changes, renames, fatal, len(voices)))
    print(f"\n補上 {added} 個標籤；{len(renames)} 個檔案更名；"
          f"{sum(p['new_id'] != p['old_id'] for p in changes)} 個 id 變更（舊 id 記入 id_prev）")
    if fatal:
        sys.exit(1)
    if len(renames) != len(changes):
        print("[中止] 有不是本次補標籤造成的變更，請先單獨執行 fix_voices_naming.py 處理。")
        sys.exit(1)
    if not args.execute:
        print("\ndry-run 完成，未變更任何檔案。加 --execute 正式執行。")
        return
    bdir = naming.execute(voices, plan, changes, renames, print)
    print(f"完成。備份在 {bdir}\n下一步：build.bat")


if __name__ == "__main__":
    main()
