# -*- coding: utf-8 -*-
"""
m2ts-encoder プラグイン: 縞(コーミング)を直す

動いている所に横縞が出る動画(インターレースのまま・テレシネのまま)を、縞のない動画に作りなおします。
  ・逆テレシネ   … 24コマの素材(アニメ・映画)を 24コマに戻す          fieldmatch + decimate
  ・インターレース解除 … ビデオ撮りの素材を 60コマ / 30コマにする        bwdif
  ・自動         … 映像を少し調べて、上のどちらかを選ぶ

置き場所: 本体の「ツール」→「プラグインフォルダを開く」で開くフォルダ。置いたら本体を再起動します。
元のファイルは変更しません。新しいファイル(名前の後ろに「_縞なし」)を作ります。

本体の内部の関数を借りています: find_ffmpeg / find_ffprobe(ffmpeg の場所を探す)、encoder_video_args(映像エンコーダーの引数)、
kill_process_tree(中止)、app._current_encoder()(設定のエンコーダー)、app.tree / app.row_data(本体の一覧で選んでいる行)。
本体の更新のあとで動かなくなったら、まずここを疑ってください(借りられないときは、自前のやり方に切りかえます)。
"""
import os
import queue
import re
import shutil
import subprocess
import sys
import threading

try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
except ImportError:  # 画面なしで、判定の部分だけを使うとき用
    tk = None

PLUGIN_API_VERSION = 1
PLUGIN_VERSION = "2026.12.22.1"

MENU_LABEL = "縞(コーミング)を直す..."
OUT_SUFFIX = "_縞なし"
SETTINGS_PREFIX = "plugin_comb_fix_"
INPUT_EXTENSIONS = (".mp4", ".mkv", ".m4v", ".mov", ".ts", ".m2ts", ".mts", ".m2t", ".avi", ".webm",
                    ".flv", ".wmv", ".mpg", ".mpeg", ".vob")

MODES = [
    ("auto", "自動で見分ける"),
    ("ivtc", "逆テレシネ(24コマに戻す。アニメ・映画向け)"),
    ("deint60", "インターレース解除(60コマ。なめらか)"),
    ("deint30", "インターレース解除(30コマ)"),
]
ORDERS = [("auto", "自動"), ("tff", "トップが先(TFF)"), ("bff", "ボトムが先(BFF)")]
CONTAINERS = [("mkv", "MKV(字幕もコピー)"), ("mp4", "MP4")]
KIND_LABEL = {"ivtc": "逆テレシネ(24コマ)", "deint60": "インターレース解除(60コマ)",
              "deint30": "インターレース解除(30コマ)", "none": "縞なし"}

DEFAULT_QP = 24
TRIAL_SECONDS = 30
SAMPLE_SECONDS = 15          # 自動判定で、1か所あたり調べる長さ
SAMPLE_POINTS = (0.1, 0.3, 0.5, 0.7, 0.9)

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
_main = sys.modules.get("__main__")   # 本体。あれば、本体の関数(ffmpeg探し・エンコーダーの設定)を借りる


# ----------------------------------------------------------------------
# 判定とコマンド作り(画面とは無関係。単体でも呼べる)
# ----------------------------------------------------------------------
def find_tool(name: str):
    """ffmpeg / ffprobe を探す。本体の探し方(本体と同じフォルダ → PATH)があれば、それを使う"""
    finder = getattr(_main, "find_" + name, None)
    if callable(finder):
        try:
            found = finder()
            if found:
                return found
        except Exception:
            pass
    return shutil.which(name) or shutil.which(name + ".exe")


def probe_video(ffprobe: str, path: str, timeout: float = 120.0):
    """最初の映像の情報。{"width","height","field_order","fps","duration","codec"} か None"""
    cmd = [ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries",
           "stream=codec_name,width,height,field_order,r_frame_rate:format=duration",
           "-of", "default=noprint_wrappers=1", path]
    try:
        done = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              timeout=timeout, creationflags=_NO_WINDOW)
    except Exception:
        return None
    values = {}
    for line in done.stdout.decode("utf-8", errors="replace").splitlines():
        key, sep, value = line.partition("=")
        if sep:
            values.setdefault(key.strip(), value.strip())
    if not values.get("width"):
        return None

    def number(text, default=0.0):
        try:
            if "/" in str(text):
                a, b = str(text).split("/")
                return float(a) / float(b) if float(b) else default
            return float(text)
        except (TypeError, ValueError):
            return default
    return {"codec": values.get("codec_name", ""), "width": int(number(values.get("width"))),
            "height": int(number(values.get("height"))), "field_order": values.get("field_order", ""),
            "fps": number(values.get("r_frame_rate")), "duration": number(values.get("duration")) or None}


