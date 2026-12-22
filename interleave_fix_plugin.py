# -*- coding: utf-8 -*-
"""
m2ts-encoder のプラグイン: 音声の並びを直す(MKV / MP4)

【直す症状】
  エンコード済みのファイルを、終盤へシークすると音が出ない(続けて再生すれば聞こえる)。
  ファイルの中で、音声が同じ時刻の映像よりずっと手前に置かれていて、シークで読み飛ばされるのが原因です。

【やること】
  ffmpeg で詰め直すだけです(-c copy -max_interleave_delta 0)。映像も音声もエンコードしなおさないので、
  画質・音質は変わりません(ファイルの大きさも、ほぼ同じ)。かかる時間は、コピーと同じくらいです。

  ・調べるだけ           … 音声が映像よりどれだけ先に置かれているかを測る(5秒を超えたら「直したほうがよい」)
  ・必要なものだけ直す   … 調べて、5秒を超えたファイルだけを詰め直す
  ・全部直す             … 調べずに、全部を詰め直す

  できたファイルは、「名前_fixed」という別の名前で作るか、元の名前に入れかえるかを選べます
  (入れかえるときは、元のファイルを「名前.old」として残します)。

  注意: 詰め直すときに写すのは、映像・音声・字幕・添付(フォントなど)です。それ以外の、ffmpeg が種類を見分けられない
  付随のデータは、写されずに落ちます(ふつうの録画のエンコード結果には、入っていません)。

(単体のツール mkv_interleave_fix.pyw を、プラグインにしたものです)

使い方: 「ツール」→「プラグインフォルダを開く」で開くフォルダにこのファイルを置き、アプリを起動しなおします。
        「ツール」→「プラグイン」→「音声の並びを直す...」から、調べたい mkv / mp4 を選びます。

本体の内部の関数を借りています: find_ffmpeg / find_ffprobe(ffmpeg の場所を探す)。
本体の更新のあとで動かなくなったら、まずここを疑ってください(借りられないときは、自前の探し方に切りかえます)。
"""
import os
import queue
import shutil
import subprocess
import sys
import threading

PLUGIN_API_VERSION = 1
PLUGIN_VERSION = "2026.12.22.1"

MENU_LABEL = "音声の並びを直す..."
WINDOW_TITLE = "音声の並びを直す(MKV / MP4)"
WINDOW_SIZE = "1000x560"
WRAP = 960
INTRO = ("終盤へシークすると音が出ないファイルを直します(続けて再生すれば聞こえるもの)。音声が映像よりずっと手前に"
         "置かれているのが原因で、詰め直すだけで直ります。映像も音声も、エンコードしなおしません。")
FIRST_STATUS = "調べたい mkv / mp4 を「ファイルを選ぶ」から選んでください。"
EXTENSIONS = (".mkv", ".mp4")
OUT_SUFFIX = "_fixed"
TEMP_MARK = ".fixing."
SKIP_MARKS = (TEMP_MARK, OUT_SUFFIX + ".")
COLUMNS = (("lead", "音声の先行(秒)", 130),)
NOT_YET, WORKING, FAILED = "まだ調べていません", "調べています...", "直せませんでした: "
START_LABEL = "はじめる"
REQUIRED_TOOLS = ("ffmpeg", "ffprobe")      # 無いと始められないもの
REDO_DONE = False
LOG_PREFIX = "[音声の並び] "
SKIP_PREFIXES = ("問題ありません",)
SETTING_MODE, SETTING_REPLACE = "plugin_interleave_fix_mode", "plugin_interleave_fix_replace"
MODES = (("check", "調べるだけ"), ("need", "必要なものだけ直す"), ("all", "全部直す"))
LEAD_THRESHOLD_SEC = 5.0     # 音声が「同じ時刻の映像」より、この秒数を超えて手前にあれば、直したほうがよい
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0


