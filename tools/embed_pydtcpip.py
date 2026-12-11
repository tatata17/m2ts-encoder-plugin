# -*- coding: utf-8 -*-
"""diga_plugin.py に、同梱する pydtcpip を埋めこむ(書きかえる)道具。

使い方:
    python tools/embed_pydtcpip.py <pydtcpip のフォルダ> <License.txt> <版(例: 1.0.3)>

pydtcpip は PyPI から消えたため、録画便(Rokuga-Bin)に入っている 1.0.3 のソースを、
プラグインの中に zip(base64)で持たせる。毎回同じ中身なら同じ zip になるよう、
ファイルの順番と日時をそろえて作る。
"""
import base64
import hashlib
import io
import os
import re
import sys
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
TARGET = os.path.join(HERE, "..", "diga_plugin.py")
BEGIN = "# ==== 同梱の pydtcpip (tools/embed_pydtcpip.py が書きます。手で直さないこと) ここから ===="
END = "# ==== 同梱の pydtcpip ここまで ===="


def build_zip(package_dir: str, license_path: str) -> bytes:
    files = []
    for root, dirs, names in os.walk(package_dir):
        dirs[:] = sorted(d for d in dirs if d != "__pycache__" and not d.startswith("."))
        for name in sorted(names):
            if name.endswith(".py"):
                full = os.path.join(root, name)
                files.append(("pydtcpip/" + os.path.relpath(full, package_dir).replace(os.sep, "/"), full))
    files.sort()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for arc, full in files + [("PYDTCPIP_LICENSE.txt", license_path)]:
            info = zipfile.ZipInfo(arc, date_time=(2026, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            with open(full, "rb") as f:
                zf.writestr(info, f.read())
    return buf.getvalue()


def main() -> int:
    package_dir, license_path, version = sys.argv[1], sys.argv[2], sys.argv[3]
    if not os.path.isfile(os.path.join(package_dir, "__init__.py")):
        print("pydtcpip のフォルダではありません:", package_dir)
        return 1
    data = build_zip(package_dir, license_path)
    text = base64.b64encode(data).decode("ascii")
    lines = [text[i:i + 100] for i in range(0, len(text), 100)]
    block = "\n".join([
        BEGIN,
        f'BUNDLED_PYDTCPIP_VERSION = "{version}"',
        f'BUNDLED_PYDTCPIP_SHA256 = "{hashlib.sha256(data).hexdigest()}"',
        "BUNDLED_PYDTCPIP_ZIP = (",
        *[f'    "{line}"' for line in lines],
        ")",
        END,
    ])
    with open(TARGET, "r", encoding="utf-8", newline="") as f:
        source = f.read()
    pattern = re.compile(re.escape(BEGIN) + r".*?" + re.escape(END), re.S)
    if pattern.search(source):
        source = pattern.sub(lambda _m: block, source)
    else:
        source = source.rstrip("\n") + "\n\n\n" + block + "\n"
    with open(TARGET, "w", encoding="utf-8", newline="") as f:
        f.write(source)
    print(f"埋めこみました: pydtcpip {version} / zip {len(data) // 1024} KB / sha256 {hashlib.sha256(data).hexdigest()[:16]}…")
    return 0


if __name__ == "__main__":
    sys.exit(main())
