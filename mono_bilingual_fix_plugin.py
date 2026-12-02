# -*- coding: utf-8 -*-
"""
m2ts-encoder のプラグイン: モノラル二か国語を、まちがえてステレオのままエンコードしたファイルを直す

モノラル二か国語の放送は、1本のステレオ音声の「左=主音声(日本語) / 右=副音声(英語など)」に分かれて入っています。
これを「ステレオ」の設定でエンコードすると、左右から別々の言葉が同時に聞こえるファイルになります。

このプラグインは、そういう mkv / mp4 を、エンコードしなおさずに直します(映像と字幕は、そのままコピー)。
音声だけを作りなおして、本体の「モノラル二か国語」の設定でエンコードしたときと同じ3本にします。
    1本目: 主音声(左だけ。モノラル)   2本目: 副音声(右だけ。モノラル)   3本目: 主/副(元のステレオのまま)

・元のファイルは消しません。直したファイルを元の名前にし、元のファイルは「名前.mkv.old」として残します
  (本体の「作り直し」と同じ残し方です。確かめたあと、いらなければ手で消してください)。
・途中で失敗・中止したときは、作りかけを消して、元のファイルには何もしません。
・元の録画(m2ts / ts)は使いません。もう消してしまっていても直せます。

使い方: 「ツール」→「プラグインフォルダを開く」で開くフォルダにこのファイルを置き、アプリを起動しなおします。
        「ツール」→「プラグイン」→「モノラル二か国語に直す...」から、直したい mkv / mp4 を選びます。
        ドラッグ&ドロップで足すには、本体のツールの画面と同じく、tkinterdnd2 が必要です(pip install tkinterdnd2)。

本体の内部の関数を借りています: find_ffmpeg / find_ffprobe(ffmpeg の場所を探す)。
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

MENU_LABEL = "モノラル二か国語に直す..."
TITLE_MAIN, TITLE_SUB, TITLE_BOTH = "主音声", "副音声", "主/副"     # 本体の「モノラル二か国語」と同じ名前
TEMP_SUFFIX = ".monofix"                                             # 作りかけのファイルに付ける印(名前.monofix.mkv)
TARGET_EXTENSIONS = (".mkv", ".mp4")
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0


class FixError(Exception):
    """直せなかったときの理由(そのまま画面に出す文)"""


# ----------------------------------------------------------------------
# 調べる・直す(画面を使わない部分)
# ----------------------------------------------------------------------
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


def probe(ffprobe, path):
    """ファイルの中身(映像・音声・字幕の並びと、長さ)を調べる"""
    cmd = [ffprobe, "-v", "error", "-show_entries",
           "stream=index,codec_type,codec_name,codec_tag_string,channels:stream_tags=title,language:format=duration",
           "-of", "json", path]
    try:
        done = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=120, creationflags=_NO_WINDOW)
        data = json.loads(done.stdout.decode("utf-8", errors="replace"))
    except Exception as e:  # noqa: BLE001
        raise FixError(f"ファイルの中身を調べられませんでした({type(e).__name__}: {e})")
    streams = data.get("streams") or []
    if not streams:
        raise FixError("ファイルの中身を調べられませんでした(動画ファイルではないか、壊れています)")
    try:
        duration = float((data.get("format") or {}).get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0.0
    return {"streams": streams, "duration": duration}


def check_target(info):
    """
    直せるファイルかを確かめる。直せないときは FixError(理由)。
    直す対象は「音声が1本だけで、それがステレオ(2ch)」のファイル。それ以外は、手を付けない。
    """
    audio = [s for s in info["streams"] if s.get("codec_type") == "audio"]
    video = [s for s in info["streams"] if s.get("codec_type") == "video"]
    if not video:
        raise FixError("映像がありません")
    if not audio:
        raise FixError("音声がありません")
    if len(audio) >= 3 and audio[0].get("channels") == 1 and audio[1].get("channels") == 1:
        raise FixError("すでに直っています(主音声・副音声・主/副の3本になっています)")
    if len(audio) != 1:
        raise FixError(f"音声が {len(audio)} 本あります(直せるのは、ステレオの音声が1本だけのファイルです)")
    if audio[0].get("channels") != 2:
        raise FixError(f"音声が {audio[0].get('channels')} チャンネルです(直せるのは、ステレオ=2チャンネルの音声です)")


def expand_dropped_paths(paths):
    """
    選んだ・ドロップしたものから、直す候補(mkv / mp4)の一覧を作る。戻り値: (ファイルの一覧, 足さなかった個数)
    フォルダは、その直下の mkv / mp4 に広げる。作りかけ(.monofix)と、残した元のファイル(.old)は入れない。
    """
    files, ignored = [], 0

    def wanted(path):
        name = os.path.basename(path).lower()
        return name.endswith(TARGET_EXTENSIONS) and TEMP_SUFFIX + "." not in name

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


def temp_path_for(path):
    base, ext = os.path.splitext(path)
    return base + TEMP_SUFFIX + ext


def backup_path_for(path):
    """元のファイルを残すときの名前(名前.mkv.old。すでにあれば .old1, .old2 …)"""
    candidate = path + ".old"
    number = 1
    while os.path.exists(candidate):
        candidate = f"{path}.old{number}"
        number += 1
    return candidate


def build_command(ffmpeg, src, dst, info):
    """音声だけを作りなおすコマンド(映像・字幕・チャプターはコピー)"""
    video = [s for s in info["streams"] if s.get("codec_type") == "video"]
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-y", "-loglevel", "error", "-nostats", "-progress", "pipe:1",
           "-i", src,
           # 左だけ・右だけを、それぞれモノラル1本に取り出す(channelsplit のままだと、AAC にできない形で出てくる)
           "-filter_complex", "[0:a:0]asplit=2[l][r];[l]pan=mono|c0=c0[FL];[r]pan=mono|c0=c1[FR]",
           "-map", "0:v", "-map", "[FL]", "-map", "[FR]", "-map", "0:a:0", "-map", "0:s?",
           "-map_metadata", "0", "-map_chapters", "0",
           "-c", "copy", "-c:a:0", "aac", "-c:a:1", "aac", "-c:a:2", "copy",
           "-metadata:s:a:0", "title=" + TITLE_MAIN, "-metadata:s:a:1", "title=" + TITLE_SUB,
           "-metadata:s:a:2", "title=" + TITLE_BOTH,
           "-disposition:a:0", "default", "-disposition:a:1", "0", "-disposition:a:2", "0"]
    if dst.lower().endswith(".mp4"):
        # mp4 は title を覚えないので、再生ソフトが音声の名前として出す handler_name にも入れる
        cmd += ["-metadata:s:a:0", "handler_name=" + TITLE_MAIN, "-metadata:s:a:1", "handler_name=" + TITLE_SUB,
                "-metadata:s:a:2", "handler_name=" + TITLE_BOTH]
        if any(s.get("codec_tag_string") == "hvc1" for s in video):
            cmd += ["-tag:v", "hvc1"]            # 付けなおさないと、一部の再生機で映らなくなる
        cmd += ["-movflags", "+faststart"]
    else:
        cmd += ["-map", "0:t?"]             # mkv に入っているフォントなどの添付も、そのまま写す
    return cmd + [dst]


def verify(ffprobe, dst, source_info):
    """できたファイルを確かめる(音声が3本で、映像と字幕の本数・長さが元と同じ)"""
    info = probe(ffprobe, dst)

    def count(i, kind):
        return len([s for s in i["streams"] if s.get("codec_type") == kind])
    audio = [s for s in info["streams"] if s.get("codec_type") == "audio"]
    if [s.get("channels") for s in audio] != [1, 1, 2]:
        raise FixError("できたファイルの音声が、主音声・副音声・主/副の3本になっていません")
    for kind, label in (("video", "映像"), ("subtitle", "字幕")):
        if count(info, kind) != count(source_info, kind):
            raise FixError(f"できたファイルの{label}の本数が、元と違います")
    if source_info["duration"] > 0 and abs(info["duration"] - source_info["duration"]) > max(2.0, source_info["duration"] * 0.01):
        raise FixError(f"できたファイルの長さが、元と違います(元 {source_info['duration']:.0f}秒 / できたもの {info['duration']:.0f}秒)")


def fix_file(path, ffmpeg, ffprobe, log=lambda s: None, progress=lambda fraction: None, should_stop=lambda: False,
             on_process=lambda proc: None):
    """
    1本を直す。うまくいったら、残した元のファイルのパスを返す。直せなければ FixError。
    元のファイルを書きかえるのは、できたファイルを確かめ終わったあとの、名前の入れかえだけ。
    """
    if not os.path.isfile(path):
        raise FixError("ファイルが見つかりません")
    if not path.lower().endswith(TARGET_EXTENSIONS):
        raise FixError("mkv か mp4 のファイルを選んでください")
    info = probe(ffprobe, path)
    check_target(info)
    tmp = temp_path_for(path)
    try:
        free = shutil.disk_usage(os.path.dirname(path) or ".").free
        need = os.path.getsize(path) + 64 * 1024 * 1024
        if free < need:
            raise FixError(f"空き容量が足りません(必要 約{need // (1024 * 1024)} MB / 空き {free // (1024 * 1024)} MB)")
    except OSError:
        pass
    cmd = build_command(ffmpeg, path, tmp, info)
    log("実行: " + subprocess.list2cmdline(cmd))
    errors = []
    try:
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
            if line.startswith("out_time_ms=") and info["duration"] > 0:
                try:
                    progress(min(1.0, int(line.split("=", 1)[1]) / 1_000_000 / info["duration"]))
                except ValueError:
                    pass
        proc.wait()
        reader.join(timeout=5)
        if should_stop():
            raise FixError("中止しました")
        if proc.returncode != 0:
            raise FixError("ffmpeg が失敗しました: " + (" / ".join(errors[-3:]) or f"終了コード {proc.returncode}"))
        verify(ffprobe, tmp, info)
        backup = backup_path_for(path)
        os.rename(path, backup)                   # 元のファイルを「名前.old」に
        try:
            os.rename(tmp, path)                  # 直したファイルを、元の名前に
        except OSError:
            os.rename(backup, path)               # 入れかえられなければ、元に戻す
            raise
        return backup
    except FixError:
        raise
    except OSError as e:
        raise FixError(f"ファイルを扱えませんでした: {e}")
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)                    # 作りかけは残さない(成功したときは、もう無い)
        except OSError:
            pass


# ----------------------------------------------------------------------
# 画面
# ----------------------------------------------------------------------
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
    class MonoFixWindow(tk.Toplevel):
        def __init__(self, host, app_module):
            super().__init__(host.app)
            self.host = host
            self.app_module = app_module
            self.title("モノラル二か国語に直す")
            self.geometry("900x520")
            self.minsize(680, 380)
            self._queue = queue.Queue()
            self._worker = None                   # 本体は、閉じるときにこの2つ(_worker / _request_stop)を見る
            self._stop = False
            self._proc = None
            self._closed = False
            self.paths = []
            self.status_var = tk.StringVar(value="直したい mkv / mp4 を「ファイルを選ぶ」から選んでください。")
            self.hint_var = tk.StringVar(value="")

            ttk.Label(
                self, padding=(10, 10, 10, 4), wraplength=860, justify="left",
                text="モノラル二か国語(左=主音声 / 右=副音声)を、ステレオのままエンコードしてしまったファイルを直します。"
                     "映像はエンコードしなおしません(音声だけを作りなおします)。直したファイルが元の名前になり、"
                     "元のファイルは「名前.old」として同じフォルダに残ります。",
            ).pack(fill=tk.X)

            mid = ttk.Frame(self, padding=(10, 4))
            mid.pack(fill=tk.BOTH, expand=True)
            self.tree = ttk.Treeview(mid, columns=("name", "state"), show="headings", selectmode="extended")
            self.tree.heading("name", text="ファイル")
            self.tree.heading("state", text="状態")
            self.tree.column("name", width=520, anchor="w")
            self.tree.column("state", width=320, anchor="w")
            scroll = ttk.Scrollbar(mid, orient="vertical", command=self.tree.yview)
            self.tree.configure(yscrollcommand=scroll.set)
            enable_range_keys(self.tree)
            self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
            scroll.pack(side=tk.LEFT, fill=tk.Y)
            self.tree.tag_configure("ok", background="#c6efce", foreground="#006100")
            self.tree.tag_configure("ng", background="#ffc7ce", foreground="#9c0006")
            self.tree.tag_configure("skip", foreground="#666666")

            ttk.Label(self, textvariable=self.hint_var, padding=(10, 0), foreground="#666666",
                      wraplength=860, justify="left").pack(fill=tk.X)

            ops = ttk.Frame(self, padding=(10, 6))
            ops.pack(fill=tk.X)
            self.add_button = ttk.Button(ops, text="ファイルを選ぶ...", command=self._choose)
            self.add_button.pack(side=tk.LEFT)
            self.clear_button = ttk.Button(ops, text="一覧を空にする", command=self._clear)
            self.clear_button.pack(side=tk.LEFT, padx=(6, 0))
            self.start_button = ttk.Button(ops, text="直す", command=self._start)
            self.start_button.pack(side=tk.LEFT, padx=(18, 0))
            self.stop_button = ttk.Button(ops, text="中止", command=self._request_stop)
            self.stop_button.pack(side=tk.LEFT, padx=(6, 0))
            ttk.Button(ops, text="閉じる", command=self._close).pack(side=tk.RIGHT)

            bottom = ttk.Frame(self, padding=(10, 0, 10, 10))
            bottom.pack(fill=tk.X)
            self.progress = ttk.Progressbar(bottom, mode="determinate", maximum=100)
            self.progress.pack(fill=tk.X)
            ttk.Label(bottom, textvariable=self.status_var, wraplength=860, justify="left").pack(anchor="w", pady=(2, 0))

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

        def _setup_dnd(self):
            """ドラッグ&ドロップ(本体のツールの画面と同じく、tkinterdnd2 が入っているときだけ使える)"""
            try:
                from tkinterdnd2 import TkinterDnD, DND_FILES  # type: ignore
                TkinterDnD._require(self)
                self.tree.drop_target_register(DND_FILES)
                self.tree.dnd_bind("<<Drop>>", self._on_drop)
                self.hint_var.set("一覧に mkv / mp4(またはフォルダ)をドラッグ&ドロップしても追加できます")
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
            chosen = filedialog.askopenfilenames(
                parent=self, title="直したい動画を選ぶ(複数選べます)",
                filetypes=[("動画ファイル", "*.mkv *.mp4"), ("すべてのファイル", "*.*")])
            self.add_paths(list(chosen or ()))

        def add_paths(self, paths):
            """一覧に足す。フォルダは、その直下の mkv / mp4 を足す(サブフォルダは見ない)。それ以外の種類は足さない"""
            if self._busy():
                return
            files, ignored = expand_dropped_paths(paths)
            added = 0
            for path in files:
                if path not in self.paths:
                    self.paths.append(path)
                    self.tree.insert("", tk.END, iid=str(len(self.paths) - 1),
                                     values=(os.path.basename(path), "まだ直していません"))
                    added += 1
            if added or ignored:
                self.status_var.set(f"{added} 本を足しました" + (f"(mkv / mp4 ではない {ignored} 個は足していません)" if ignored else ""))
            self._update_buttons()

        def _clear(self):
            if self._busy():
                return
            self.paths = []
            self.tree.delete(*self.tree.get_children())
            try:
                while True:
                    self._queue.get_nowait()             # 前の処理の、まだ画面に出していない知らせは捨てる
            except queue.Empty:
                pass
            self.progress.configure(value=0)
            self._update_buttons()

        # ---- 直す
        def _start(self):
            if self._busy() or not self.paths:
                return
            ffmpeg = find_tool(self.app_module, "ffmpeg")
            ffprobe = find_tool(self.app_module, "ffprobe")
            if not ffmpeg or not ffprobe:
                messagebox.showerror("モノラル二か国語に直す",
                                     "ffmpeg / ffprobe が見つかりません。\n「ツール」→「環境セットアップ...」で確かめてください。",
                                     parent=self)
                return
            todo = [i for i in range(len(self.paths)) if "ok" not in self.tree.item(str(i), "tags")]
            if not todo:
                messagebox.showinfo("モノラル二か国語に直す", "一覧のファイルは、すべて直してあります。", parent=self)
                return
            if not messagebox.askyesno(
                    "モノラル二か国語に直す",
                    f"{len(todo)} 本のファイルの音声を、主音声・副音声・主/副の3本に作りなおします。\n\n"
                    "・左=主音声 / 右=副音声 の録画だけを選んでいますか?\n"
                    "  (ふつうのステレオの番組を直すと、左右がばらばらの音声になります)\n"
                    "・元のファイルは「名前.old」として残ります。確かめたあと、手で消してください\n\n"
                    "はじめますか?", parent=self):
                return
            self._stop = False
            self._worker = threading.Thread(target=self._work, args=(todo, ffmpeg, ffprobe), daemon=True)
            self._worker.start()
            self._update_buttons()

        def _work(self, todo, ffmpeg, ffprobe):
            fixed = failed = skipped = 0
            for count, index in enumerate(todo, 1):
                if self._stop:
                    break
                path = self.paths[index]
                name = os.path.basename(path)
                self._queue.put(("row", index, "直しています...", ""))
                self._queue.put(("status", f"{count} / {len(todo)} 本目: {name}"))
                self._queue.put(("progress", 0.0))
                self.host.log(f"[二か国語に直す] 開始: {path}")
                try:
                    backup = fix_file(
                        path, ffmpeg, ffprobe,
                        log=lambda line: self.host.log("[二か国語に直す] " + line),
                        progress=lambda fraction: self._queue.put(("progress", fraction)),
                        should_stop=lambda: self._stop,
                        on_process=lambda proc: setattr(self, "_proc", proc))
                    fixed += 1
                    self._queue.put(("row", index, f"直しました(元は {os.path.basename(backup)})", "ok"))
                    self.host.log(f"[二か国語に直す] 完了: {name}(元のファイル: {os.path.basename(backup)})")
                except FixError as e:
                    reason = str(e)
                    if self._stop:                       # 中止は、失敗に数えない(行は「まだ」の扱いに戻す)
                        self._queue.put(("row", index, "中止しました", ""))
                    elif reason.startswith("すでに直っています"):
                        skipped += 1
                        self._queue.put(("row", index, reason, "skip"))
                    else:
                        failed += 1
                        self._queue.put(("row", index, "直せませんでした: " + reason, "ng"))
                    self.host.log(f"[二か国語に直す] {name}: {reason}")
                except Exception as e:  # noqa: BLE001
                    failed += 1
                    self._queue.put(("row", index, f"直せませんでした: {type(e).__name__}: {e}", "ng"))
                    self.host.log(f"[二か国語に直す] {name}: {type(e).__name__}: {e}")
                finally:
                    self._proc = None
            summary = f"終わりました。直した {fixed} 本" + (f" / 直せなかった {failed} 本" if failed else "") \
                + (f" / すでに直っていた {skipped} 本" if skipped else "") + ("(途中で中止しました)" if self._stop else "")
            self._queue.put(("status", summary))
            self.host.log("[二か国語に直す] " + summary)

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
                        index, text, tag = rest
                        self.tree.item(str(index), values=(os.path.basename(self.paths[index]), text),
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
                if not messagebox.askyesno("確認", "直している途中です。中止して閉じますか?\n(途中のファイルは、元のまま残ります)",
                                           parent=self):
                    return
                self._request_stop()
                self._worker.join(timeout=10)
            self._closed = True
            self.destroy()

    return MonoFixWindow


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
