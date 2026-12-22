# -*- coding: utf-8 -*-
"""
m2ts-encoder のプラグイン: 壊れた動画を直す

傷のあるディスクから救い出した動画・途中で途切れた録画など、再生はできるのに、編集ソフトで開けない・mp4 にできない・
ほかのソフトで変換するとエラーになる動画(mkv / mp4 / ts など)を、ふつうに扱えるファイルに作りなおします。
元のファイルは読むだけで、変更しません。できたものは、元のとなりに「名前_直し.mp4」(または .mkv)として置きます。

直しかたは2つ:
  ・入れなおすだけ(無変換) … 映像と音声はそのまま、壊れたかたまりを捨てて、時刻を付けなおして、入れものだけ作りなおす。
                              速くて劣化なし。入れものや時刻のおかしさが原因なら、これで直る。壊れたコマそのものは残る
  ・エンコードしなおす(確実) … 映像と音声を、いったんぜんぶほどいて、作りなおす。壊れたコマ・壊れた音は、止まらずに捨てる。
                              絵が抜けた所は前のコマで、音が抜けた所は無音で埋めて、1秒あたりのコマ数が一定のファイルにする。
                              音声は AAC になる。時間はかかるが、編集ソフトや mp4 で、いちばん通りやすい

直せないもの:
  ・元の動画の中で、絵と音がずれてしまっているもの(ずれたまま、作りなおします)
  ・絵や音が、そもそも入っていない所(前のコマ・無音で埋めるだけで、中身は戻りません)
  DVD の ISO・VIDEO_TS フォルダが手元にあるなら、「DVD の ISO をエンコードする」で「傷のあるディスク用」にチェックを入れて、
  取り出しなおすほうが、きれいに直ります(時刻を、ディスクの情報から正しく付けられるため)。

字幕: mkv にするときは、そのまま残します。mp4 にするときは、画像の字幕(DVD・BD のもの)は入れられないので、外します。

本体の内部の関数を借りています: find_ffmpeg / find_ffprobe(ffmpeg の場所を探す)、encoder_video_args(映像エンコーダーの引数)、
kill_process_tree(中止)、app._current_encoder()(設定のエンコーダー)。
本体の更新のあとで動かなくなったら、まずここを疑ってください(借りられないときは、自前のやり方に切りかえます)。

使い方: 「ツール」→「プラグインを更新...」から入れるか、プラグインフォルダにこのファイルを置いて、アプリを起動しなおします。
        「ツール」→「プラグイン」→「壊れた動画を直す...」を開きます。
"""
import json
import os
import queue
import shutil
import subprocess
import sys
import threading

PLUGIN_API_VERSION = 1
PLUGIN_VERSION = "2026.12.22.1"

MENU_LABEL = "壊れた動画を直す..."
LOG_PREFIX = "[動画を直す] "
SETTINGS_PREFIX = "plugin_video_repair_"
EXTENSIONS = (".mkv", ".mp4", ".m4v", ".mov", ".ts", ".m2ts", ".mts", ".mpg", ".mpeg", ".vob", ".avi", ".wmv", ".flv", ".webm")
OUTPUT_MARK = "_直し"
MODE_REMUX, MODE_ENCODE = "remux", "encode"
MODE_LABELS = ((MODE_ENCODE, "エンコードしなおす(確実。壊れたコマ・音を捨てて、抜けた所を埋める)"),
               (MODE_REMUX, "入れなおすだけ(無変換・速い。時刻と入れものだけ直す)"))
DEFAULT_QP = 22
IMAGE_SUBTITLES = ("dvd_subtitle", "hdmv_pgs_subtitle", "dvb_subtitle", "xsub")
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0


class RepairError(Exception):
    """処理できなかったときの理由(そのまま画面に出す文)"""


def find_tool(app_module, name):
    """ffmpeg / ffprobe の場所。本体と同じ探し方(アプリのフォルダ → PATH)を使い、だめなら PATH から探す"""
    finder = getattr(app_module, "find_" + name, None)
    if callable(finder):
        try:
            path = finder()
            if path and (os.path.isfile(path) or shutil.which(path)):
                return path
        except Exception:  # noqa: BLE001
            pass
    return shutil.which(name)


def time_text(seconds):
    whole = int(max(0.0, seconds))
    if whole >= 3600:
        return f"{whole // 3600}:{whole % 3600 // 60:02d}:{whole % 60:02d}"
    return f"{whole // 60}:{whole % 60:02d}"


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


