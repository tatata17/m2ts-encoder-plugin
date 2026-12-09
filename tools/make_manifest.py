#!/usr/bin/env python3
"""plugins.json(更新用の一覧)を書き出す。

    python tools/make_manifest.py
    python tools/make_manifest.py plex_format_plugin.py="mp4 にも .summary を作れるようにしました"

・一覧に載せるのは、下の PLUGINS に書いたファイルだけ(ここに無いファイルは、更新の対象にならない)。
・版は、各ファイルの PLUGIN_VERSION = "…" から読む。SHA-256 は、改行を LF にそろえた中身で計算する。
・中身を変えたのに PLUGIN_VERSION を上げていないファイルがあれば、何も書かずに止まる。
・構文エラーのあるファイルがあれば、何も書かずに止まる。
"""
import hashlib
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = ROOT / "plugins.json"
PLUGINS = [                                    # (ファイル, 一覧に出す名前)
    ("plex_format_plugin.py", "PLEX用に整形する"),
    ("mono_bilingual_fix_plugin.py", "モノラル二か国語に直す"),
    ("comb_fix.py", "縞(コーミング)を直す"),
    ("audio_balance_fix_plugin.py", "左右の音量差を直す"),
    ("interleave_fix_plugin.py", "音声の並びを直す"),
    ("ts_drop_check_plugin.py", "録画の傷を調べる"),
    ("cm_collector_plugin.py", "CMを収集する"),
    ("dvd_iso_encode_plugin.py", "DVD の ISO をエンコードする"),
    ("disc_rescue_plugin.py", "読みにくいディスクを ISO に救い出す"),
    ("video_repair_plugin.py", "壊れた動画を直す"),
    ("remote_control_plugin.py", "スマホから操作する"),
    ("diga_plugin_v3.27.py", "レコーダーから取得"),
    ("diga_keyregen_plugin.py", "資格情報を再生成"),
]
VERSION_LINE = re.compile(r'^PLUGIN_VERSION\s*=\s*["\']([0-9][0-9.]*)["\']', re.MULTILINE)


def version_key(text):
    return tuple(int(x) for x in text.split("."))


def main():
    notes = dict(arg.split("=", 1) for arg in sys.argv[1:] if "=" in arg)
    unknown = set(notes) - {name for name, _title in PLUGINS}
    if unknown:
        sys.exit("一覧に無いファイルの説明が指定されています: " + ", ".join(sorted(unknown)))
    old = {}
    if MANIFEST.exists():
        old = {e["file"]: e for e in json.loads(MANIFEST.read_text(encoding="utf-8")).get("plugins", [])}
    entries, problems = [], []
    for name, title in PLUGINS:
        path = ROOT / name
        data = path.read_bytes().replace(b"\r\n", b"\n")
        text = data.decode("utf-8")
        try:
            compile(text, name, "exec")
        except SyntaxError as e:
            problems.append(f"{name}: 構文エラー({e})")
            continue
        match = VERSION_LINE.search(text)
        if not match:
            problems.append(f"{name}: PLUGIN_VERSION = \"…\" の行がありません")
            continue
        version, sha = match.group(1), hashlib.sha256(data).hexdigest()
        before = old.get(name)
        if before and before["sha256"] != sha and version_key(version) <= version_key(before["version"]):
            problems.append(f"{name}: 中身が変わっていますが、PLUGIN_VERSION が上がっていません(いま {version} / 一覧 {before['version']})")
            continue
        note = notes.get(name, before["notes"] if before and before["sha256"] == sha else "")
        entries.append({"file": name, "title": title, "version": version, "sha256": sha, "notes": note})
        print(f"{name}: {version}" + ("" if before and before["sha256"] == sha else "  ← 新しい版"))
    if problems:
        sys.exit("止めました(plugins.json は変えていません)。\n" + "\n".join("・" + p for p in problems))
    MANIFEST.write_text(json.dumps({"plugins": entries}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    print("plugins.json を書き出しました")


if __name__ == "__main__":
    main()