def parse_idet(text: str) -> dict:
    """ffmpeg の idet フィルターの集計(最後に出たもの)を読む"""
    out = {"tff": 0, "bff": 0, "prog": 0, "undet": 0, "rep_none": 0, "rep_top": 0, "rep_bottom": 0}
    m = None
    for m in re.finditer(r"Multi frame detection:\s*TFF:\s*(\d+)\s*BFF:\s*(\d+)\s*Progressive:\s*(\d+)"
                         r"\s*Undetermined:\s*(\d+)", text):
        pass
    if m:
        out["tff"], out["bff"], out["prog"], out["undet"] = (int(x) for x in m.groups())
    m = None
    for m in re.finditer(r"Repeated Fields:\s*Neither:\s*(\d+)\s*Top:\s*(\d+)\s*Bottom:\s*(\d+)", text):
        pass
    if m:
        out["rep_none"], out["rep_top"], out["rep_bottom"] = (int(x) for x in m.groups())
    return out


def analyze(ffmpeg: str, path: str, duration, should_stop=lambda: False, set_proc=lambda p: None,
            timeout: float = 300.0) -> dict:
    """映像を何か所か少しずつ調べて、idet の集計を足し合わせる"""
    if duration and duration > SAMPLE_SECONDS * len(SAMPLE_POINTS) * 2:
        spans = [(duration * p, SAMPLE_SECONDS) for p in SAMPLE_POINTS]
    else:
        spans = [(0.0, SAMPLE_SECONDS * len(SAMPLE_POINTS))]
    total = {"tff": 0, "bff": 0, "prog": 0, "undet": 0, "rep_none": 0, "rep_top": 0, "rep_bottom": 0}
    for start, length in spans:
        if should_stop():
            break
        cmd = [ffmpeg, "-hide_banner", "-nostdin"]
        if start > 0:
            cmd += ["-ss", f"{start:.3f}"]
        cmd += ["-t", str(length), "-i", path, "-map", "0:v:0", "-vf", "idet=rep_thres=1.5", "-an", "-sn", "-dn", "-f", "null", "-"]
        try:
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                    creationflags=_NO_WINDOW)
        except OSError:
            continue
        set_proc(proc)
        try:
            _out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            _out, err = proc.communicate()
        finally:
            set_proc(None)
        part = parse_idet((err or b"").decode("utf-8", errors="replace"))
        for key in total:
            total[key] += part[key]
    return total


def decide(stats: dict, field_order_flag: str = ""):
    """
    idet の集計から、(やること, フィールドの順, 説明) を決める。
    やること: "ivtc"(テレシネ) / "deint60"(インターレース) / "none"(縞なし)
    """
    tff, bff, prog = stats["tff"], stats["bff"], stats["prog"]
    frames = tff + bff + prog + stats["undet"]
    inter = tff + bff
    # フィールドの順: 映像の中身から分かればそれ、分からなければファイルの記載、それも無ければTFF
    if inter >= 30 and max(tff, bff) >= inter * 0.8:
        order = "tff" if tff >= bff else "bff"
    elif field_order_flag in ("tt", "tb"):
        order = "tff"
    elif field_order_flag in ("bb", "bt"):
        order = "bff"
    else:
        order = "tff"
    if frames < 30:
        return "deint60", order, "映像を調べられなかったので、インターレース解除にしました"
    top, bottom = stats["rep_top"], stats["rep_bottom"]
    repeat_ratio = (top + bottom) / frames
    balanced = min(top, bottom) >= max(top, bottom) * 0.25 if max(top, bottom) else False
    # テレシネは、5コマのうち2コマで片方のフィールドがくり返される(トップとボトムがほぼ同数)。
    # 止め絵の多いアニメでは割合が下がるので、しきい値は低めにしてある
    if repeat_ratio >= 0.06 and balanced:
        return "ivtc", order, f"テレシネ(24コマの素材)と判定しました(くり返しフィールド {repeat_ratio:.0%})"
    # ノイズの多いプログレッシブの映像は、TFFとBFFが半々に出る。本物のインターレースは、どちらかにかたよる
    one_sided = max(tff, bff) >= inter * 0.8
    if inter < max(10, frames * 0.05) or not one_sided:
        return "none", order, "縞は見つかりませんでした(プログレッシブ)"
    return "deint60", order, f"インターレースと判定しました(縞のあるコマ {inter / frames:.0%})"