def unique_path(path):
    """同じ名前のファイルがあれば、「名前 (2)」…にする(上書きしない)"""
    if not os.path.exists(path):
        return path
    base, ext = os.path.splitext(path)
    number = 2
    while os.path.exists(f"{base} ({number}){ext}"):
        number += 1
    return f"{base} ({number}){ext}"


# ----------------------------------------------------------------------
# 調べる・直す
# ----------------------------------------------------------------------
def _rate(text):
    """「30000/1001」を数にする。おかしな値(0 や、120 より大きい)は 0"""
    try:
        top, _slash, bottom = (text or "").partition("/")
        value = float(top) / float(bottom or 1)
    except (ValueError, ZeroDivisionError):
        return 0.0
    return value if 1.0 <= value <= 120.0 else 0.0


def probe(ffprobe, path):
    """
    動画の中身。戻り値: {"duration", "video": {"index", "codec", "rate"(文字), "interlaced"} か None,
                         "audio": [index…], "subs": [{"index", "codec"}…]}
    """
    cmd = [ffprobe, "-v", "error", "-show_entries",
           "format=duration:stream=index,codec_type,codec_name,r_frame_rate,avg_frame_rate,field_order:stream_disposition=attached_pic",
           "-of", "json", path]
    try:
        done = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=180, creationflags=_NO_WINDOW)
        data = json.loads(done.stdout.decode("utf-8", errors="replace") or "{}")
    except Exception as e:  # noqa: BLE001
        raise RepairError(f"中身を調べられませんでした({type(e).__name__}: {e})")
    streams = data.get("streams") or []
    if not streams:
        raise RepairError("中身を読めませんでした(動画のファイルではないか、頭から壊れています)")
    try:
        duration = float((data.get("format") or {}).get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0.0
    video = None
    for s in streams:
        if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic"):
            rate = s.get("r_frame_rate") if _rate(s.get("r_frame_rate")) else s.get("avg_frame_rate")
            video = {"index": s["index"], "codec": s.get("codec_name") or "", "rate": rate if _rate(rate) else "",
                     "interlaced": s.get("field_order") in ("tt", "bb", "tb", "bt") or s.get("codec_name") == "mpeg2video"}
            break
    return {"duration": duration, "video": video,
            "audio": [s["index"] for s in streams if s.get("codec_type") == "audio"],
            "subs": [{"index": s["index"], "codec": s.get("codec_name") or ""} for s in streams if s.get("codec_type") == "subtitle"]}


def build_command(ffmpeg, src, dst, info, mode, container, encoder_args):
    """直すための ffmpeg の引数と、気をつける点(文の一覧)を返す"""
    notes = []
    # 壊れたかたまりは捨てて、時刻が無いものには付けなおす。エラーがあっても、止まらずに先へ進む
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "warning", "-nostdin", "-y", "-nostats", "-progress", "pipe:1",
           "-fflags", "+genpts+discardcorrupt", "-err_detect", "ignore_err", "-i", src]
    video, audio = info["video"], info["audio"]
    subs = info["subs"]
    if container == "mp4":
        kept = [s for s in subs if s["codec"] not in IMAGE_SUBTITLES]
        if len(kept) < len(subs):
            notes.append(f"画像の字幕 {len(subs) - len(kept)} 本は、mp4 には入れられないので外しました(残すなら mkv で)")
        subs = kept
    if video:
        cmd += ["-map", f"0:{video['index']}"]
    for index in audio:
        cmd += ["-map", f"0:{index}"]
    for s in subs:
        cmd += ["-map", f"0:{s['index']}"]
    cmd += ["-map_metadata", "0", "-map_chapters", "-1" if container == "mp4" else "0"]
    if mode == MODE_REMUX:
        cmd += ["-c", "copy", "-avoid_negative_ts", "make_zero"]
        if container == "mp4" and subs:
            cmd += ["-c:s", "mov_text"]
    else:
        if video:
            chain = []
            if video["rate"]:
                chain.append(f"fps={video['rate']}")      # 絵が抜けた所を、先に、前のコマで埋める
            if video["interlaced"]:
                chain.append("bwdif=mode=send_frame:deint=interlaced")
            if chain:
                cmd += ["-vf", ",".join(chain)]
            if video["rate"]:
                cmd += ["-fps_mode", "cfr"]
            else:
                notes.append("1秒あたりのコマ数が分からなかったので、コマの数は、元のまま(そろえていません)")
            cmd += list(encoder_args) + ["-pix_fmt", "yuv420p"]
        for number in range(len(audio)):
            # 音が抜けた所には無音を入れて、映像と長さをそろえる
            cmd += [f"-filter:a:{number}", "aresample=async=1:first_pts=0", f"-c:a:{number}", "aac", f"-b:a:{number}", "192k"]
        if subs:
            cmd += ["-c:s", "mov_text" if container == "mp4" else "copy"]
    cmd += ["-max_muxing_queue_size", "4096", "-f", "matroska" if container == "mkv" else "mp4"]
    if container == "mp4":
        cmd += ["-movflags", "+faststart"]
    cmd.append(dst)
    return cmd, notes