# ----------------------------------------------------------------------
# 調べる・直す(画面を使わない部分)
# ----------------------------------------------------------------------
def max_audio_lead(packets):
    """
    packets: ファイルに書かれている順の (種類 'video'/'audio', 時刻[秒])。
    音声のパケットごとに「それより前に書かれた映像の、いちばん進んだ時刻」との差(音声が先行している秒数)を求め、
    その最大を返す。ふつうのファイルでは 1〜2 秒以内。映像が無ければ 0。
    """
    video_times = [t for kind, t in packets if kind == "video"]
    if not video_times:
        return 0.0
    seen = min(video_times)                  # 映像の始まり(これより前の音声は、先行に数えない)
    worst = 0.0
    for kind, t in packets:
        if kind == "video":
            if t > seen:
                seen = t
        elif t - seen > worst:
            worst = t - seen
    return worst


def read_packets(ffprobe, path, should_stop=lambda: False, on_process=lambda p: None):
    cmd = [ffprobe, "-v", "error", "-show_entries", "packet=codec_type,pts_time", "-of", "compact", path]
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            creationflags=_NO_WINDOW)
    on_process(proc)
    packets = []
    try:
        for raw in proc.stdout:
            if should_stop():
                proc.kill()
                break
            line = raw.decode("ascii", errors="replace").strip()
            if not line.startswith("packet|"):
                continue
            fields = dict(part.split("=", 1) for part in line.split("|")[1:] if "=" in part)
            kind = fields.get("codec_type", "")
            if kind not in ("video", "audio"):
                continue
            try:
                packets.append((kind, float(fields["pts_time"])))
            except (KeyError, ValueError):
                continue
    finally:
        proc.stdout.close()
        proc.wait()
    if should_stop():
        raise ToolError("中止しました")
    if proc.returncode != 0:
        # 途中で読めなくなったファイルを、読めた所までの結果で「問題なし」と言わないように
        raise ToolError("ファイルを最後まで読めませんでした(壊れているか、動画ファイルではありません)")
    if not packets:
        raise ToolError("ファイルの中身を調べられませんでした(動画ファイルではないか、壊れています)")
    return packets


def check_file(ffprobe, path, should_stop=lambda: False, on_process=lambda p: None):
    """音声が映像よりどれだけ先に置かれているか(秒)と、ファイルの長さ(秒)"""
    packets = read_packets(ffprobe, path, should_stop, on_process)
    return max_audio_lead(packets), max(t for _kind, t in packets) - min(t for _kind, t in packets)


def remux_command(ffmpeg, src, dst):
    return [ffmpeg, "-hide_banner", "-nostdin", "-y", "-loglevel", "error", "-nostats", "-progress", "pipe:1",
            "-i", src, "-map", "0", "-c", "copy", "-max_interleave_delta", "0", "-ignore_unknown", dst]


def check_free_space(path, need):
    """path のあるドライブに、need バイトの空きがあるか。足りなければ ToolError(空きを調べられないときは、そのまま進む)"""
    try:
        free = shutil.disk_usage(os.path.dirname(path) or ".").free
    except OSError:
        return
    if free < need:
        raise ToolError(f"空き容量が足りません(必要 約{need // (1024 * 1024)} MB / 空き {free // (1024 * 1024)} MB)")


