# -*- coding: utf-8 -*-
"""
m2ts-encoder のプラグイン: 録画の傷を調べる(ts / m2ts)

録画したままのファイル(ts / m2ts)を読んで、放送の受信や録画の途中で抜け落ちた所(ドロップ)を数えます。
エンコードの前に調べておくと、エンコード後のノイズや音とびが「元の録画の傷」なのか「エンコードの失敗」なのかを
見分けられます(元の録画に傷がある所は、エンコードをやりなおしても直りません)。

調べること:
  ・欠落(ドロップ)   … パケットの通し番号(連続性カウンター)が飛んでいる所。映像・音声・そのほかに分けて数える
  ・受信エラー        … 受信機が「壊れている」と印を付けたパケット
  ・スクランブル      … 暗号がかかったままのパケット(再生もエンコードもできない部分)
  それぞれ、録画の先頭から何分何秒あたりかを出します(時刻は、録画に入っている時計=PCR から求めます)。

・ファイルは読むだけで、変更しません。ffprobe を、映像・音声の見分けにだけ使います(ffmpeg は使いません)。
・結果は、行を選ぶと下に出ます。「結果を保存...」で、テキストに書き出せます。
・「結果を録画の横に残す」にすると、録画と同じフォルダに「名前.傷.txt」を作ります(傷が無かったファイルには作りません)。

使い方: 「ツール」→「プラグインフォルダを開く」で開くフォルダにこのファイルを置き、アプリを起動しなおします。
        「ツール」→「プラグイン」→「録画の傷を調べる...」から、調べたい ts / m2ts を選びます。

本体の内部の関数を借りています: find_ffprobe(ffprobe の場所を探す)。
本体の更新のあとで動かなくなったら、まずここを疑ってください(借りられないときは、自前の探し方に切りかえます)。
"""
import json
import os
import queue
import shutil
import subprocess
import sys
import threading

PLUGIN_API_VERSION = 1
PLUGIN_VERSION = "2026.12.02.2"

MENU_LABEL = "録画の傷を調べる..."
WINDOW_TITLE = "録画の傷を調べる(ts / m2ts)"
WINDOW_SIZE = "1100x600"
WRAP = 1060
INTRO = ("録画したままのファイルを読んで、途中で抜け落ちた所(ドロップ)を数えます。ここで傷が見つかった所は、"
         "エンコードをやりなおしても直りません(元の録画の傷です)。ファイルは読むだけで、変更しません。")
FIRST_STATUS = "調べたい ts / m2ts を「ファイルを選ぶ」から選んでください。"
EXTENSIONS = (".ts", ".m2ts", ".mts", ".m2t")
SKIP_MARKS = ()
COLUMNS = (("video", "映像の欠落", 100), ("audio", "音声の欠落", 100), ("other", "そのほか", 90),
           ("error", "受信エラー", 90), ("scrambled", "スクランブル", 100))
NOT_YET, WORKING, FAILED = "まだ調べていません", "調べています...", "調べられませんでした: "
START_LABEL = "調べる"
REQUIRED_TOOLS = ("ffprobe",)      # 無いと始められないもの
REDO_DONE = True
LOG_PREFIX = "[録画の傷] "
SKIP_PREFIXES = ()
SETTING_SIDECAR = "plugin_ts_drop_check_sidecar"
SIDECAR_SUFFIX = ".傷.txt"
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0

SYNC = 0x47
NULL_PID = 0x1FFF
CHUNK_PACKETS = 20000
MERGE_SECONDS = 1.0          # 同じ種類の欠落が、この秒数のうちに続いたら、1か所にまとめる
KIND_LABEL = {"video": "映像", "audio": "音声", "other": "そのほか", "error": "受信エラー"}


# ----------------------------------------------------------------------
# 調べる(画面を使わない部分)
# ----------------------------------------------------------------------
def detect_packet_layout(head):
    """TS のパケットの大きさと、先頭のずれを調べる。戻り値: (大きさ 188/192/204, 最初の同期バイトの位置)。分からなければ None"""
    for size in (188, 192, 204):
        for offset in range(size):
            if offset + size * 7 < len(head) and all(head[offset + size * k] == SYNC for k in range(8)):
                return size, offset
    return None