SCENE_BREAK = 0.15   # 組みなおせなかったコマが、前のコマとこれ以上ちがえば「場面の変わり目でくずれたコマ」とみなす


def build_filter(kind: str, order: str, strong: bool = False, ntsc: bool = True) -> str:
    """縞を直す映像フィルター。order は "auto" / "tff" / "bff"。strong と ntsc は逆テレシネのときだけ効く"""
    order = order if order in ("tff", "bff") else "auto"
    if kind == "ivtc":
        chain = [f"fieldmatch=order={order}:mode=pc_n_ub:combmatch=full"]
        if ntsc:
            # 場面の変わり目・点滅では、1コマの上半分のフィールドと下半分のフィールドが別の絵になっていて、
            # 組みなおせない。圧縮された素材だと解除しても横すじの残った汚いコマになるので、
            # そういうコマ(組みなおせず、しかも前のコマと大きくちがう)は捨てて、前のコマで埋める
            chain += [f"select='eq(interlace_type,PROGRESSIVE)+lt(scene,{SCENE_BREAK})'", "fps=30000/1001"]
        # それ以外で縞が残ったコマは解除する。強めでは見分けに頼らず、全部のコマに解除をかける
        chain.append(f"bwdif=mode=send_frame:parity={order}:deint={'all' if strong else 'interlaced'}")
        return ",".join(chain + ["decimate"])
    if kind == "deint30":
        return f"bwdif=mode=send_frame:parity={order}:deint=all"
    return f"bwdif=mode=send_field:parity={order}:deint=all"


def video_encoder_args(encoder: str, qp: int, mp4: bool):
    """映像エンコーダーの引数。本体があれば本体と同じ決め方(設定のエンコーダー)。無ければ libx264"""
    make = getattr(_main, "encoder_video_args", None)
    if callable(make) and encoder:
        try:
            args = list(make(encoder, qp))
            return args + (["-tag:v", "hvc1"] if mp4 else [])
        except Exception:
            pass
    return ["-c:v", "libx264", "-preset", "medium", "-crf", str(max(0, qp - 4))]


def build_command(ffmpeg: str, src: str, dst: str, kind: str, order: str, encoder: str, qp: int,
                  with_subs: bool = True, trial=None, strong: bool = False, ntsc: bool = True, audio_copy: bool = True):
    """作りなおしの ffmpeg の引数。trial は (開始秒, 長さ秒) か None。audio_copy が False なら、音声を AAC にする"""
    mp4 = dst.lower().endswith((".mp4", ".m4v", ".mov"))
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-y", "-loglevel", "error", "-nostats", "-progress", "pipe:1"]
    if trial:
        cmd += ["-ss", f"{trial[0]:.3f}", "-t", str(trial[1])]
    cmd += ["-i", src, "-map", "0:v:0", "-map", "0:a?"]
    if with_subs and not mp4:
        cmd += ["-map", "0:s?", "-c:s", "copy"]
    cmd += ["-dn", "-vf", build_filter(kind, order, strong, ntsc)]
    cmd += video_encoder_args(encoder, qp, mp4) + ["-pix_fmt", "yuv420p"]
    cmd += ["-c:a", "copy"] if audio_copy else ["-c:a", "aac", "-b:a", "192k"]
    if not mp4:
        cmd += ["-max_interleave_delta", "0"]
    return cmd + [dst]


def unique_path(path: str, reserved: set) -> str:
    """同じ名前があれば (2)(3)… を付ける(上書きしない)"""
    base, ext = os.path.splitext(path)
    cand, n = path, 1
    while os.path.exists(cand) or os.path.normcase(cand) in reserved:
        n += 1
        cand = f"{base}({n}){ext}"
    reserved.add(os.path.normcase(cand))
    return cand


def kill(proc) -> None:
    if proc is None:
        return
    killer = getattr(_main, "kill_process_tree", None)
    try:
        if callable(killer):
            killer(proc)
        elif proc.poll() is None:
            proc.kill()
    except Exception:
        pass


