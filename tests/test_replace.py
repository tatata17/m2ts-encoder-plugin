"""元のファイルを置きかえるプラグイン。どこで失敗しても、元のファイルが、元の名前・元の中身で残ること。"""
import os
import unittest
from unittest import mock

from support import FFMPEG, FFPROBE, TOOLS, FolderCase, broken_ffmpeg, disk_full, load, needs_ffmpeg, rename_fails_for, video


class ReplaceChecks:
    """3つのプラグインに、同じ確かめをする(この部品だけでは、実行されない)"""
    module_name = error_name = command_name = temp_mark = ""

    def setUp(self):
        super().setUp()
        self.module = load(self.module_name)
        self.error = getattr(self.module, self.error_name)
        self.src = self.put(video(), "番組.mkv")
        self.before = self.snapshot()

    def run_plugin(self, **kwargs):
        raise NotImplementedError

    def assert_untouched(self, message=""):
        """失敗して、フォルダの中が、始める前とまったく同じ(作りかけも残っていない)"""
        with self.assertRaisesRegex(self.error, message):
            self.run_plugin()
        self.assertEqual(self.snapshot(), self.before)

    def test_success_keeps_original_as_old(self):
        """うまくいったら、元のファイルは「名前.old」に、そのまま残る"""
        self.run_plugin()
        after = self.snapshot()
        self.assertEqual(set(after), {"番組.mkv", "番組.mkv.old"})
        self.assertEqual(after["番組.mkv.old"], self.before["番組.mkv"])
        self.assertNotEqual(after["番組.mkv"], self.before["番組.mkv"])

    def test_existing_old_is_not_overwritten(self):
        """前に残した「名前.old」があれば、上書きせずに「.old1」にする"""
        with open(self.path("番組.mkv.old"), "wb") as f:
            f.write(b"older")
        older = self.snapshot()["番組.mkv.old"]
        self.run_plugin()
        after = self.snapshot()
        self.assertEqual(after["番組.mkv.old"], older)
        self.assertEqual(after["番組.mkv.old1"], self.before["番組.mkv"])

    def test_ffmpeg_failure(self):
        """ffmpeg が途中で失敗した"""
        with broken_ffmpeg(self.module, self.command_name):
            self.assert_untouched()

    def test_swap_failure(self):
        """最後の名前の入れかえに失敗した(ほかのソフトが使っている、など)"""
        with rename_fails_for(self.temp_mark):
            self.assert_untouched("ファイルを扱えませんでした")

    def test_disk_full(self):
        """空き容量が足りない"""
        with disk_full():
            self.assert_untouched("空き容量が足りません")

    def test_stopped(self):
        """中止した"""
        with self.assertRaisesRegex(self.error, "中止"):
            self.run_plugin(should_stop=lambda: True)
        self.assertEqual(self.snapshot(), self.before)

    def test_not_a_video(self):
        """動画ではないファイル"""
        with open(self.src, "wb") as f:
            f.write(b"this is not a video" * 100)
        self.before = self.snapshot()
        self.assert_untouched()


@needs_ffmpeg
class MonoBilingual(ReplaceChecks, FolderCase):
    """モノラル二か国語に直す"""
    module_name, error_name, command_name, temp_mark = "mono_bilingual_fix_plugin", "FixError", "build_command", ".monofix."

    def run_plugin(self, **kwargs):
        return self.module.fix_file(self.src, FFMPEG, FFPROBE, **kwargs)

    def test_result_has_three_audio_tracks(self):
        """音声が、主音声(モノラル)・副音声(モノラル)・主/副(ステレオ)の3本になる"""
        self.run_plugin()
        audio = [s for s in self.module.probe(FFPROBE, self.src)["streams"] if s["codec_type"] == "audio"]
        self.assertEqual([s["channels"] for s in audio], [1, 1, 2])
        self.assertEqual([s["tags"]["title"] for s in audio], ["主音声", "副音声", "主/副"])

    def test_already_fixed_is_refused(self):
        """もう直してあるファイルは、もう一度直さない"""
        self.run_plugin()
        self.before = self.snapshot()
        self.assert_untouched("すでに直っています")

    def test_bad_result_is_not_used(self):
        """できたファイルが、確かめで不合格だった"""
        with mock.patch.object(self.module, "verify", side_effect=self.module.FixError("長さが違います")):
            self.assert_untouched("長さが違います")

    def test_mp4(self):
        """mp4 でも直せる"""
        self.src = self.put(video(".mp4"), "番組.mp4")
        self.run_plugin()
        audio = [s for s in self.module.probe(FFPROBE, self.src)["streams"] if s["codec_type"] == "audio"]
        self.assertEqual([s["channels"] for s in audio], [1, 1, 2])