def scan_ts(path, kind_of_pid=None, progress=lambda fraction: None, should_stop=lambda: False):
    """
    TS を先頭から読んで、欠落・受信エラー・スクランブルを数える。
      kind_of_pid: {PID: "video"/"audio"}(無い PID は "other")
    戻り値: {"packets": 総数, "duration": 秒, "counts": {"video","audio","other","error","scrambled"}(パケット数),
             "events": [{"time": 秒 or None, "kind": 種類, "pid": PID, "count": 個数}, ...], "sync_lost": 同期を失った回数}
    """
    kind_of_pid = kind_of_pid or {}
    total = max(os.path.getsize(path), 1)
    counts = {"video": 0, "audio": 0, "other": 0, "error": 0, "scrambled": 0}
    events = []
    last_cc = {}
    get_cc = last_cc.get
    dup_pids = set()
    state = {"first": None, "prev": None, "clock": 0.0, "pid": None}     # PCR から作る、先頭からの時刻

    def now():
        return state["clock"] if state["first"] is not None else None

    def add_event(kind, pid, lost):
        counts[kind] += lost                             # 抜けた個数(通し番号の飛びから数える。16個を超える抜けは、少なめに出る)
        t = now()
        if events:
            last = events[-1]
            if last["kind"] == kind and last["pid"] == pid and (
                    (t is None and last["time"] is None) or
                    (t is not None and last["time"] is not None and t - last["end"] <= MERGE_SECONDS)):
                last["count"] += lost
                last["end"] = t
                return
        events.append({"time": t, "end": t, "kind": kind, "pid": pid, "count": lost})

    with open(path, "rb") as f:
        head = f.read(204 * 9)
        layout = detect_packet_layout(head)
        if layout is None:
            raise ToolError("TS(放送の録画)の形をしていません")
        size, offset = layout
        f.seek(offset)
        position, packets, sync_lost = offset, 0, 0
        while True:
            if should_stop():
                raise ToolError("中止しました")
            chunk = f.read(size * CHUNK_PACKETS)
            if len(chunk) < size:
                break
            usable = len(chunk) - len(chunk) % size
            syncs = chunk[0:usable:size]
            good = len(syncs) - len(syncs.lstrip(b"G"))      # 先頭から、同期バイト(0x47 = "G")が正しく続いている個数
            if good == 0:
                # 同期バイトがずれている(途中にごみが入っている)。次に8個そろう所まで読みとばす
                sync_lost += 1
                rest = chunk + f.read(size * 9)
                found = None
                for skip in range(1, max(1, len(rest) - size * 8)):
                    if rest[skip] == SYNC and all(rest[skip + size * k] == SYNC for k in range(8)):
                        found = skip
                        break
                position += found if found is not None else len(chunk)
                f.seek(position)
                last_cc.clear()                          # ずれた直後は、通し番号を比べない
                continue
            usable = good * size                         # ずれる手前までを、ふつうに調べる(続きは、次の回で合わせなおす)
            # ここが、いちばん回数の多い所(1ギガバイトで約570万回)。1個ごとの手間を、できるだけ少なくしてある
            index = -1
            for x1, x2, x3 in zip(chunk[1:usable:size], chunk[2:usable:size], chunk[3:usable:size]):
                index += 1
                pid = ((x1 & 0x1F) << 8) | x2
                if pid == NULL_PID:
                    continue
                if x3 & 0x20 or x1 & 0x80:               # 時計(PCR)や「ここで切れている」の印があるパケット・受信エラー: まれなので、ていねいに見る
                    discontinuity = False
                    if x3 & 0x20:
                        base = index * size
                        if chunk[base + 4] > 0:
                            flags = chunk[base + 5]
                            discontinuity = bool(flags & 0x80)
                            if flags & 0x10 and chunk[base + 4] >= 7 and (state["pid"] is None or state["pid"] == pid):
                                state["pid"] = pid
                                raw = chunk[base + 6:base + 11]
                                pcr = ((raw[0] << 25) | (raw[1] << 17) | (raw[2] << 9) | (raw[3] << 1) | (raw[4] >> 7)) / 90000.0
                                if state["first"] is None:
                                    state["first"] = pcr
                                elif 0 < pcr - state["prev"] < 10:
                                    state["clock"] += pcr - state["prev"]    # 時計が飛んだ所(番組の切れ目など)は、進めない
                                state["prev"] = pcr
                    if x1 & 0x80:
                        add_event("error", pid, 1)
                        last_cc.pop(pid, None)
                        continue
                    if discontinuity:
                        last_cc[pid] = x3 & 0x0F
                        continue
                if not x3 & 0x10:                        # 中身(ペイロード)の無いパケットは、通し番号が進まない
                    continue
                cc = x3 & 0x0F
                previous = get_cc(pid)
                last_cc[pid] = cc
                if previous is None or cc == (previous + 1) & 0x0F:
                    if x3 & 0xC0:
                        counts["scrambled"] += 1
                    continue
                if x3 & 0xC0:
                    counts["scrambled"] += 1
                if cc == previous and pid not in dup_pids:
                    dup_pids.add(pid)                    # 同じパケットが2回続くのは、決まりで許されている(1回まで)
                    continue
                dup_pids.discard(pid)
                add_event(kind_of_pid.get(pid, "other"), pid, (cc - previous - 1) & 0x0F or 16)
            packets += usable // size
            position += usable
            if usable != len(chunk):
                f.seek(position)
            progress(min(1.0, position / total))
    for event in events:
        event.pop("end", None)
    return {"packets": packets, "duration": state["clock"], "counts": counts, "events": events, "sync_lost": sync_lost}