def check_free_space(path, need):
    """path のあるドライブに、need バイトの空きがあるか。足りなければ RepairError(空きを調べられないときは、そのまま進む)"""
    try:
        free = shutil.disk_usage(os.path.dirname(path) or ".").free
    except OSError:
        return
    if free < need:
        raise RepairError(f"空き容量が足りません(必要 約{need // (1024 * 1024)} MB / 空き {free // (1024 * 1024)} MB)")


def repair(ffmpeg, ffprobe, src, mode, container, encoder_args, progress=lambda f: None, log=lambda s: None,
           should_stop=lambda: False, on_process=lambda p: None):
    """
    src を直したファイルを、となりに作る。戻り値: (できたファイル, 画面に出す文)。できなければ RepairError。
    作りかけは「名前.part」に書き、最後まで行ったときだけ、本当の名前にする。
    """
    info = probe(ffprobe, src)
    if not info["video"] and not info["audio"]:
        raise RepairError("映像も音声も見つかりませんでした")
    final = os.path.splitext(src)[0] + OUTPUT_MARK + "." + container
    # 「入れなおすだけ」は元と同じくらい要る。エンコードしなおすときの大きさは映像しだいなので、半分を目安にする
    size = os.path.getsize(src)
    check_free_space(src, (size if mode == MODE_REMUX else size // 2) + 64 * 1024 * 1024)
    tmp = final + ".part"
    cmd, notes = build_command(ffmpeg, src, tmp, info, mode, container, encoder_args)
    errors = []
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                creationflags=_NO_WINDOW)
        on_process(proc)
        reader = threading.Thread(target=lambda: errors.extend(
            raw.decode("utf-8", errors="replace").rstrip() for raw in proc.stderr), daemon=True)
        reader.start()
        for raw in proc.stdout:
            if should_stop():
                proc.kill()
                break
            text = raw.decode("ascii", errors="replace").strip()
            if text.startswith("out_time_ms=") and info["duration"] > 0:
                try:
                    progress(min(1.0, int(text.split("=", 1)[1]) / 1_000_000 / info["duration"]))
                except ValueError:
                    pass
        proc.wait()
        reader.join(timeout=10)
        if should_stop():
            raise RepairError("中止しました")
        if proc.returncode != 0 or not os.path.isfile(tmp) or os.path.getsize(tmp) == 0:
            tail = [x for x in errors if x.strip()][-3:]
            raise RepairError("ffmpeg が失敗しました: " + (" / ".join(tail) or f"終了コード {proc.returncode}"))
        after = probe(ffprobe, tmp)
        final = unique_path(final)
        os.replace(tmp, final)
        progress(1.0)
        skipped = sum(1 for line in errors if line.strip())
        text = f"長さ {time_text(info['duration'])} → {time_text(after['duration'])}"
        if skipped:
            text += f"・途中で ffmpeg の警告 {skipped} 件(壊れた所を飛ばした印です)"
            for line in [x for x in errors if x.strip()][:5]:
                log("ffmpeg: " + line[:300])
        if abs(after["duration"] - info["duration"]) > max(2.0, info["duration"] * 0.02):
            notes.append("長さが、元と大きく違います。途中から読めなかったかもしれません")
        if notes:
            text += "。" + "。".join(notes)
        return final, text
    except OSError as e:
        raise RepairError(f"書きこめませんでした: {e}")
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)                            # 作りかけは残さない
        except OSError:
            pass


