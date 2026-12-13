# -*- coding: utf-8 -*-
"""
投稿匯入流程測試（不需網路；轉檔測試需要 ffmpeg）。

  python -m unittest discover -s python-scripts/tests -v
"""
import asyncio
import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

SCRIPTS = Path(__file__).resolve().parent.parent
REPO = SCRIPTS.parent


def load(name, alias):
    spec = importlib.util.spec_from_file_location(alias, SCRIPTS / name)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[alias] = mod
    spec.loader.exec_module(mod)
    return mod


vi = load("voices_ingest.py", "voices_ingest")
df = load("discord_fetch.py", "discord_fetch")
conv = load("轉檔v3.py", "convert_v3")


def make_repo(tmp: Path):
    (tmp / "config").mkdir()
    (tmp / "voices").mkdir()
    shutil.copy(REPO / "config" / "tags.json", tmp / "config" / "tags.json")
    (tmp / "config" / "vote-results.json").write_text("[]", encoding="utf-8")
    entries = []
    for tags, title in ((["阿萬"], "閉嘴"), (["貓下去", "阿萬"], "合作[x]"), (["花雕雞", "笑"], "哈哈")):
        lib_stream = {"阿萬", "貓下去", "花雕雞"}
        f = vi.naming.canonical_name(tags, title, ".mp3", lib_stream)
        entries.append({"file": f, "title": title, "tags": tags,
                        "id": vi.ufid64.ufid(f, **vi.UA, k=0), "id_old": "OLD" + title})
        (tmp / "voices" / f).write_bytes(b"old-audio-" + f.encode())
    vi.write_json_atomic(tmp / "config" / "voices.json", entries, indent=4, crlf=True)
    return vi.Library(tmp)


def make_batch(tmp: Path, specs):
    """specs: [(key, original_filename, streamer, audio_bytes)]"""
    batch = tmp / "batch"
    items = []
    for key, orig, streamer, data in specs:
        raw = Path("raw", "ch", f"{key}_x.mp3")
        (batch / raw.parent).mkdir(parents=True, exist_ok=True)
        (batch / raw).write_bytes(data)
        conv_rel = vi.converted_rel(raw.as_posix())
        (batch / conv_rel).parent.mkdir(parents=True, exist_ok=True)
        (batch / conv_rel).write_bytes(data)
        items.append({"key": key, "valid": True, "path": raw.as_posix(), "original_filename": orig,
                      "streamer": streamer, "sha256": vi.hashlib.sha256(data).hexdigest(),
                      "channel": "ch", "author": "someone", "jump_url": "https://x/1"})
    batch.mkdir(exist_ok=True)
    (batch / "manifest.json").write_text(json.dumps({"items": items}, ensure_ascii=False), encoding="utf-8")
    return batch


def quiet(*_a, **_k):
    pass


class SuggestTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.lib = make_repo(self.tmp)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_discord_underscore_spaces_stay_in_title(self):
        s = vi.suggest_from_filename("萬_好啦_我錯了.mp3", "阿萬", self.lib)
        self.assertEqual(s["title"], "好啦 我錯了")
        self.assertEqual(s["tags"], ["阿萬"])

    def test_old_dash_format(self):
        s = vi.suggest_from_filename("萬-豹-合作片段[笑,迷因].mp3", "阿萬", self.lib)
        self.assertEqual(s["title"], "合作片段")
        self.assertEqual(s["tags"], ["阿萬", "豹子頭", "笑", "迷因"])

    def test_language_tag_aliases(self):
        cases = {"[日]": "日語", "[日文]": "日語", "[英]": "英語", "[英文]": "英語",
                 "[法]": "法語", "[法文]": "法語", "[台]": "台語", "[臺]": "台語", "[臺語]": "台語"}
        for raw, key in cases.items():
            s = vi.suggest_from_filename(f"豹-すべてできる{raw}.mp3", "豹子頭", self.lib)
            self.assertEqual(s["tags"], ["豹子頭", key], raw)
            self.assertNotIn(key, " ".join(s["notes"]))
        s = vi.suggest_from_filename("萬-說話[臺,笑].mp3", "阿萬", self.lib)
        self.assertEqual(s["tags"], ["阿萬", "台語", "笑"])

    def test_stacked_abbreviations(self):
        s = vi.suggest_from_filename("狗豹-隨時準備開搓.mp3", None, self.lib)
        self.assertEqual((s["title"], s["tags"]), ("隨時準備開搓", ["Matsuko", "豹子頭"]))
        s = vi.suggest_from_filename("鈴鼠-好.mp3", None, self.lib)
        self.assertEqual(s["tags"], ["馬鈴鼠"])
        s = vi.suggest_from_filename("豹-萬- Fear Fear.mp3", None, self.lib)
        self.assertEqual((s["title"], s["tags"]), ("Fear Fear", ["豹子頭", "阿萬"]))

    def test_unknown_head_is_title(self):
        s = vi.suggest_from_filename("貓狗大戰-開打.mp3", "阿萬", self.lib)
        self.assertEqual(s["title"], "貓狗大戰-開打")

    def test_channel_streamer_added_and_mismatch_noted(self):
        s = vi.suggest_from_filename("貓_喵喵.mp3", "阿萬", self.lib)
        self.assertEqual(s["tags"], ["阿萬", "貓下去"])
        self.assertTrue(any("不符" in n for n in s["notes"]))

    def test_tag_case_normalised(self):
        s = vi.suggest_from_filename("阿萬_x[sus].mp3", "阿萬", self.lib)
        self.assertIn("SUS", s["tags"])

    def test_path_traversal_becomes_harmless_name(self):
        s = vi.suggest_from_filename("..\\..\\evil.mp3", "阿萬", self.lib)
        f = self.lib.canonical(s["tags"], s["title"])
        self.assertNotIn("\\", f)
        self.assertNotIn("/", f)


class ApplyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.lib = make_repo(self.tmp)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def snapshot(self):
        return {p.relative_to(self.tmp).as_posix(): p.read_bytes()
                for p in sorted((self.tmp / "config").glob("*")) + sorted((self.tmp / "voices").glob("*"))}

    def prepared(self, specs):
        batch = make_batch(self.tmp, specs)
        review = vi.prepare(batch, self.lib, log=quiet, convert=False)
        return batch, review

    def approve_all(self, batch):
        r = vi.load_review(batch)
        for it in r["items"]:
            it["status"] = "approve"
        vi.save_review(batch, r)

    def test_conflict_with_existing_and_within_batch_flagged(self):
        batch, review = self.prepared([
            ("1_0", "萬_閉嘴.mp3", "阿萬", b"a"),
            ("2_0", "萬_新的.mp3", "阿萬", b"b"),
            ("3_0", "阿萬_新的.mp3", "阿萬", b"c"),
        ])
        flags = {it["key"]: it["flags"] for it in review["items"]}
        self.assertTrue(any(f.startswith("衝突：與既有") for f in flags["1_0"]))
        self.assertFalse(flags["2_0"])
        self.assertTrue(any(f.startswith("衝突：與本批") for f in flags["3_0"]))

    def test_blocked_apply_changes_nothing(self):
        batch, _ = self.prepared([("1_0", "萬_閉嘴.mp3", "阿萬", b"a")])
        self.approve_all(batch)
        before = self.snapshot()
        self.assertEqual(vi.apply(batch, execute=True, lib=vi.Library(self.tmp), log=quiet), 1)
        self.assertEqual(before, self.snapshot())

    def test_dry_run_changes_nothing(self):
        batch, _ = self.prepared([("1_0", "萬_全新.mp3", "阿萬", b"a")])
        self.approve_all(batch)
        before = self.snapshot()
        self.assertEqual(vi.apply(batch, execute=False, lib=vi.Library(self.tmp), log=quiet), 0)
        self.assertEqual(before, self.snapshot())

    def test_execute_appends_only_and_is_idempotent(self):
        batch, _ = self.prepared([("1_0", "萬_全新.mp3", "阿萬", b"new1"),
                                  ("2_0", "萬_也是新的[笑].mp3", "阿萬", b"new2"),
                                  ("3_0", "萬_待審的.mp3", "阿萬", b"new3")])
        r = vi.load_review(batch)
        r["items"][0]["status"] = r["items"][1]["status"] = "approve"
        vi.save_review(batch, r)
        old = json.loads((self.tmp / "config/voices.json").read_text(encoding="utf-8"))
        self.assertEqual(vi.apply(batch, execute=True, lib=vi.Library(self.tmp), log=quiet), 0)

        raw = (self.tmp / "config/voices.json").read_bytes()
        self.assertIn(b"\r\n", raw)
        new = json.loads(raw.decode("utf-8"))
        self.assertEqual(new[:len(old)], old)
        self.assertEqual([e["file"] for e in new[len(old):]], ["阿萬_全新.mp3", "阿萬_也是新的[笑].mp3"])
        self.assertEqual((self.tmp / "voices/阿萬_全新.mp3").read_bytes(), b"new1")
        self.assertFalse((self.tmp / "voices/阿萬_待審的.mp3").exists())
        self.assertEqual(vi.verify_library(vi.Library(self.tmp)), [])
        backups = list((self.tmp / "backup-ingest").iterdir())
        self.assertEqual(len(backups), 1)
        self.assertTrue((backups[0] / "voices.json").exists())

        snap = self.snapshot()
        self.assertEqual(vi.apply(batch, execute=True, lib=vi.Library(self.tmp), log=quiet), 0)
        self.assertEqual(snap, self.snapshot())

    def test_failure_after_write_rolls_back(self):
        batch, _ = self.prepared([("1_0", "萬_全新.mp3", "阿萬", b"new1")])
        self.approve_all(batch)
        before = self.snapshot()
        real = vi.verify_library
        calls = {"n": 0}

        def broken(lib):
            calls["n"] += 1
            return real(lib) + (["假錯誤"] if calls["n"] > 1 else [])

        vi.verify_library = broken
        try:
            with self.assertRaises(vi.ApplyError):
                vi.apply(batch, execute=True, lib=vi.Library(self.tmp), log=quiet)
        finally:
            vi.verify_library = real
        self.assertEqual(before, self.snapshot())
        self.assertFalse(any(it.get("applied") for it in vi.load_review(batch)["items"]))

    def test_orphan_file_on_disk_blocks(self):
        batch, _ = self.prepared([("1_0", "萬_全新.mp3", "阿萬", b"new1")])
        self.approve_all(batch)
        (self.tmp / "voices/阿萬_全新.mp3").write_bytes(b"someone else")
        self.assertEqual(vi.apply(batch, execute=True, lib=vi.Library(self.tmp), log=quiet), 1)
        self.assertEqual((self.tmp / "voices/阿萬_全新.mp3").read_bytes(), b"someone else")

    def test_replace_keeps_metadata_and_backs_up_audio(self):
        batch, _ = self.prepared([("1_0", "萬_閉嘴.mp3", "阿萬", b"better audio")])
        r = vi.load_review(batch)
        r["items"][0].update(status="approve", action="replace")
        vi.save_review(batch, r)
        old_json = (self.tmp / "config/voices.json").read_bytes()
        self.assertEqual(vi.apply(batch, execute=True, lib=vi.Library(self.tmp), log=quiet), 0)
        self.assertEqual((self.tmp / "config/voices.json").read_bytes(), old_json)
        self.assertEqual((self.tmp / "voices/阿萬_閉嘴.mp3").read_bytes(), b"better audio")
        bk = next((self.tmp / "backup-ingest").iterdir())
        self.assertEqual((bk / "voices/阿萬_閉嘴.mp3").read_bytes(), b"old-audio-" + "阿萬_閉嘴.mp3".encode())

    def test_rename_suggestion_resolves_conflict(self):
        batch, review = self.prepared([("1_0", "萬_閉嘴.mp3", "阿萬", b"a")])
        it = review["items"][0]
        it["title"] = vi.suggest_rename_title(it, self.lib, review)
        vi.recompute(review, self.lib, batch)
        self.assertEqual(it["file"], "阿萬_閉嘴 (2).mp3")
        self.assertFalse(vi.blocking_flags(it))


