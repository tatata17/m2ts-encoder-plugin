# -*- coding: utf-8 -*-
"""diga_keyregen_plugin.py - DTCP-IP資格情報の再生成専用プラグイン

m2ts-encoder の plugins フォルダ直下に配置する。
取得機能は持たず、ツールメニューに資格情報再生成の項目だけを追加する。
依存ライブラリは初回実行時に専用venvへインストールし、以後は再利用する。
"""

import hashlib
import os
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
import uuid
from tkinter import filedialog, messagebox, ttk
from typing import Optional

PLUGIN_API_VERSION = 1
PLUGIN_VERSION = "2026.12.09.1"   # 自動更新の一覧(plugins.json)が見る版。中身を変えたら上げる
KEYREGEN_VERSION_LABEL = "1.1"

DTCP_KEYREGISTER_SHA256 = (
    "af780ac3e6ed662b29d8bcfe30e077f09c6d3420eeed1a16de9ed5a5e2dd0bc8"
)

_APK_METHODS = {
    "efc97741bbca5020cc6ff4b3f03b4f0a4397ab2d01adea6697aa8dc2752a54f0": "regza",
    "c6dfaef253629f7d4952a5ebc6e113bcd3b14667aa323c6a9351d160c0f99ba6": "cableplus",
    "297ea03986a68cca51c6eec79e92b37ded9c1429b5cbd38141189380c0b6d223": "catv",
}

# dtcp-keyRegister.py の PEP 723 メタデータと同じ依存関係。
_REQUIRED_PACKAGES = [
    "curl-cffi>=0.17.0,<0.18.0",
    "pyelftools>=0.33",
    "pydantic>=2.14.3",
    "pydtcpip>=1.0.0,<2.0.0",
    "rich>=15.0.0",
    "typer>=0.29.1",
    "unicorn>=2.1.4",
]
_REQUIRED_IMPORTS = (
    "curl_cffi, elftools, pydantic, pydtcpip, rich, typer, unicorn"
)


def _keyregen_root() -> str:
    """専用venvの保存先を返す。"""
    local_app_data = os.environ.get("LOCALAPPDATA")
    if not local_app_data:
        local_app_data = os.path.join(os.path.expanduser("~"), "AppData", "Local")
    return os.path.join(local_app_data, "m2ts_encoder", "keyregen_venv")


def _venv_python(venv_dir: str) -> str:
    if sys.platform == "win32":
        return os.path.join(venv_dir, "Scripts", "python.exe")
    return os.path.join(venv_dir, "bin", "python")


# ==== Python 3.13 以上の探し方 (共通) ここから ====================================
# diga_plugin(環境セットアップ画面)と diga_keyregen_plugin(実際に環境を作る側)に、
# 同じ中身を置いています。直すときは、両方を同じにしてください。
#
# 「見つかった」とするのは、3.13 以上で、しかも仮想環境(venv)を作れる Python だけです。
# インストーラー版(exe 版)に同梱の Python は、軽くするために ensurepip などを抜いてあり、
# 3.13 以上でも環境作りには使えないので、ここでは選びません。
_PY313_PROBE = (
    "import sys, os, importlib.util as u\n"
    "full = all(u.find_spec(m) is not None for m in ('venv', 'ensurepip'))\n"
    "if full and os.name == 'nt':\n"
    "    import venv\n"
    "    full = os.path.isdir(os.path.join(os.path.dirname(venv.__file__), 'scripts', 'nt'))\n"
    "print('%d.%d' % sys.version_info[:2])\n"
    "print(sys.executable)\n"
    "print(1 if full else 0)\n"
)