def run_ffmpeg(cmd, dst: str, duration, on_progress, set_proc, should_stop):
    """ffmpeg を1回動かす。(成功か, 失敗の理由)。失敗・中止のときは、できかけの出力を消す"""
    tail = []
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                creationflags=_NO_WINDOW)
    except OSError as e:
        return False, f"ffmpegを起動できませんでした: {e}"
    set_proc(proc)
    try:
        for raw in proc.stdout:
            line = raw.decode("utf-8", errors="replace").strip()
            m = re.match(r"out_time_(?:us|ms)=(\d+)", line)
            if m:
                if duration:
                    on_progress(min(99, int(int(m.group(1)) / 1_000_000 / duration * 100)))
                continue
            if re.match(r"[a-z_0-9]+=", line):
                continue
            if line:
                tail = (tail + [line])[-6:]
        proc.wait()
    finally:
        set_proc(None)
    ok = proc.returncode == 0 and os.path.isfile(dst) and os.path.getsize(dst) > 0
    if should_stop():
        ok, tail = False, ["中止しました"]
    if not ok:
        try:
            if os.path.exists(dst):
                os.remove(dst)
        except OSError:
            pass
        return False, (tail[-1] if tail else f"失敗(code={proc.returncode})")
    return True, ""


def space_problem(src: str, dst: str) -> str:
    """出力先の空きが、目安(元のファイルの半分。エンコードしなおすので、実際の大きさは映像しだい)に足りないときの理由。足りていれば空"""
    try:
        need = os.path.getsize(src) // 2 + 64 * 1024 * 1024
        free = shutil.disk_usage(os.path.dirname(dst) or ".").free
    except OSError:
        return ""
    if free >= need:
        return ""
    return f"空き容量が足りません(必要 約{need // (1024 * 1024)} MB / 空き {free // (1024 * 1024)} MB)"


def fix_one(ffmpeg: str, ffprobe, src: str, dst_wanted: str, mode: str, order: str, encoder: str, qp: int,
            trial: bool, reserved: set, on_status=lambda s: None, set_proc=lambda p: None,
            should_stop=lambda: False, strong: bool = False):
    """1ファイルを直す。(成功か, 画面に出す文)"""
    info = probe_video(ffprobe, src) if ffprobe else None
    duration = info["duration"] if info else None
    flag = info["field_order"] if info else ""
    notes = []
    kind = mode
    if mode == "auto" or order == "auto":
        on_status("映像を調べています…")
        stats = analyze(ffmpeg, src, duration, should_stop, set_proc)
        if should_stop():
            return False, "中止しました"
        found_kind, found_order, why = decide(stats, flag)
        if order == "auto":
            order = found_order
        if mode == "auto":
            kind = found_kind
            notes.append(why)
            if kind == "none":
                return True, why + "。何もしていません"
    ntsc = not info or not info["fps"] or 29.5 <= info["fps"] <= 30.5   # コマの埋めなおしは、30コマの素材のときだけ
    span = None
    job_duration = duration
    if trial:
        start = max(0.0, (duration or 0) / 2 - TRIAL_SECONDS / 2) if duration and duration > TRIAL_SECONDS else 0.0
        span = (start, TRIAL_SECONDS)
        job_duration = min(TRIAL_SECONDS, duration) if duration else TRIAL_SECONDS
    if trial:
        base, ext = os.path.splitext(dst_wanted)
        dst_wanted = base + "_お試し" + ext
    problem = "" if trial else space_problem(src, dst_wanted)      # お試しは短いので、調べない
    if problem:
        return False, problem
    dst = unique_path(dst_wanted, reserved)
    ok, msg = False, ""
    # 字幕や音声が、出力の入れ物にそのまま入らない形式のことがある。そのときは、字幕なし → 音声を AAC に変換 → その両方、の順でやりなおす
    mp4_out = dst.lower().endswith((".mp4", ".m4v", ".mov"))
    attempts = [(False, True), (False, False)] if mp4_out else [(True, True), (False, True), (True, False), (False, False)]
    used = attempts[0]
    for used in attempts:
        with_subs, audio_copy = used
        cmd = build_command(ffmpeg, src, dst, kind, order, encoder, qp, with_subs=with_subs, trial=span, strong=strong,
                            ntsc=ntsc, audio_copy=audio_copy)
        ok, msg = run_ffmpeg(cmd, dst, job_duration, lambda p: on_status(f"{p}%"), set_proc, should_stop)
        if ok or should_stop():
            break
    if ok and not mp4_out and not used[0]:
        notes.append("字幕は入れられませんでした")
    if ok and not used[1]:
        notes.append("音声は、そのままでは入らなかったので AAC に変換しました")
    if not ok:
        return False, msg
    head = f"→ {os.path.basename(dst)} / {KIND_LABEL.get(kind, kind)}{'(強め)' if strong and kind == 'ivtc' else ''}・{order.upper()}"
    return True, " / ".join([head] + notes)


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


