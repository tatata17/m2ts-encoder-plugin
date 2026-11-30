# -*- coding: utf-8 -*-
"""
m2ts-encoder のプラグイン: プラグインを更新する

プラグインの置き場所(GitHub)にある一覧(plugins.json)と、いま入っているプラグインを見くらべて、
新しい版があれば、ダウンロードして置きかえます。まだ入れていないプラグインを、ここから入れることもできます。

・インターネットに出るのは、「ツール」→「プラグインを更新...」を開いたときと、ボタンを押したときだけです。
・一覧(plugins.json)に載っているプラグインだけを扱います。載っていないファイルには、さわりません。
・ダウンロードしたファイルは、一覧の SHA-256 と合っていること、Python として読めること、
  プラグインの形をしていることを確かめてから、置きかえます。
・置きかえる前のファイルは、「名前.py.bak」として残します(1つ前の版だけ)。
・新しい版が動きだすのは、アプリを起動しなおしたあとです。

使い方: 「ツール」→「プラグインフォルダを開く」で開くフォルダにこのファイルを置き、アプリを起動しなおします。
        (このプラグイン自身も、ここから更新できます)
"""
import hashlib
import json
import os
import queue
import re
import threading
import time
import urllib.request

PLUGIN_API_VERSION = 1
PLUGIN_VERSION = "2026.11.30.1"

MENU_LABEL = "プラグインを更新..."
BASE_URL = "https://raw.githubusercontent.com/tatata17/m2ts-encoder-pulgin/main/"
MANIFEST_NAME = "plugins.json"
MAX_PLUGIN_BYTES = 2 * 1024 * 1024
_FILE_NAME = re.compile(r"[A-Za-z0-9_\-]+\.py")           # 一覧に書けるファイル名(フォルダは含められない)
_VERSION_LINE = re.compile(r'^PLUGIN_VERSION\s*=\s*["\']([0-9][0-9.]*)["\']', re.MULTILINE)


class UpdateError(Exception):
    """更新できなかったときの理由(そのまま画面に出す文)"""