def process_file(path, tools, options, app_module=None, log=lambda s: None, progress=lambda f: None,
                 should_stop=lambda: False, on_process=lambda p: None):
    mode, replace = options.get("mode", "need"), bool(options.get("replace"))
    values, duration = {}, 0.0
    if mode in ("check", "need"):
        lead, duration = check_file(tools["ffprobe"], path, should_stop, on_process)
        values["lead"] = f"{lead:.1f}"
        need = lead > LEAD_THRESHOLD_SEC
        log(f"音声の先行: {lead:.1f} 秒" + ("(直したほうがよい)" if need else "(問題なし)"))
        if not need:
            return {"state": "問題ありません", "tag": "skip", "values": values}
        if mode == "check":
            return {"state": f"直したほうがよい(音声が {lead:.0f} 秒 先に置かれています)", "tag": "warn", "values": values}
    progress(0.3)
    base, ext = os.path.splitext(path)
    tmp = base + TEMP_MARK.rstrip(".") + ext
    final = path if replace else base + OUT_SUFFIX + ext
    if not replace and os.path.exists(final):
        raise ToolError(f"同じ名前のファイルが、すでにあります: {os.path.basename(final)}")
    check_free_space(path, os.path.getsize(path) + 64 * 1024 * 1024)        # 詰め直すだけなので、元と同じくらい要る
    try:
        cmd = remux_command(tools["ffmpeg"], path, tmp)
        log("実行: " + subprocess.list2cmdline(cmd))
        run_ffmpeg(cmd, duration, lambda f: progress(0.3 + f * 0.5), should_stop, on_process)
        if not os.path.isfile(tmp) or os.path.getsize(tmp) == 0:
            raise ToolError("詰め直したファイルが、できていません")
        after, _length = check_file(tools["ffprobe"], tmp, should_stop, on_process)
        if after > LEAD_THRESHOLD_SEC:
            raise ToolError(f"詰め直しても、先行が残りました({after:.0f} 秒)。元のファイルは、そのままです")
        values["lead"] = (values.get("lead", "(調べず)") + f" → {after:.1f}")
        stamp = os.stat(path)
        backup = None
        if replace:
            backup = backup_path_for(path)
            os.rename(path, backup)                # 元のファイルを「名前.old」に
            try:
                os.rename(tmp, final)
            except OSError:
                os.rename(backup, path)            # 入れかえられなければ、元に戻す
                raise
        else:
            os.rename(tmp, final)
        try:
            os.utime(final, (stamp.st_atime, stamp.st_mtime))      # 更新日時は、元に合わせる
        except OSError:
            pass
    except OSError as e:
        raise ToolError(f"ファイルを扱えませんでした: {e}")
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
    note = f"(元は {os.path.basename(backup)})" if backup else f" → {os.path.basename(final)}"
    return {"state": "直しました" + note, "tag": "ok", "values": values}


# ---- 画面のうち、このプラグインだけの部分
def build_options(frame, tk, ttk, host):
    mode = str(host.settings.get(SETTING_MODE, "need"))
    mode_var = tk.StringVar(value=mode if mode in dict(MODES) else "need")
    replace_var = tk.BooleanVar(value=bool(host.settings.get(SETTING_REPLACE, False)))
    for value, label in MODES:
        ttk.Radiobutton(frame, text=label, value=value, variable=mode_var).pack(side=tk.LEFT, padx=(0, 10))
    ttk.Checkbutton(frame, text="元の名前に入れかえる(元は「名前.old」で残す。外すと「名前_fixed」で作る)",
                    variable=replace_var).pack(side=tk.LEFT, padx=(16, 0))
    return {"mode": mode_var, "replace": replace_var}


def build_extra_buttons(frame, tk, ttk, window):
    return []


def save_options(host, options):
    host.settings[SETTING_MODE] = options.get("mode", "need")
    host.settings[SETTING_REPLACE] = bool(options.get("replace"))
    try:
        host.save_settings()
    except Exception:  # noqa: BLE001
        pass


def confirm_text(count, options):
    if options.get("mode") == "check":
        return ""
    how = "元の名前に入れかえます(元のファイルは「名前.old」として残ります)" if options.get("replace") \
        else "「名前_fixed」という別のファイルを作ります(元のファイルは、そのまま)"
    which = "調べて、直したほうがよいものだけを" if options.get("mode") == "need" else "全部を"
    return f"{count} 本のうち、{which}詰め直します。\n\n・{how}\n・映像も音声も、エンコードしなおしません\n\nはじめますか?"


def summary_text(counts):
    return (f"終わりました。直した {counts['ok']} 本" + (f" / 直したほうがよい {counts['warn']} 本" if counts["warn"] else "")
            + (f" / 問題なし {counts['skip']} 本" if counts["skip"] else "")
            + (f" / 失敗 {counts['ng']} 本" if counts["ng"] else ""))


# ----------------------------------------------------------------------
# 共通の部品(ファイルの一覧つきの画面。どのプラグインも、同じ形)
# ----------------------------------------------------------------------
class ToolError(Exception):
    """処理できなかったときの理由(そのまま画面に出す文)"""


def find_tool(app_module, name):
    """ffmpeg / ffprobe の場所。本体と同じ探し方(アプリのフォルダ → PATH)を使い、だめなら PATH から探す"""
    finder = getattr(app_module, "find_" + name, None)
    if callable(finder):
        try:
            path = finder()
            if path:
                return path
        except Exception:  # noqa: BLE001
            pass
    return shutil.which(name)


