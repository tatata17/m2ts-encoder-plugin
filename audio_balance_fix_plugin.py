# -*- coding: utf-8 -*-
"""
m2ts-encoder のプラグイン: 左右の音量差を直す

片方のチャンネル(たいていは左)だけ音が小さい動画を、左右がそろった音声に作りなおします。
映像はエンコードしなおしません(音声だけを作りなおします)。

やること(もとにしたバッチと同じ決め方です):
  1. 左と右の音量を、それぞれ測る(平均と最大)
  2. 小さいほうを、平均の差のぶんだけ上げる
       ・上げたあとの最大が -3 dB を超えないところまで(音割れを避ける)
       ・上げる量は、最大 24 dB まで
  3. リミッターをかけて、AAC(192 kbps)にする
  4. できたファイルの音声は2本: 1本目=左右をそろえた音声 / 2本目=元の音声(そのまま)

・元のファイルは変更しません。同じフォルダに、新しいファイル(名前の後ろに「_左右補正」)を作ります。
・左右の差が 1 dB に満たないファイルは、何もしません。
・「調べるだけ」にすると、音量を測って結果を出すだけで、ファイルは作りません。

使い方: 「ツール」→「プラグインフォルダを開く」で開くフォルダにこのファイルを置き、アプリを起動しなおします。
        「ツール」→「プラグイン」→「左右の音量差を直す...」から、直したい動画を選びます。
"""
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading

PLUGIN_API_VERSION = 1
PLUGIN_VERSION = "2026.12.01.2"

MENU_LABEL = "左右の音量差を直す..."
WINDOW_TITLE = "左右の音量差を直す"
WINDOW_SIZE = "1100x560"
WRAP = 1060
INTRO = ("片方のチャンネルだけ音が小さい動画を、左右がそろった音声に作りなおします。映像はエンコードしなおしません。"
         "元のファイルは変更せず、同じフォルダに「名前_左右補正」を作ります(1本目=そろえた音声 / 2本目=元の音声)。")
FIRST_STATUS = "直したい動画を「ファイルを選ぶ」から選んでください。"
EXTENSIONS = (".mp4", ".mkv", ".m4v", ".mov", ".ts", ".m2ts", ".mpg", ".mpeg", ".vob", ".avi")
OUT_SUFFIX = "_左右補正"
TEMP_MARK = ".balfix."
SKIP_MARKS = (TEMP_MARK, OUT_SUFFIX.lower() + ".")
COLUMNS = (("left", "左(平均 / 最大)", 150), ("right", "右(平均 / 最大)", 150), ("gain", "上げる量", 130))
NOT_YET, WORKING, FAILED = "まだ調べていません", "調べています...", "直せませんでした: "
START_LABEL = "はじめる"
REDO_DONE = False
LOG_PREFIX = "[左右の音量差] "
SKIP_PREFIXES = ("左右の差が", "音声が", "これ以上")
SETTING_CHECK_ONLY = "plugin_balance_fix_check_only"
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0

MIN_DIFF_DB = 1.0        # 左右の平均の差がこれより小さければ、直さない
PEAK_CEILING_DB = -3.0   # 上げたあとの最大が、これを超えないようにする
MAX_GAIN_DB = 24.0       # 上げる量の上限
_VOLUME_LINE = re.compile(r"Parsed_volumedetect_(\d+).*?(mean_volume|max_volume):\s*(-?[\d.]+|-?inf)\s*dB")


# ----------------------------------------------------------------------
# 測る・直す(画面を使わない部分)
# ----------------------------------------------------------------------
def probe(ffprobe, path):
    cmd = [ffprobe, "-v", "error", "-show_entries", "stream=index,codec_type,channels:format=duration", "-of", "json", path]
    try:
        done = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=120, creationflags=_NO_WINDOW)
        data = json.loads(done.stdout.decode("utf-8", errors="replace"))
    except Exception as e:  # noqa: BLE001
        raise ToolError(f"ファイルの中身を調べられませんでした({type(e).__name__}: {e})")
    streams = data.get("streams") or []
    if not streams:
        raise ToolError("ファイルの中身を調べられませんでした(動画ファイルではないか、壊れています)")
    try:
        duration = float((data.get("format") or {}).get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0.0
    return {"streams": streams, "duration": duration}


def parse_volumes(lines):
    """
    volumedetect の出力から、左と右の (平均, 最大) を読む。フィルターは 左→右 の順に並べてあるので、番号の小さいほうが左。
    読めなければ ToolError。
    """
    found = {}
    for line in lines:
        m = _VOLUME_LINE.search(line)
        if m:
            value = float("-inf") if "inf" in m.group(3) else float(m.group(3))
            found.setdefault(int(m.group(1)), {})[m.group(2)] = value
    sides = [found[k] for k in sorted(found)]
    if len(sides) != 2 or any("mean_volume" not in s or "max_volume" not in s for s in sides):
        raise ToolError("音量を測れませんでした")
    return (sides[0]["mean_volume"], sides[0]["max_volume"]), (sides[1]["mean_volume"], sides[1]["max_volume"])


def measure(ffmpeg, path, duration=0.0, progress=lambda f: None, should_stop=lambda: False, on_process=lambda p: None):
    """左と右の音量を、1回の読みこみで測る。戻り値: ((左の平均, 左の最大), (右の平均, 右の最大))"""
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-nostats", "-progress", "pipe:1", "-fflags", "+discardcorrupt", "-i", path,
           "-filter_complex", "[0:a:0]asplit=2[a][b];[a]pan=mono|c0=c0,volumedetect[l];[b]pan=mono|c0=c1,volumedetect[r]",
           "-map", "[l]", "-f", "null", "-", "-map", "[r]", "-f", "null", "-"]
    return parse_volumes(run_ffmpeg(cmd, duration, progress, should_stop, on_process))


