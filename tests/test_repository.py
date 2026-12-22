"""公開する一覧(plugins.json)と、README・ファイルの食い違いを見つける。ファイルは読むだけ。"""
import hashlib
import json
import re
import unittest

from support import ROOT


class Manifest(unittest.TestCase):
    """plugins.json"""

    @classmethod
    def setUpClass(cls):
        cls.entries = json.loads((ROOT / "plugins.json").read_text(encoding="utf-8"))["plugins"]

    def test_matches_files(self):
        """版と SHA-256 が、いまのファイルと同じ(違うなら、tools/make_manifest.py のやり忘れ。更新が、使う人に届かない)"""
        for entry in self.entries:
            with self.subTest(file=entry["file"]):
                data = (ROOT / entry["file"]).read_bytes().replace(b"\r\n", b"\n")
                self.assertEqual(hashlib.sha256(data).hexdigest(), entry["sha256"])
                version = re.search(r'^PLUGIN_VERSION\s*=\s*["\']([0-9.]+)["\']', data.decode("utf-8"), re.MULTILINE).group(1)
                self.assertEqual(version, entry["version"])

    def test_every_plugin_is_listed(self):
        """register を持つファイルは、ぜんぶ plugins.json と README に載っている"""
        plugins = {p.name for p in ROOT.glob("*.py") if re.search(r"^def register\(", p.read_text(encoding="utf-8"), re.MULTILINE)}
        self.assertEqual(plugins, {entry["file"] for entry in self.entries})
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        for name in sorted(plugins):
            self.assertIn(f"`{name}`", readme)

    def test_syntax(self):
        """構文エラーが無い"""
        for entry in self.entries:
            with self.subTest(file=entry["file"]):
                compile((ROOT / entry["file"]).read_text(encoding="utf-8"), entry["file"], "exec")


if __name__ == "__main__":
    unittest.main()