def expand_paths(paths, extensions, skip_marks=()):
    """選んだ・ドロップしたものから、対象のファイルの一覧を作る。フォルダは直下だけ。戻り値: (ファイル, 足さなかった個数)"""
    files, ignored = [], 0

    def wanted(path):
        name = os.path.basename(path).lower()
        return name.endswith(tuple(extensions)) and not any(mark in name for mark in skip_marks)

    for raw in paths:
        path = os.path.normpath(str(raw))
        if os.path.isdir(path):
            try:
                names = sorted(os.listdir(path))
            except OSError:
                ignored += 1
                continue
            files += [os.path.join(path, n) for n in names if wanted(n) and os.path.isfile(os.path.join(path, n))]
        elif os.path.isfile(path) and wanted(path):
            files.append(path)
        else:
            ignored += 1
    unique = []
    for path in files:
        if path not in unique:
            unique.append(path)
    return unique, ignored


def run_ffmpeg(cmd, duration=0.0, progress=lambda fraction: None, should_stop=lambda: False, on_process=lambda proc: None):
    """ffmpeg を動かす(-progress pipe:1 を付けたコマンド)。失敗・中止は ToolError"""
    errors = []
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            creationflags=_NO_WINDOW)
    on_process(proc)
    reader = threading.Thread(target=lambda: errors.extend(
        line.decode("utf-8", errors="replace").rstrip() for line in proc.stderr), daemon=True)
    reader.start()
    for raw in proc.stdout:
        if should_stop():
            proc.kill()
            break
        line = raw.decode("ascii", errors="replace").strip()
        if line.startswith("out_time_ms=") and duration > 0:
            try:
                progress(min(1.0, int(line.split("=", 1)[1]) / 1_000_000 / duration))
            except ValueError:
                pass
    proc.wait()
    reader.join(timeout=5)
    if should_stop():
        raise ToolError("中止しました")
    if proc.returncode != 0:
        raise ToolError("ffmpeg が失敗しました: " + (" / ".join(errors[-3:]) or f"終了コード {proc.returncode}"))
    return errors


def backup_path_for(path):
    """元のファイルを残すときの名前(名前.mkv.old。すでにあれば .old1, .old2 …)"""
    candidate = path + ".old"
    number = 1
    while os.path.exists(candidate):
        candidate = f"{path}.old{number}"
        number += 1
    return candidate


def enable_range_keys(tree):
    """
    一覧で、Shift+↑↓ で範囲を広げて選べるようにする(Tk の一覧は、Shift+クリックにしか対応していないため)。
    Ctrl+A で、ぜんぶ選ぶ。
    """
    state = {"anchor": None}

    def rows(parent=""):
        result = []
        for item in tree.get_children(parent):
            result.append(item)
            if tree.item(item, "open"):
                result.extend(rows(item))
        return result

    def extend(step):
        order = rows()
        current = tree.focus() or (tree.selection() or order[:1] or [""])[0]
        if not order or current not in order:
            return "break"
        if state["anchor"] not in order or state["anchor"] not in tree.selection():
            state["anchor"] = current
        target = order[max(0, min(len(order) - 1, order.index(current) + step))]
        low, high = sorted((order.index(state["anchor"]), order.index(target)))
        tree.selection_set(order[low:high + 1])
        tree.focus(target)
        tree.see(target)
        return "break"

    def forget(_event=None):
        state["anchor"] = None

    def select_all(_event=None):
        tree.selection_set(rows())
        return "break"

    tree.bind("<Shift-Down>", lambda e: extend(1))
    tree.bind("<Shift-Up>", lambda e: extend(-1))
    tree.bind("<Button-1>", forget, add="+")
    tree.bind("<Down>", forget, add="+")
    tree.bind("<Up>", forget, add="+")
    tree.bind("<Control-a>", select_all)
    tree.bind("<Control-A>", select_all)