def encoder_args_for(app, app_module, qp):
    """本体で選んでいるエンコーダーの引数(借りられないときは、x264)。戻り値: (引数, 画面に出す名前)"""
    try:
        encoder = app._current_encoder()
        make = getattr(app_module, "encoder_video_args", None)
        if callable(make):
            return list(make(encoder, qp)), str(encoder)
    except Exception:  # noqa: BLE001
        pass
    return ["-c:v", "libx264", "-preset", "medium", "-crf", str(max(0, qp - 2))], "x264"


# ----------------------------------------------------------------------
# 画面
# ----------------------------------------------------------------------
WINDOW_TITLE = "壊れた動画を直す"
INTRO = ("再生はできるのに、編集ソフトで開けない・mp4 にできない動画を、ふつうに扱えるファイルに作りなおします。"
         "元のファイルは変更せず、となりに「名前_直し」として置きます。\n"
         "まず「エンコードしなおす」を試してください。DVD の ISO が手元にあるなら、「DVD の ISO をエンコードする」で取り出しなおすほうが、きれいに直ります。")
WRAP = 940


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
    class RepairWindow(tk.Toplevel):
        def __init__(self, host, app_module):
            super().__init__(host.app)
            self.host, self.app_module = host, app_module
            self.title(WINDOW_TITLE)
            self.geometry("1000x560")
            self.minsize(820, 420)
            self._queue = queue.Queue()
            self._worker = None                    # 本体は、閉じるときにこの2つ(_worker / _request_stop)を見る
            self._stop = False
            self._proc = None
            self._closed = False
            self.files = []                        # [{"path", "state", "tag", "done"}]
            settings = host.settings
            mode = str(settings.get(SETTINGS_PREFIX + "mode", MODE_ENCODE))
            self.mode_var = tk.StringVar(value=mode if mode in (MODE_REMUX, MODE_ENCODE) else MODE_ENCODE)
            self.container_var = tk.StringVar(value="mkv" if settings.get(SETTINGS_PREFIX + "container") == "mkv" else "mp4")
            try:
                qp = int(settings.get(SETTINGS_PREFIX + "qp", DEFAULT_QP))
            except (TypeError, ValueError):
                qp = DEFAULT_QP
            self.qp_var = tk.IntVar(value=max(10, min(40, qp)))
            self.status_var = tk.StringVar(value="直したい動画を足して、「開始」を押してください")
            self.hint_var = tk.StringVar(value="")

            ttk.Label(self, padding=(10, 10, 10, 4), wraplength=WRAP, justify="left", text=INTRO).pack(fill=tk.X)
            box = ttk.LabelFrame(self, text="直しかた", padding=(8, 4))
            box.pack(fill=tk.X, padx=10, pady=(2, 0))
            for value, label in MODE_LABELS:
                ttk.Radiobutton(box, text=label, value=value, variable=self.mode_var, command=self._on_mode).pack(anchor="w")
            row = ttk.Frame(self, padding=(10, 6, 10, 0))
            row.pack(fill=tk.X)
            ttk.Label(row, text="できるファイルの形:").pack(side=tk.LEFT)
            ttk.Combobox(row, textvariable=self.container_var, values=("mp4", "mkv"), width=5, state="readonly").pack(
                side=tk.LEFT, padx=(4, 0))
            ttk.Label(row, text="(画像の字幕を残すなら mkv)", foreground="#666666").pack(side=tk.LEFT, padx=(4, 0))
            ttk.Label(row, text="画質(QP。小さいほどきれいで大きい):").pack(side=tk.LEFT, padx=(18, 0))
            self.qp_box = ttk.Spinbox(row, from_=10, to=40, width=4, textvariable=self.qp_var)
            self.qp_box.pack(side=tk.LEFT, padx=(4, 0))

            mid = ttk.Frame(self, padding=(10, 6))
            mid.pack(fill=tk.BOTH, expand=True)
            self.tree = ttk.Treeview(mid, columns=("name", "state"), show="headings", selectmode="extended")
            self.tree.heading("name", text="ファイル")
            self.tree.heading("state", text="状態")
            self.tree.column("name", width=420, anchor="w")
            self.tree.column("state", width=520, anchor="w")
            scroll = ttk.Scrollbar(mid, orient="vertical", command=self.tree.yview)
            self.tree.configure(yscrollcommand=scroll.set)
            enable_range_keys(self.tree)
            self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
            scroll.pack(side=tk.LEFT, fill=tk.Y)
            self.tree.tag_configure("ok", background="#c6efce", foreground="#006100")
            self.tree.tag_configure("ng", background="#ffc7ce", foreground="#9c0006")
            self.tree.tag_configure("warn", background="#ffeb9c", foreground="#7f6000")
            ttk.Label(self, textvariable=self.hint_var, padding=(10, 0), foreground="#666666",
                      wraplength=WRAP, justify="left").pack(fill=tk.X)

            ops = ttk.Frame(self, padding=(10, 6))
            ops.pack(fill=tk.X)
            self.add_button = ttk.Button(ops, text="ファイルを選ぶ...", command=self._choose)
            self.add_button.pack(side=tk.LEFT)
            self.remove_button = ttk.Button(ops, text="選んだ行を外す", command=self._remove)
            self.remove_button.pack(side=tk.LEFT, padx=(6, 0))
            self.clear_button = ttk.Button(ops, text="一覧を空にする", command=self._clear)
            self.clear_button.pack(side=tk.LEFT, padx=(6, 0))
            ttk.Button(ops, text="閉じる", command=self._close).pack(side=tk.RIGHT)
            self.stop_button = ttk.Button(ops, text="中止", command=self._request_stop)
            self.stop_button.pack(side=tk.RIGHT, padx=(0, 6))
            self.start_button = ttk.Button(ops, text="開始", command=self._start)
            self.start_button.pack(side=tk.RIGHT, padx=(0, 6))

            bottom = ttk.Frame(self, padding=(10, 0, 10, 10))
            bottom.pack(fill=tk.X)
            self.progress = ttk.Progressbar(bottom, mode="determinate", maximum=100)
            self.progress.pack(fill=tk.X)
            ttk.Label(bottom, textvariable=self.status_var, wraplength=WRAP, justify="left").pack(anchor="w", pady=(2, 0))

            self.protocol("WM_DELETE_WINDOW", self._close)
            self._setup_dnd()
            self._on_mode()
            self.after(150, self._poll)

        def _busy(self):
            return self._worker is not None and self._worker.is_alive()

        def _on_mode(self):
            self.qp_box.state(["disabled" if self.mode_var.get() == MODE_REMUX else "!disabled"])

        def _update_buttons(self):
            busy = self._busy()
            for button in (self.add_button, self.remove_button, self.clear_button):
                button.state(["disabled" if busy else "!disabled"])
            self.start_button.state(["disabled" if busy or not any(not f.get("done") for f in self.files) else "!disabled"])
            self.stop_button.state(["!disabled" if busy else "disabled"])

        def _put(self, n):
            item = self.files[n]
            values = (os.path.basename(item["path"]), item.get("state", ""))
            tags = (item["tag"],) if item.get("tag") else ()
            if self.tree.exists(str(n)):
                self.tree.item(str(n), values=values, tags=tags)
            else:
                self.tree.insert("", tk.END, iid=str(n), values=values, tags=tags)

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
            chosen = filedialog.askopenfilenames(parent=self, title="直したい動画を選ぶ(複数選べます)",
                                                 filetypes=[("動画", pattern), ("すべてのファイル", "*.*")])
            self.add_paths(list(chosen or ()))

        def add_paths(self, paths):
            if self._busy():
                return
            files, ignored = expand_paths(paths, EXTENSIONS, skip_marks=(OUTPUT_MARK.lower() + ".",))
            known = {os.path.normcase(f["path"]) for f in self.files}
            added = 0
            for path in files:
                if os.path.normcase(path) not in known:
                    known.add(os.path.normcase(path))
                    self.files.append({"path": path, "state": "まだ", "tag": "", "done": False})
                    self._put(len(self.files) - 1)
                    added += 1
            if added or ignored:
                self.status_var.set(f"{added} 本を足しました" + (f"(対象ではない・直したあとのファイル {ignored} 個は足していません)" if ignored else ""))
            self._update_buttons()

        def _remove(self):
            if self._busy():
                return
            chosen = {int(i) for i in self.tree.selection()}
            self.files = [f for n, f in enumerate(self.files) if n not in chosen]
            self.tree.delete(*self.tree.get_children())
            for n in range(len(self.files)):
                self._put(n)
            self._update_buttons()

        def _clear(self):
            if self._busy():
                return
            self.files = []
            self.tree.delete(*self.tree.get_children())
            try:
                while True:
                    self._queue.get_nowait()             # 前の処理の、まだ画面に出していない知らせは捨てる
            except queue.Empty:
                pass
            self.progress.configure(value=0)
            self._update_buttons()

        def _start(self):
            if self._busy():
                return
            todo = [n for n, f in enumerate(self.files) if not f.get("done")]
            if not todo:
                return
            ffmpeg, ffprobe = find_tool(self.app_module, "ffmpeg"), find_tool(self.app_module, "ffprobe")
            if not ffmpeg or not ffprobe:
                messagebox.showerror(WINDOW_TITLE, "ffmpeg / ffprobe が見つかりません。\n「ツール」→「環境セットアップ...」で確かめてください。",
                                     parent=self)
                return
            mode, container = self.mode_var.get(), self.container_var.get()
            try:
                qp = max(10, min(40, int(self.qp_var.get())))
            except (tk.TclError, TypeError, ValueError):
                qp = DEFAULT_QP
            settings = self.host.settings
            settings[SETTINGS_PREFIX + "mode"], settings[SETTINGS_PREFIX + "container"] = mode, container
            settings[SETTINGS_PREFIX + "qp"] = qp
            try:
                self.host.save_settings()
            except Exception:  # noqa: BLE001
                pass
            args, encoder_name = encoder_args_for(self.host.app, self.app_module, qp)
            self._stop = False
            self._worker = threading.Thread(target=self._work, daemon=True,
                                            args=(todo, ffmpeg, ffprobe, mode, container, args, encoder_name))
            self._worker.start()
            self._update_buttons()

        def _work(self, todo, ffmpeg, ffprobe, mode, container, args, encoder_name):
            def log(line):
                self.host.log(LOG_PREFIX + line)
            done = failed = 0
            for count, n in enumerate(todo, 1):
                if self._stop:
                    break
                path = self.files[n]["path"]
                name = os.path.basename(path)
                self._queue.put(("file", n, {"state": "直しています...", "tag": ""}))
                self._queue.put(("status", f"{count} / {len(todo)} 本目: {name}" + ("" if mode == MODE_REMUX else f"(エンコーダー: {encoder_name})")))
                self._queue.put(("progress", 0.0))
                log(f"始めます: {path}")
                try:
                    final, text = repair(ffmpeg, ffprobe, path, mode, container, args,
                                         progress=lambda f: self._queue.put(("progress", f)), log=log,
                                         should_stop=lambda: self._stop,
                                         on_process=lambda proc: setattr(self, "_proc", proc))
                    update = {"state": f"できました: {os.path.basename(final)}({text})",
                              "tag": "warn" if "長さが、元と大きく違います" in text else "ok", "done": True}
                    done += 1
                except RepairError as e:
                    if self._stop:                       # 中止は、失敗に数えない
                        update = {"state": "中止しました", "tag": ""}
                    else:
                        update = {"state": "できませんでした: " + str(e), "tag": "ng"}
                        failed += 1
                except Exception as e:  # noqa: BLE001
                    update = {"state": f"できませんでした: {type(e).__name__}: {e}", "tag": "ng"}
                    failed += 1
                finally:
                    self._proc = None
                log(f"{name}: {update['state']}")
                self._queue.put(("file", n, update))
            text = (f"終わりました。できた {done} 本" + (f" / できなかった {failed} 本" if failed else "")
                    + ("(途中で中止しました)" if self._stop else ""))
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
                        kill = getattr(self.app_module, "kill_process_tree", None)
                        if callable(kill):
                            kill(proc)
                        else:
                            proc.kill()
                    except Exception:  # noqa: BLE001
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
                    if kind == "status":
                        self.status_var.set(rest[0])
                    elif kind == "progress":
                        self.progress.configure(value=rest[0] * 100.0)
                    elif kind == "file":
                        n, update = rest
                        if n >= len(self.files):
                            continue                     # 一覧を空にしたあとに届いた、古い知らせ
                        self.files[n].update(update)
                        self._put(n)
            except queue.Empty:
                pass

        def _close(self):
            if self._busy():
                if not messagebox.askyesno("確認", "処理の途中です。中止して閉じますか?\n(作りかけのファイルは、残しません)", parent=self):
                    return
                self._request_stop()
                self._worker.join(timeout=10)
            self._closed = True
            self.destroy()

    return RepairWindow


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