def decide_gain(left, right):
    """
    どちらを、どれだけ上げるかを決める。戻り値: (上げる側 "L"/"R"/"", 上げる量 dB, 決めた理由)
      平均の差のぶんだけ上げる。ただし、上げたあとの最大が -3 dB を超えない量まで。上限は 24 dB。
    """
    (l_mean, l_max), (r_mean, r_max) = left, right
    if l_mean == float("-inf") and r_mean == float("-inf"):
        return "", 0.0, "音が入っていません"
    side, quiet_mean, quiet_max, loud_mean = ("L", l_mean, l_max, r_mean) if l_mean <= r_mean else ("R", r_mean, r_max, l_mean)
    if quiet_mean == float("-inf"):
        return "", 0.0, "片方のチャンネルに、音が入っていません(上げても直りません)"
    diff = round(loud_mean - quiet_mean, 1)
    if diff < MIN_DIFF_DB:
        return "", 0.0, f"左右の差がほとんどありません({diff:.1f} dB)"
    gain, reason = diff, "平均の差"
    safe = round(PEAK_CEILING_DB - quiet_max, 1)
    if gain > safe:
        gain, reason = safe, "音割れを避けるため、差のぶんより少なめ"
    if gain > MAX_GAIN_DB:
        gain, reason = MAX_GAIN_DB, "上限の 24 dB"
    if gain <= 0:
        return "", 0.0, "これ以上は上げられません(小さいほうの最大が、すでに -3 dB に届いています)"
    return side, round(gain, 1), reason


def output_path_for(path):
    base, ext = os.path.splitext(path)
    ext = ext.lower() if ext.lower() in (".mp4", ".mkv") else ".mp4"     # mp4 / mkv 以外は、バッチと同じく mp4 にする
    return base + OUT_SUFFIX + ext


def build_command(ffmpeg, src, dst, side, gain):
    fix = ("[L]volume={g}dB[NL];[NL][R]" if side == "L" else "[R]volume={g}dB[NR];[L][NR]").format(g=gain)
    graph = ("[0:a:0]channelsplit=channel_layout=stereo[L][R];" + fix
             + "join=inputs=2:channel_layout=stereo[bal];[bal]alimiter=limit=0.89:attack=5:release=50[afix]")
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-y", "-loglevel", "error", "-nostats", "-progress", "pipe:1",
           "-fflags", "+discardcorrupt", "-i", src, "-filter_complex", graph,
           "-map", "0:v", "-map", "[afix]", "-map", "0:a:0"]
    if os.path.splitext(src)[1].lower() == os.path.splitext(dst)[1].lower():
        cmd += ["-map", "0:s?"]                  # 字幕は、入れ物が同じ(mkv→mkv / mp4→mp4)ときだけ写す。ts などの字幕は、mp4 に入らない
    cmd += ["-c", "copy", "-c:a:0", "aac", "-b:a:0", "192k", "-c:a:1", "copy",
           "-metadata:s:a:0", "language=jpn", "-metadata:s:a:1", "language=jpn",
           "-metadata:s:a:0", "title=左右をそろえた音声", "-metadata:s:a:1", "title=元の音声",
           "-disposition:a:0", "default", "-disposition:a:1", "0"]
    if dst.lower().endswith(".mp4"):
        cmd += ["-movflags", "+faststart"]
    return cmd + [dst]


def text_db(pair):
    return " / ".join("無音" if v == float("-inf") else f"{v:.1f}" for v in pair) + " dB"


