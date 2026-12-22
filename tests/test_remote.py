"""スマホから操作する: 削除してよいものだけを消すこと・取ってきたものを確かめること。通信はしない。"""
import hashlib
import io
import json
import os
import types
import unittest
import zipfile
from unittest import mock

from support import FolderCase, load


class RemoteDelete(FolderCase):
    """スマホからの、変換済みの録画の削除"""

    def setUp(self):
        super().setUp()
        self.r = load("remote_control_plugin")
        self.recording = self.path("録画.m2ts")
        with open(self.recording, "wb") as f:
            f.write(b"recording")
        self.row = {"path": self.recording, "converted": True}
        self.app = types.SimpleNamespace(
            row_data={"1": self.row}, tree=mock.MagicMock(), status_var=mock.MagicMock(), encoding_running=False,
            _converted_file_exists_now=lambda data: True, _is_recording_row=lambda data: True, delete_to_bin=lambda: False)
        self.module = types.SimpleNamespace(delete_file=mock.MagicMock())
        self.settings = {self.r.SETTINGS_PREFIX + "allow_delete": "1"}

    def bridge(self):
        return self.r.Bridge(types.SimpleNamespace(app=self.app, settings=self.settings, log=lambda text: None), self.module)

    def delete(self):
        bridge = self.bridge()
        with mock.patch.object(bridge, "_busy_check"):
            return bridge.delete(["1"])

    def assert_kept(self):
        self.assertTrue(os.path.exists(self.recording))
        self.assertIn("1", self.app.row_data)

    def test_not_allowed(self):
        """PC の側で許していなければ、消さない(はじめは、許していない)"""
        self.settings.clear()
        with self.assertRaises(self.r.ApiError):
            self.delete()
        self.assert_kept()

    def test_allowed(self):
        self.assertEqual(self.delete()["deleted"], 1)
        self.assertFalse(os.path.exists(self.recording))

    def test_not_converted(self):
        """変換していない録画は、消さない"""
        self.row["converted"] = False
        self.assertEqual(self.delete()["skipped_count"], 1)
        self.assert_kept()

    def test_converted_file_is_gone(self):
        """「変換済み」の印があっても、変換後のファイルがもう無ければ、消さない"""
        self.app._converted_file_exists_now = lambda data: False
        self.assertEqual(self.delete()["skipped_count"], 1)
        self.assert_kept()

    def test_noise_check_is_running(self):
        """ノイズ検査の途中なら、消さない"""
        self.row["noise_state"] = "pending"
        self.assertEqual(self.delete()["skipped_count"], 1)
        self.assert_kept()

    def test_recycle_bin(self):
        """本体の設定が「ごみ箱へ」なら、本体のごみ箱の処理に渡し、自分では消さない"""
        self.app.delete_to_bin = lambda: True
        self.assertEqual(self.delete()["deleted"], 1)
        self.module.delete_file.assert_called_once_with(self.recording, True, interactive=False)
        self.assertTrue(os.path.exists(self.recording))

    def test_recycle_bin_refuses(self):
        """ごみ箱に入らなければ、消さずに知らせる"""
        self.app.delete_to_bin = lambda: True
        self.module.delete_file.side_effect = OSError("ごみ箱に入りません")
        self.assertEqual(self.delete()["error_count"], 1)
        self.assert_kept()

    def test_phone_is_told_where_files_go(self):
        """スマホの確認の画面に出せるように、ごみ箱へ入るかを知らせる"""
        for to_bin in (True, False):
            with self.subTest(to_bin=to_bin):
                self.app.delete_to_bin = lambda value=to_bin: value
                bridge = self.bridge()
                with mock.patch.object(bridge, "_ordered", return_value=[]), mock.patch.object(bridge, "presets", return_value=[]):
                    self.assertIs(bridge.state()["delete_to_bin"], to_bin)

    def test_older_app(self):
        """ごみ箱の設定が無い、前の版の本体でも動く"""
        del self.app.delete_to_bin
        self.assertEqual(self.delete()["deleted"], 1)


class RokugaDownload(FolderCase):
    """録画便の PC 側ソフトを取ってくる"""

    def setUp(self):
        super().setUp()
        self.r = load("remote_control_plugin")
        self.folder = self.path("rokuga")
        self.files = {self.r.ROKUGA_MAIN: "def build_panel(): pass\n"}

    def download(self, digest=None):
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as z:
            for name, text in self.files.items():
                z.writestr(name, text)
        data = data.getvalue()
        if digest is None:
            digest = "sha256:" + hashlib.sha256(data).hexdigest()
        release = {"tag_name": "v1", "assets": [{"name": self.r.ROKUGA_ASSET, "browser_download_url": "zip", "digest": digest}]}
        return self.r.rokuga_download(
            self.folder, lambda url, limit, accept: json.dumps(release).encode() if url == self.r.ROKUGA_RELEASE_API else data)

    def assert_refused(self, *args):
        with self.assertRaises(self.r.RokugaError):
            self.download(*args)
        self.assertEqual(self.snapshot(), {})

    def test_good(self):
        self.assertEqual(self.download(), "v1")
        self.assertEqual(set(self.snapshot()), {os.path.join("rokuga", self.r.ROKUGA_MAIN)})

    def test_wrong_or_missing_digest(self):
        """公開ページの記録と合わない・記録が無いものは、置かない"""
        for digest in ("sha256:" + "0" * 64, ""):
            with self.subTest(digest=digest):
                self.assert_refused(digest)

    def test_broken_python(self):
        """Python として読めないものは、置かない"""
        self.files[self.r.ROKUGA_MAIN] = "def build_panel(:\n"
        self.assert_refused()

    def test_path_outside_folder(self):
        """zip の中の「..」で、フォルダの外に書かれない"""
        self.files["../../evil.py"] = "x = 1\n"
        self.files["pydtcpip/__init__.py"] = ""
        self.files["pydtcpip/../../evil2.py"] = "x = 1\n"
        self.download()
        self.assertFalse([name for name in self.snapshot() if "evil" in name])


if __name__ == "__main__":
    unittest.main()
