"""テストの共通の土台。プラグインを、画面を出さずに読みこみ、試すための短い動画を作る。

・tkinter(画面)は使わない。確かめるのは、画面を使わない部分(調べる・直す・置きかえる)だけ。
・テストが作るファイルは、すべて一時フォルダの中。終わったら、フォルダごと消す。
・diga_plugin.py と diga_keyregen_plugin.py は、読みこまない・実行しない・書きかえない。
"""
import atexit
import hashlib
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from collections import namedtuple
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
FFMPEG, FFPROBE = shutil.which("ffmpeg"), shutil.which("ffprobe")
TOOLS = {"ffmpeg": FFMPEG, "ffprobe": FFPROBE}
if os.environ.get("REQUIRE_FFMPEG") and not (FFMPEG and FFPROBE):      # 自動実行で、気づかないまま、とばさないように
    raise RuntimeError("ffmpeg / ffprobe が見つかりません")
needs_ffmpeg = unittest.skipUnless(FFMPEG and FFPROBE, "ffmpeg / ffprobe が、PATH にありません")

SANDBOX = tempfile.mkdtemp(prefix="m2ts_plugin_test_")
atexit.register(shutil.rmtree, SANDBOX, ignore_errors=True)
tempfile.tempdir = SANDBOX
sys.dont_write_bytecode = True
_loaded, _videos = {}, {}
_real_rename = os.rename


def load(name):
    """プラグイン(name.py)を読みこむ。本体からの呼び出し(register)は、しない"""
    if name.startswith("diga"):
        raise RuntimeError("DIGA 関連のプラグインは、テストでは読みこまない")
    if name not in _loaded:
        spec = importlib.util.spec_from_file_location(name, str(ROOT / (name + ".py")))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _loaded[name] = module
    return _loaded[name]


def video(ext=".mkv", left=0.5, right=0.05, seconds=3):
    """試すための動画(映像1本 + ステレオの音声1本)。同じ条件のものは、1回だけ作って使いまわす"""
    key = (ext, left, right, seconds)
    if key not in _videos:
        path = os.path.join(SANDBOX, f"source{len(_videos)}{ext}")
        sound = f"aevalsrc={left}*sin(2*PI*440*t)|{right}*sin(2*PI*660*t):s=48000:d={seconds}"
        subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=s=320x240:r=30000/1001:d={seconds}",
                        "-f", "lavfi", "-i", sound, "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                        "-c:a", "aac", path], check=True, stdin=subprocess.DEVNULL)
        _videos[key] = path
    return _videos[key]


def disk_full():
    """空き容量が、ほとんど無いことにする"""
    return mock.patch("shutil.disk_usage", lambda _path: namedtuple("usage", "total used free")(100, 90, 10))


def rename_fails_for(mark):
    """名前に mark を含むファイル(作りかけのファイル)の名前を変えようとすると、失敗することにする"""
    def rename(src, dst, **kwargs):
        if mark in os.path.basename(src):
            raise PermissionError(13, "ほかのソフトが使っています(テスト)", src)
        return _real_rename(src, dst, **kwargs)
    return mock.patch("os.rename", rename)


def broken_ffmpeg(module, name):
    """module.name(ffmpeg の引数を作る関数)に細工して、途中まで書いたところで ffmpeg が失敗したことにする"""
    real = getattr(module, name)

    def make(*args, **kwargs):
        made = real(*args, **kwargs)
        cmd = made[0] if isinstance(made, tuple) else made
        with open(cmd[-1], "wb") as f:
            f.write(b"half")                                       # 作りかけのファイル
        cmd[1:1] = ["-no_such_option_for_test", "1"]
        return made
    return mock.patch.object(module, name, make)


class FolderCase(unittest.TestCase):
    """1項目ごとに、空の一時フォルダを使うテスト"""

    def setUp(self):
        self.dir = tempfile.mkdtemp(dir=SANDBOX)
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def path(self, name):
        return os.path.join(self.dir, name)

    def put(self, source, name):
        """source を、フォルダの中に name で置く。戻り値はパス"""
        return shutil.copyfile(source, self.path(name))

    def snapshot(self):
        """フォルダの中の {ファイル名: 中身の SHA-256}"""
        found = {}
        for folder, _dirs, files in os.walk(self.dir):
            for name in files:
                full = os.path.join(folder, name)
                found[os.path.relpath(full, self.dir)] = hashlib.sha256(Path(full).read_bytes()).hexdigest()
        return found
