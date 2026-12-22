"""となりに新しいファイルを作るプラグイン。元のファイルを変えないこと・失敗したら作りかけを残さないこと。"""
import os
import unittest

from support import FFMPEG, FFPROBE, TOOLS, FolderCase, broken_ffmpeg, disk_full, load, needs_ffmpeg, video

X264 = ["-c:v", "libx264", "-preset", "ultrafast"]


class NewFileChecks:
    """どのプラグインにも、同じ確かめをする(この部品だけでは、実行されない)"""
    module_name = ""

    def setUp(self):
        super().setUp()
        self.module = load(self.module_name)
        self.src = self.put(video(), "番組.mkv")
        self.before = self.snapshot()

    def run_plugin(self, should_stop=lambda: False):
        """動かして、失敗の理由を返す(うまくいったら空)"""
        raise NotImplementedError

    def assert_nothing_left(self, message, **kwargs):
        self.assertRegex(self.run_plugin(**kwargs), message)
        self.assertEqual(self.snapshot(), self.before)

    def test_success(self):
        """元のファイルは変わらず、新しいファイルが1つだけできる"""
        self.assertEqual(self.run_plugin(), "")
        after = self.snapshot()
        self.assertEqual(after.pop("番組.mkv"), self.before["番組.mkv"])
        self.assertEqual(len(after), 1, after)

    def test_ffmpeg_failure(self):
        """ffmpeg が途中で失敗した"""
        with broken_ffmpeg(self.module, "build_command"):
            self.assert_nothing_left(".")

    def test_disk_full(self):
        """空き容量が足りない"""
        with disk_full():
            self.assert_nothing_left("空き")

    def test_stopped(self):
        """中止した"""
        self.assert_nothing_left("中止", should_stop=lambda: True)


@needs_ffmpeg
class Balance(NewFileChecks, FolderCase):
    """左右の音量差を直す"""
    module_name = "audio_balance_fix_plugin"

    def run_plugin(self, should_stop=lambda: False, **options):
        try:
            self.result = self.module.process_file(self.src, TOOLS, options, should_stop=should_stop)
            return ""
        except self.module.ToolError as error:
            return str(error)

    def test_sides_become_even(self):
        """できたファイルの1本目は、左右の差がほとんど無い"""
        self.run_plugin()
        left, right = self.module.measure(FFMPEG, self.path("番組_左右補正.mkv"))
        self.assertLess(abs(left[0] - right[0]), 1.0)

    def test_check_only(self):
        """「調べるだけ」は、何も書かない"""
        self.run_plugin(check_only=True)
        self.assertEqual(self.result["tag"], "warn")
        self.assertEqual(self.snapshot(), self.before)

    def test_even_file_is_skipped(self):
        """左右がそろっている動画には、何もしない"""
        self.src = self.put(video(left=0.3, right=0.3), "番組.mkv")
        self.before = self.snapshot()
        self.run_plugin()
        self.assertEqual(self.result["tag"], "skip")
        self.assertEqual(self.snapshot(), self.before)


class RepairChecks(NewFileChecks):
    module_name, mode = "video_repair_plugin", ""

    def run_plugin(self, should_stop=lambda: False):
        try:
            self.final, _text = self.module.repair(FFMPEG, FFPROBE, self.src, self.mode, "mkv", X264, should_stop=should_stop)
            return ""
        except self.module.RepairError as error:
            return str(error)

    def test_second_run_does_not_overwrite(self):
        """もう一度やっても、前にできたファイルを上書きしない"""
        self.run_plugin()
        first = self.final
        self.run_plugin()
        self.assertNotEqual(self.final, first)
        self.assertEqual(len(self.snapshot()), 3)


@needs_ffmpeg
class RepairEncode(RepairChecks, FolderCase):
    """壊れた動画を直す(エンコードしなおす)"""
    mode = "encode"

    def test_damaged_file(self):
        """途中が壊れた動画でも、最後まで行って、長さがほぼ同じものができる"""
        self.src = self.put(video(seconds=30), "番組.mkv")          # 短すぎる mkv は、壊れた所から先の目印が無い
        with open(self.src, "r+b") as f:
            f.seek(os.path.getsize(self.src) // 2)
            f.write(b"\x00" * 3000)
        self.assertEqual(self.run_plugin(), "")
        self.assertAlmostEqual(self.module.probe(FFPROBE, self.final)["duration"], 30.0, delta=0.5)


@needs_ffmpeg
class RepairRemux(RepairChecks, FolderCase):
    """壊れた動画を直す(入れなおすだけ)"""
    mode = "remux"


@needs_ffmpeg
class CombFix(NewFileChecks, FolderCase):
    """縞(コーミング)を直す"""
    module_name = "comb_fix"

    def run_plugin(self, should_stop=lambda: False, mode="deint30", order="tff"):
        ok, self.text = self.module.fix_one(FFMPEG, FFPROBE, self.src, self.path("番組_縞なし.mkv"), mode, order, "", 30,
                                            False, set(), should_stop=should_stop)
        return "" if ok else self.text

    def test_auto_leaves_clean_video(self):
        """「自動で見分ける」は、縞の無い動画を、作りなおさない"""
        self.assertEqual(self.run_plugin(mode="auto", order="auto"), "")
        self.assertIn("何もしていません", self.text)
        self.assertEqual(self.snapshot(), self.before)


if __name__ == "__main__":
    unittest.main()