@needs_ffmpeg
class Interleave(ReplaceChecks, FolderCase):
    """音声の並びを直す(元のファイルと置きかえる、の設定)"""
    module_name, error_name, command_name, temp_mark = "interleave_fix_plugin", "ToolError", "remux_command", ".fixing."

    def run_plugin(self, mode="all", replace=True, **kwargs):
        return self.module.process_file(self.src, TOOLS, {"mode": mode, "replace": replace}, **kwargs)

    def test_check_only_changes_nothing(self):
        """「調べるだけ」は、直したほうがよいファイルでも、何も書かない"""
        with mock.patch.object(self.module, "check_file", return_value=(30.0, 3.0)):
            self.assertEqual(self.run_plugin(mode="check")["tag"], "warn")
        self.assertEqual(self.snapshot(), self.before)

    def test_healthy_file_is_skipped(self):
        """「必要なものだけ直す」は、問題の無いファイルに、さわらない"""
        self.assertEqual(self.run_plugin(mode="need")["tag"], "skip")
        self.assertEqual(self.snapshot(), self.before)

    def test_new_file_mode(self):
        """置きかえない設定では、元はそのまま、となりに「名前_fixed」ができる。同じ名前があれば、作らない"""
        self.run_plugin(replace=False)
        after = self.snapshot()
        self.assertEqual(set(after), {"番組.mkv", "番組_fixed.mkv"})
        self.assertEqual(after["番組.mkv"], self.before["番組.mkv"])
        with self.assertRaisesRegex(self.error, "すでにあります"):
            self.run_plugin(replace=False)
        self.assertEqual(self.snapshot(), after)


@needs_ffmpeg
class PlexInPlace(ReplaceChecks, FolderCase):
    """PLEX用に整形する(保存先を決めずに、元の場所で整える)"""
    module_name, error_name, command_name, temp_mark = "plex_format_plugin", "FormatError", "build_command", ".plexfmt."

    def run_plugin(self, dest="", mode="keep", **kwargs):
        plan = self.module.make_plan(self.src, FFPROBE)
        return self.module.format_file(plan, FFMPEG, FFPROBE, dest, mode, **kwargs)

    def test_bad_result_is_not_used(self):
        """できたファイルが、確かめで不合格だった"""
        with mock.patch.object(self.module, "verify", side_effect=self.module.FormatError("本数が違います")):
            self.assert_untouched("本数が違います")

    def test_destination_leaves_original(self):
        """保存先があるときは、元のファイルにさわらない。同じ名前のものがあれば、上書きしない"""
        target, backup = self.run_plugin(dest=self.path("保存先"), mode="title")
        self.assertIsNone(backup)
        self.assertTrue(os.path.isfile(target))
        after = self.snapshot()
        self.assertEqual(after["番組.mkv"], self.before["番組.mkv"])
        with self.assertRaisesRegex(self.error, "すでにあります"):
            self.run_plugin(dest=self.path("保存先"), mode="title")
        self.assertEqual(self.snapshot(), after)


if __name__ == "__main__":
    unittest.main()