def stream_kinds(ffprobe, path):
    """PID ごとの種類(映像 / 音声)。調べられなければ空(その場合、欠落はすべて「そのほか」に入る)"""
    cmd = [ffprobe, "-v", "error", "-show_entries", "stream=id,codec_type", "-of", "json", path]
    try:
        done = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=120, creationflags=_NO_WINDOW)
        streams = json.loads(done.stdout.decode("utf-8", errors="replace")).get("streams") or []
    except Exception:  # noqa: BLE001
        return {}
    kinds = {}
    for s in streams:
        try:
            pid = int(str(s.get("id", "")), 0)
        except ValueError:
            continue
        if s.get("codec_type") in ("video", "audio"):
            kinds[pid] = s["codec_type"]
    return kinds


def time_text(seconds):
    if seconds is None:
        return "(時刻不明)"
    seconds = int(seconds)
    return f"{seconds // 3600}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}" if seconds >= 3600 else f"{seconds // 60}:{seconds % 60:02d}"


def report_lines(path, result):
    """結果を、人が読む文にする(保存するテキストと同じもの)"""
    c = result["counts"]
    places = {k: len([e for e in result["events"] if e["kind"] == k]) for k in ("video", "audio", "other", "error")}
    lines = [f"ファイル: {path}",
             f"長さ: {time_text(result['duration'])}  /  パケット: {result['packets']:,} 個",
             f"映像の欠落: {places['video']} か所({c['video']} 個)  /  音声の欠落: {places['audio']} か所({c['audio']} 個)"
             f"  /  そのほかの欠落: {places['other']} か所({c['other']} 個)",
             f"受信エラー: {places['error']} か所({c['error']} 個)  /  スクランブルのまま: {c['scrambled']:,} 個"
             + (f"  /  同期のずれ: {result['sync_lost']} 回" if result["sync_lost"] else "")]
    if result["events"]:
        lines.append("--- 見つかった所(録画の先頭からの時刻) ---")
        for e in result["events"]:
            lines.append(f"{time_text(e['time']):>8}  {KIND_LABEL[e['kind']]}  {e['count']} 個  (PID 0x{e['pid']:04X})")
    else:
        lines.append("欠落・受信エラーは、ありません。")
    return lines