def _py313_run(cmd, timeout=15.0) -> str:
    try:
        result = subprocess.run(
            cmd, capture_output=True, timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if result.returncode != 0:
            return ""
        return result.stdout.decode("utf-8", errors="replace").strip()
    except Exception:
        return ""


def _py313_uv() -> str:
    cand = os.path.join(os.path.expanduser("~"), ".local", "bin", "uv.exe")
    if os.path.isfile(cand):
        return cand
    return shutil.which("uv") or shutil.which("uv.exe") or ""


def _py313_console_exe(path: str) -> str:
    """pythonw.exe なら、となりの python.exe に読みかえる(裏で動かして結果を受け取るため)"""
    folder, name = os.path.split(path or "")
    if name.lower() == "pythonw.exe":
        other = os.path.join(folder, "python.exe")
        if os.path.isfile(other):
            return other
    return path or ""


def _py313_probe(exe: str):
    """その Python を実際に動かして確かめる。動かなければ None"""
    exe = _py313_console_exe(exe)
    if not exe or not os.path.isfile(exe):
        return None
    if "windowsapps" in exe.lower():
        return None  # Microsoft Store の入口(中身が無いことがある)は対象にしない
    lines = _py313_run([exe, "-c", _PY313_PROBE]).splitlines()
    if len(lines) < 3:
        return None
    try:
        version = tuple(int(x) for x in lines[0].strip().split(".")[:2])
    except ValueError:
        return None
    return {"path": lines[1].strip() or exe, "version": version, "full": lines[2].strip() == "1"}


def _py313_candidates():
    """(見つけた場所の名前, パス) を、試す順に返す"""
    found = []
    found.append(("アプリを動かしている Python", sys.executable or ""))
    uv = _py313_uv()
    if uv:
        out = _py313_run([uv, "python", "find", ">=3.13"], timeout=20)
        if out:
            found.append(("uv が見つけた Python", out.splitlines()[-1].strip()))
    if sys.platform == "win32":
        launcher = shutil.which("py") or shutil.which("py.exe")
        if launcher:
            for flag in ("-3", "-3.13"):
                out = _py313_run([launcher, flag, "-c", "import sys; print(sys.executable)"])
                if out:
                    found.append(("py ランチャー", out.splitlines()[-1].strip()))
    for command in ("python", "python3", "python3.13"):
        path = shutil.which(command)
        if path:
            found.append(("PATH", path))
    if sys.platform == "win32":
        import glob
        roots = [
            os.path.join(os.environ.get("LOCALAPPDATA") or "", "Programs", "Python"),
            os.environ.get("ProgramFiles") or "",
        ]
        for root in roots:
            if root:
                for path in sorted(glob.glob(os.path.join(root, "Python3*", "python.exe")), reverse=True):
                    found.append(("ふつうのインストール先", path))
    return found


def find_python313_for_tools() -> dict:
    """鍵ツールの環境作りに使える Python 3.13 以上を探す。

    返すもの: {"path": 見つかったパス(無ければ ""), "source": 見つけた場所の名前,
               "version": "3.13" など, "skipped": [使えなかった候補の説明, ...], "uv": uv のパス(無ければ "")}
    """
    result = {"path": "", "source": "", "version": "", "skipped": [], "uv": _py313_uv()}
    seen = set()
    for source, path in _py313_candidates():
        key = os.path.normcase(os.path.abspath(_py313_console_exe(path))) if path else ""
        if not key or key in seen:
            continue
        seen.add(key)
        info = _py313_probe(path)
        if info is None:
            continue
        label = "%d.%d" % info["version"]
        if info["version"] < (3, 13):
            result["skipped"].append(f"{info['path']} ({label}: 3.13 より古い)")
            continue
        if not info["full"]:
            result["skipped"].append(f"{info['path']} ({label}: 環境作りの部品が入っていない)")
            continue
        result.update(path=info["path"], source=source, version=label)
        return result
    return result
# ==== Python 3.13 以上の探し方 (共通) ここまで ====================================


def _find_python_313() -> str:
    """環境作りに使える Python 3.13 以上を返す。無ければ ""(そのときは uv に用意してもらう)"""
    return find_python313_for_tools()["path"]


def _run_command(command, *, timeout=900):
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=creationflags,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(detail[-1800:] or f"コマンドが失敗しました (終了コード {result.returncode})")
    return result


def _venv_is_broken(python_exe: str) -> bool:
    """作りかけで止まった環境(pip も ensurepip も無く、直しようがない)かどうか"""
    for module in ("pip", "ensurepip"):
        check = subprocess.run(
            [python_exe, "-c", f"import {module}"],
            capture_output=True, timeout=60,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if check.returncode == 0:
            return False
    return True


def _ensure_keyregen_environment(progress) -> str:
    """専用venvを作成し、依存関係がなければpipで導入してPython実行パスを返す。"""
    venv_dir = _keyregen_root()
    python_exe = _venv_python(venv_dir)
    os.makedirs(os.path.dirname(venv_dir), exist_ok=True)

    # 以前、環境作りに使えない Python(インストーラー版に同梱のもの)で作りかけて止まった環境は、作り直す
    if os.path.isfile(python_exe):
        try:
            broken = _venv_is_broken(python_exe)
        except (OSError, subprocess.SubprocessError):
            broken = True
        if broken:
            progress("作りかけの環境が残っていたため、作り直します…")
            shutil.rmtree(venv_dir, ignore_errors=True)

    if not os.path.isfile(python_exe):
        progress("Python 3.13以上の仮想環境を作成しています…")
        base_python = _find_python_313()
        uv = _py313_uv()
        if base_python:
            _run_command([base_python, "-m", "venv", venv_dir], timeout=180)
        elif uv:
            # 使える Python がこの PC に無いときは、uv に Python 3.13 ごと用意してもらう
            progress("uv で Python 3.13 を用意しています(数分かかることがあります)…")
            _run_command([uv, "venv", "--python", "3.13", "--seed", venv_dir], timeout=900)
        else:
            raise RuntimeError(
                "資格情報生成には、環境を作れる Python 3.13 以上が必要です。\n"
                "アプリに同梱の Python は、環境作りには使えません。\n"
                "「プラグイン環境セットアップ」で uv を入れるか、Python 3.13 以上をインストールしてから再試行してください。"
            )
        if not os.path.isfile(python_exe):
            raise RuntimeError("仮想環境の作成後にPython実行ファイルが見つかりません。")

    # 破損・不完全な環境も検出し、必要ならpipで依存関係を補修する。
    imports_check = subprocess.run(
        [python_exe, "-c", f"import {_REQUIRED_IMPORTS}"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if imports_check.returncode != 0:
        progress("初回セットアップ：必要なライブラリをインストールしています…")
        pip_check = subprocess.run(
            [python_exe, "-m", "pip", "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if pip_check.returncode != 0:
            _run_command([python_exe, "-m", "ensurepip", "--upgrade"], timeout=180)
        _run_command(
            [python_exe, "-m", "pip", "install", "--disable-pip-version-check", *_REQUIRED_PACKAGES],
            timeout=900,
        )
        # インストール完了をimportで確認。失敗時は成功扱いにしない。
        _run_command([python_exe, "-c", f"import {_REQUIRED_IMPORTS}"], timeout=60)

    return python_exe


def _sha256_file(path: str) -> str:
    """大きなAPKでも全体をメモリに読み込まず、1MBずつSHA-256を計算する。"""
    hasher = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def _download_is_running(app: tk.Misc) -> bool:
    """取得プラグインの内部には触れず、Toplevelのdownloading属性だけを見る。"""
    try:
        for child in app.winfo_children():
            if isinstance(child, tk.Toplevel) and getattr(child, "downloading", False):
                return True
    except Exception:
        return True
    return False


def _set_progress(app, state: dict, message: str) -> None:
    """ワーカースレッドからUIスレッドへ進捗表示を依頼する。"""
    def update():
        label = state.get("progress_label")
        if label is not None:
            try:
                label.configure(text=message)
            except tk.TclError:
                pass
    try:
        app.after(0, update)
    except Exception:
        pass


def _close_progress(state: dict) -> None:
    window = state.get("progress_window")
    state["progress_window"] = None
    state["progress_label"] = None
    if window is not None:
        try:
            window.destroy()
        except tk.TclError:
            pass


def _show_progress(app, state: dict) -> None:
    window = tk.Toplevel(app)
    window.title("資格情報の再生成")
    window.transient(app)
    window.resizable(False, False)
    window.protocol("WM_DELETE_WINDOW", lambda: None)
    frame = ttk.Frame(window, padding=18)
    frame.pack(fill="both", expand=True)
    label = ttk.Label(frame, text="処理を準備しています…", width=48, wraplength=360)
    label.pack(fill="x", pady=(0, 12))
    bar = ttk.Progressbar(frame, mode="indeterminate", length=340)
    bar.pack(fill="x")
    bar.start(10)
    window.update_idletasks()
    try:
        x = app.winfo_rootx() + (app.winfo_width() - window.winfo_width()) // 2
        y = app.winfo_rooty() + (app.winfo_height() - window.winfo_height()) // 2
        window.geometry(f"+{max(0, x)}+{max(0, y)}")
    except tk.TclError:
        pass
    state["progress_window"] = window
    state["progress_label"] = label


def _finish_job(host, state: dict, success: bool, message: str) -> None:
    """UIスレッド上で実行中フラグを戻し、ログとダイアログを表示する。"""
    state["running"] = False
    _close_progress(state)
    app = host.app
    if success:
        host.log("[資格情報] 再生成が完了しました")
        messagebox.showinfo("資格情報の再生成", message, parent=app)
    else:
        host.log(f"[資格情報] 再生成に失敗しました: {message}")
        messagebox.showerror(
            "資格情報の再生成に失敗しました",
            message + "\n\n既存の credentials.env は変更していません。",
            parent=app,
        )


def _start_credential_regeneration(host, state: dict) -> None:
    """ツールメニューから呼び出される再生成処理の開始関数。"""
    app = host.app

    if state["running"]:
        messagebox.showwarning("処理中です", "資格情報の再生成は既に実行中です。", parent=app)
        return

    if _download_is_running(app):
        messagebox.showwarning(
            "処理中です",
            "レコーダーからのダウンロード中は、資格情報を再生成できません。",
            parent=app,
        )
        return

    apk_path = filedialog.askopenfilename(
        parent=app,
        title="DiNASアプリのAPKを選択",
        filetypes=[("Android APK", "*.apk"), ("すべてのファイル", "*.*")],
    )
    if not apk_path:
        return

    if not messagebox.askyesno(
        "資格情報の再生成",
        "選択したAPKを使って認証サーバーから資格情報を再取得します。\n"
        "初回はPython仮想環境と必要なライブラリのセットアップを行います。\n"
        "セットアップ時はインターネット接続が必要です。続行しますか？",
        parent=app,
    ):
        return

    if _download_is_running(app):
        messagebox.showwarning(
            "処理中です",
            "レコーダーからのダウンロードが開始されたため、資格情報の再生成を中止しました。",
            parent=app,
        )
        return

    state["running"] = True
    host.log("[資格情報] APKを確認しています")
    try:
        _show_progress(app, state)
    except Exception as exc:
        state["running"] = False
        messagebox.showerror("資格情報の再生成", f"進捗画面を表示できませんでした: {exc}", parent=app)
        return

    def worker():
        temp_output = None
        try:
            digest = _sha256_file(apk_path)
            method = _APK_METHODS.get(digest)
            if method is None:
                raise ValueError("このAPKは未対応です。対応するAPKのバージョンを確認してください。")

            script = os.path.join(
                os.path.dirname(os.path.abspath(__file__)),
                "diga_support",
                "dtcp-keyRegister.py",
            )
            if not os.path.isfile(script):
                raise FileNotFoundError(
                    "資格情報生成スクリプトが見つかりません。\n"
                    "diga_support/dtcp-keyRegister.py をプラグインと同じ場所に配置してください。"
                )

            helper_digest = _sha256_file(script)
            if helper_digest.lower() != DTCP_KEYREGISTER_SHA256:
                raise RuntimeError(
                    "資格情報生成スクリプトの検証に失敗しました。\n"
                    f"期待値: {DTCP_KEYREGISTER_SHA256}\n"
                    f"実際値: {helper_digest}\n"
                    "ファイルを正規の dtcp-keyRegister.py に戻してから再試行してください。"
                )

            python_exe = _ensure_keyregen_environment(
                lambda message: _set_progress(app, state, message)
            )
            _set_progress(app, state, "APKから資格情報を再生成しています…")

            base = os.environ.get("APPDATA") or os.path.expanduser("~")
            folder = os.path.join(base, "pydtcpip")
            os.makedirs(folder, exist_ok=True)
            destination = os.path.join(folder, "credentials.env")
            temp_output = os.path.join(folder, f".credentials-{uuid.uuid4().hex}.env")

            cmd = [
                python_exe, script, "mint",
                "--method", method, "--output", temp_output, "--apk", apk_path,
            ]
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=900,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if result.returncode != 0:
                detail = (result.stderr or result.stdout or "").strip()
                raise RuntimeError(
                    detail[-1800:]
                    or f"資格情報の生成に失敗しました (終了コード {result.returncode})"
                )

            if not os.path.isfile(temp_output):
                raise RuntimeError("生成処理は終了しましたが、資格情報ファイルが作成されていません。")

            with open(temp_output, "r", encoding="utf-8") as f:
                generated = f.read()

            generated_values = {}
            for line in generated.splitlines():
                if "=" in line and not line.lstrip().startswith("#"):
                    key, value = line.split("=", 1)
                    generated_values[key.strip()] = value.strip()

            if (
                not generated_values.get("PYDTCPIP_CERTIFICATE")
                or not generated_values.get("PYDTCPIP_PRIVATE_KEY")
            ):
                raise RuntimeError(
                    "生成されたファイルに証明書または秘密鍵がありません。既存の資格情報は変更していません。"
                )

            backup_path = None
            if os.path.isfile(destination):
                backup_path = (
                    destination
                    + ".backup-"
                    + time.strftime("%Y%m%d-%H%M%S")
                    + "-"
                    + uuid.uuid4().hex[:8]
                )
                shutil.copy2(destination, backup_path)

            os.replace(temp_output, destination)
            temp_output = None

            success_message = f"資格情報を再生成し、更新しました。\n\n保存先: {destination}"
            if backup_path:
                success_message += f"\n\n更新前のバックアップ: {backup_path}"

            app.after(0, lambda message=success_message: _finish_job(host, state, True, message))

        except Exception as exc:
            error_message = str(exc)
            app.after(0, lambda message=error_message: _finish_job(host, state, False, message))
        finally:
            if temp_output and os.path.exists(temp_output):
                try:
                    os.remove(temp_output)
                except OSError:
                    pass

    try:
        threading.Thread(target=worker, daemon=True).start()
    except Exception as exc:
        state["running"] = False
        _close_progress(state)
        host.log(f"[資格情報] 再生成スレッドを開始できませんでした: {exc}")
        messagebox.showerror(
            "資格情報の再生成に失敗しました",
            f"処理を開始できませんでした: {exc}",
            parent=app,
        )


def register(host) -> None:
    """プラグイン読み込み時に、再生成メニューだけを登録する。"""
    state = {"running": False, "progress_window": None, "progress_label": None}
    host.add_tool_menu_item(
        "資格情報を再生成... (個人用)",
        lambda: _start_credential_regeneration(host, state),
    )
    host.log(
        f"[資格情報] 再生成プラグイン v{KEYREGEN_VERSION_LABEL} を読み込みました"
    )