def _make_window_class(tk, ttk, messagebox, filedialog):
    class ToolWindow(tk.Toplevel):
        """
        ファイルを一覧に足して、ボタンで順に処理する画面。
        プラグインごとの違いは、このファイルの上のほうの定数と関数(WINDOW_TITLE / COLUMNS / build_options / process_file …)で決まる。
        """

        def __init__(self, host, app_module):
            super().__init__(host.app)
            self.host = host
            self.app_module = app_module
            self.title(WINDOW_TITLE)
            self.geometry(WINDOW_SIZE)
            self.minsize(760, 400)
            self._queue = queue.Queue()
            self._worker = None                    # 本体は、閉じるときにこの2つ(_worker / _request_stop)を見る
            self._stop = False
            self._proc = None
            self._closed = False
            self.paths = []
            self.results = {}                      # {行の番号: process_file の戻り値}
            self.status_var = tk.StringVar(value=FIRST_STATUS)
            self.hint_var = tk.StringVar(value="")

            ttk.Label(self, padding=(10, 10, 10, 4), wraplength=WRAP, justify="left", text=INTRO).pack(fill=tk.X)
            options = ttk.Frame(self, padding=(10, 2))
            options.pack(fill=tk.X)
            self.option_vars = build_options(options, tk, ttk, host)

            mid = ttk.Frame(self, padding=(10, 4))
            mid.pack(fill=tk.BOTH, expand=True)
            columns = (("file", "ファイル", 300),) + tuple(COLUMNS) + (("state", "状態", 300),)
            self.column_keys = [c[0] for c in columns]
            self.tree = ttk.Treeview(mid, columns=self.column_keys, show="headings", selectmode="extended")
            for key, label, width in columns:
                self.tree.heading(key, text=label)
                self.tree.column(key, width=width, anchor="w")
            scroll = ttk.Scrollbar(mid, orient="vertical", command=self.tree.yview)
            self.tree.configure(yscrollcommand=scroll.set)
            enable_range_keys(self.tree)
            self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
            scroll.pack(side=tk.LEFT, fill=tk.Y)
            self.tree.tag_configure("ok", background="#c6efce", foreground="#006100")
            self.tree.tag_configure("ng", background="#ffc7ce", foreground="#9c0006")
            self.tree.tag_configure("warn", background="#ffeb9c", foreground="#7f6000")
            self.tree.tag_configure("skip", foreground="#666666")
            self.tree.bind("<<TreeviewSelect>>", lambda e: self._show_detail())
            self.detail_var = tk.StringVar(value="")
            ttk.Label(self, textvariable=self.detail_var, padding=(10, 0), wraplength=WRAP, justify="left").pack(fill=tk.X)
            ttk.Label(self, textvariable=self.hint_var, padding=(10, 0), foreground="#666666",
                      wraplength=WRAP, justify="left").pack(fill=tk.X)

            ops = ttk.Frame(self, padding=(10, 6))
            ops.pack(fill=tk.X)
            self.add_button = ttk.Button(ops, text="ファイルを選ぶ...", command=self._choose)
            self.add_button.pack(side=tk.LEFT)
            self.clear_button = ttk.Button(ops, text="一覧を空にする", command=self._clear)
            self.clear_button.pack(side=tk.LEFT, padx=(6, 0))
            self.start_button = ttk.Button(ops, text=START_LABEL, command=self._start)
            self.start_button.pack(side=tk.LEFT, padx=(18, 0))
            self.stop_button = ttk.Button(ops, text="中止", command=self._request_stop)
            self.stop_button.pack(side=tk.LEFT, padx=(6, 0))
            self.extra_buttons = build_extra_buttons(ops, tk, ttk, self)
            ttk.Button(ops, text="閉じる", command=self._close).pack(side=tk.RIGHT)

            bottom = ttk.Frame(self, padding=(10, 0, 10, 10))
            bottom.pack(fill=tk.X)
            self.progress = ttk.Progressbar(bottom, mode="determinate", maximum=100)
            self.progress.pack(fill=tk.X)
            ttk.Label(bottom, textvariable=self.status_var, wraplength=WRAP, justify="left").pack(anchor="w", pady=(2, 0))

            self.protocol("WM_DELETE_WINDOW", self._close)
            self._setup_dnd()
            self._update_buttons()
            self.after(150, self._poll)

        # ---- 部品
        def _busy(self):
            return self._worker is not None and self._worker.is_alive()

        def _update_buttons(self):
            busy = self._busy()
            for button in (self.add_button, self.clear_button):
                button.state(["disabled" if busy else "!disabled"])
            self.start_button.state(["disabled" if (busy or not self.paths) else "!disabled"])
            self.stop_button.state(["!disabled" if busy else "disabled"])
            for button in self.extra_buttons:
                button.state(["disabled" if (busy or not self.results) else "!disabled"])

        def _row(self, index, state, values=None):
            values = values or {}
            return [os.path.basename(self.paths[index]) if key == "file" else (state if key == "state" else values.get(key, ""))
                    for key in self.column_keys]

        def _show_detail(self):
            selected = self.tree.selection()
            result = self.results.get(int(selected[0])) if selected else None
            self.detail_var.set((result or {}).get("detail", ""))

        def _setup_dnd(self):
            """ドラッグ&ドロップ(本体のツールの画面と同じく、tkinterdnd2 が入っているときだけ使える)"""
            try:
                from tkinterdnd2 import TkinterDnD, DND_FILES  # type: ignore
                TkinterDnD._require(self)
                self.tree.drop_target_register(DND_FILES)
                self.tree.dnd_bind("<<Drop>>", self._on_drop)
                self.hint_var.set("一覧にファイル(またはフォルダ)をドラッグ&ドロップしても追加できます")
            except Exception:  # noqa: BLE001
                self.hint_var.set("ドラッグ&ドロップを使うには、コマンドプロンプトで  pip install tkinterdnd2  を実行して"
                                  "再起動してください(使わなくても、「ファイルを選ぶ」から追加できます)")

        def _on_drop(self, event):
            try:
                dropped = list(self.tk.splitlist(event.data))
            except tk.TclError:
                dropped = [event.data]
            self.add_paths(dropped)

        def _choose(self):
            if self._busy():
                return
            pattern = " ".join("*" + ext for ext in EXTENSIONS)
            chosen = filedialog.askopenfilenames(parent=self, title="ファイルを選ぶ(複数選べます)",
                                                 filetypes=[("対象のファイル", pattern), ("すべてのファイル", "*.*")])
            self.add_paths(list(chosen or ()))

        def add_paths(self, paths):
            if self._busy():
                return
            files, ignored = expand_paths(paths, EXTENSIONS, SKIP_MARKS)
            added = 0
            for path in files:
                if path not in self.paths:
                    self.paths.append(path)
                    index = len(self.paths) - 1
                    self.tree.insert("", tk.END, iid=str(index), values=self._row(index, NOT_YET))
                    added += 1
            if added or ignored:
                self.status_var.set(f"{added} 本を足しました" + (f"(対象ではない {ignored} 個は足していません)" if ignored else ""))
            self._update_buttons()

        def _clear(self):
            if self._busy():
                return
            self.paths, self.results = [], {}
            self.tree.delete(*self.tree.get_children())
            try:
                while True:
                    self._queue.get_nowait()             # 前の処理の、まだ画面に出していない知らせは捨てる
            except queue.Empty:
                pass
            self.progress.configure(value=0)
            self.detail_var.set("")
            self._update_buttons()

        # ---- 実行
        def _start(self):
            if self._busy() or not self.paths:
                return
            tools = {name: find_tool(self.app_module, name) for name in ("ffmpeg", "ffprobe")}
            missing = [name for name in REQUIRED_TOOLS if not tools.get(name)]
            if missing:
                messagebox.showerror(WINDOW_TITLE, " / ".join(missing) + " が見つかりません。\n「ツール」→「環境セットアップ...」で確かめてください。",
                                     parent=self)
                return
            todo = [i for i in range(len(self.paths)) if (self.results.get(i) or {}).get("tag") != "ok" or REDO_DONE]
            if not todo:
                messagebox.showinfo(WINDOW_TITLE, "一覧のファイルは、すべて終わっています。", parent=self)
                return
            options = {key: var.get() for key, var in self.option_vars.items()}
            question = confirm_text(len(todo), options)
            if question and not messagebox.askyesno(WINDOW_TITLE, question, parent=self):
                return
            save_options(self.host, options)
            self._stop = False
            self._worker = threading.Thread(target=self._work, args=(todo, tools, options), daemon=True)
            self._worker.start()
            self._update_buttons()

        def _work(self, todo, tools, options):
            counts = {"ok": 0, "ng": 0, "warn": 0, "skip": 0}

            def log(line):
                self.host.log(LOG_PREFIX + line)
            for count, index in enumerate(todo, 1):
                if self._stop:
                    break
                path = self.paths[index]
                name = os.path.basename(path)
                self._queue.put(("row", index, {"state": WORKING, "tag": ""}))
                self._queue.put(("status", f"{count} / {len(todo)} 本目: {name}"))
                self._queue.put(("progress", 0.0))
                log(f"開始: {path}")
                try:
                    result = process_file(
                        path, tools, options, self.app_module, log=log,
                        progress=lambda fraction: self._queue.put(("progress", fraction)),
                        should_stop=lambda: self._stop,
                        on_process=lambda proc: setattr(self, "_proc", proc))
                except ToolError as e:
                    reason = str(e)
                    if self._stop:                       # 中止は、失敗に数えない(行は「まだ」の扱いに戻す)
                        result = {"state": "中止しました", "tag": ""}
                    elif reason.startswith(SKIP_PREFIXES):
                        result = {"state": reason, "tag": "skip"}
                    else:
                        result = {"state": FAILED + reason, "tag": "ng"}
                except Exception as e:  # noqa: BLE001
                    result = {"state": f"{FAILED}{type(e).__name__}: {e}", "tag": "ng"}
                finally:
                    self._proc = None
                if result.get("tag"):
                    counts[result["tag"]] = counts.get(result["tag"], 0) + 1
                log(f"{name}: {result['state']}")
                self._queue.put(("row", index, result))
            text = summary_text(counts) + ("(途中で中止しました)" if self._stop else "")
            self._queue.put(("status", text))
            log(text)

        def _request_stop(self):
            """中止(本体を閉じるときにも呼ばれる)"""
            if self._busy():
                self._stop = True
                self.status_var.set("中止しています...")
                proc = self._proc
                if proc is not None:
                    try:
                        proc.kill()
                    except Exception:  # noqa: BLE001
                        pass

        def _poll(self):
            """裏の処理からの知らせを、画面に出す。途中で失敗しても、次の回は必ず動かす(ここが止まると、画面が固まったままになる)"""
            if self._closed:
                return
            try:
                self._drain()
            except Exception as e:  # noqa: BLE001
                try:
                    self.host.log(f"[プラグイン] 画面の更新で失敗しました: {type(e).__name__}: {e}")
                except Exception:  # noqa: BLE001
                    pass
            finally:
                if not self._closed:
                    try:
                        self._update_buttons()
                    except Exception:  # noqa: BLE001
                        pass                             # ボタンの更新で失敗しても、次の回は動かす
                    try:
                        self.after(150, self._poll)
                    except Exception:  # noqa: BLE001
                        pass                             # 画面がもう無い

        def _drain(self):
            try:
                while True:
                    kind, *rest = self._queue.get_nowait()
                    if rest and isinstance(rest[0], int) and not isinstance(rest[0], bool) and kind not in ("status", "progress") \
                            and (rest[0] >= len(self.paths) or not self.tree.exists(str(rest[0]))):
                        continue                         # 一覧を空にしたあとに届いた、古い行の知らせ
                    if kind == "row":
                        index, result = rest
                        if result.get("tag"):
                            self.results[index] = result
                        tag = result.get("tag", "")
                        self.tree.item(str(index), values=self._row(index, result["state"], result.get("values")),
                                       tags=((tag,) if tag else ()))
                        self.tree.see(str(index))
                    elif kind == "status":
                        self.status_var.set(rest[0])
                    elif kind == "progress":
                        self.progress.configure(value=rest[0] * 100.0)
            except queue.Empty:
                pass

        def _close(self):
            if self._busy():
                if not messagebox.askyesno("確認", "処理の途中です。中止して閉じますか?\n(途中のファイルは、元のまま残ります)", parent=self):
                    return
                self._request_stop()
                self._worker.join(timeout=10)
            self._closed = True
            self.destroy()

    return ToolWindow


def register(host):
    """起動時に、本体から1回呼ばれる"""
    import tkinter as tk
    from tkinter import ttk, messagebox, filedialog

    app_module = sys.modules.get(type(host.app).__module__)
    if app_module is None:                       # 見つからないときは、本体の関数の置き場所から直接たどる
        import types
        app_module = types.SimpleNamespace(**getattr(type(host.app).__init__, "__globals__", {}))
    window_class = _make_window_class(tk, ttk, messagebox, filedialog)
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
        state["window"] = window_class(host, app_module)

    host.add_tool_menu_item(MENU_LABEL, open_window)