def process_file(path, tools, options, app_module=None, log=lambda s: None, progress=lambda f: None,
                 should_stop=lambda: False, on_process=lambda p: None):
    info = probe(tools["ffprobe"], path)
    audio = [s for s in info["streams"] if s.get("codec_type") == "audio"]
    if not audio:
        raise ToolError("音声がありません")
    if audio[0].get("channels") != 2:
        raise ToolError(f"音声が {audio[0].get('channels')} チャンネルです(直せるのは、ステレオ=2チャンネルの音声です)")
    check_only = bool(options.get("check_only"))
    share = 1.0 if check_only else 0.4            # 進みぐあい: 測る 40% → 作る 60%
    left, right = measure(tools["ffmpeg"], path, info["duration"], lambda f: progress(f * share), should_stop, on_process)
    side, gain, reason = decide_gain(left, right)
    values = {"left": text_db(left), "right": text_db(right),
              "gain": f"{'左' if side == 'L' else '右'}を +{gain:.1f} dB" if side else "-"}
    log(f"左 {text_db(left)} / 右 {text_db(right)} → " + (values["gain"] + f"({reason})" if side else reason))
    if not side:
        return {"state": reason, "tag": "skip", "values": values, "detail": reason}
    detail = f"{values['gain']}(決めかた: {reason})"
    if check_only:
        return {"state": "調べました(直していません): " + values["gain"], "tag": "warn", "values": values, "detail": detail}
    target = output_path_for(path)
    if os.path.exists(target):
        raise ToolError(f"同じ名前のファイルが、すでにあります: {os.path.basename(target)}")
    base, ext = os.path.splitext(target)
    tmp = base + TEMP_MARK.rstrip(".") + ext
    try:
        cmd = build_command(tools["ffmpeg"], path, tmp, side, gain)
        log("実行: " + subprocess.list2cmdline(cmd))
        run_ffmpeg(cmd, info["duration"], lambda f: progress(share + f * (1 - share)), should_stop, on_process)
        out = probe(tools["ffprobe"], tmp)
        if len([s for s in out["streams"] if s.get("codec_type") == "audio"]) != 2:
            raise ToolError("できたファイルの音声が、2本になっていません")
        if info["duration"] > 0 and abs(out["duration"] - info["duration"]) > max(2.0, info["duration"] * 0.01):
            raise ToolError("できたファイルの長さが、元と違います")
        os.rename(tmp, target)
    except OSError as e:
        raise ToolError(f"ファイルを扱えませんでした: {e}")
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
    return {"state": f"直しました → {os.path.basename(target)}", "tag": "ok", "values": values, "detail": detail}


# ---- 画面のうち、このプラグインだけの部分
def build_options(frame, tk, ttk, host):
    check_only = tk.BooleanVar(value=bool(host.settings.get(SETTING_CHECK_ONLY, False)))
    ttk.Checkbutton(frame, text="調べるだけ(音量を測って結果を出す。ファイルは作らない)", variable=check_only).pack(side=tk.LEFT)
    return {"check_only": check_only}


def build_extra_buttons(frame, tk, ttk, window):
    return []


def save_options(host, options):
    host.settings[SETTING_CHECK_ONLY] = bool(options.get("check_only"))
    try:
        host.save_settings()
    except Exception:  # noqa: BLE001
        pass


def confirm_text(count, options):
    if options.get("check_only"):
        return ""
    return (f"{count} 本の左右の音量を測り、差があるものは、音声を作りなおします。\n\n"
            "・元のファイルは変更しません。同じフォルダに「名前_左右補正」を作ります\n"
            "・二か国語(左=日本語 / 右=英語)の動画は選ばないでください。左右で別の音なので、そろえても意味がありません\n\n"
            "はじめますか?")


def summary_text(counts):
    return (f"終わりました。直した {counts['ok']} 本" + (f" / 調べただけ {counts['warn']} 本" if counts["warn"] else "")
            + (f" / 直さなかった {counts['skip']} 本" if counts["skip"] else "")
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
            self.progress.configure(value=0)
            self.detail_var.set("")
            self._update_buttons()

        # ---- 実行
        def _start(self):
            if self._busy() or not self.paths:
                return
            tools = {name: find_tool(self.app_module, name) for name in ("ffmpeg", "ffprobe")}
            if not all(tools.values()):
                messagebox.showerror(WINDOW_TITLE, "ffmpeg / ffprobe が見つかりません。\n「ツール」→「環境セットアップ...」で確かめてください。",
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
                    result = {"state": reason, "tag": "skip"} if reason.startswith(SKIP_PREFIXES) \
                        else {"state": FAILED + reason, "tag": "ng"}
                except Exception as e:  # noqa: BLE001
                    result = {"state": f"{FAILED}{type(e).__name__}: {e}", "tag": "ng"}
                finally:
                    self._proc = None
                counts[result.get("tag") or "ok"] = counts.get(result.get("tag") or "ok", 0) + 1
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
            if self._closed:
                return
            try:
                while True:
                    kind, *rest = self._queue.get_nowait()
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
            self._update_buttons()
            self.after(150, self._poll)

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