if tk is not None:
    class CombFixWindow(tk.Toplevel):
        def __init__(self, host):
            super().__init__(host.app)
            self.host = host
            s = host.settings
            self.title("縞(コーミング)を直す")
            self.geometry("940x560")
            self.minsize(720, 460)
            self.items = {}            # iid -> path
            self._queue = queue.Queue()
            self._worker = None
            self._proc = None
            self._stop = False

            def saved(key, choices, default):
                value = str(s.get(SETTINGS_PREFIX + key, default))
                return value if value in dict(choices) else default
            self.mode_var = tk.StringVar(value=saved("mode", MODES, "auto"))
            self.order_var = tk.StringVar(value=saved("order", ORDERS, "auto"))
            self.container_var = tk.StringVar(value=saved("container", CONTAINERS, "mkv"))
            try:
                qp = int(s.get(SETTINGS_PREFIX + "qp", DEFAULT_QP))
            except (TypeError, ValueError):
                qp = DEFAULT_QP
            self.qp_var = tk.IntVar(value=max(10, min(51, qp)))
            self.trial_var = tk.BooleanVar(value=False)
            self.strong_var = tk.BooleanVar(value=str(s.get(SETTINGS_PREFIX + "strong", "0")) == "1")

            top = ttk.Frame(self, padding=8)
            top.pack(fill=tk.X)
            ttk.Button(top, text="ファイルを追加...", command=self._add_files).pack(side=tk.LEFT)
            ttk.Button(top, text="本体の一覧で選んでいる行を追加", command=self._add_from_app).pack(side=tk.LEFT, padx=(6, 0))
            ttk.Button(top, text="選択を外す", command=self._remove_selected).pack(side=tk.LEFT, padx=(6, 0))
            ttk.Button(top, text="全部クリア", command=self._clear).pack(side=tk.LEFT, padx=(6, 0))

            mid = ttk.Frame(self, padding=(8, 0))
            mid.pack(fill=tk.BOTH, expand=True)
            self.tree = ttk.Treeview(mid, columns=("file", "result"), show="headings", selectmode="extended", height=8)
            for col, label, width in (("file", "ファイル", 360), ("result", "結果", 540)):
                self.tree.heading(col, text=label)
                self.tree.column(col, width=width, anchor="w")
            vsb = ttk.Scrollbar(mid, orient="vertical", command=self.tree.yview)
            self.tree.configure(yscrollcommand=vsb.set)
            enable_range_keys(self.tree)
            vsb.pack(side=tk.RIGHT, fill=tk.Y)
            self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
            self.tree.tag_configure("ok", background="#c6efce", foreground="#006100")
            self.tree.tag_configure("ng", background="#ffc7ce", foreground="#9c0006")

            box = ttk.LabelFrame(self, text="直しかた", padding=(8, 2, 8, 6))
            box.pack(fill=tk.X, padx=8, pady=(6, 0))
            for value, label in MODES:
                ttk.Radiobutton(box, text=label, variable=self.mode_var, value=value).pack(anchor="w")
            ttk.Checkbutton(box, variable=self.strong_var,
                            text="逆テレシネで残った縞も消す(強め。動いている所の線が少し甘くなります)"
                            ).pack(anchor="w", padx=(18, 0))
            ttk.Label(box, foreground="#555",
                      text="コマ送りで、5コマのうち2コマだけ縞が出るなら「逆テレシネ」、動くコマすべてに出るなら「インターレース解除」です。"
                      ).pack(anchor="w", pady=(4, 0))

            opt = ttk.LabelFrame(self, text="設定", padding=(8, 4, 8, 6))
            opt.pack(fill=tk.X, padx=8, pady=(6, 0))
            row = ttk.Frame(opt)
            row.pack(fill=tk.X)
            ttk.Label(row, text="フィールドの順:").pack(side=tk.LEFT)
            self.order_combo = ttk.Combobox(row, state="readonly", width=18, values=[l for _k, l in ORDERS])
            self.order_combo.set(dict(ORDERS)[self.order_var.get()])
            self.order_combo.pack(side=tk.LEFT, padx=(4, 16))
            ttk.Label(row, text="出力形式:").pack(side=tk.LEFT)
            self.container_combo = ttk.Combobox(row, state="readonly", width=18, values=[l for _k, l in CONTAINERS])
            self.container_combo.set(dict(CONTAINERS)[self.container_var.get()])
            self.container_combo.pack(side=tk.LEFT, padx=(4, 16))
            ttk.Label(row, text="画質(QP・小さいほど高画質):").pack(side=tk.LEFT)
            ttk.Spinbox(row, from_=10, to=51, width=4, textvariable=self.qp_var).pack(side=tk.LEFT, padx=(4, 0))
            ttk.Checkbutton(opt, text=f"お試し(まん中の{TRIAL_SECONDS}秒だけ作って、仕上がりを確かめる)",
                            variable=self.trial_var).pack(anchor="w", pady=(6, 0))
            ttk.Label(opt, foreground="#555",
                      text="直したのにカクカクする・縞が残るときは、フィールドの順を逆にして試してください。"
                           "元のファイルは変更しません(同じフォルダーに「" + OUT_SUFFIX + "」付きで作ります)。"
                      ).pack(anchor="w", pady=(4, 0))

            bottom = ttk.Frame(self, padding=8)
            bottom.pack(fill=tk.X)
            self.run_button = ttk.Button(bottom, text="実行", command=self._run)
            self.run_button.pack(side=tk.RIGHT)
            self.stop_button = ttk.Button(bottom, text="中止", command=self._request_stop, state=tk.DISABLED)
            self.stop_button.pack(side=tk.RIGHT, padx=(0, 6))
            self.status_var = tk.StringVar(value="ファイルを追加してください")
            ttk.Label(bottom, textvariable=self.status_var).pack(side=tk.LEFT, fill=tk.X, expand=True)

            self._setup_dnd()
            self._add_from_app(quiet=True)
            self.after(150, self._poll)
            self.protocol("WM_DELETE_WINDOW", self._close)

        # ---- ファイルの追加
        def _busy(self) -> bool:
            return bool(self._worker and self._worker.is_alive())

        def _setup_dnd(self):
            try:
                from tkinterdnd2 import TkinterDnD, DND_FILES  # type: ignore
                TkinterDnD._require(self)
                self.tree.drop_target_register(DND_FILES)
                self.tree.dnd_bind("<<Drop>>", lambda e: self.add_paths(list(self.tk.splitlist(e.data))))
            except Exception:
                pass   # 入っていなければ、ボタンから追加するだけ

        def _add_files(self):
            exts = " ".join("*" + e for e in INPUT_EXTENSIONS)
            paths = filedialog.askopenfilenames(parent=self, title="縞を直すファイル",
                                                filetypes=[("動画ファイル", exts), ("すべて", "*.*")])
            self.add_paths(list(paths))

        def _add_from_app(self, quiet: bool = False):
            app = self.host.app
            paths = []
            try:
                for iid in app.tree.selection():
                    path = (app.row_data.get(iid) or {}).get("path")
                    if path:
                        paths.append(str(path))
            except Exception:
                paths = []
            added = self.add_paths(paths)
            if not quiet and not added:
                messagebox.showinfo("情報", "本体の一覧で、動画の行(.m2ts など)を選んでから押してください。", parent=self)

        def add_paths(self, paths) -> int:
            if self._busy():
                return 0
            existing = {os.path.normcase(os.path.abspath(p)) for p in self.items.values()}
            added = 0
            for p in paths:
                p = os.path.abspath(p)
                if not os.path.isfile(p) or p.lower().endswith(".rpls") or os.path.normcase(p) in existing:
                    continue
                existing.add(os.path.normcase(p))
                iid = self.tree.insert("", "end", values=(os.path.basename(p), ""))
                self.items[iid] = p
                added += 1
            if self.items:
                self.status_var.set(f"{len(self.items)}件")
            return added

        def _remove_selected(self):
            if self._busy():
                return
            for iid in self.tree.selection():
                self.items.pop(iid, None)
                self.tree.delete(iid)

        def _clear(self):
            if self._busy():
                return
            for iid in list(self.items):
                self.tree.delete(iid)
            self.items.clear()
            self.status_var.set("ファイルを追加してください")

        # ---- 実行
        @staticmethod
        def _key_of(choices, label, default):
            return next((k for k, l in choices if l == label), default)

        def _run(self):
            if self._busy():
                return
            if not self.items:
                messagebox.showinfo("情報", "ファイルを追加してください。", parent=self)
                return
            ffmpeg = find_tool("ffmpeg")
            if not ffmpeg:
                messagebox.showerror("エラー", "ffmpeg が見つかりません。", parent=self)
                return
            try:
                qp = max(10, min(51, int(self.qp_var.get())))
            except (tk.TclError, ValueError):
                qp = DEFAULT_QP
            o = {"mode": self.mode_var.get(),
                 "order": self._key_of(ORDERS, self.order_combo.get(), "auto"),
                 "container": self._key_of(CONTAINERS, self.container_combo.get(), "mkv"),
                 "qp": qp, "trial": bool(self.trial_var.get()),
                 "strong": bool(self.strong_var.get())}
            s = self.host.settings
            for key in ("mode", "order", "container", "qp"):
                s[SETTINGS_PREFIX + key] = str(o[key])
            s[SETTINGS_PREFIX + "strong"] = "1" if o["strong"] else "0"
            try:
                self.host.save_settings()
            except Exception:
                pass
            try:
                encoder = self.host.app._current_encoder()
            except Exception:
                encoder = ""
            for iid in self.items:
                self.tree.set(iid, "result", "")
                self.tree.item(iid, tags=())
            self._stop = False
            self.run_button.config(state=tk.DISABLED)
            self.stop_button.config(state=tk.NORMAL)
            jobs = list(self.items.items())
            self._worker = threading.Thread(target=self._work, args=(ffmpeg, o, encoder, jobs), daemon=True)
            self._worker.start()

        def _request_stop(self):
            self._stop = True
            kill(self._proc)

        def _set_proc(self, proc):
            self._proc = proc

        def _work(self, ffmpeg, o, encoder, jobs):
            ffprobe = find_tool("ffprobe")
            done = failed = 0
            reserved = set()
            for n, (iid, src) in enumerate(jobs, 1):
                if self._stop:
                    break
                head = f"{n}/{len(jobs)} {os.path.basename(src)}"
                self._queue.put(("status", head + " を処理中…"))
                stem = os.path.splitext(src)[0]
                try:
                    ok, msg = fix_one(ffmpeg, ffprobe, src, stem + OUT_SUFFIX + "." + o["container"], o["mode"],
                                      o["order"], encoder, o["qp"], o["trial"], reserved,
                                      on_status=lambda t, h=head: self._queue.put(("status", f"{h} {t}")),
                                      set_proc=self._set_proc, should_stop=lambda: self._stop,
                                      strong=o["strong"])
                except Exception as e:  # noqa: BLE001
                    ok, msg = False, f"失敗: {type(e).__name__}: {e}"
                done, failed = done + (1 if ok else 0), failed + (0 if ok else 1)
                self._queue.put(("result", iid, ok, msg))
                self.host.log(f"[縞を直す] {os.path.basename(src)}: {msg}")
            self._queue.put(("finish", f"完了: 成功 {done}件 / 失敗 {failed}件" + ("(中止しました)" if self._stop else "")))

        def _poll(self):
            try:
                while True:
                    kind, *rest = self._queue.get_nowait()
                    if kind == "result":
                        iid, ok, msg = rest
                        if self.tree.exists(iid):
                            self.tree.set(iid, "result", msg)
                            self.tree.item(iid, tags=("ok" if ok else "ng",))
                    elif kind == "status":
                        self.status_var.set(rest[0])
                    elif kind == "finish":
                        self.status_var.set(rest[0])
                        self.run_button.config(state=tk.NORMAL)
                        self.stop_button.config(state=tk.DISABLED)
            except queue.Empty:
                pass
            if self.winfo_exists():
                self.after(150, self._poll)

        def _close(self):
            if self._busy():
                if not messagebox.askyesno("確認", "処理中です。中止して閉じますか?", parent=self):
                    return
                self._request_stop()
            self.destroy()


def register(host):
    state = {"win": None}

    def open_window():
        win = state["win"]
        if win is not None and win.winfo_exists():
            win.lift()
            win.focus_set()
            return
        state["win"] = CombFixWindow(host)

    host.add_tool_menu_item(MENU_LABEL, open_window)
