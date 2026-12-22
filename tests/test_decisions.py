"""計算と見分けかた。ffmpeg を使わずに、決まった入力から、決まった答えが出ること。"""
import os
import unittest
from unittest import mock

from support import FolderCase, load

INF = float("-inf")


class BalanceGain(unittest.TestCase):
    """左右の音量差: どちらを、どれだけ上げるか"""

    def test_cases(self):
        decide = load("audio_balance_fix_plugin").decide_gain
        for left, right, side, gain in (
                ((-30, -20), (-20, -10), "L", 10.0),          # 左が小さい
                ((-20, -10), (-30, -20), "R", 10.0),          # 右が小さい
                ((-20, -10), (-20.5, -10), "", 0.0),          # 差が 1 dB より小さい
                ((-40, -5), (-10, -1), "L", 8.0),             # 音割れを避けて、途中で止める
                ((-90, -80), (-20, -10), "L", 40.0),          # 上限
                ((INF, INF), (-20, -10), "", 0.0),            # 片方が無音
                ((INF, INF), (INF, INF), "", 0.0)):           # 両方が無音
            with self.subTest(left=left, right=right):
                self.assertEqual(decide(left, right)[:2], (side, gain))


class AudioLead(unittest.TestCase):
    """音声の並び: 音声が、映像よりどれだけ手前に置かれているか"""

    def test_cases(self):
        lead = load("interleave_fix_plugin").max_audio_lead
        self.assertEqual(lead([("video", 0), ("audio", 0), ("video", 1), ("audio", 1)]), 0)
        self.assertEqual(lead([("video", 0), ("audio", 0), ("audio", 20), ("video", 1), ("video", 20)]), 20)
        self.assertEqual(lead([("audio", 0), ("audio", 50)]), 0)              # 映像が無い


class CombDecide(unittest.TestCase):
    """縞: 素材の見分け"""

    def test_cases(self):
        decide = load("comb_fix").decide
        base = {"tff": 0, "bff": 0, "prog": 0, "undet": 0, "rep_none": 0, "rep_top": 0, "rep_bottom": 0}
        for stats, kind, order in (
                ({"prog": 1000}, "none", "tff"),
                ({"tff": 900, "prog": 100}, "deint60", "tff"),
                ({"bff": 900, "prog": 100}, "deint60", "bff"),
                ({"tff": 400, "prog": 600, "rep_top": 200, "rep_bottom": 200}, "ivtc", "tff"),
                ({"tff": 100, "bff": 100, "prog": 800}, "none", "tff"),       # ノイズで半々に出たもの
                ({}, "deint60", "tff")):                                      # 調べられなかった
            with self.subTest(stats=stats):
                self.assertEqual(decide({**base, **stats})[:2], (kind, order))


class PlexNames(FolderCase):
    """PLEX用の名前・話数・番組情報"""

    def setUp(self):
        super().setUp()
        self.p = load("plex_format_plugin")

    def plan(self, **changes):
        plan = {"path": self.path("a.mkv"), "show": "架空の番組", "title": "架空の番組 #27", "season": 1, "episode": 27,
                "date": "2026-10-05", "description": "", "manual": False}
        return {**plan, **changes}

    def test_episode_number(self):
        for text, number in (("番組 #12", 12), ("番組 ＃１", 1), ("番組 第3話", 3), ("番組 5話", 5), ("番組 #1-8", 1), ("番組 2026", None)):
            with self.subTest(text=text):
                self.assertEqual(self.p.episode_number(text), number)

    def test_iso_date(self):
        for text, date in (("2026/10/5", "2026-10-05"), ("20261005", "2026-10-05"), ("2026/13/01", ""), ("", "")):
            with self.subTest(text=text):
                self.assertEqual(self.p.iso_date(text), date)

    def test_season_split(self):
        """26話ごとに区切ると、#27 はシーズン2の第1話。手で直した行は、そのまま"""
        self.assertEqual(self.p.season_episode(self.plan(), 26), (2, 1))
        self.assertEqual(self.p.season_episode(self.plan(manual=True), 26), (1, 27))
        self.assertEqual(self.p.season_episode(self.plan(episode=None), 26), (1, None))

    def test_output_name(self):
        name = self.p.output_name
        self.assertEqual(name(self.plan(), "plex"), "架空の番組 - S01E27.mkv")
        self.assertEqual(name(self.plan(episode=None), "plex"), "架空の番組 - 2026-10-05.mkv")
        self.assertEqual(name(self.plan(), "keep"), "a.mkv")

    def test_forbidden_characters(self):
        """名前に使えない文字があっても、保存先の外に出ない"""
        path = self.p.output_path(self.plan(show="../a:b", title='c/d?"'), self.dir, "title")
        self.assertEqual(os.path.commonpath([self.dir, os.path.normpath(path)]), self.dir)
        self.assertFalse(set('/\\:*?"<>|') & set(os.path.basename(path)))

    def test_csv(self):
        """本体が作る csv(タブ区切り)を、どの文字コードでも読める"""
        line = "\t".join(("a.m2ts", "架空の番組 #1", "2026/10/05", "21:00", "架空の局", "#1「はじまり」", "番組情報 くわしい説明"))
        for encoding in ("utf-8-sig", "utf-16", "cp932"):
            with self.subTest(encoding=encoding):
                with open(self.path("a.csv"), "w", encoding=encoding) as f:
                    f.write(line + "\n")
                info = self.p.read_csv_info(self.path("a.csv"))
                self.assertEqual((info["program"], info["detail"]), ("架空の番組 #1", "くわしい説明"))
                self.assertEqual(self.p.title_and_description(info), ("#1「はじまり」", "くわしい説明"))
        self.assertIsNone(self.p.read_csv_info(self.path("無い.csv")))

    def test_summary_is_not_overwritten(self):
        """手で書いた .summary があれば、書きかえない"""
        path = self.path("a.summary")
        self.assertTrue(self.p.write_summary(path, "はじめの文"))
        self.assertFalse(self.p.write_summary(path, "別の文"))
        with open(path, encoding="utf-8") as f:
            self.assertEqual(f.read(), "はじめの文")