# ----------------------------------------------------------------------
# 調べる・入れる(画面を使わない部分)
# ----------------------------------------------------------------------
def http_get(url, timeout=30.0):
    request = urllib.request.Request(url + f"?t={int(time.time())}", headers={"User-Agent": "m2ts-encoder-plugin-updater"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read(MAX_PLUGIN_BYTES + 1)


def parse_version(text):
    try:
        return tuple(int(x) for x in str(text).strip().split("."))
    except ValueError:
        return ()


def normalized_sha256(data):
    """改行を LF にそろえた中身の SHA-256(手元のファイルが CRLF になっていても、同じ値になる)"""
    return hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest()


def read_manifest(raw):
    """plugins.json を読む。形がおかしい項目は捨てる。1つも読めなければ UpdateError"""
    try:
        data = json.loads(raw.decode("utf-8-sig"))
        entries = data["plugins"]
    except Exception:  # noqa: BLE001
        raise UpdateError("プラグインの一覧を読めませんでした(形がちがいます)")
    result = []
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        name, sha = str(entry.get("file", "")), str(entry.get("sha256", "")).lower()
        if not _FILE_NAME.fullmatch(name) or not re.fullmatch(r"[0-9a-f]{64}", sha) or not parse_version(entry.get("version", "")):
            continue
        result.append({"file": name, "sha256": sha, "version": str(entry["version"]).strip(),
                       "title": str(entry.get("title") or name), "notes": str(entry.get("notes") or "")})
    if not result:
        raise UpdateError("プラグインの一覧に、読める項目がありませんでした")
    return result


def installed_state(folder, entry):
    """
    手元のファイルと、一覧の1項目を見くらべる。戻り値: (状態, 手元の版)
      "missing"=入っていない / "same"=最新 / "update"=新しい版がある / "differs"=中身がちがう(版は新しくない)
    """
    path = os.path.join(folder, entry["file"])
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError:
        return "missing", ""
    match = _VERSION_LINE.search(data.decode("utf-8", errors="replace"))
    local = match.group(1) if match else ""
    if normalized_sha256(data) == entry["sha256"]:
        return "same", local or entry["version"]
    if parse_version(entry["version"]) > parse_version(local):
        return "update", local
    return "differs", local


def check_plugin_source(data, entry):
    """ダウンロードした中身を確かめる。問題があれば UpdateError。戻り値は、LF にそろえた中身"""
    if len(data) > MAX_PLUGIN_BYTES:
        raise UpdateError("ファイルが大きすぎます")
    data = data.replace(b"\r\n", b"\n")
    if hashlib.sha256(data).hexdigest() != entry["sha256"]:
        raise UpdateError("ダウンロードしたファイルが、一覧の SHA-256 と一致しません(途中で壊れたか、置き場所が更新の途中です)。"
                          "少し待ってから、もう一度試してください")
    try:
        text = data.decode("utf-8")
        compile(text, entry["file"], "exec")
    except (UnicodeDecodeError, SyntaxError, ValueError) as e:
        raise UpdateError(f"ダウンロードしたファイルを、Python として読めません: {e}")
    if "PLUGIN_API_VERSION" not in text or not re.search(r"^def register\(", text, re.MULTILINE):
        raise UpdateError("ダウンロードしたファイルが、プラグインの形をしていません")
    return data


def install_plugin(folder, entry, get=None, log=lambda s: None):
    """1本をダウンロードして、確かめてから置きかえる。前のファイルは「名前.py.bak」に残す"""
    if not _FILE_NAME.fullmatch(entry["file"]):
        raise UpdateError("ファイル名がおかしいので、入れません")
    url = BASE_URL + entry["file"]
    log(f"ダウンロードしています: {url}")
    try:
        raw = (get or http_get)(url)
    except Exception as e:  # noqa: BLE001
        raise UpdateError(f"ダウンロードできませんでした: {type(e).__name__}: {e}")
    data = check_plugin_source(raw, entry)
    target = os.path.join(folder, entry["file"])
    tmp = target + ".part"
    try:
        with open(tmp, "wb") as f:
            f.write(data)
        if os.path.exists(target):
            os.replace(target, target + ".bak")     # 1つ前の版を残す(.bak は、プラグインとして読みこまれない)
            log(f"前の版を残しました: {os.path.basename(target)}.bak")
        os.replace(tmp, target)
    except OSError as e:
        raise UpdateError(f"ファイルを置けませんでした: {e}")
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
    log(f"入れました: {entry['file']}(版 {entry['version']})")
    return target


# ----------------------------------------------------------------------
# 画面
# ----------------------------------------------------------------------
STATE_TEXT = {"missing": "入っていません", "same": "最新です", "update": "新しい版があります",
              "differs": "手元のファイルが、置き場所のものと違います"}


def _make_window_class(tk, ttk, messagebox):
    class UpdaterWindow(tk.Toplevel):
        def __init__(self, host, folder):
            super().__init__(host.app)
            self.host = host
            self.folder = folder
            self.title("プラグインを更新")
            self.geometry("980x460")
            self.minsize(760, 340)
            self._queue = queue.Queue()
            self._worker = None                    # 本体は、閉じるときにこの2つ(_worker / _request_stop)を見る
            self._stop = False
            self._closed = False
            self.entries = []
            self.states = {}
            self.changed = False
            self.status_var = tk.StringVar(value="")

            ttk.Label(
                self, padding=(10, 10, 10, 4), wraplength=940, justify="left",
                text="プラグインの置き場所にある一覧と、いま入っているプラグインを見くらべます(インターネットへの接続が必要です)。"
                     "新しい版は、アプリを起動しなおすと動きだします。置きかえる前のファイルは「名前.py.bak」として残ります。",
            ).pack(fill=tk.X)
            mid = ttk.Frame(self, padding=(10, 4))
            mid.pack(fill=tk.BOTH, expand=True)
            columns = (("title", "プラグイン", 220), ("file", "ファイル", 210), ("local", "入っている版", 110),
                       ("remote", "最新の版", 110), ("state", "状態", 280))
            self.tree = ttk.Treeview(mid, columns=[c[0] for c in columns], show="headings", selectmode="extended")
            for key, label, width in columns:
                self.tree.heading(key, text=label)
                self.tree.column(key, width=width, anchor="w")
            self.tree.pack(fill=tk.BOTH, expand=True)
            self.tree.tag_configure("update", background="#ffeb9c", foreground="#7f6000")
            self.tree.tag_configure("same", foreground="#006100")
            self.tree.tag_configure("ng", background="#ffc7ce", foreground="#9c0006")
            self.tree.bind("<<TreeviewSelect>>", lambda e: self._show_notes())
            self.notes_var = tk.StringVar(value="")
            ttk.Label(self, textvariable=self.notes_var, padding=(10, 0), foreground="#444444",
                      wraplength=940, justify="left").pack(fill=tk.X)

            ops = ttk.Frame(self, padding=(10, 6))
            ops.pack(fill=tk.X)
            self.check_button = ttk.Button(ops, text="もう一度調べる", command=self.check)
            self.check_button.pack(side=tk.LEFT)
            self.all_button = ttk.Button(ops, text="新しい版をすべて入れる", command=lambda: self._install(None))
            self.all_button.pack(side=tk.LEFT, padx=(18, 0))
            self.selected_button = ttk.Button(ops, text="選んだものを入れる", command=lambda: self._install(self.tree.selection()))
            self.selected_button.pack(side=tk.LEFT, padx=(6, 0))
            ttk.Button(ops, text="閉じる", command=self._close).pack(side=tk.RIGHT)
            ttk.Label(self, textvariable=self.status_var, padding=(10, 0, 10, 10), wraplength=940,
                      justify="left").pack(fill=tk.X)

            self.protocol("WM_DELETE_WINDOW", self._close)
            self._update_buttons()
            self.after(150, self._poll)
            self.check()

        def _busy(self):
            return self._worker is not None and self._worker.is_alive()

        def _update_buttons(self):
            busy = self._busy()
            has_update = any(s == "update" for s in self.states.values())
            self.check_button.state(["disabled" if busy else "!disabled"])
            self.all_button.state(["disabled" if (busy or not has_update) else "!disabled"])
            self.selected_button.state(["disabled" if (busy or not self.entries) else "!disabled"])

        def _show_notes(self):
            selected = self.tree.selection()
            entry = next((e for e in self.entries if selected and e["file"] == selected[0]), None)
            self.notes_var.set(f"{entry['title']}(版 {entry['version']}): {entry['notes']}" if entry and entry["notes"] else "")

        def _log(self, line):
            self.host.log("[プラグイン更新] " + line)

        # ---- 調べる
        def check(self):
            if self._busy():
                return
            self.status_var.set("置き場所の一覧を調べています...")
            self._worker = threading.Thread(target=self._check_worker, daemon=True)
            self._worker.start()
            self._update_buttons()

        def _check_worker(self):
            try:
                entries = read_manifest(http_get(BASE_URL + MANIFEST_NAME))
                self._queue.put(("entries", entries))
            except UpdateError as e:
                self._queue.put(("error", str(e)))
            except Exception as e:  # noqa: BLE001
                self._queue.put(("error", f"置き場所の一覧を取得できませんでした: {type(e).__name__}: {e}"))

        def _show_entries(self, entries):
            self.entries = entries
            self.states = {}
            self.tree.delete(*self.tree.get_children())
            for entry in entries:
                state, local = installed_state(self.folder, entry)
                self.states[entry["file"]] = state
                self.tree.insert("", tk.END, iid=entry["file"], tags=((state,) if state in ("update", "same") else ()),
                                 values=(entry["title"], entry["file"], local or "-", entry["version"], STATE_TEXT[state]))
            updates = sum(1 for s in self.states.values() if s == "update")
            missing = sum(1 for s in self.states.values() if s == "missing")
            text = f"新しい版があります: {updates} 本" if updates else "入っているプラグインは、すべて最新です"
            if missing:
                text += f"  /  まだ入れていないもの: {missing} 本(選んで「選んだものを入れる」で入れられます)"
            if self.changed:
                text += "  /  入れたものは、アプリを起動しなおすと動きだします"
            self.status_var.set(text)

        # ---- 入れる
        def _install(self, selection):
            if self._busy():
                return
            if selection is None:
                names = [e["file"] for e in self.entries if self.states.get(e["file"]) == "update"]
            else:
                names = [n for n in selection if self.states.get(n) != "same"]
            todo = [e for e in self.entries if e["file"] in names]
            if not todo:
                messagebox.showinfo("プラグインを更新", "入れるものがありません(選んだものは、最新です)。", parent=self)
                return
            lines = "\n".join(f"・{e['title']}(版 {e['version']})" for e in todo)
            differs = [e["title"] for e in todo if self.states.get(e["file"]) == "differs"]
            warn = ("\n\n次のものは、手元のファイルが置き場所のものと違います。入れると、手元の変更は「.bak」に移ります:\n"
                    + "\n".join("・" + t for t in differs)) if differs else ""
            if not messagebox.askyesno("プラグインを更新", f"次のプラグインを、ダウンロードして入れます。\n\n{lines}{warn}\n\nはじめますか?",
                                       parent=self):
                return
            self._stop = False
            self.status_var.set("入れています...")
            self._worker = threading.Thread(target=self._install_worker, args=(todo,), daemon=True)
            self._worker.start()
            self._update_buttons()

        def _install_worker(self, todo):
            done, failed = 0, []
            for entry in todo:
                if self._stop:
                    break
                try:
                    install_plugin(self.folder, entry, log=self._log)
                    done += 1
                except UpdateError as e:
                    failed.append(f"{entry['title']}: {e}")
                    self._log(f"{entry['file']}: {e}")
                except Exception as e:  # noqa: BLE001
                    failed.append(f"{entry['title']}: {type(e).__name__}: {e}")
                    self._log(f"{entry['file']}: {type(e).__name__}: {e}")
            self._queue.put(("installed", done, failed))

        def _request_stop(self):
            """中止(本体を閉じるときにも呼ばれる)"""
            if self._busy():
                self._stop = True

        def _poll(self):
            if self._closed:
                return
            try:
                while True:
                    kind, *rest = self._queue.get_nowait()
                    if kind == "entries":
                        self._show_entries(rest[0])
                    elif kind == "error":
                        self.status_var.set(rest[0])
                        messagebox.showerror("プラグインを更新", rest[0], parent=self)
                    elif kind == "installed":
                        done, failed = rest
                        if done:
                            self.changed = True
                        self._show_entries(self.entries)
                        if failed:
                            messagebox.showerror("プラグインを更新", "入れられなかったものがあります。\n\n" + "\n".join(failed), parent=self)
                        if done:
                            self.after(50, self._offer_restart, done)
            except queue.Empty:
                pass
            self._update_buttons()
            self.after(150, self._poll)

        def _offer_restart(self, done):
            restart = getattr(self.host.app, "_restart_from_menu", None)
            if not callable(restart):
                messagebox.showinfo("プラグインを更新", f"{done} 本を入れました。アプリを起動しなおすと、動きだします。", parent=self)
                return
            if messagebox.askyesno("プラグインを更新", f"{done} 本を入れました。\nいま、アプリを起動しなおしますか?\n"
                                   "(エンコードなどの途中のときは、あとで「ファイル」→「再起動」を使ってください)", parent=self):
                self._worker = None
                restart()

        def _close(self):
            self._stop = True
            self._closed = True
            self.destroy()

    return UpdaterWindow


def register(host):
    """起動時に、本体から1回呼ばれる"""
    import tkinter as tk
    from tkinter import ttk, messagebox

    folder = os.path.dirname(os.path.abspath(__file__))     # このファイルがある場所=いま使われているプラグインフォルダ
    window_class = _make_window_class(tk, ttk, messagebox)
    state = {"window": None}

    def open_window():
        window = state["window"]
        try:
            if window is not None and window.winfo_exists():
                window.lift()
                window.focus_force()
                return
        except tk.TclError:
            pass
        state["window"] = window_class(host, folder)

    host.add_tool_menu_item(MENU_LABEL, open_window)