class RetagTest(unittest.TestCase):
    """補標籤：改檔名、改 id、舊 id 記入 id_prev、失敗還原。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.lib = make_repo(self.tmp)
        self.nm = load("fix_voices_naming.py", "fvn_retag")
        for k, v in (("ROOT", self.tmp), ("VOICES_DIR", self.tmp / "voices"),
                     ("VOICES_JSON", self.tmp / "config" / "voices.json"),
                     ("TAGS_JSON", self.tmp / "config" / "tags.json"),
                     ("VOTES_JSON", self.tmp / "config" / "vote-results.json"),
                     ("BACKUP_DIR", self.tmp / "backup")):
            setattr(self.nm, k, v)
        sys.modules["fix_voices_naming"] = self.nm
        self.rt = load("retag_voices.py", "retag_voices")
        self.old = json.loads((self.tmp / "config" / "voices.json").read_text(encoding="utf-8"))
        (self.tmp / "config" / "vote-results.json").write_text(
            json.dumps([{"id": self.old[0]["id"], "votes": 3}]), encoding="utf-8")

    def tearDown(self):
        sys.modules.pop("fix_voices_naming", None)
        shutil.rmtree(self.tmp)

    def retag(self, decisions):
        voices = json.loads(self.nm.VOICES_JSON.read_text(encoding="utf-8"))
        keys = {t["key"] for t in json.loads(self.nm.TAGS_JSON.read_text(encoding="utf-8"))}
        added, errors = self.rt.apply_decisions(voices, decisions, keys)
        self.assertEqual(errors, [])
        plan = self.nm.build_plan(voices)
        self.assertEqual(plan[4], [])
        return self.nm.execute(*plan[:4], quiet)

    def test_retag_renames_and_keeps_prev_id(self):
        f0 = self.old[0]["file"]
        self.retag({"日語": [f0]})
        new = json.loads(self.nm.VOICES_JSON.read_text(encoding="utf-8"))
        e = new[0]
        self.assertEqual(e["file"], "阿萬_閉嘴[日語].mp3")
        self.assertEqual(e["id_prev"], [self.old[0]["id"]])
        self.assertEqual(e["id_old"], self.old[0]["id_old"])
        self.assertNotEqual(e["id"], self.old[0]["id"])
        self.assertTrue((self.tmp / "voices" / e["file"]).is_file())
        self.assertFalse((self.tmp / "voices" / f0).exists())
        votes = json.loads(self.nm.VOTES_JSON.read_text(encoding="utf-8"))
        self.assertEqual(votes[0]["id"], e["id"])
        self.assertEqual(new[1:], self.old[1:])
        self.assertEqual(vi.verify_library(vi.Library(self.tmp)), [])
        # 再改一次：id_prev 累積，舊 id 不會被重新分配
        self.retag({"哭": [e["file"]]})
        e2 = json.loads(self.nm.VOICES_JSON.read_text(encoding="utf-8"))[0]
        self.assertEqual(e2["id_prev"], [self.old[0]["id"], e["id"]])
        self.assertIn(self.old[0]["id"], vi.Library(self.tmp).ids)

    def test_unknown_tag_or_file_rejected(self):
        _, errors = self.rt.apply_decisions(self.old, {"火星語": [self.old[0]["file"]],
                                                       "日語": ["不存在.mp3"]}, {"日語"})
        self.assertEqual(len(errors), 2)

    def test_rollback_on_failure(self):
        voices = json.loads(self.nm.VOICES_JSON.read_text(encoding="utf-8"))
        self.rt.apply_decisions(voices, {"日語": [voices[0]["file"], voices[2]["file"]]}, {"日語"})
        plan = self.nm.build_plan(voices)
        # 第二個更名的目標被人搶先放了檔案 → 必須整批還原
        (self.tmp / "voices" / plan[3][1][1]).write_bytes(b"intruder")
        before = (self.tmp / "config" / "voices.json").read_bytes()
        with self.assertRaises(FileExistsError):
            self.nm.execute(*plan[:4], quiet)
        self.assertEqual((self.tmp / "config" / "voices.json").read_bytes(), before)
        self.assertTrue((self.tmp / "voices" / self.old[0]["file"]).is_file())
        self.assertEqual((self.tmp / "voices" / plan[3][1][1]).read_bytes(), b"intruder")


def msg(mid, author, content="", attachments=()):
    return SimpleNamespace(id=mid, author=SimpleNamespace(id=author), content=content,
                           attachments=list(attachments))


ME, BOT, OTHER = 1, 2, 3


class MarkerTest(unittest.TestCase):
    allowed = {ME, BOT}

    def run_sel(self, history_oldest_first, from_start=False):
        msgs, marker = df.select_new_messages(list(reversed(history_oldest_first)),
                                              self.allowed, BOT, from_start)
        return (None if msgs is None else [m.id for m in msgs]), marker

    def test_manual_marker(self):
        h = [msg(10, OTHER), msg(11, ME, df.MARKER), msg(12, OTHER), msg(13, OTHER)]
        self.assertEqual(self.run_sel(h)[0], [12, 13])

    def test_latest_marker_wins(self):
        h = [msg(10, ME, df.MARKER), msg(11, OTHER), msg(12, ME, df.MARKER), msg(13, OTHER)]
        self.assertEqual(self.run_sel(h)[0], [13])

    def test_marker_by_stranger_ignored(self):
        h = [msg(10, ME, df.MARKER), msg(11, OTHER), msg(12, OTHER, df.MARKER), msg(13, OTHER)]
        self.assertEqual(self.run_sel(h)[0], [11, 12, 13])

    def test_bot_marker_cursor_catches_posts_during_download(self):
        # 游標停在 11；12 是下載途中投稿、比 bot 標記 (13) 早
        h = [msg(10, OTHER), msg(11, OTHER), msg(12, OTHER),
             msg(13, BOT, f"{df.MARKER}\n-# 至 https://discord.com/channels/1/2/11"), msg(14, OTHER)]
        self.assertEqual(self.run_sel(h)[0], [12, 14])

    def test_no_marker(self):
        h = [msg(10, OTHER), msg(11, OTHER)]
        self.assertEqual(self.run_sel(h), (None, None))
        self.assertEqual(self.run_sel(h, from_start=True)[0], [10, 11])

    def test_marker_must_be_first_line_exactly(self):
        h = [msg(10, ME, "好 " + df.MARKER), msg(11, OTHER)]
        self.assertEqual(self.run_sel(h), (None, None))

    def test_safe_filenames(self):
        self.assertEqual(df.safe_component(".."), "_")
        name = df.attachment_filename(5, 0, "..\\..\\a:b?.MP3")
        self.assertNotIn("\\", name)
        self.assertNotIn("/", name)
        self.assertTrue(name.startswith("5_0_") and name.endswith(".mp3"))

    def test_original_name_uses_title(self):
        att = SimpleNamespace(filename="-.mp3", title="豹-優嘎搭")
        self.assertEqual(df.original_name(att), "豹-優嘎搭.mp3")
        att = SimpleNamespace(filename="voice.ogg", title=None)
        self.assertEqual(df.original_name(att), "voice.ogg")

    def test_only_locked_posts_skipped_by_default(self):
        # 「已關閉」多半是 Discord 自動關閉（沒人回覆），預設照常下載；只有鎖定才略過
        ch = SimpleNamespace(name="forum")
        post = lambda arch, lock: SimpleNamespace(name="p", archived=arch, locked=lock)
        args = SimpleNamespace(skip_closed=False, include_locked=False)
        self.assertEqual(df.closed_states(ch, ch), [])
        self.assertIsNone(df.skip_reason(args, df.closed_states(ch, post(False, False))))
        self.assertIsNone(df.skip_reason(args, df.closed_states(ch, post(True, False))))
        self.assertEqual(df.skip_reason(args, df.closed_states(ch, post(True, True))), "已鎖定")
        args.skip_closed = True
        self.assertEqual(df.skip_reason(args, ["已關閉"]), "已關閉")
        args.skip_closed, args.include_locked = False, True
        self.assertIsNone(df.skip_reason(args, ["已關閉", "已鎖定"]))

    def test_streamer_matching(self):
        st = ["阿萬", "貓下去", "鼠ki雅", "馬鈴鼠"]
        self.assertEqual(df.match_streamer("阿萬投稿區", 1, {}, st), "阿萬")
        self.assertIsNone(df.match_streamer("綜合", 1, {}, st))
        self.assertEqual(df.match_streamer("綜合", 1, {"綜合": "貓下去"}, st), "貓下去")


@unittest.skipUnless(importlib.util.find_spec("discord"), "需要 discord.py")
class FetchChannelsTest(unittest.TestCase):
    # 999 代表 discord.py 不認得的類型（實際遇到的是伺服器的類型 20 頻道）
    RAW = [{"id": "1", "type": 4, "name": "投稿分類", "position": 0},
           {"id": "2", "type": 0, "name": "投稿區", "position": 1, "parent_id": "1"},
           {"id": "3", "type": 999, "name": "server-hub", "position": 2},
           {"id": "4", "type": 999, "name": "分類內新類型", "position": 3, "parent_id": "1"}]

    def test_unknown_channel_type_is_skipped(self):
        import discord
        raw = self.RAW

        class Guild:
            id = 9

            async def fetch_channels(self):
                raise discord.InvalidData("Unknown channel type 999")

        class Http:
            async def get_all_guild_channels(self, guild_id):
                return raw

        guild, logs = Guild(), []
        guild._state = SimpleNamespace(http=Http())
        channels = asyncio.run(df.fetch_guild_channels(guild, 1, logs.append))
        self.assertEqual([c.id for c in channels], [1, 2])
        target, kids = df.target_channels(channels, 1)
        self.assertEqual((target.id, [c.id for c in kids]), (1, [2]))
        self.assertIn("不影響下載", logs[0])
        self.assertIn("不會下載", logs[1])


@unittest.skipUnless(shutil.which("ffmpeg"), "需要 ffmpeg")
class ConvertTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def tone(self, path, fmt_args=()):
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=f=440:d=1",
                        *fmt_args, str(path)], check=True)

    def run_conv(self, inp, out):
        return subprocess.run([sys.executable, str(SCRIPTS / "轉檔v3.py"), "-i", str(inp), "-o", str(out)],
                              capture_output=True, text=True, encoding="utf-8", errors="replace")

    def test_same_stem_different_ext_aborts(self):
        inp = self.tmp / "in"
        inp.mkdir()
        self.tone(inp / "a.wav")
        self.tone(inp / "a.ogg")
        p = self.run_conv(inp, self.tmp / "out")
        self.assertNotEqual(p.returncode, 0)
        self.assertFalse((self.tmp / "out" / "a.mp3").exists())

    def test_ogg_converts_and_no_part_left(self):
        inp = self.tmp / "in"
        inp.mkdir()
        self.tone(inp / "voice.ogg")
        p = self.run_conv(inp, self.tmp / "out")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertTrue((self.tmp / "out" / "voice.mp3").stat().st_size > 0)
        self.assertEqual(list((self.tmp / "out").glob("*.part")), [])

    def test_failure_gives_nonzero_exit(self):
        inp = self.tmp / "in"
        inp.mkdir()
        (inp / "broken.mp3").write_bytes(b"not audio at all")
        p = self.run_conv(inp, self.tmp / "out")
        self.assertNotEqual(p.returncode, 0)
        self.assertFalse((self.tmp / "out" / "broken.mp3").exists())


if __name__ == "__main__":
    unittest.main()