class DropCheck(FolderCase):
    """録画の傷を調べる: TS の通し番号の飛びを数える"""

    @staticmethod
    def packet(number, pid=0x100, flags=0, scramble=0):
        return bytes([0x47, flags | pid >> 8, pid & 0xFF, scramble | 0x10 | number & 15]) + bytes(184)

    def scan(self, packets):
        with open(self.path("a.ts"), "wb") as f:
            f.write(b"".join(packets))
        before = self.snapshot()
        result = load("ts_drop_check_plugin").scan_ts(self.path("a.ts"), {0x100: "video"})
        self.assertEqual(self.snapshot(), before)                          # 読むだけ
        return result["counts"], result

    def test_clean(self):
        counts, result = self.scan([self.packet(n) for n in range(100)])
        self.assertEqual((result["packets"], sum(counts.values())), (100, 0))

    def test_missing_packets(self):
        counts, _ = self.scan([self.packet(n) for n in range(100) if n not in (50, 51, 52)])
        self.assertEqual(counts["video"], 3)

    def test_repeated_packet_is_allowed(self):
        """同じパケットが1回だけ続くのは、決まりで許されている"""
        counts, _ = self.scan([self.packet(n) for n in sorted([*range(100), 50])])
        self.assertEqual(counts["video"], 0)

    def test_error_and_scramble(self):
        packets = [self.packet(n) for n in range(100)]
        packets[40] = self.packet(40, flags=0x80)
        packets[60] = self.packet(60, scramble=0x80)
        counts, _ = self.scan(packets)
        self.assertEqual((counts["error"], counts["scrambled"], counts["video"]), (1, 1, 0))

    def test_garbage_in_the_middle(self):
        """途中にごみが入っていても、その先まで調べる"""
        _, result = self.scan([*(self.packet(n) for n in range(50)), b"garbage", *(self.packet(n) for n in range(50, 100))])
        self.assertEqual((result["packets"], result["sync_lost"]), (100, 1))

    def test_not_ts(self):
        with self.assertRaises(load("ts_drop_check_plugin").ToolError):
            self.scan([b"not a ts" * 500])


class DiscRescue(FolderCase):
    """読みにくいディスクを救い出す(ふつうのファイルを、ディスクのかわりに読む)"""

    def setUp(self):
        super().setUp()
        self.d = load("disc_rescue_plugin")
        self.data = b"".join(bytes([n % 251 + 1]) * self.d.SECTOR for n in range(200))
        with open(self.path("disc.bin"), "wb") as f:
            f.write(self.data)

    def rescue(self, bad=(), **kwargs):
        device = self.d.FileDevice(self.path("disc.bin"), bad)
        self.addCleanup(device.close)
        states = self.d.rescue(device, self.path("out.iso"), retries=1, **kwargs)
        with open(self.path("out.iso"), "rb") as f:
            return states, f.read()

    def test_healthy_disc(self):
        self.assertEqual(self.rescue()[1], self.data)

    def test_bad_sectors_then_resume(self):
        """読めない所だけが 0 で残り、続きからやると、そこだけが埋まる"""
        with mock.patch.object(self.d.time, "sleep"):
            states, iso = self.rescue(bad=(70, 71))
        size = self.d.SECTOR
        self.assertEqual([n for n, s in enumerate(states) if s == self.d.BAD], [70, 71])
        self.assertEqual(iso, self.data[:70 * size] + bytes(2 * size) + self.data[72 * size:])
        states = self.d.load_map(self.path("out.iso.rescue.json"), 200)
        self.assertEqual(self.rescue(states=states, only=[(70, 72)])[1], self.data)


class CmTime(unittest.TestCase):
    """CMを収集する: 時刻の読みかた"""

    def test_parse_time(self):
        parse = load("cm_collector_plugin").parse_time
        for text, seconds in (("1:02:03.5", 3723.5), ("12:34", 754), ("95.5", 95.5), ("１：００", 60), ("あ", None), ("1:2:3:4", None), ("", None)):
            with self.subTest(text=text):
                self.assertEqual(parse(text), seconds)


class DvdParts(unittest.TestCase):
    """DVD の ISO: 再生時間とファイル名"""

    def test_cell_seconds(self):
        seconds = load("dvd_iso_encode_plugin")._cell_seconds
        self.assertEqual(seconds(bytes([0x01, 0x02, 0x03, 0x40 | 0x05])), 3723.2)       # 25コマ
        self.assertAlmostEqual(seconds(bytes([0, 0x10, 0, 0xC0])), 600.6)                # 30コマ

    def test_safe_name(self):
        safe = load("dvd_iso_encode_plugin").safe_name
        self.assertEqual(safe("a/b:c?"), "a_b_c_")
        for name in ("CON", "...", ""):
            self.assertNotIn(safe(name), ("CON", "...", ""))


if __name__ == "__main__":
    unittest.main()