def process_file(path, tools, options, app_module=None, log=lambda s: None, progress=lambda f: None,
                 should_stop=lambda: False, on_process=lambda p: None):
    kinds = stream_kinds(tools["ffprobe"], path)
    result = scan_ts(path, kinds, progress, should_stop)
    c = result["counts"]
    places = {k: len([e for e in result["events"] if e["kind"] == k]) for k in ("video", "audio", "other", "error")}
    values = {k: (f"{places[k]} か所" if places[k] else "なし") for k in ("video", "audio", "other", "error")}
    values["scrambled"] = f"{c['scrambled']:,} 個" if c["scrambled"] else "なし"
    lines = report_lines(path, result)
    damaged = places["video"] or places["audio"] or places["error"] or c["scrambled"] or result["sync_lost"]
    shown = [f"{time_text(e['time'])} {KIND_LABEL[e['kind']]}×{e['count']}" for e in result["events"]
             if e["kind"] != "other"][:40]
    detail = lines[1] + ("\n見つかった所: " + " / ".join(shown) + (" …" if len(shown) == 40 else "") if shown else "")
    if not kinds:
        detail += "\n(映像・音声の見分けができなかったので、欠落はすべて「そのほか」に数えています)"
    if options.get("sidecar") and (damaged or places["other"]):
        try:
            with open(os.path.splitext(path)[0] + SIDECAR_SUFFIX, "w", encoding="utf-8-sig", newline="\r\n") as f:
                f.write("\n".join(lines) + "\n")
        except OSError as e:
            log(f"結果を残せませんでした: {e}")
    if damaged:
        parts = [f"映像 {places['video']} か所" if places["video"] else "", f"音声 {places['audio']} か所" if places["audio"] else "",
                 f"受信エラー {places['error']} か所" if places["error"] else "", "スクランブルあり" if c["scrambled"] else "",
                 "同期のずれあり" if result["sync_lost"] else ""]
        return {"state": "傷があります: " + " / ".join(p for p in parts if p), "tag": "warn", "values": values,
                "detail": detail, "lines": lines}
    state = "傷はありません" + ("(映像・音声のほかに、欠落が少しあります)" if places["other"] else "")
    return {"state": state, "tag": "ok", "values": values, "detail": detail, "lines": lines}


# ---- 画面のうち、このプラグインだけの部分
def build_options(frame, tk, ttk, host):
    sidecar = tk.BooleanVar(value=bool(host.settings.get(SETTING_SIDECAR, False)))
    ttk.Checkbutton(frame, text="結果を録画の横に残す(傷があったファイルだけ「名前.傷.txt」を作る)", variable=sidecar).pack(side=tk.LEFT)
    return {"sidecar": sidecar}


def build_extra_buttons(frame, tk, ttk, window):
    def save():
        from tkinter import filedialog, messagebox
        if not window.results:
            return
        target = filedialog.asksaveasfilename(parent=window, title="結果を保存", defaultextension=".txt",
                                              initialfile="録画の傷.txt", filetypes=[("テキスト", "*.txt")])
        if not target:
            return
        blocks = ["\n".join(window.results[i]["lines"]) for i in sorted(window.results) if window.results[i].get("lines")]
        try:
            with open(target, "w", encoding="utf-8-sig", newline="\r\n") as f:
                f.write("\n\n".join(blocks) + "\n")
        except OSError as e:
            messagebox.showerror(WINDOW_TITLE, f"保存できませんでした。\n{e}", parent=window)
    button = ttk.Button(frame, text="結果を保存...", command=save)
    button.pack(side=tk.LEFT, padx=(18, 0))
    return [button]


def save_options(host, options):
    host.settings[SETTING_SIDECAR] = bool(options.get("sidecar"))
    try:
        host.save_settings()
    except Exception:  # noqa: BLE001
        pass


def confirm_text(count, options):
    return ""


def summary_text(counts):
    return (f"調べ終わりました。傷なし {counts['ok']} 本" + (f" / 傷あり {counts['warn']} 本" if counts["warn"] else "")
            + (f" / 調べられなかった {counts['ng']} 本" if counts["ng"] else ""))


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
