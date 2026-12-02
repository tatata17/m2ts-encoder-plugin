# -*- coding: utf-8 -*-
"""
m2ts-encoder のプラグイン: CM を収集する

録画(ts / m2ts。エンコード後の mp4 / mkv でも可)から CM を見つけて、1本ずつ「CMライブラリ」に記録していきます。
元の録画は読むだけで、変更しません。書きこむのは、CMライブラリのフォルダの中だけです。

流れ:
  1. 探す    … 録画を読んで、CM がつながっていそうな所(ブロック)の候補を出す
  2. 直す    … ブロックを開いて、CM と CM の境目を手で直す(自動は、候補を出すところまで)
  3. 収集する … 確定した CM を、1本ずつ記録する

探しかた(候補の出しかた):
  CM と CM の間は、黒い画面を挟まずに直接切りかわるのがふつうなので、黒い画面には頼りません。
  「音が途切れる所」と「絵が大きく切りかわる所(カット)」を拾い、その間隔が 5秒の倍数(5 / 10 / 15 / 30秒…)で
  続いている所を、CM のブロックの候補にします。音が途切れなくても、強いカットは、それだけで境目の候補にします
  (ただし、CM の中のカットで細かく割れないように、音の途切れのある候補が先。強いカットだけの候補は、ほかに進む先が無いときだけ使います)。
  あわせて、画面の右上に出る局のロゴ(ウォーターマーク)も見ます。CM の間はロゴが消えるので、ロゴが出ている部分は
  ブロックから外し、ロゴが消えている所は(間隔で拾えなくても)ブロックの候補にします。ロゴの無い局や、右上以外に出る局では、
  自動で「見分けられない」と判断して、音と絵の切りかわりだけで探します。
  当たり外れがあるので、境目は必ず目で確かめてください。

1本の CM の記録(CMライブラリ\\cm_長さ_番号\\ の中):
  01.jpg 〜 09.jpg … CM の中から、ほぼ等間隔に取り出した9枚の画像
  info.json       … 長さ、元のファイル、番組名・チャンネル・放送日(分かるとき)、収集した日時、放送された回数、読み取った文字など
  text.txt        … 画像から読み取った文字(文字認識が使えて、文字があったとき)
  clip.ts / .mkv  … CM の動画そのもの(設定でオンにしたとき。エンコードしなおさない切りぬきなので、頭が少し手前から始まることがあります)

同じ CM をもう一度見つけたとき:
  9枚の画像の見た目(指紋)と長さが、収集済みの CM とほぼ同じなら、新しい記録は作りません。
  その CM の「放送された回数」と「最後に放送された日」だけを更新します。長さが違うもの(15秒版と30秒版)は、別の CM です。

境目を直す画面でできること:
  境目をドラッグで動かす(近くの絵の切りかわりに吸いつく)/ ダブルクリックで足す・消す /
  一覧で Ctrl・Shift を押しながら選んだ CM を1本につなげる / 「ここから5秒・10秒・15秒・30秒」で次の境目を置く /
  境目の直前・直後の絵を見る / 境目の前後3秒や、選んだ CM を、絵と音で再生する(確かめる用の、小さく・コマ数の少ない再生) / CM ごとに「収集する・しない」を切りかえる。
  このとき見せる絵と音は、Windows の一時フォルダに作り、画面を閉じるときに消します(録画のあるフォルダには、何も作りません)。
  「一時フォルダを開く」で、その場所を開けます。

検出のチェック(探しかたの良し悪しを、数字で見る):
  CM を収集すると、そのとき確定した境目を、CMライブラリの truth.json に「正解」として残します。
  あとで同じ録画を足して「CMを探す」をしてから「検出のチェック」を押すと、正解の境目のうち、候補が出た割合・出なかった数・
  正解でない候補の数を出します(結果は CMライブラリの _check フォルダにも残ります)。探しかたを変えたときの見くらべ用です。

文字認識:
  Tesseract(日本語のデータ jpn つき)が入っていれば、9枚の画像から文字を読んで、info.json と text.txt に残します。
  入っていなければ、画像だけ記録して、info.json に「"ocr": "未実施"」と書いておきます。あとで Tesseract を入れてから
  「文字認識をやり直す(未実施だけ)」を押すと、未実施の CM だけ読みなおします。
  Tesseract は、PATH と、よくある入れ先(Program Files\\Tesseract-OCR など)から探します。別の所にあるときは、画面で場所を選べます。

本体の内部の関数を借りています: find_ffmpeg / find_ffprobe(ffmpeg の場所を探す)、app.tree / app.row_data(本体の一覧で
選んでいる行と、番組名・チャンネル・放送日)。
本体の更新のあとで動かなくなったら、まずここを疑ってください(借りられないときは、自前のやり方に切りかえます)。

使い方: 「ツール」→「プラグインを更新...」から入れるか、プラグインフォルダにこのファイルを置いて、アプリを起動しなおします。
        「ツール」→「プラグイン」→「CMを収集する...」を開きます。
"""
import datetime
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time

PLUGIN_API_VERSION = 1
PLUGIN_VERSION = "2026.12.02.4"

MENU_LABEL = "CMを収集する..."
LOG_PREFIX = "[CM収集] "
SETTING_LIBRARY, SETTING_CLIP = "plugin_cm_collector_library", "plugin_cm_collector_save_clip"
SETTING_TESSERACT = "plugin_cm_collector_tesseract"
EXTENSIONS = (".ts", ".m2ts", ".mts", ".mp4", ".mkv")
INDEX_NAME = "index.json"
TRUTH_NAME = "truth.json"          # 確定した境目の記録(検出のチェックに使う「正解」)
CHECK_FOLDER = "_check"            # 検出のチェックの結果を置くフォルダ(CMライブラリの中)
CHECK_TOLERANCE = 1.0              # 正解の境目から、この秒数以内に候補があれば「出た」と数える
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0

# ---- 探すときの目安
SCENE_MIN = 0.25             # これより大きく絵が変わった所を「カット」として拾う(0〜1)
SCENE_STRONG = 0.40          # これ以上なら「強いカット」
SILENCE_DB = -45             # これより小さい音が
SILENCE_MIN_SEC = 0.25       # この秒数つづいたら「音の途切れ」
CUT_NEAR_SILENCE = 0.35      # 音の途切れの前後この秒数にあるカットを、その途切れの「境目」とみなす
GRID_SEC = 5.0               # CM の長さの目安(この倍数)
GRID_TOLERANCE = 0.4         # 目安からのずれを、この秒数まで許す
SEGMENT_MAX_SEC = 65.0       # 1本の CM として見る、いちばん長い長さ
BLOCK_MIN_SEGMENTS = 2       # この本数より少ないつながりは、ブロックにしない
BLOCK_MIN_SEC = 25.0         # これより短いつながりも、ブロックにしない
SAME_AIRING_SEC = 2.0        # 同じ録画の、この秒数より近い所は「同じ1回の放送」とみなす(回数を2重に数えない)
LOGO_W, LOGO_H = 96, 40      # 右上のすみ(横 1/3 × 縦 1/4)を、この大きさに縮めて、1秒に1枚ずつ見る
LOGO_EDGE_MIN = 16           # 「いつも同じ所にある線」とみなす、線の強さの下限(0〜255)
LOGO_MIN_PIXELS = 12         # ロゴの線が、これより少ない点しか無ければ、ロゴは無いものとする
LOGO_MIN_SEC = 8.0           # ロゴが消えている時間が、これより短いものは数えない
LOGO_BLOCK_SEC = (25.0, 600.0)   # ロゴが消えている所を、そのままブロックの候補にするときの長さの範囲
JOIN_GAP_SEC = 20.0          # となりのブロックとの間が、これより短ければ、1つのブロックにまとめる
JOIN_GAP_LOGO_SEC = 45.0     # 間にロゴが出ていない(番組ではない)なら、ここまで離れていても、まとめる
SOFT_HOPS_MAX = 1            # 音の途切れが無い候補(強いカットだけ)を、つづけて境目にしてよい回数
SNAP_SEC = 0.5               # 境目を動かすとき、この秒数より近くにカットがあれば、そこに吸いつける
QUICK_LENGTHS = (5, 10, 15, 30)
PLAY_FPS = 12                # 境目を直す画面で再生するときの、1秒あたりのコマ数(確かめるだけなので、少なめ)
PLAY_AROUND = 3.0            # 「境目の前後を再生」で、境目の前とうしろに再生する秒数

# ---- 記録するときの決まり
FRAME_COUNT = 9
FRAME_INSET = 0.06           # 両端から、長さのこの割合だけ内側に寄せて画像を取る(となりの CM の絵が入らないように)
FRAME_MAX_WIDTH = 1280
OCR_WIDTH = 1920             # 文字を読むときは、画像を白黒にして、この幅に広げてから読む
HASH_W, HASH_H = 9, 8        # 指紋を作るときの、小さな白黒画像の大きさ(横にとなり合う明るさを比べて、64ビットにする)
SAME_FRAME_DISTANCE = 12     # 指紋の違いがこのビット数以下なら「同じ絵」
SAME_FRAMES_NEEDED = 6       # 9枚のうち、これだけ「同じ絵」なら「同じ CM」
SAME_DURATION_SEC = 0.8      # 長さの違いがこれ以下のものどうしだけを比べる


class CmError(Exception):
    """処理できなかったときの理由(そのまま画面に出す文)"""


# ----------------------------------------------------------------------
# 道具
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


def run_tool(cmd, timeout, should_stop=None):
    """
    道具(ffmpeg など)を動かして、終わるのを待つ。待っている間も中止の合図を見て、合図があれば、すぐに止める。
    戻り値: (終了コード, 出力, エラー出力)。中止・時間切れのときは CmError
    """
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            creationflags=_NO_WINDOW)
    waited = 0.0
    while True:
        try:
            out, err = proc.communicate(timeout=0.25)
            return proc.returncode, out, err
        except subprocess.TimeoutExpired:
            waited += 0.25
            stopped = should_stop is not None and should_stop()
            if stopped or waited >= timeout:
                proc.kill()
                proc.communicate()
                raise CmError("中止しました" if stopped else "時間がかかりすぎたので、止めました")


def time_text(seconds, decimals=0):
    seconds = max(0.0, float(seconds))
    whole = int(seconds)
    tail = f".{int(round((seconds - whole) * 10 ** decimals)):0{decimals}d}" if decimals else ""
    if decimals and tail == "." + "1" + "0" * decimals:      # 0.96 → 1.0 のような、くり上がり
        whole, tail = whole + 1, "." + "0" * decimals
    if whole >= 3600:
        return f"{whole // 3600}:{whole % 3600 // 60:02d}:{whole % 60:02d}{tail}"
    return f"{whole // 60}:{whole % 60:02d}{tail}"


def parse_time(text):
    """「1:23:45.6」「12:34」「95.5」を秒にする。読めなければ None"""
    parts = (text or "").strip().replace("：", ":").split(":")
    try:
        numbers = [float(p) for p in parts]
    except ValueError:
        return None
    if not 1 <= len(numbers) <= 3 or any(n < 0 for n in numbers):
        return None
    seconds = 0.0
    for n in numbers:
        seconds = seconds * 60 + n
    return seconds


def probe(ffprobe, path):
    """長さ(秒)と、映像の大きさ。調べられなければ CmError"""
    cmd = [ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries",
           "stream=width,height:format=duration", "-of", "json", path]
    try:
        done = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=120, creationflags=_NO_WINDOW)
        data = json.loads(done.stdout.decode("utf-8", errors="replace"))
        duration = float((data.get("format") or {}).get("duration") or 0)
        stream = (data.get("streams") or [{}])[0]
    except Exception as e:  # noqa: BLE001
        raise CmError(f"ファイルの中身を調べられませんでした({type(e).__name__}: {e})")
    if duration <= 0 or not stream.get("width"):
        raise CmError("映像のあるファイルではないか、長さが分かりません")
    return {"duration": duration, "width": int(stream["width"]), "height": int(stream["height"])}


# ----------------------------------------------------------------------
# 探す(音の途切れとカットを拾って、CM のブロックの候補を作る)
# ----------------------------------------------------------------------
_SILENCE_START = re.compile(r"silence_start:\s*(-?[\d.]+)")
_SILENCE_END = re.compile(r"silence_end:\s*(-?[\d.]+)")
_PTS_TIME = re.compile(r"pts_time:\s*(-?[\d.]+)")
_SCENE_SCORE = re.compile(r"lavfi\.scene_score=([\d.]+)")


def parse_detection(lines, duration):
    """
    ffmpeg の出力から、音の途切れ [(始まり, 終わり)] と、カット [(時刻, 強さ)] を読む。
    """
    silences, cuts = [], []
    open_start, last_time = None, None
    for line in lines:
        m = _SILENCE_START.search(line)
        if m:
            open_start = max(0.0, float(m.group(1)))
            continue
        m = _SILENCE_END.search(line)
        if m:
            end = float(m.group(1))
            if open_start is not None and end > open_start:
                silences.append((open_start, end))
            open_start = None
            continue
        if "Parsed_metadata" in line or "lavfi.scene_score" in line:
            m = _PTS_TIME.search(line)
            if m:
                last_time = float(m.group(1))
            m = _SCENE_SCORE.search(line)
            if m and last_time is not None:
                cuts.append((last_time, float(m.group(1))))
                last_time = None
    if open_start is not None and duration > open_start:      # 最後まで無音のまま終わった
        silences.append((open_start, duration))
    return silences, cuts


def detect(ffmpeg, path, duration, progress=lambda f: None, should_stop=lambda: False, on_process=lambda p: None):
    """
    録画を1回読んで、音の途切れ・カット・右上のすみの絵(1秒に1枚。線だけにしたもの)を拾う。
    戻り値: (途切れの一覧, カットの一覧, すみの絵の一覧)
    """
    graph = (f"[0:v:0]split=2[v1][v2];[v1]scale=160:90,select='gt(scene,{SCENE_MIN})',metadata=print[v];"
             f"[v2]fps=1,crop=iw/3:ih/4:iw*2/3:0,scale={LOGO_W}:{LOGO_H}:flags=area,format=gray,sobel[l];"
             f"[0:a:0]silencedetect=noise={SILENCE_DB}dB:d={SILENCE_MIN_SEC}[a]")
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-nostats", "-progress", "pipe:2", "-fflags", "+discardcorrupt",
           "-i", path, "-filter_complex", graph, "-map", "[v]", "-f", "null", "-", "-map", "[a]", "-f", "null", "-",
           "-map", "[l]", "-f", "rawvideo", "pipe:1"]
    lines, corners = [], []
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            creationflags=_NO_WINDOW)
    on_process(proc)

    def read_log():
        for raw in proc.stderr:
            text = raw.decode("utf-8", errors="replace").rstrip()
            if text.startswith("out_time_ms="):
                try:
                    if duration > 0:
                        progress(min(1.0, int(text.split("=", 1)[1]) / 1_000_000 / duration))
                except ValueError:
                    pass
            elif "=" not in text[:24] or "silence_" in text or "lavfi" in text or "pts_time" in text:
                lines.append(text)                       # 進みぐあいの行(名前=値)は、ためない
    reader = threading.Thread(target=read_log, daemon=True)
    reader.start()
    size = LOGO_W * LOGO_H
    while True:
        if should_stop():
            proc.kill()
            break
        frame = proc.stdout.read(size)
        if len(frame) < size:
            break
        corners.append(frame)
    proc.wait()
    reader.join(timeout=10)
    if should_stop():
        raise CmError("中止しました")
    if proc.returncode != 0:
        tail = [x for x in lines if x and "silence_" not in x and "Parsed_metadata" not in x and "lavfi" not in x][-3:]
        raise CmError("ffmpeg が失敗しました: " + (" / ".join(tail) or f"終了コード {proc.returncode}"))
    silences, cuts = parse_detection(lines, duration)
    return silences, cuts, corners


def logo_absent(corners):
    """
    右上のすみの絵(1秒に1枚)から、「局のロゴが出ていない所」を探す。CM の間は、ふつうロゴが消えるので、手がかりになる。
    しくみ: 録画ぜんたいで平均すると、動く絵の線は薄まり、いつも同じ所にあるロゴの線だけが残る。その線の形が、1枚ごとにあるかどうかを見る。
    ロゴの形・大きさ・場所は、録画ごとに、その録画から覚える(右上の 横 1/3 × 縦 1/4 の中なら、どこにあってもよい)。
    戻り値: [(始まり, 終わり)…](秒)。ロゴが見分けられないとき(ロゴの無い局・ずっと出ている・ずっと無い)は None
    """
    count, size = len(corners), LOGO_W * LOGO_H
    if count < 60:
        return None
    total = [0] * size
    for frame in corners:
        total = [a + b for a, b in zip(total, frame)]
    mean = [value / count for value in total]
    floor = max(LOGO_EDGE_MIN, sorted(mean)[size // 2] * 3)
    strongest = sorted(range(size), key=mean.__getitem__, reverse=True)[:size * 4 // 100]
    mask = [i for i in strongest if mean[i] >= floor]
    # 画面の端から端まで続く線(上下の黒い帯のふちなど)は、ロゴではないので外す
    per_row, per_col = [0] * LOGO_H, [0] * LOGO_W
    for i in mask:
        per_row[i // LOGO_W] += 1
        per_col[i % LOGO_W] += 1
    mask = [i for i in mask if per_row[i // LOGO_W] < LOGO_W * 0.5 and per_col[i % LOGO_W] < LOGO_H * 0.6]
    if len(mask) < LOGO_MIN_PIXELS:
        return None
    # ロゴのまわり(少し広め)で、「平均の線の形」と「1枚ごとの線の形」が、どれだけ似ているか(相関)を見る。
    # 半透明のロゴは、うしろの絵によって線の強さが変わるが、形は変わらない。うしろの絵がにぎやかでも、形が似ていなければ低くなる。
    rows, cols = [i // LOGO_W for i in mask], [i % LOGO_W for i in mask]
    box = [r * LOGO_W + c for r in range(max(0, min(rows) - 2), min(LOGO_H, max(rows) + 3))
           for c in range(max(0, min(cols) - 2), min(LOGO_W, max(cols) + 3))]
    shape = [mean[i] for i in box]
    centre = sum(shape) / len(shape)
    shape = [v - centre for v in shape]
    shape_size = sum(v * v for v in shape) ** 0.5
    if shape_size <= 0:
        return None
    scores = []
    for frame in corners:
        values = [frame[i] for i in box]
        middle = sum(values) / len(values)
        size = sum((v - middle) ** 2 for v in values) ** 0.5
        if size < len(box) ** 0.5:                       # ほぼ真っ平ら(線が無い)
            scores.append(0.0)
        else:
            scores.append(max(0.0, sum((v - middle) * t for v, t in zip(values, shape)) / (size * shape_size)))
    smooth = [sorted(scores[max(0, i - 2):i + 3])[len(scores[max(0, i - 2):i + 3]) // 2] for i in range(count)]
    # 2つの山(ロゴあり / なし)に分ける境(大津の方法)
    histogram = [0] * 101
    for value in smooth:
        histogram[int(value * 100)] += 1
    all_sum = sum(i * h for i, h in enumerate(histogram))
    best, threshold, below, below_sum = -1.0, 0.0, 0, 0
    for i in range(101):
        below += histogram[i]
        below_sum += i * histogram[i]
        if below == 0 or below == count:
            continue
        gap = below_sum / below - (all_sum - below_sum) / (count - below)
        spread = below * (count - below) * gap * gap
        if spread > best:
            best, threshold = spread, (i + 1) / 100
    low = [v for v in smooth if v < threshold]
    high = [v for v in smooth if v >= threshold]
    if len(low) < count * 0.02 or len(high) < count * 0.3 or sum(high) / len(high) - sum(low) / len(low) < 0.2:
        return None                                      # 2つの山に、はっきり分かれない
    runs, start = [], None
    for i, value in enumerate(smooth + [threshold]):
        if value < threshold and start is None:
            start = i
        elif value >= threshold and start is not None:
            runs.append((max(0.0, start - 0.5), i - 0.5))
            start = None
    merged = []
    for a, b in runs:
        if merged and a - merged[-1][1] <= 3.0:
            merged[-1] = (merged[-1][0], b)
        else:
            merged.append((a, b))
    return [(a, b) for a, b in merged if b - a >= LOGO_MIN_SEC]


def absent_share(start, end, absent):
    """start〜end のうち、ロゴが出ていない時間の割合(0〜1)"""
    if end <= start:
        return 0.0
    return sum(max(0.0, min(end, b) - max(start, a)) for a, b in absent) / (end - start)


def boundary_candidates(silences, cuts):
    """
    境目の候補を作る。
      ・音の途切れ1つにつき1つ。途切れのそばにカットがあれば、そのカットの時刻(いちばん強いもの)、無ければ途切れのまん中
      ・音の途切れが無くても、強いカットは、それだけで候補にする(音楽が続いたまま次の CM に切りかわる所を、落とさないため)
    戻り値: [{"time": 秒, "cut": カットの強さ(無ければ 0), "kind": "無音+カット" / "無音" / "カット"}](時刻の順)
    """
    result = []
    for start, end in silences:
        near = [(score, t) for t, score in cuts if start - CUT_NEAR_SILENCE <= t <= end + CUT_NEAR_SILENCE]
        if near:
            score, t = max(near)
            result.append({"time": t, "cut": score, "kind": "無音+カット"})
        else:
            result.append({"time": (start + end) / 2, "cut": 0.0, "kind": "無音"})
    result.sort(key=lambda c: c["time"])
    merged = []
    for c in result:                                     # ごく近い候補は、強いほうを残す
        if merged and c["time"] - merged[-1]["time"] < 1.0:
            if c["cut"] > merged[-1]["cut"]:
                merged[-1] = c
        else:
            merged.append(c)
    hard_times = [c["time"] for c in merged]
    position, soft = 0, []
    for t, score in sorted(cuts):
        if score < SCENE_STRONG:
            continue
        while position < len(hard_times) and hard_times[position] < t - 1.0:
            position += 1
        if position < len(hard_times) and abs(hard_times[position] - t) < 1.0:
            continue                                     # 音の途切れの候補が、すぐそばにある
        if soft and t - soft[-1]["time"] < 1.0:
            if score > soft[-1]["cut"]:
                soft[-1] = {"time": t, "cut": score, "kind": "カット"}
        else:
            soft.append({"time": t, "cut": score, "kind": "カット"})
    return sorted(merged + soft, key=lambda c: c["time"])


def on_grid(gap):
    """間隔が、5秒の倍数(5〜95秒)に近いか"""
    if gap < GRID_SEC - GRID_TOLERANCE or gap > SEGMENT_MAX_SEC + GRID_TOLERANCE:
        return False
    return abs(gap - GRID_SEC * round(gap / GRID_SEC)) <= GRID_TOLERANCE


def find_blocks(candidates, absent=None):
    """
    境目の候補のうち、間隔が 5秒の倍数で続いている所を、CM のブロックとして取り出す。
    absent(ロゴが出ていない所)が分かっているときは、それも使う:
      ・つながりの中の「ロゴが出ている部分」は、番組とみなして、そこで切る
      ・ロゴが消えているのに、間隔からは拾えなかった所も、両端に境目の候補があれば、ブロックにする
    戻り値: [{"start": 秒, "end": 秒, "bounds": [境目の時刻…(両端をふくむ)], "by": "間隔" / "ロゴ"}]
    """
    times = [c["time"] for c in candidates]
    soft = [c.get("kind") == "カット" for c in candidates]     # 音の途切れが無い、強いカットだけの候補
    used, blocks = set(), []
    for first in range(len(times)):
        if first in used or soft[first]:
            continue                                     # つながりは、音の途切れのある候補から始める
        chain, current, soft_run = [first], first, 0
        while True:
            reach = []
            for j in range(current + 1, len(times)):
                if times[j] - times[current] > SEGMENT_MAX_SEC + GRID_TOLERANCE:
                    break
                if j not in used and on_grid(times[j] - times[current]):
                    reach.append(j)
            # いちばん近い「5秒の倍数の所にある、音の途切れの候補」へ進む。あいだに、倍数に乗らない候補があっても、とばす。
            # それが無いときだけ、強いカットだけの候補(いちばん強いもの)へ進む。CM の中のカットで細かく割れないように、
            # これは続けて SOFT_HOPS_MAX 回まで
            hard = [j for j in reach if not soft[j]]
            if hard:
                following = hard[0]
            elif reach and soft_run < SOFT_HOPS_MAX:
                following = max(reach, key=lambda j: candidates[j].get("cut", 0.0))
            else:
                break
            soft_run = soft_run + 1 if soft[following] else 0
            chain.append(following)
            current = following
        while len(chain) > 1 and soft[chain[-1]]:
            chain.pop()                                  # ブロックの端は、音の途切れのある候補にする
        pieces = [chain]
        if absent is not None:                           # ロゴが出ている部分(番組)で、つながりを切る(両端も、途中も)
            pieces = [[chain[0]]]
            for before, after in zip(chain, chain[1:]):
                if absent_share(times[before], times[after], absent) < 0.5:
                    pieces.append([after])
                else:
                    pieces[-1].append(after)
        for piece in pieces:
            while piece and soft[piece[0]]:
                piece.pop(0)
            while piece and soft[piece[-1]]:
                piece.pop()
            if len(piece) - 1 >= BLOCK_MIN_SEGMENTS and times[piece[-1]] - times[piece[0]] >= BLOCK_MIN_SEC:
                used.update(piece)
                bounds = [round(times[i], 3) for i in piece]
                blocks.append({"start": bounds[0], "end": bounds[-1], "bounds": bounds, "by": "間隔"})
    for a, b in absent or ():
        if not LOGO_BLOCK_SEC[0] <= b - a <= LOGO_BLOCK_SEC[1]:
            continue
        if any(a < block["end"] and block["start"] < b for block in blocks):
            continue
        firm = [t for t, is_soft in zip(times, soft) if not is_soft]
        head = min((t for t in firm if abs(t - a) <= 6.0), key=lambda t: abs(t - a), default=None)
        tail = min((t for t in firm if abs(t - b) <= 6.0), key=lambda t: abs(t - b), default=None)
        if head is None or tail is None or tail - head < LOGO_BLOCK_SEC[0]:
            continue                                     # 両端に、音の途切れ(境目の候補)が無い所は、暗い場面などかもしれない
        bounds = [round(t, 3) for t in firm if head <= t <= tail]
        blocks.append({"start": bounds[0], "end": bounds[-1], "bounds": bounds, "by": "ロゴ"})
    blocks.sort(key=lambda block: block["start"])
    merged = []
    for block in blocks:        # 重なっている・すぐ近くにあるブロックは、1つにまとめる(境目は、両方のものを合わせる)
        gap = block["start"] - merged[-1]["end"] if merged else None
        if merged and (gap <= JOIN_GAP_SEC or (
                absent is not None and gap <= JOIN_GAP_LOGO_SEC
                and absent_share(merged[-1]["end"], block["start"], absent) >= 0.7)):
            last = merged[-1]
            last["bounds"] = clean_bounds(last["bounds"] + block["bounds"], 0.0, float("inf"))
            last["start"], last["end"] = last["bounds"][0], last["bounds"][-1]
        else:
            merged.append(block)
    return merged


def snap_time(t, cuts, limit=SNAP_SEC, strong_only=False):
    """t の近く(limit 秒以内)にカットがあれば、その時刻を返す。無ければ t のまま"""
    near = [(abs(c - t), c) for c, score in cuts if abs(c - t) <= limit and (score >= SCENE_STRONG or not strong_only)]
    return min(near)[1] if near else t


def clean_bounds(bounds, low, high, minimum=1.0):
    """境目を、時刻の順にそろえ、範囲の外と、近すぎるもの(minimum 秒より近い)を取り除く"""
    result = []
    for t in sorted(b for b in bounds if low <= b <= high):
        if not result or t - result[-1] >= minimum:
            result.append(round(t, 3))
    return result


# ----------------------------------------------------------------------
# 記録する(画像・指紋・切りぬき・重複の照合)
# ----------------------------------------------------------------------
def frame_times(start, end, count=FRAME_COUNT):
    """CM の中から画像を取る時刻(等間隔。両端は少し内側)"""
    length = end - start
    inner_start, inner_end = start + length * FRAME_INSET, end - length * FRAME_INSET
    if count == 1:
        return [(inner_start + inner_end) / 2]
    return [inner_start + (inner_end - inner_start) * i / (count - 1) for i in range(count)]


# 画面の縦横比を正しくして(放送は横に縮めた形で送られてくる)、縞を消し、大きすぎるものは縮める
_FRAME_FILTER = (f"bwdif=mode=send_frame:deint=interlaced,scale=trunc(iw*sar/2)*2:ih,setsar=1,"
                 f"scale='min({FRAME_MAX_WIDTH},iw)':-2")


def grab_frame(ffmpeg, src, t, dst, width=None, deinterlace=False, timeout=60, height=None, should_stop=None):
    """時刻 t の画像を1枚、dst に書き出す(width か height を決めると、その大きさに縮める)。できなければ CmError"""
    vf = _FRAME_FILTER if width is None and height is None else (
        ("bwdif=mode=send_frame:deint=interlaced," if deinterlace else "")
        + "scale=trunc(iw*sar/2)*2:ih,setsar=1,"
        + (f"scale=-2:{int(height)}" if height else f"scale={int(width)}:-2"))
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-y", "-loglevel", "error", "-ss", f"{max(0.0, t):.3f}", "-i", src,
           "-map", "0:v:0", "-frames:v", "1", "-vf", vf, "-q:v", "3", dst]
    try:
        code, _out, err = run_tool(cmd, timeout, should_stop)
    except OSError as e:
        raise CmError(f"画像を取り出せませんでした({type(e).__name__}: {e})")
    if code != 0 or not os.path.isfile(dst) or os.path.getsize(dst) == 0:
        tail = err.decode("utf-8", errors="replace").strip().splitlines()[-1:] or ["理由は分かりません"]
        raise CmError("画像を取り出せませんでした: " + tail[0])


def image_hashes(ffmpeg, pattern, count, should_stop=None):
    """
    連番の画像(pattern=…%02d.jpg)から、1枚ずつの指紋(64ビットの整数)を作る。
    小さな白黒画像(横9×縦8)にして、横にとなり合う点の明るさの大小を、1ビットずつ並べたもの(dHash)。
    少しのぼけや明るさの違いでは、ほとんど変わらない。
    """
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-start_number", "1", "-i", pattern,
           "-vf", f"scale={HASH_W}:{HASH_H}:flags=area,format=gray", "-f", "rawvideo", "-"]
    try:
        code, out, _err = run_tool(cmd, 120, should_stop)
    except OSError as e:
        raise CmError(f"画像の指紋を作れませんでした({type(e).__name__}: {e})")
    size = HASH_W * HASH_H
    if code != 0 or len(out) < size * count:
        raise CmError("画像の指紋を作れませんでした")
    return [dhash(out[i * size:(i + 1) * size]) for i in range(count)]


def dhash(gray):
    value = 0
    for row in range(HASH_H):
        for col in range(HASH_W - 1):
            value = (value << 1) | (1 if gray[row * HASH_W + col] > gray[row * HASH_W + col + 1] else 0)
    return value


def hamming(a, b):
    return bin(a ^ b).count("1")


def same_cm(hashes_a, duration_a, hashes_b, duration_b):
    """2つの CM が同じものか(長さがほぼ同じで、9枚のうち6枚以上が同じ絵)"""
    if abs(duration_a - duration_b) > SAME_DURATION_SEC or len(hashes_a) != len(hashes_b):
        return False
    same = sum(1 for x, y in zip(hashes_a, hashes_b) if hamming(x, y) <= SAME_FRAME_DISTANCE)
    return same >= SAME_FRAMES_NEEDED


# ----------------------------------------------------------------------
# 文字認識(Tesseract が入っているときだけ)
# ----------------------------------------------------------------------
_CJK = "\u3040-\u30ff\u3400-\u9fff\uff10-\uff5a\uff66-\uff9f々〆ー"
_CJK_GAP = re.compile(f"(?<=[{_CJK}])[ \u3000]+(?=[{_CJK}])")
_WORD_CHAR = re.compile(f"[0-9A-Za-z{_CJK}]")


def find_tesseract(saved=""):
    """Tesseract の場所。設定で選んだもの → PATH → よくある入れ先、の順に探す。無ければ None"""
    places = [saved or "", shutil.which("tesseract") or ""]
    for variable in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        root = os.environ.get(variable)
        if root:
            places += [os.path.join(root, "Tesseract-OCR", "tesseract.exe"),
                       os.path.join(root, "Programs", "Tesseract-OCR", "tesseract.exe")]
    return next((place for place in places if place and os.path.isfile(place)), None)


def ocr_setup(saved=""):
    """
    文字認識が使えるか調べる。戻り値: (使うときの設定 か None, 画面に出す文)
    日本語のデータ(jpn)が入っているときだけ、使う。
    """
    exe = find_tesseract(saved)
    if not exe:
        return None, "文字認識: Tesseract が見つかりません(画像だけ記録します。入れたあとで「未実施だけやり直す」が使えます)"
    try:
        done = subprocess.run([exe, "--list-langs"], stdin=subprocess.DEVNULL, capture_output=True, timeout=20,
                              creationflags=_NO_WINDOW)
        names = set((done.stdout + b"\n" + done.stderr).decode("utf-8", errors="replace").split())
    except Exception as e:  # noqa: BLE001
        return None, f"文字認識: Tesseract を動かせませんでした({type(e).__name__}: {e})。画像だけ記録します"
    if "jpn" not in names:
        return None, "文字認識: Tesseract に日本語のデータ(jpn)が入っていません(画像だけ記録します)"
    langs = "jpn+eng" if "eng" in names else "jpn"
    return {"exe": exe, "langs": langs}, f"文字認識: 使えます(Tesseract・{'日本語と英語' if 'eng' in names else '日本語'})"


def clean_ocr(texts):
    """読み取った文(画像ごと)を、1つにまとめる。文字のあいだの空白を詰め、ごみらしい行と、同じ行のくり返しを捨てる"""
    seen, result = set(), []
    for text in texts:
        for line in text.splitlines():
            line = _CJK_GAP.sub("", line.strip())
            letters = len(_WORD_CHAR.findall(line))
            if letters < 2 or letters < len(line.replace(" ", "")) * 0.6:
                continue
            key = re.sub(r"\s+", "", line)
            if key not in seen:
                seen.add(key)
                result.append(line)
    return "\n".join(result)


def ocr_folder(ocr, folder, should_stop=lambda: False):
    """フォルダの中の 01.jpg〜09.jpg から文字を読む。戻り値: まとめた文(文字が無ければ空)。読めなければ CmError"""
    texts = []
    for number in range(1, FRAME_COUNT + 1):
        image = os.path.join(folder, f"{number:02d}.jpg")
        if not os.path.isfile(image):
            continue
        if should_stop():
            raise CmError("中止しました")
        big = os.path.join(folder, "_ocr.png")
        try:
            source = image
            if ocr.get("ffmpeg"):                        # 白黒にして大きくしておくと、小さな字が読みやすくなる
                code, _out, _err = run_tool([ocr["ffmpeg"], "-hide_banner", "-nostdin", "-y", "-loglevel", "error", "-i", image,
                                             "-vf", f"scale={OCR_WIDTH}:-2:flags=lanczos,format=gray", "-frames:v", "1", big],
                                            60, should_stop)
                if code == 0 and os.path.isfile(big):
                    source = big
            code, out, err = run_tool([ocr["exe"], source, "stdout", "-l", ocr["langs"], "--psm", "11"], 120, should_stop)
        except OSError as e:
            raise CmError(f"文字を読めませんでした({type(e).__name__}: {e})")
        finally:
            try:
                os.remove(big)
            except OSError:
                pass
        if code != 0:
            raise CmError("文字を読めませんでした: "
                          + (err.decode("utf-8", errors="replace").strip().splitlines()[-1:] or ["理由は分かりません"])[0])
        texts.append(out.decode("utf-8", errors="replace"))
    if not texts:
        raise CmError("画像がありません")
    return clean_ocr(texts)


def write_text(folder, text):
    """読み取った文を text.txt に書く(文字が無ければ、ファイルは作らない)"""
    path = os.path.join(folder, "text.txt")
    if text:
        with open(path, "w", encoding="utf-8-sig", newline="\r\n") as f:
            f.write(text + "\n")
    elif os.path.exists(path):
        os.remove(path)


def redo_ocr(library, ocr, log=lambda s: None, should_stop=lambda: False, progress=lambda f: None):
    """文字認識が「未実施」の CM だけ、読みなおす。戻り値: {"done": 本数, "ng": 本数, "left": 残り}"""
    index = load_index(library)
    todo = [item for item in index["items"] if item.get("ocr") != "済み"]
    counts = {"done": 0, "ng": 0, "left": 0}
    for number, item in enumerate(todo, 1):
        if should_stop():
            counts["left"] = len(todo) - number + 1
            break
        folder = os.path.join(library, str(item.get("id")))
        try:
            text = ocr_folder(ocr, folder, should_stop)
            write_text(folder, text)
            item["ocr"], item["text"] = "済み", text
            save_json(os.path.join(folder, "info.json"), item)
            save_json(os.path.join(library, INDEX_NAME), index)
            counts["done"] += 1
            log(f"文字を読みました: {item.get('id')}({len(text)} 文字)")
        except (CmError, OSError) as e:
            if should_stop():
                counts["left"] = len(todo) - number + 1
                break
            counts["ng"] += 1
            log(f"文字を読めませんでした: {item.get('id')}: {e}")
        progress(number / len(todo))
    return counts


def load_index(library):
    """CMライブラリの一覧(index.json)。無ければ空。壊れていたら CmError(上書きして消してしまわないように)"""
    path = os.path.join(library, INDEX_NAME)
    if not os.path.exists(path):
        return {"version": 1, "items": []}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data.get("items"), list):
            raise ValueError("items がありません")
        return data
    except Exception as e:  # noqa: BLE001
        raise CmError(f"CMライブラリの一覧({INDEX_NAME})を読めません。直すか、別の名前にしてから、やりなおしてください({e})")


def save_json(path, data):
    """いったん別の名前で書いてから入れかえる(書いている途中で落ちても、前の中身が残る)"""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


# ----------------------------------------------------------------------
# 正解の記録と、検出のチェック(探しかたを変えたときに、良くなったか悪くなったかを数字で見る)
# ----------------------------------------------------------------------
def load_truth(library):
    """確定した境目の記録(truth.json)。無ければ空。壊れていたら CmError"""
    path = os.path.join(library, TRUTH_NAME)
    if not os.path.exists(path):
        return {"version": 1, "files": {}}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data.get("files"), dict):
            raise ValueError("files がありません")
        return data
    except Exception as e:  # noqa: BLE001
        raise CmError(f"正解の記録({TRUTH_NAME})を読めません({e})")


def save_truth(library, src, duration, bounds, keep):
    """収集したブロックの境目を、正解として残す。同じ録画の、重なる範囲の古い記録は、入れかえる"""
    data = load_truth(library)
    entry = data["files"].setdefault(os.path.basename(src), {"duration": round(float(duration), 2), "blocks": []})
    start, end = bounds[0], bounds[-1]
    entry["blocks"] = [b for b in entry.get("blocks", []) if not (b["start"] < end and start < b["end"])]
    entry["blocks"].append({"start": start, "end": end, "bounds": [round(b, 3) for b in bounds], "keep": list(keep),
                            "saved": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "plugin": PLUGIN_VERSION})
    entry["blocks"].sort(key=lambda b: b["start"])
    save_json(os.path.join(library, TRUTH_NAME), data)


def check_detection(truth_blocks, candidates, auto_blocks, tolerance=CHECK_TOLERANCE):
    """
    正解(truth_blocks)と、いまの探しかたの結果(candidates = 境目の候補、auto_blocks = 自動で出したブロックの境目の一覧)を比べる。
    戻り値: 数えた結果の dict
    """
    def near(t, others):
        return any(abs(t - o) <= tolerance for o in others)
    truth = [t for block in truth_blocks for t in block["bounds"]]
    spans = [(block["start"] - tolerance, block["end"] + tolerance) for block in truth_blocks]
    firm = [c["time"] for c in candidates if c.get("kind") != "カット"]
    soft = [c["time"] for c in candidates if c.get("kind") == "カット"]
    auto = [t for bounds in auto_blocks for t in bounds]
    inside = [t for t in firm + soft if any(a <= t <= b for a, b in spans)]
    auto_inside = [t for t in auto if any(a <= t <= b for a, b in spans)]
    return {
        "truth": len(truth),
        "hit": sum(1 for t in truth if near(t, firm + soft)),               # 候補が出た境目
        "hit_soft_only": sum(1 for t in truth if not near(t, firm) and near(t, soft)),   # うち、強いカットだけで拾えたもの
        "hit_auto": sum(1 for t in truth if near(t, auto)),                 # 自動で、ブロックの境目になっていたもの
        "missed": [t for t in truth if not near(t, firm + soft)],           # 候補が出なかった境目
        "extra": sum(1 for t in inside if not near(t, truth)),              # 正解のブロックの中の、正解でない候補
        "extra_auto": sum(1 for t in auto_inside if not near(t, truth)),    # 同じく、自動で境目にしてしまったもの
        "stray_blocks": sum(1 for bounds in auto_blocks                      # 正解のどのブロックとも重ならない、自動のブロック
                            if not any(bounds[0] < b and a < bounds[-1] for a, b in spans)),
        "truth_blocks": len(truth_blocks), "auto_blocks": len(auto_blocks),
    }


def check_report(results):
    """results = [(ファイル名, check_detection の結果)…] を、読める文にする"""
    def percent(part, whole):
        return f"{part} / {whole}({part * 100 // whole if whole else 0}%)"
    lines = [f"CM収集プラグイン {PLUGIN_VERSION} 検出のチェック  {datetime.datetime.now():%Y-%m-%d %H:%M}",
             f"正解の境目から ±{CHECK_TOLERANCE:g} 秒以内に候補があれば「出た」と数えています。", ""]
    total = {}
    for name, r in results:
        lines += [name,
                  f"  正解: ブロック {r['truth_blocks']} 個 / 境目 {r['truth']} 個   自動で出たブロック: {r['auto_blocks']} 個",
                  f"  候補が出た境目: {percent(r['hit'], r['truth'])}(うち、強いカットだけで拾えたもの {r['hit_soft_only']} 個)",
                  f"  自動でブロックの境目になっていたもの: {percent(r['hit_auto'], r['truth'])}",
                  f"  候補が出なかった境目: {len(r['missed'])} 個" + ("  " + " ".join(time_text(t, 1) for t in r["missed"][:20]) if r["missed"] else ""),
                  f"  正解のブロックの中の、正解でない候補: {r['extra']} 個(うち、自動で境目にしてしまったもの {r['extra_auto']} 個)",
                  f"  正解のどのブロックとも重ならない、自動のブロック: {r['stray_blocks']} 個", ""]
        for key, value in r.items():
            total[key] = total.get(key, 0) + (len(value) if isinstance(value, list) else value)
    if len(results) > 1:
        lines += ["あわせて",
                  f"  候補が出た境目: {percent(total['hit'], total['truth'])}(うち、強いカットだけ {total['hit_soft_only']} 個)",
                  f"  自動でブロックの境目になっていたもの: {percent(total['hit_auto'], total['truth'])}",
                  f"  候補が出なかった境目: {total['missed']} 個 / 正解でない候補: {total['extra']} 個(自動で境目にしたもの {total['extra_auto']} 個)"
                  f" / 正解と重ならない自動のブロック: {total['stray_blocks']} 個", ""]
    lines.append("「正解と重ならない自動のブロック」は、その録画の CM をぜんぶ収集したあとでないと、ほんとうの外れかどうかは分かりません。")
    return "\n".join(lines)


def find_same(index, hashes, duration):
    for item in index["items"]:
        try:
            known = [int(h, 16) for h in item["hashes"]]
            if same_cm(hashes, duration, known, float(item["duration"])):
                return item
        except (KeyError, TypeError, ValueError):
            continue
    return None


def next_folder_name(library, duration):
    """新しい CM のフォルダの名前(cm_015s_0001 の形。すでにある番号の次)"""
    prefix = f"cm_{int(round(duration)):03d}s_"
    numbers = [0]
    try:
        for name in os.listdir(library):
            m = re.fullmatch(r"cm_\d{3}s_(\d{4,})", name)
            if m:
                numbers.append(int(m.group(1)))
    except OSError:
        pass
    return prefix + f"{max(numbers) + 1:04d}"


def collect_cm(ffmpeg, src, start, end, library, meta, save_clip=False, log=lambda s: None, should_stop=lambda: False,
               ocr=None):
    """
    1本の CM(src の start〜end 秒)を、CMライブラリに記録する。
    戻り値: {"status": "new" / "duplicate", "id": フォルダの名前, "count": 放送された回数}
    同じ CM がすでにあれば、新しいフォルダは作らず、回数と最後の放送日だけを更新する。
    ocr(ocr_setup の戻り値)があれば、新しい CM の画像から文字も読む。
    """
    duration = end - start
    if duration < 1.0:
        raise CmError("CM が短すぎます(1秒未満)")
    os.makedirs(library, exist_ok=True)
    index = load_index(library)
    work = tempfile.mkdtemp(prefix=".collecting_", dir=library)      # 作りかけは、ここに。できあがったら名前を変える
    try:
        for number, t in enumerate(frame_times(start, end), 1):
            if should_stop():
                raise CmError("中止しました")
            grab_frame(ffmpeg, src, t, os.path.join(work, f"{number:02d}.jpg"), should_stop=should_stop)
        hashes = image_hashes(ffmpeg, os.path.join(work, "%02d.jpg"), FRAME_COUNT, should_stop)
        now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        aired = meta.get("broadcast_date") or ""
        seen = {"file": os.path.basename(src), "at": round(start, 2), "program": meta.get("program_name") or "",
                "channel": meta.get("channel") or "", "date": aired, "collected": now}
        known = find_same(index, hashes, duration)
        if known is not None:
            sources = known.setdefault("sources", [])
            if not any(s.get("file") == seen["file"] and abs(float(s.get("at") or 0) - seen["at"]) < SAME_AIRING_SEC
                       for s in sources):                # 同じ録画の同じ所を、2回数えない
                sources.append(seen)
                known["count"] = int(known.get("count", 1)) + 1
                if aired and aired > str(known.get("last_date") or ""):
                    known["last_date"] = aired
                if aired and (not known.get("first_date") or aired < str(known["first_date"])):
                    known["first_date"] = aired
                save_json(os.path.join(library, INDEX_NAME), index)
                info_path = os.path.join(library, known["id"], "info.json")
                if os.path.isdir(os.path.dirname(info_path)):
                    save_json(info_path, known)
            log(f"収集済みの CM と同じでした: {known['id']}(放送 {known.get('count', 1)} 回)")
            return {"status": "duplicate", "id": known["id"], "count": int(known.get("count", 1))}
        if save_clip:
            if should_stop():
                raise CmError("中止しました")
            ext = ".ts" if src.lower().endswith((".ts", ".m2ts", ".mts")) else ".mkv"
            cmd = [ffmpeg, "-hide_banner", "-nostdin", "-y", "-loglevel", "error", "-ss", f"{start:.3f}", "-t", f"{duration:.3f}",
                   "-i", src, "-map", "0:v:0", "-map", "0:a?", "-c", "copy", "-avoid_negative_ts", "make_zero",
                   os.path.join(work, "clip" + ext)]
            code, _out, err = run_tool(cmd, 600, should_stop)
            if code != 0:
                log("動画の切りぬきは、できませんでした(画像だけ記録します): "
                    + (err.decode("utf-8", errors="replace").strip().splitlines()[-1:] or [""])[0])
                try:
                    os.remove(os.path.join(work, "clip" + ext))
                except OSError:
                    pass
        item = {"id": next_folder_name(library, duration), "duration": round(duration, 2),
                "hashes": [f"{h:016x}" for h in hashes], "count": 1, "first_date": aired, "last_date": aired,
                "ocr": "未実施", "text": "", "sources": [seen]}
        if ocr:
            try:
                item["text"] = ocr_folder(ocr, work, should_stop)
                item["ocr"] = "済み"
                write_text(work, item["text"])
            except CmError as e:
                if should_stop():
                    raise
                log(f"文字認識は、できませんでした(画像だけ記録します。あとで「未実施だけやり直す」が使えます): {e}")
        save_json(os.path.join(work, "info.json"), item)
        os.rename(work, os.path.join(library, item["id"]))
        work = None
        index["items"].append(item)
        save_json(os.path.join(library, INDEX_NAME), index)
        log(f"新しい CM を記録しました: {item['id']}({duration:.1f} 秒)")
        return {"status": "new", "id": item["id"], "count": 1}
    except OSError as e:
        raise CmError(f"CMライブラリに書きこめませんでした: {e}")
    finally:
        if work and os.path.isdir(work):
            shutil.rmtree(work, ignore_errors=True)                  # 作りかけは残さない


def program_meta(app, app_module, path):
    """番組名・チャンネル・放送日。本体の一覧に同じファイルの行があればそこから、無ければ対の csv から。分からなければ空"""
    meta = {"program_name": "", "channel": "", "broadcast_date": ""}
    try:
        for row in getattr(app, "row_data", {}).values():
            if os.path.normcase(str(row.get("path", ""))) == os.path.normcase(path):
                for key in meta:
                    meta[key] = str(row.get(key) or "")
                break
    except Exception:  # noqa: BLE001
        pass
    if not meta["program_name"]:
        csv_path = os.path.splitext(path)[0] + ".csv"
        try:
            read = getattr(app_module, "read_program_info_from_sidecar_csv", None)
            if callable(read) and os.path.isfile(csv_path):
                name, date = read(csv_path)
                meta["program_name"], meta["broadcast_date"] = name or "", date or ""
            channel = getattr(app_module, "read_channel_from_sidecar_csv", None)
            if callable(channel) and os.path.isfile(csv_path):
                meta["channel"] = channel(csv_path, []) or ""
        except Exception:  # noqa: BLE001
            pass
    if meta["channel"] in ("(不明)",):
        meta["channel"] = ""
    return meta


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


# ----------------------------------------------------------------------
# 境目を直すときの、中身(画面とは切りはなしてある)
# ----------------------------------------------------------------------
BOUND_MIN_GAP = 1.0          # 境目どうしは、これより近づけない
FRAME_STEP = 1001 / 30000    # 1コマぶんの秒数(放送の映像)


class BlockModel:
    """1つのブロックの、境目の並び(bounds)と、CM ごとの「収集する / しない」(keep)"""

    def __init__(self, bounds, cuts, duration, keep=None):
        self.cuts = list(cuts)
        self.duration = float(duration)
        self.bounds = clean_bounds(bounds, 0.0, self.duration, BOUND_MIN_GAP)
        count = max(0, len(self.bounds) - 1)
        self.keep = list(keep) if keep is not None and len(keep) == count else [True] * count

    def segments(self):
        return [{"start": a, "end": b, "keep": k} for a, b, k in zip(self.bounds, self.bounds[1:], self.keep)]

    def _snap(self, t, snap):
        return snap_time(t, self.cuts) if snap else t

    def move(self, index, t, snap=True):
        """境目を動かす(となりの境目は、こえない)。動かしたあとの時刻を返す"""
        low = self.bounds[index - 1] + BOUND_MIN_GAP if index > 0 else 0.0
        high = self.bounds[index + 1] - BOUND_MIN_GAP if index + 1 < len(self.bounds) else self.duration
        if low > high:
            return self.bounds[index]
        target = self._snap(t, snap)
        if not low <= target <= high:                # 吸いついた先が、となりをこえるなら、吸いつけない
            target = min(max(t, low), high)
        self.bounds[index] = round(target, 3)
        return self.bounds[index]

    def add(self, t, snap=True):
        """境目を足す。足した番号を返す(ほかの境目に近すぎる・範囲の外なら None)"""
        target = self._snap(t, snap)
        for candidate in (target, t):
            if 0.0 <= candidate <= self.duration and all(abs(candidate - b) >= BOUND_MIN_GAP for b in self.bounds):
                break
        else:
            return None
        candidate = round(candidate, 3)
        index = sum(1 for b in self.bounds if b < candidate)
        self.bounds.insert(index, candidate)
        if len(self.bounds) == 2:
            self.keep = [True]
        elif index == 0:
            self.keep.insert(0, True)
        elif index == len(self.bounds) - 1:
            self.keep.append(True)
        else:
            self.keep.insert(index, self.keep[index - 1])     # 2つに分かれた CM は、どちらも元の設定を受けつぐ
        return index

    def delete(self, index):
        """境目を消す(2つより少なくは、できない)。消せたら True"""
        if len(self.bounds) <= 2 or not 0 <= index < len(self.bounds):
            return False
        if index == 0:
            del self.keep[0]
        elif index == len(self.bounds) - 1:
            del self.keep[-1]
        else:
            merged = self.keep[index - 1] or self.keep[index]
            self.keep[index - 1:index + 1] = [merged]
        del self.bounds[index]
        return True

    def quick(self, index, seconds):
        """index 番の境目から seconds 秒うしろに、次の境目を置く。その境目の番号を返す(置けなければ None)"""
        target = self._snap(self.bounds[index] + seconds, True)
        for i, b in enumerate(self.bounds):
            if abs(b - target) < BOUND_MIN_GAP:
                return i                              # すでに境目がある
        if target > self.duration:
            return None
        return self.add(target, snap=False)

    def nearest(self, t):
        return min(range(len(self.bounds)), key=lambda i: abs(self.bounds[i] - t)) if self.bounds else None


def parse_range(text):
    """「12:30-14:30」「12:30〜14:30」を (始まり, 終わり) の秒にする。読めなければ None"""
    parts = re.split(r"\s*[-‐−–—~〜～]\s*", (text or "").strip())
    if len(parts) != 2:
        return None
    start, end = parse_time(parts[0]), parse_time(parts[1])
    if start is None or end is None or end - start < 2.0:
        return None
    return start, end


def new_block(start, end, candidates=()):
    """ブロックの入れもの。candidates(境目の候補)のうち、内側にあるものを、最初の境目にする"""
    inner = [c["time"] for c in candidates if start + BOUND_MIN_GAP <= c["time"] <= end - BOUND_MIN_GAP]
    bounds = clean_bounds([start] + inner + [end], start, end, BOUND_MIN_GAP)
    return {"start": bounds[0], "end": bounds[-1], "bounds": bounds, "keep": [True] * (len(bounds) - 1),
            "confirmed": False, "done": False, "state": "", "tag": ""}


def block_state(block):
    if block.get("state"):
        return block["state"]
    return "確定しました(まだ収集していません)" if block.get("confirmed") else "候補です。開いて、境目を確かめてください"


# ----------------------------------------------------------------------
# 画面
# ----------------------------------------------------------------------
WINDOW_TITLE = "CMを収集する"
INTRO = ("録画から CM を見つけて、1本ずつ「CMライブラリ」に記録します(元の録画は読むだけで、変更しません)。\n"
         "① 録画を足して「CMを探す」 → ② 見つかったブロックを開いて、CM の境目を直して確定する → ③「確定したCMを収集する」")
WRAP = 1040
PAD = 14                       # 時間の帯の、左右の余白
LEGEND = ("水色 = 音の途切れ / 灰色の短い線 = 絵の切りかわり(濃いほど大きい) / 赤い線 = 境目 / "
          "緑 = 5秒の倍数の長さ / 黄 = それ以外の長さ / 灰 = 収集しない / 下の紫 = 右上にロゴが出ている所(番組)")
EDIT_HELP_FULL = ("境目(赤い線)はドラッグで動かせます。近くに絵の切りかわりがあれば、そこに吸いつきます(Shift を押しながらだと、吸いつきません)。\n"
             "何もない所をダブルクリックで境目を足し、境目をダブルクリック(または右クリック・Delete)で消します。"
             "← → で1コマずつ、Shift+← → で 0.5 秒ずつ動かせます。\n"
             "分かれてしまった CM は、下の一覧で Ctrl か Shift を押しながら選んで「選んだ CM をつなげる」(または J キー)で、1本にできます。"
             "CM ではないものは、一覧で選んで Delete で外せます(どちらも、一覧の右クリックからも選べます)。\n"
             "中身は、再生して確かめられます: P で境目の前後3秒、Enter で選んだ CM を頭から(左上の絵の所に出ます。音も出ます)。")
EDIT_HELP = "境目(赤い線)はドラッグで動かし、ダブルクリックで足したり消したりします。P で境目の前後を、Enter で選んだ CM を再生して確かめられます。"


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


def _make_window_classes(tk, ttk, messagebox, filedialog, simpledialog):
    class BlockEditor(tk.Toplevel):
        """1つのブロックを開いて、CM の境目を直す画面"""

        def __init__(self, owner, file, block, ffmpeg, on_done, on_remove=lambda: None):
            super().__init__(owner)
            self.owner, self.file, self.ffmpeg, self.on_done, self.on_remove = owner, file, ffmpeg, on_done, on_remove
            self.title("CM の境目を直す - " + os.path.basename(file["path"]))
            # 画面の高さに合わせて、絵の大きさと、この画面の高さを決める(下のボタンが、画面の外に出ないように)
            try:
                screen = int(self.winfo_screenheight())
            except (tk.TclError, TypeError, ValueError):
                screen = 900
            self.pic_h = max(120, min(240, (screen - 110 - 400) // 2))
            self.geometry(f"1080x{400 + 2 * self.pic_h}+40+10")
            self.minsize(900, 520)
            self.model = BlockModel(block["bounds"], file.get("cuts") or [], file["duration"], block.get("keep"))
            self.silences = file.get("silences") or []
            self.logo_absent = file.get("logo_absent")   # None = ロゴは見分けられなかった
            self.sel = 0 if self.model.bounds else None
            self.view = self._full_view()
            self._drag = None
            self._closed = False
            self._filling = False
            self._jobs, self._results = queue.Queue(), queue.Queue()
            self._pair_token, self._pair_after, self._pair_files = 0, None, ()
            self._audio_token = 0
            self._player, self._play_span, self._play_after = None, None, None   # 再生中のもの
            self.before_caption = tk.StringVar(value="境目の直前の絵")
            self._images = {}                        # 画面に出している画像(持っていないと、消えてしまう)
            self._thumbs, self._thumb_asked, self._row_keys = {}, set(), []
            self._tmp = tempfile.mkdtemp(prefix="cm_collector_")
            self._serial = 0
            self.sel_var = tk.StringVar(value="")
            self.status_var = tk.StringVar(value="")

            ttk.Label(self, padding=(10, 8, 10, 2), wraplength=WRAP, justify="left", text=EDIT_HELP).pack(fill=tk.X)
            self.canvas = tk.Canvas(self, height=120, background="#ffffff", highlightthickness=1,
                                    highlightbackground="#999999")
            self.canvas.pack(fill=tk.X, padx=10, pady=(4, 0))
            ttk.Label(self, padding=(10, 0), foreground="#666666", text=LEGEND, wraplength=WRAP, justify="left").pack(fill=tk.X)

            row = ttk.Frame(self, padding=(10, 6, 10, 0))
            row.pack(fill=tk.X)
            ttk.Button(row, text="全体を表示", command=self._view_all).pack(side=tk.LEFT)
            ttk.Button(row, text="選んだ境目のまわりを拡大", command=self._view_zoom).pack(side=tk.LEFT, padx=(6, 0))
            ttk.Label(row, textvariable=self.sel_var).pack(side=tk.LEFT, padx=(18, 0))
            ttk.Button(row, text="◀ 1コマ", width=8, command=lambda: self._nudge(-FRAME_STEP)).pack(side=tk.LEFT, padx=(12, 0))
            ttk.Button(row, text="1コマ ▶", width=8, command=lambda: self._nudge(FRAME_STEP)).pack(side=tk.LEFT, padx=(4, 0))
            ttk.Button(row, text="この境目を消す", command=self._delete_selected).pack(side=tk.LEFT, padx=(12, 0))
            ttk.Button(row, text="▶ 境目の前後を再生 (P)", command=self._play).pack(side=tk.RIGHT)
            ttk.Button(row, text="▶ 選んだ CM を再生 (Enter)", command=self._play_cm).pack(side=tk.RIGHT, padx=(0, 6))

            row = ttk.Frame(self, padding=(10, 6, 10, 0))
            row.pack(fill=tk.X)
            ttk.Label(row, text="選んだ境目から").pack(side=tk.LEFT)
            for seconds in QUICK_LENGTHS:
                ttk.Button(row, text=f"ここから{seconds}秒", command=lambda s=seconds: self._quick(s)).pack(side=tk.LEFT, padx=(6, 0))
            ttk.Label(row, text="の所に、次の境目を置きます", foreground="#666666").pack(side=tk.LEFT, padx=(8, 0))
            ttk.Button(row, text="操作の説明...", command=lambda: messagebox.showinfo(
                "操作の説明", EDIT_HELP_FULL, parent=self)).pack(side=tk.RIGHT)

            bottom = ttk.Frame(self, padding=(10, 8, 10, 10))
            bottom.pack(side=tk.BOTTOM, fill=tk.X)       # 先に置く(画面が低くても、ボタンが隠れないように)
            ttk.Label(self, textvariable=self.status_var, foreground="#666666", padding=(10, 4, 10, 0)).pack(
                side=tk.BOTTOM, fill=tk.X)
            ttk.Button(bottom, text="選んだ CM をつなげる (J)", command=self._join).pack(side=tk.LEFT)
            ttk.Button(bottom, text="CM ではないので外す (Delete)", command=self._remove_rows).pack(side=tk.LEFT, padx=(6, 0))
            ttk.Button(bottom, text="選んだ CM を 収集する / しない", command=self._toggle_keep).pack(side=tk.LEFT, padx=(6, 0))
            ttk.Button(bottom, text="一時フォルダを開く", command=self._open_tmp).pack(side=tk.LEFT, padx=(6, 0))
            ttk.Button(bottom, text="キャンセル", command=self._close).pack(side=tk.RIGHT)
            ttk.Button(bottom, text="この内容で確定する", command=self._confirm).pack(side=tk.RIGHT, padx=(0, 6))

            mid = ttk.Frame(self, padding=(10, 8, 10, 0))
            mid.pack(fill=tk.BOTH, expand=True)
            left = ttk.Frame(mid)
            left.pack(side=tk.LEFT, fill=tk.Y)
            ttk.Label(left, textvariable=self.before_caption).pack(anchor="w")
            self.before_label = ttk.Label(left, text="(境目を選ぶと、ここに出ます)", width=30, anchor="center")
            self.before_label.pack(anchor="w")
            ttk.Label(left, text="境目の直後の絵").pack(anchor="w", pady=(8, 0))
            self.after_label = ttk.Label(left, text="", width=30, anchor="center")
            self.after_label.pack(anchor="w")
            right = ttk.Frame(mid)
            right.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(12, 0))
            try:
                ttk.Style(self).configure("CmCollector.Treeview", rowheight=58)
            except tk.TclError:
                pass
            columns = (("no", "番号", 50), ("start", "始まり", 90), ("end", "終わり", 90), ("length", "長さ", 80),
                       ("keep", "収集", 110))
            self.tree = ttk.Treeview(right, columns=[c[0] for c in columns], show="tree headings", selectmode="extended",
                                     style="CmCollector.Treeview")
            self.tree.heading("#0", text="絵(まん中)")
            self.tree.column("#0", width=120, anchor="w", stretch=False)
            for key, label, width in columns:
                self.tree.heading(key, text=label)
                self.tree.column(key, width=width, anchor="w")
            scroll = ttk.Scrollbar(right, orient="vertical", command=self.tree.yview)
            self.tree.configure(yscrollcommand=scroll.set)
            self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
            scroll.pack(side=tk.LEFT, fill=tk.Y)
            self.tree.tag_configure("skip", foreground="#888888")
            self.tree.tag_configure("odd", background="#ffeb9c")
            self.tree.bind("<<TreeviewSelect>>", lambda e: self._on_list_select())
            self.tree.bind("<Double-Button-1>", lambda e: self._toggle_keep())
            enable_range_keys(self.tree)
            self.tree.bind("<Delete>", lambda e: (self._remove_rows(), "break")[1])   # 一覧の上では、境目ではなく CM を外す
            self.menu = tk.Menu(self, tearoff=0)
            self.menu.add_command(label="選んだ CM をつなげる", command=self._join)
            self.menu.add_command(label="▶ この CM を再生", command=self._play_cm)
            self.menu.add_command(label="CM ではないので外す", command=self._remove_rows)
            self.menu.add_separator()
            self.menu.add_command(label="収集する / しない を切りかえる", command=self._toggle_keep)
            self.tree.bind("<Button-3>", self._on_list_menu)

            self.canvas.bind("<Configure>", lambda e: self._redraw())
            self.canvas.bind("<Button-1>", self._on_press)
            self.canvas.bind("<B1-Motion>", self._on_motion)
            self.canvas.bind("<ButtonRelease-1>", self._on_release)
            self.canvas.bind("<Double-Button-1>", self._on_double)
            self.canvas.bind("<Button-3>", self._on_right)
            self.bind("<Left>", lambda e: self._nudge(-FRAME_STEP))
            self.bind("<Right>", lambda e: self._nudge(FRAME_STEP))
            self.bind("<Shift-Left>", lambda e: self._nudge(-0.5))
            self.bind("<Shift-Right>", lambda e: self._nudge(0.5))
            self.bind("<Delete>", lambda e: self._delete_selected())
            self.bind("<Key-j>", lambda e: self._join())
            self.bind("<Key-J>", lambda e: self._join())
            self.bind("<Key-p>", lambda e: self._play())
            self.bind("<Key-P>", lambda e: self._play())
            self.bind("<Return>", lambda e: self._play_cm())
            self.bind("<Destroy>", self._on_destroy)
            self.protocol("WM_DELETE_WINDOW", self._close)

            self._thread = threading.Thread(target=self._serve, daemon=True)
            self._thread.start()
            self._refresh_list()
            self._changed(list_too=False)
            self.after(120, self._poll)
            try:
                self.transient(owner)
                self.grab_set()
            except tk.TclError:
                pass

        # ---- 時間の帯
        def _full_view(self):
            bounds = self.model.bounds or [0.0, self.model.duration]
            margin = max(4.0, (bounds[-1] - bounds[0]) * 0.06)
            return max(0.0, bounds[0] - margin), min(self.model.duration, bounds[-1] + margin)

        def _width(self):
            try:
                return max(200, int(self.canvas.winfo_width()))
            except (tk.TclError, TypeError, ValueError):
                return 1000

        def _x(self, t):
            a, b = self.view
            return PAD + (t - a) / max(0.001, b - a) * (self._width() - 2 * PAD)

        def _t(self, x):
            a, b = self.view
            return a + (x - PAD) / max(1, self._width() - 2 * PAD) * (b - a)

        def _hit(self, x):
            """x の近く(6ドット以内)にある境目の番号。無ければ None"""
            near = [(abs(self._x(b) - x), i) for i, b in enumerate(self.model.bounds) if abs(self._x(b) - x) <= 6]
            return min(near)[1] if near else None

        def _redraw(self):
            c = self.canvas
            c.delete("all")
            a, b = self.view
            span = max(0.001, b - a)
            step = next((s for s in (1, 2, 5, 10, 30, 60, 120, 300, 600) if span / s <= 12), 1800)
            tick = -(-a // step) * step
            while tick <= b:
                x = self._x(tick)
                c.create_line(x, 16, x, 112, fill="#eeeeee")
                c.create_text(x, 8, text=time_text(tick), fill="#666666", font=("TkDefaultFont", 8))
                tick += step
            for start, end in self.silences:
                if end >= a and start <= b:
                    c.create_rectangle(self._x(max(start, a)), 20, max(self._x(min(end, b)), self._x(max(start, a)) + 1), 36,
                                       fill="#b7d7f5", outline="")
            for t, score in self.model.cuts:
                if a <= t <= b:
                    strong = score >= SCENE_STRONG
                    c.create_line(self._x(t), 38 if strong else 44, self._x(t), 58, fill="#444444" if strong else "#aaaaaa")
            if self.logo_absent is not None:
                edge = a
                for start, end in sorted(self.logo_absent) + [(b, b)]:
                    if start > edge and edge < b:
                        c.create_rectangle(self._x(edge), 101, self._x(min(start, b)), 107, fill="#9b7fd6", outline="")
                    edge = max(edge, end)
            for number, seg in enumerate(self.model.segments(), 1):
                if seg["end"] < a or seg["start"] > b:
                    continue
                x1, x2 = self._x(max(seg["start"], a)), self._x(min(seg["end"], b))
                length = seg["end"] - seg["start"]
                fill = "#dddddd" if not seg["keep"] else ("#c6efce" if on_grid(length) else "#ffeb9c")
                c.create_rectangle(x1, 64, x2, 98, fill=fill, outline="#999999")
                if x2 - x1 > 44:
                    c.create_text((x1 + x2) / 2, 81, text=f"{number}: {length:.1f}秒", fill="#333333")
            for i, t in enumerate(self.model.bounds):
                if a - 0.001 <= t <= b + 0.001:
                    x = self._x(t)
                    chosen = i == self.sel
                    color = "#0050c8" if chosen else "#d00000"
                    c.create_line(x, 18, x, 112, fill=color, width=3 if chosen else 2)
                    c.create_polygon(x - 5, 16, x + 5, 16, x, 24, fill=color, outline="")

        def _show(self, t):
            """t が帯の外なら、見える所まで帯を広げる"""
            a, b = self.view
            if t < a or t > b:
                self.view = (max(0.0, min(a, t - 4.0)), min(self.model.duration, max(b, t + 4.0)))

        def _view_all(self):
            self.view = self._full_view()
            self._redraw()

        def _view_zoom(self):
            if self.sel is None:
                return
            t = self.model.bounds[self.sel]
            self.view = (max(0.0, t - 8.0), min(self.model.duration, t + 8.0))
            self._redraw()

        # ---- 操作
        def _changed(self, list_too=True):
            """境目を変えたあと・選びなおしたあとに呼ぶ"""
            if self.sel is not None and self.sel >= len(self.model.bounds):
                self.sel = len(self.model.bounds) - 1 if self.model.bounds else None
            if self.sel is None:
                self.sel_var.set("境目を選んでいません")
            else:
                self.sel_var.set(f"選んだ境目: {time_text(self.model.bounds[self.sel], 2)}")
            self._redraw()
            if list_too:
                self._refresh_list()
            self._ask_pair()

        def _select(self, index):
            self.sel = index
            if index is not None:
                self._show(self.model.bounds[index])
            self._changed(list_too=False)
            self._mark_list()

        def _on_press(self, event):
            self.canvas.focus_set()
            index = self._hit(event.x)
            if index is None:
                return
            self._drag = index
            self._select(index)

        def _on_motion(self, event):
            if self._drag is None:
                return
            snap = not (event.state & 0x0001)        # Shift を押している間は、吸いつけない
            self.model.move(self._drag, self._t(event.x), snap=snap)
            self._changed(list_too=False)

        def _on_release(self, event):
            if self._drag is not None:
                self._drag = None
                self._refresh_list()

        def _on_double(self, event):
            self._drag = None
            index = self._hit(event.x)
            if index is not None:
                self._delete(index)
                return
            added = self.model.add(self._t(event.x), snap=not (event.state & 0x0001))
            if added is None:
                self.status_var.set("ほかの境目に近すぎるので、足せませんでした")
                return
            self.status_var.set("")
            self.sel = added
            self._changed()

        def _on_right(self, event):
            index = self._hit(event.x)
            if index is not None:
                self._delete(index)

        def _delete(self, index):
            if not self.model.delete(index):
                self.status_var.set("境目は、2つより少なくはできません")
                return
            self.status_var.set("")
            self.sel = min(index, len(self.model.bounds) - 1)
            self._changed()

        def _delete_selected(self):
            if self.sel is not None:
                self._delete(self.sel)

        def _nudge(self, seconds):
            if self.sel is None:
                return
            self.model.move(self.sel, self.model.bounds[self.sel] + seconds, snap=False)
            self._show(self.model.bounds[self.sel])
            self._changed()

        def _quick(self, seconds):
            if self.sel is None:
                self.status_var.set("先に、境目を選んでください")
                return
            index = self.model.quick(self.sel, seconds)
            if index is None:
                self.status_var.set("ファイルの終わりをこえるので、置けませんでした")
                return
            self.status_var.set("")
            self.sel = index
            self._show(self.model.bounds[index])
            self._changed()

        # ---- CM の一覧
        def _refresh_list(self):
            self._filling = True
            try:
                self.tree.delete(*self.tree.get_children())
                self._row_keys = []
                for number, seg in enumerate(self.model.segments(), 1):
                    length = seg["end"] - seg["start"]
                    key = (round(seg["start"], 1), round(seg["end"], 1))
                    self._row_keys.append(key)
                    tags = ("skip",) if not seg["keep"] else (() if on_grid(length) else ("odd",))
                    options = {"image": self._thumbs[key]} if key in self._thumbs else {}
                    self.tree.insert("", tk.END, iid=str(number - 1), text="", tags=tags, values=(
                        number, time_text(seg["start"], 2), time_text(seg["end"], 2), f"{length:.2f} 秒",
                        "収集する" if seg["keep"] else "収集しない"), **options)
                    if key not in self._thumbs and key not in self._thumb_asked:
                        self._thumb_asked.add(key)
                        self._jobs.put(("thumb", key, (seg["start"] + seg["end"]) / 2))
            finally:
                self._filling = False
            self._mark_list()

        def _mark_list(self):
            """選んでいる境目から始まる CM を、一覧でも選ぶ"""
            self._filling = True
            try:
                row = str(self.sel) if self.sel is not None else ""
                if row and self.tree.exists(row):
                    self.tree.selection_set(row)
                    self.tree.see(row)
            finally:
                self._filling = False

        def _on_list_select(self):
            if self._filling:
                return
            chosen = self.tree.selection()
            if not chosen:
                return
            index = int(chosen[0])
            if index != self.sel and index < len(self.model.bounds):
                self.sel = index
                self._show(self.model.bounds[index])
                self._changed(list_too=False)

        def _chosen_rows(self):
            return sorted(int(row) for row in self.tree.selection() if int(row) < len(self.model.keep))

        def _toggle_keep(self):
            rows = self._chosen_rows()
            if not rows:
                return
            value = not self.model.keep[rows[0]]          # いくつか選んでいるときは、先頭に合わせて、まとめて切りかえる
            for index in rows:
                self.model.keep[index] = value
            self._redraw()
            self._refresh_list()
            self._mark_rows(rows)

        def _on_list_menu(self, event):
            """一覧の右クリックメニュー。選んでいない行の上で押したときは、その行だけを選びなおす"""
            row = self.tree.identify_row(event.y)
            if not row:
                return
            if row not in self.tree.selection():
                self.tree.selection_set(row)
            try:
                self.menu.entryconfigure(0, state="normal" if len(self.tree.selection()) >= 2 else "disabled")
                self.menu.tk_popup(event.x_root, event.y_root)
            finally:
                self.menu.grab_release()

        def _remove_rows(self):
            """
            一覧で選んだ CM を、ブロックから外す(CM ではなかったとき)。
            ブロックの端にあるものは、ブロックをそこまで縮める。まん中にあるものは「収集しない」にする。
            """
            rows = self._chosen_rows()
            if not rows:
                self.status_var.set("先に、一覧で外したい CM を選んでください")
                return
            chosen = set(rows)
            head = 0
            while head in chosen and len(self.model.bounds) - head > 2:
                head += 1                                 # 先頭から続けて選ばれている本数
            tail, last = 0, len(self.model.keep) - 1
            while last - tail in chosen and last - tail >= head and len(self.model.bounds) - head - tail > 2:
                tail += 1                                 # 末尾から続けて選ばれている本数
            middle = [row - head for row in rows if head <= row <= last - tail]
            for _ in range(tail):
                self.model.delete(len(self.model.bounds) - 1)
            for _ in range(head):
                self.model.delete(0)
            for row in middle:
                self.model.keep[row] = False
            parts = ([f"{head + tail} 本を外しました"] if head + tail else []) + (
                [f"{len(middle)} 本を「収集しない」にしました(まん中・最後の1本は、外せないので)"] if middle else [])
            self.status_var.set(" / ".join(parts))
            self.sel = 0 if self.model.bounds else None
            self.view = self._full_view()
            self._changed()
            if not any(self.model.keep):
                self._offer_remove()

        def _offer_remove(self):
            """収集する CM が1本も無くなったとき: ブロックごと外すか、たずねる。外したら True"""
            if not messagebox.askyesno(WINDOW_TITLE, "このブロックには、収集する CM が1本もありません。\nブロックごと、一覧から外しますか?",
                                       parent=self):
                return False
            self._close()
            self.on_remove()
            return True

        def _join(self):
            """一覧で選んだ CM(いちばん上から、いちばん下まで)を、1本につなげる。あいだの境目を消す"""
            rows = self._chosen_rows()
            if len(rows) < 2:
                self.status_var.set("Ctrl か Shift を押しながら、つなげたい CM を2本以上選んでください")
                return
            first, last = rows[0], rows[-1]
            for _ in range(last - first):
                self.model.delete(first + 1)
            self.status_var.set(f"{last - first + 1} 本を、1本につなげました")
            self.sel = first
            self._changed()

        def _mark_rows(self, rows):
            self._filling = True
            try:
                self.tree.selection_set([str(row) for row in rows if self.tree.exists(str(row))])
            finally:
                self._filling = False

        # ---- 絵と音(裏で作って、できたら画面に出す)
        def _ask_pair(self):
            self._pair_token += 1
            if self._pair_after is not None:
                try:
                    self.after_cancel(self._pair_after)
                except Exception:  # noqa: BLE001
                    pass
                self._pair_after = None
            if self.sel is None:
                return
            token, t = self._pair_token, self.model.bounds[self.sel]
            self._pair_after = self.after(250, lambda: self._jobs.put(("pair", token, t)))

        def _play(self):
            """選んだ境目の前後(3秒ずつ)を、絵と音で再生する"""
            if self.sel is None:
                self.status_var.set("先に、境目を選んでください")
                return
            t = self.model.bounds[self.sel]
            self._start_play(max(0.0, t - PLAY_AROUND), min(self.model.duration, t + PLAY_AROUND), "境目の前後")

        def _play_cm(self):
            """一覧で選んだ CM(いくつか選んでいるときは、いちばん上)を、頭から終わりまで再生する"""
            rows = self._chosen_rows()
            index = rows[0] if rows else self.sel
            if index is None or index >= len(self.model.keep):
                self.status_var.set("先に、一覧で CM を選んでください")
                return
            self._start_play(self.model.bounds[index], self.model.bounds[index + 1], f"{index + 1} 番の CM")

        def _start_play(self, start, end, what):
            if self._player is not None and self._play_span == (start, end):
                self._stop_play()                        # 再生中に同じものをもう一度押したら、止める
                self.status_var.set("再生を止めました")
                return
            self._stop_play()
            self._audio_token += 1
            self._play_span = (start, end)
            self.status_var.set(what + "を再生する準備をしています...")
            self._jobs.put(("play", self._audio_token, (start, end)))

        def _read_frames(self, player):
            """ffmpeg が出す絵(PPM)を、1枚ずつ読んで、ためる(別スレッド)。たまりすぎたら待つので、作りすぎない"""
            out = player["proc"].stdout
            try:
                while not player["stop"]:
                    head = out.readline() + out.readline() + out.readline()      # 「P6」「幅 高さ」「255」
                    parts = head.split()
                    if len(parts) < 4:
                        break
                    body = out.read(int(parts[1]) * int(parts[2]) * 3)
                    if len(body) < int(parts[1]) * int(parts[2]) * 3:
                        break
                    while not player["stop"]:
                        try:
                            player["frames"].put(head + body, timeout=0.2)
                            break
                        except queue.Full:
                            pass
            except Exception:  # noqa: BLE001
                pass
            finally:
                player["done"] = True

        def _play_tick(self):
            """再生中の絵を、時計に合わせて1枚ずつ出す(遅れたぶんは、とばす)"""
            self._play_after = None
            player = self._player
            if player is None or self._closed:
                return
            now = time.monotonic()
            if player["t0"] is None:
                if player["frames"].empty() and not player["done"]:
                    self._play_after = self.after(30, self._play_tick)
                    return
                player["t0"] = now
                if player["wav"]:
                    try:
                        import winsound
                        winsound.PlaySound(player["wav"], winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT)
                    except Exception:  # noqa: BLE001
                        pass
                self.before_caption.set("再生中(同じボタンをもう一度押すと、止まります)")
                self.status_var.set("再生しています。帯の上の緑の線が、いま再生している所です")
            elapsed = now - player["t0"]
            frame = None
            while player["shown"] <= int(elapsed * PLAY_FPS):
                try:
                    frame = player["frames"].get_nowait()
                    player["shown"] += 1
                except queue.Empty:
                    break
            if frame is not None:
                self._images["play"] = tk.PhotoImage(master=self, data=frame, format="ppm")
                self.before_label.configure(image=self._images["play"], text="", width=0)
            x = self._x(min(player["end"], player["start"] + elapsed))
            self.canvas.delete("playhead")
            self.canvas.create_line(x, 16, x, 116, fill="#00a040", width=2, tags="playhead")
            if elapsed >= player["end"] - player["start"] + 0.3 or (player["done"] and player["frames"].empty()):
                self._stop_play(finished=True)
                self.status_var.set("再生が終わりました")
                return
            self._play_after = self.after(30, self._play_tick)

        def _stop_play(self, finished=False):
            player, self._player, self._play_span = self._player, None, None
            self._audio_token += 1                       # 準備中のものがあれば、それも捨てる
            if self._play_after is not None:
                try:
                    self.after_cancel(self._play_after)
                except Exception:  # noqa: BLE001
                    pass
                self._play_after = None
            if player is None:
                return
            self._kill_player(player, purge=not finished)
            try:
                self.canvas.delete("playhead")
                self.before_caption.set("境目の直前の絵")
                if "before" in self._images:
                    self.before_label.configure(image=self._images["before"], text="", width=0)
            except tk.TclError:
                pass

        @staticmethod
        def _kill_player(player, purge=True):
            player["stop"] = True
            try:
                player["proc"].kill()
            except Exception:  # noqa: BLE001
                pass
            if purge and sys.platform == "win32":
                try:
                    import winsound
                    winsound.PlaySound(None, winsound.SND_PURGE)
                except Exception:  # noqa: BLE001
                    pass

        def _open_tmp(self):
            """絵と音を作っている一時フォルダを開く(画面を閉じると、フォルダごと消える)"""
            try:
                os.startfile(self._tmp)  # type: ignore[attr-defined]
            except Exception as e:  # noqa: BLE001
                self.status_var.set(f"開けませんでした({self._tmp}): {e}")

        def _new_file(self, ext):
            self._serial += 1
            return os.path.join(self._tmp, f"{self._serial:05d}{ext}")

        def _serve(self):
            """絵と音を作る係(別スレッド)。画面にはさわらず、できたものを _results に入れるだけ"""
            while True:
                job = self._jobs.get()
                if job is None or self._closed:
                    return
                kind, token, t = job
                try:
                    if kind == "pair":
                        if token != self._pair_token:
                            continue                   # もう別の所を選んでいる
                        before, after = self._new_file(".png"), self._new_file(".png")
                        grab_frame(self.ffmpeg, self.file["path"], max(0.0, t - 0.10), before, height=self.pic_h, deinterlace=True)
                        grab_frame(self.ffmpeg, self.file["path"], min(self.model.duration - 0.05, t + 0.07), after,
                                   height=self.pic_h, deinterlace=True)
                        self._results.put(("pair", token, before, after))
                    elif kind == "thumb":
                        path = self._new_file(".png")
                        grab_frame(self.ffmpeg, self.file["path"], t, path, height=54, deinterlace=True)   # 行の高さに収める
                        self._results.put(("thumb", token, path))
                    elif kind == "play":
                        if token != self._audio_token:
                            continue
                        start, end = t
                        source, wav = self.file["path"], None
                        if sys.platform == "win32":      # 音は、先に WAV にしておいて、絵が出はじめるのと同時に鳴らす
                            wav = self._new_file(".wav")
                            code, _out, _err = run_tool(
                                [self.ffmpeg, "-hide_banner", "-nostdin", "-y", "-loglevel", "error", "-ss", f"{start:.3f}",
                                 "-t", f"{end - start:.3f}", "-i", source, "-map", "0:a:0", "-vn", "-ac", "2", "-ar", "44100",
                                 "-c:a", "pcm_s16le", wav], 60, lambda: token != self._audio_token or self._closed)
                            if code != 0 or not os.path.isfile(wav):
                                wav = None
                        proc = subprocess.Popen(
                            [self.ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-ss", f"{start:.3f}",
                             "-t", f"{end - start:.3f}", "-i", source, "-map", "0:v:0", "-an",
                             "-vf", f"fps={PLAY_FPS},scale=trunc(iw*sar/2)*2:ih,setsar=1,scale=-2:{self.pic_h}",
                             "-f", "image2pipe", "-c:v", "ppm", "-"],
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=_NO_WINDOW)
                        player = {"proc": proc, "frames": queue.Queue(maxsize=24), "start": start, "end": end, "wav": wav,
                                  "t0": None, "shown": 0, "done": False, "stop": False}
                        threading.Thread(target=self._read_frames, args=(player,), daemon=True).start()
                        self._results.put(("play", token, player))
                except CmError as e:
                    self._results.put(("error", kind, str(e)))
                except Exception as e:  # noqa: BLE001
                    self._results.put(("error", kind, f"{type(e).__name__}: {e}"))

        def _poll(self):
            if self._closed:
                return
            try:
                self._drain()
            except Exception as e:  # noqa: BLE001
                try:
                    self.status_var.set(f"画面の更新で失敗しました: {type(e).__name__}: {e}")
                except Exception:  # noqa: BLE001
                    pass
            finally:
                if not self._closed:
                    try:
                        self.after(120, self._poll)
                    except Exception:  # noqa: BLE001
                        pass                             # 画面がもう無い

        def _drain(self):
            try:
                while True:
                    kind, *rest = self._results.get_nowait()
                    if kind == "pair":
                        token, before, after = rest
                        if token == self._pair_token:
                            self._images["before"] = tk.PhotoImage(master=self, file=before)
                            self._images["after"] = tk.PhotoImage(master=self, file=after)
                            if self._player is None:     # 再生中は、上の絵を再生に使っている
                                self.before_label.configure(image=self._images["before"], text="", width=0)
                            self.after_label.configure(image=self._images["after"], text="", width=0)
                            self._forget(*self._pair_files)      # 前の境目の絵は消す(いまの絵は、フォルダに残す)
                            self._pair_files = (before, after)
                        else:
                            self._forget(before, after)
                    elif kind == "thumb":
                        key, path = rest
                        self._thumbs[key] = tk.PhotoImage(master=self, file=path)
                        for row, row_key in enumerate(self._row_keys):
                            if row_key == key and self.tree.exists(str(row)):
                                self.tree.item(str(row), image=self._thumbs[key])
                    elif kind == "play":
                        token, player = rest
                        if token == self._audio_token and not self._closed:
                            self._player = player
                            self._play_tick()
                        else:
                            self._kill_player(player, purge=False)
                    elif kind == "error":
                        if rest[0] != "thumb":
                            self.status_var.set(rest[1])
            except queue.Empty:
                pass

        @staticmethod
        def _forget(*paths):
            for path in paths:
                try:
                    os.remove(path)
                except OSError:
                    pass

        # ---- 閉じる
        def _confirm(self):
            if len(self.model.bounds) < 2 or not any(self.model.keep):
                self._offer_remove()
                return
            odd = sum(1 for seg in self.model.segments() if seg["keep"] and not on_grid(seg["end"] - seg["start"]))
            if odd and not messagebox.askyesno(
                    WINDOW_TITLE, f"長さが 5秒の倍数になっていない CM が {odd} 本あります(一覧で黄色の行)。\nこのまま確定しますか?",
                    parent=self):
                return
            bounds, keep = list(self.model.bounds), list(self.model.keep)
            self._close()
            self.on_done(bounds, keep)

        def _cleanup(self):
            self._closed = True
            self._jobs.put(None)
            player, self._player = self._player, None
            if player is not None:
                self._kill_player(player, purge=False)
            if sys.platform == "win32":
                try:
                    import winsound
                    winsound.PlaySound(None, winsound.SND_PURGE)
                except Exception:  # noqa: BLE001
                    pass
            tmp, self._tmp = self._tmp, None
            if tmp:
                shutil.rmtree(tmp, ignore_errors=True)

        def _on_destroy(self, event):
            if event.widget is self:
                self._cleanup()

        def _close(self):
            if self._closed:
                return
            self._cleanup()
            try:
                self.grab_release()
            except tk.TclError:
                pass
            self.destroy()

    class CollectorWindow(tk.Toplevel):
        """録画を足して、CM のブロックを探し、確定したものを収集する画面"""

        def __init__(self, host, app_module):
            super().__init__(host.app)
            self.host, self.app_module = host, app_module
            self.title(WINDOW_TITLE)
            self.geometry("1100x680")
            self.minsize(900, 440)
            self._queue = queue.Queue()
            self._worker = None                    # 本体は、閉じるときにこの2つ(_worker / _request_stop)を見る
            self._stop = False
            self._proc = None
            self._closed = False
            self._editor = None
            self.files = []                        # [{"path", "duration", "cuts", "silences", "candidates", "blocks", "state", "tag"}]
            self.status_var = tk.StringVar(value="録画(ts / m2ts / mp4 / mkv)を足して、「CMを探す」を押してください")
            self.hint_var = tk.StringVar(value="")
            self.library_var = tk.StringVar(value=str(host.settings.get(SETTING_LIBRARY, "") or ""))
            self.clip_var = tk.BooleanVar(value=bool(host.settings.get(SETTING_CLIP, False)))

            ttk.Label(self, padding=(10, 10, 10, 4), wraplength=WRAP, justify="left", text=INTRO).pack(fill=tk.X)
            options = ttk.Frame(self, padding=(10, 2))
            options.pack(fill=tk.X)
            ttk.Label(options, text="CMライブラリ(記録する場所):").pack(side=tk.LEFT)
            ttk.Entry(options, textvariable=self.library_var).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(6, 0))
            ttk.Button(options, text="選ぶ...", command=self._choose_library).pack(side=tk.LEFT, padx=(6, 0))
            ttk.Button(options, text="開く", command=self._open_library).pack(side=tk.LEFT, padx=(6, 0))
            options = ttk.Frame(self, padding=(10, 2))
            options.pack(fill=tk.X)
            ttk.Checkbutton(options, text="CM の動画も残す(エンコードしなおさない切りぬき。頭が少し手前から始まることがあります)",
                            variable=self.clip_var).pack(side=tk.LEFT)

            options = ttk.Frame(self, padding=(10, 2))
            options.pack(fill=tk.X)
            self.ocr = None
            self.ocr_var = tk.StringVar(value="")
            ttk.Label(options, textvariable=self.ocr_var).pack(side=tk.LEFT)
            self.ocr_redo_button = ttk.Button(options, text="文字認識をやり直す(未実施だけ)", command=self._start_ocr)
            self.ocr_redo_button.pack(side=tk.RIGHT)
            self.ocr_pick_button = ttk.Button(options, text="Tesseract の場所を選ぶ...", command=self._choose_tesseract)
            self.ocr_pick_button.pack(side=tk.RIGHT, padx=(0, 6))
            self._check_ocr()

            mid = ttk.Frame(self, padding=(10, 4))
            mid.pack(fill=tk.BOTH, expand=True)
            columns = (("range", "場所(長さ)", 230), ("count", "CM", 110), ("state", "状態", 380))
            self.tree = ttk.Treeview(mid, columns=[c[0] for c in columns], show="tree headings", selectmode="browse")
            self.tree.heading("#0", text="録画 / ブロック")
            self.tree.column("#0", width=340, anchor="w")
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
            self.tree.bind("<<TreeviewSelect>>", lambda e: self._update_buttons())
            self.tree.bind("<Double-Button-1>", lambda e: self._open_editor())
            ttk.Label(self, textvariable=self.hint_var, padding=(10, 0), foreground="#666666",
                      wraplength=WRAP, justify="left").pack(fill=tk.X)

            ops = ttk.Frame(self, padding=(10, 6, 10, 0))
            ops.pack(fill=tk.X)
            self.add_button = ttk.Button(ops, text="ファイルを選ぶ...", command=self._choose)
            self.add_button.pack(side=tk.LEFT)
            self.app_button = ttk.Button(ops, text="本体の一覧で選んでいる行を足す", command=self._add_from_app)
            self.app_button.pack(side=tk.LEFT, padx=(6, 0))
            self.clear_button = ttk.Button(ops, text="一覧を空にする", command=self._clear)
            self.clear_button.pack(side=tk.LEFT, padx=(6, 0))
            ttk.Button(ops, text="閉じる", command=self._close).pack(side=tk.RIGHT)
            self.check_button = ttk.Button(ops, text="検出のチェック(正解と比べる)...", command=self._check)
            self.check_button.pack(side=tk.RIGHT, padx=(0, 6))
            ops = ttk.Frame(self, padding=(10, 6))
            ops.pack(fill=tk.X)
            self.find_button = ttk.Button(ops, text="① CMを探す", command=self._start_find)
            self.find_button.pack(side=tk.LEFT)
            self.edit_button = ttk.Button(ops, text="② ブロックを開く(境目を直す)...", command=self._open_editor)
            self.edit_button.pack(side=tk.LEFT, padx=(6, 0))
            self.manual_button = ttk.Button(ops, text="ブロックを手で足す...", command=self._add_block)
            self.manual_button.pack(side=tk.LEFT, padx=(6, 0))
            self.drop_button = ttk.Button(ops, text="ブロックを外す", command=self._remove_block)
            self.drop_button.pack(side=tk.LEFT, padx=(6, 0))
            self.collect_button = ttk.Button(ops, text="③ 確定したCMを収集する", command=self._start_collect)
            self.collect_button.pack(side=tk.LEFT, padx=(18, 0))
            self.stop_button = ttk.Button(ops, text="中止", command=self._request_stop)
            self.stop_button.pack(side=tk.LEFT, padx=(6, 0))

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

        def _selected(self):
            """選んでいる行。(録画の番号, ブロックの番号 か None)。何も選んでいなければ (None, None)"""
            chosen = self.tree.selection()
            m = re.fullmatch(r"f(\d+)(?:b(\d+))?", chosen[0]) if chosen else None
            if not m or int(m.group(1)) >= len(self.files):
                return None, None
            n = int(m.group(1))
            b = int(m.group(2)) if m.group(2) is not None else None
            if b is not None and b >= len(self.files[n]["blocks"]):
                b = None
            return n, b

        def _ready_blocks(self):
            return [(n, b) for n, file in enumerate(self.files) for b, block in enumerate(file["blocks"])
                    if block.get("confirmed") and not block.get("done")]

        def _update_buttons(self):
            busy = self._busy()
            n, b = self._selected()

            def enable(button, on):
                button.state(["!disabled" if on else "disabled"])
            for button in (self.add_button, self.app_button, self.clear_button):
                enable(button, not busy)
            enable(self.find_button, not busy and any(not f.get("detected") for f in self.files))
            enable(self.edit_button, not busy and b is not None)
            enable(self.drop_button, not busy and b is not None)
            enable(self.manual_button, not busy and n is not None)
            enable(self.collect_button, not busy and bool(self._ready_blocks()))
            enable(self.stop_button, busy)
            enable(self.ocr_pick_button, not busy)
            enable(self.check_button, not busy and any(f.get("detected") for f in self.files))
            enable(self.ocr_redo_button, not busy and self.ocr is not None)

        def _refresh_file(self, n, keep_selection=None):
            file = self.files[n]
            iid = f"f{n}"
            length = time_text(file["duration"]) if file.get("duration") else ""
            values = (length, f"ブロック {len(file['blocks'])} 個" if file.get("duration") else "", file.get("state", ""))
            tag = file.get("tag", "")
            if self.tree.exists(iid):
                self.tree.delete(*self.tree.get_children(iid))
                self.tree.item(iid, values=values, tags=((tag,) if tag else ()))
            else:
                self.tree.insert("", tk.END, iid=iid, text=os.path.basename(file["path"]), values=values, open=True,
                                 tags=((tag,) if tag else ()))
            for b, block in enumerate(file["blocks"]):
                kept = sum(1 for k in block["keep"] if k)
                tag = block.get("tag") or ("warn" if block.get("confirmed") and not block.get("done") else "")
                self.tree.insert(iid, tk.END, iid=f"f{n}b{b}", text=f"ブロック {b + 1}", tags=((tag,) if tag else ()), values=(
                    f"{time_text(block['start'])} 〜 {time_text(block['end'])}({time_text(block['end'] - block['start'])})",
                    f"{kept} 本", block_state(block)))
            if keep_selection and self.tree.exists(keep_selection):
                self.tree.selection_set(keep_selection)
                self.tree.see(keep_selection)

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
            chosen = filedialog.askopenfilenames(parent=self, title="録画を選ぶ(複数選べます)",
                                                 filetypes=[("録画・動画", pattern), ("すべてのファイル", "*.*")])
            self.add_paths(list(chosen or ()))

        def _add_from_app(self):
            """本体の一覧で選んでいる行のファイルを足す"""
            paths = []
            try:
                app = self.host.app
                for iid in app.tree.selection():
                    path = (app.row_data.get(iid) or {}).get("path")
                    if path:
                        paths.append(path)
            except Exception:  # noqa: BLE001
                paths = []
            if not paths:
                messagebox.showinfo(WINDOW_TITLE, "本体の一覧で、行を選んでから押してください。", parent=self)
                return
            self.add_paths(paths)

        def add_paths(self, paths):
            if self._busy():
                return
            files, ignored = expand_paths(paths, EXTENSIONS)
            known = {os.path.normcase(f["path"]) for f in self.files}
            added = 0
            for path in files:
                if os.path.normcase(path) not in known:
                    known.add(os.path.normcase(path))
                    self.files.append({"path": path, "duration": None, "cuts": [], "silences": [], "candidates": [],
                                       "blocks": [], "state": "まだ探していません", "tag": ""})
                    self._refresh_file(len(self.files) - 1)
                    added += 1
            if added or ignored:
                self.status_var.set(f"{added} 本を足しました" + (f"(対象ではない {ignored} 個は足していません)" if ignored else ""))
            self._update_buttons()

        def _clear(self):
            if self._busy():
                return
            if any(block.get("confirmed") and not block.get("done") for f in self.files for block in f["blocks"]) and \
                    not messagebox.askyesno(WINDOW_TITLE, "確定したのに、まだ収集していないブロックがあります。\n一覧を空にしますか?", parent=self):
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

        # ---- CMライブラリ
        def _choose_library(self):
            chosen = filedialog.askdirectory(parent=self, title="CMライブラリのフォルダを選ぶ",
                                             initialdir=self.library_var.get().strip() or None)
            if chosen:
                self.library_var.set(os.path.normpath(chosen))
                self._save_options()

        def _open_library(self):
            library = self.library_var.get().strip()
            if not library or not os.path.isdir(library):
                messagebox.showinfo(WINDOW_TITLE, "CMライブラリのフォルダが、まだありません。", parent=self)
                return
            try:
                os.startfile(library)  # type: ignore[attr-defined]
            except Exception as e:  # noqa: BLE001
                messagebox.showerror(WINDOW_TITLE, f"開けませんでした。\n{e}", parent=self)

        def _save_options(self):
            self.host.settings[SETTING_LIBRARY] = self.library_var.get().strip()
            self.host.settings[SETTING_CLIP] = bool(self.clip_var.get())
            try:
                self.host.save_settings()
            except Exception:  # noqa: BLE001
                pass

        # ---- 文字認識
        def _check_ocr(self):
            self.ocr, text = ocr_setup(str(self.host.settings.get(SETTING_TESSERACT, "") or ""))
            self.ocr_var.set(text)

        def _choose_tesseract(self):
            chosen = filedialog.askopenfilename(parent=self, title="tesseract.exe を選ぶ",
                                                filetypes=[("Tesseract", "tesseract.exe tesseract"), ("すべてのファイル", "*.*")])
            if chosen:
                self.host.settings[SETTING_TESSERACT] = os.path.normpath(chosen)
                try:
                    self.host.save_settings()
                except Exception:  # noqa: BLE001
                    pass
                self._check_ocr()
                self._update_buttons()

        def _start_ocr(self):
            if self._busy():
                return
            self._check_ocr()
            library = self.library_var.get().strip()
            if self.ocr is None or not library or not os.path.isdir(library):
                messagebox.showinfo(WINDOW_TITLE, "CMライブラリのフォルダが無いか、文字認識が使えません。", parent=self)
                return
            self._stop = False
            self._worker = threading.Thread(target=self._work_ocr, args=(os.path.abspath(library), dict(self.ocr, ffmpeg=find_tool(self.app_module, "ffmpeg"))),
                                            daemon=True)
            self._worker.start()
            self._update_buttons()

        def _work_ocr(self, library, ocr):
            self._queue.put(("status", "文字認識が未実施の CM を、読みなおしています..."))
            self._queue.put(("progress", 0.0))
            try:
                counts = redo_ocr(library, ocr, log=lambda line: self.host.log(LOG_PREFIX + line),
                                  should_stop=lambda: self._stop, progress=lambda f: self._queue.put(("progress", f)))
                if not (counts["done"] or counts["ng"] or counts["left"]):
                    text = "文字認識が未実施の CM は、ありませんでした"
                else:
                    text = (f"文字認識が終わりました。読んだ CM {counts['done']} 本" + (f" / 失敗 {counts['ng']} 本" if counts["ng"] else "")
                            + (f"(途中で中止しました。残り {counts['left']} 本)" if counts["left"] else ""))
            except CmError as e:
                text = "文字認識は、できませんでした: " + str(e)
            except Exception as e:  # noqa: BLE001
                text = f"文字認識は、できませんでした: {type(e).__name__}: {e}"
            self._queue.put(("status", text))
            self.host.log(LOG_PREFIX + text)

        # ---- 検出のチェック
        def _check(self):
            """いま一覧にある録画の「探した結果」を、前に収集したときの境目(正解)と比べて、数字で出す"""
            if self._busy():
                return
            library = self.library_var.get().strip()
            try:
                truth = load_truth(library)["files"] if library and os.path.isdir(library) else {}
            except CmError as e:
                messagebox.showerror(WINDOW_TITLE, str(e), parent=self)
                return
            results = [(os.path.basename(f["path"]), check_detection(
                truth[os.path.basename(f["path"])]["blocks"], f.get("candidates") or [], f.get("auto_blocks") or []))
                for f in self.files if f.get("detected") and (truth.get(os.path.basename(f["path"])) or {}).get("blocks")]
            if not results:
                messagebox.showinfo(WINDOW_TITLE, "比べられる録画がありません。\n\n正解は、CM を収集したときに、CMライブラリに自動で残ります。\n"
                                                  "前に収集した録画を、もう一度一覧に足して「CMを探す」をしてから、押してください。", parent=self)
                return
            text = check_report(results)
            saved = ""
            try:
                folder = os.path.join(library, CHECK_FOLDER)
                os.makedirs(folder, exist_ok=True)
                path = os.path.join(folder, f"check_{datetime.datetime.now():%Y%m%d_%H%M%S}_{PLUGIN_VERSION}.txt")
                with open(path, "w", encoding="utf-8-sig", newline="\r\n") as f:
                    f.write(text + "\n")
                saved = path
            except OSError as e:
                self.host.log(LOG_PREFIX + f"チェックの結果を保存できませんでした: {e}")
            window = tk.Toplevel(self)
            window.title("検出のチェック")
            window.geometry("860x520")
            ttk.Label(window, padding=(10, 8, 10, 0), wraplength=820, justify="left",
                      text=("結果は、ここにも保存しました: " + saved) if saved else "結果は保存できませんでした(下の文を写してください)").pack(fill=tk.X)
            box = tk.Text(window, wrap="word")
            box.insert("1.0", text)
            box.configure(state="disabled")
            box.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)
            self.host.log(LOG_PREFIX + "検出のチェック: " + " / ".join(
                f"{name}: 候補が出た境目 {r['hit']}/{r['truth']}" for name, r in results))

        def _tool(self, name):
            path = find_tool(self.app_module, name)
            if not path:
                messagebox.showerror(WINDOW_TITLE, name + " が見つかりません。\n「ツール」→「環境セットアップ...」で確かめてください。",
                                     parent=self)
            return path

        # ---- ① 探す
        def _start_find(self):
            if self._busy():
                return
            todo = [n for n, f in enumerate(self.files) if not f.get("detected")]
            if not todo:
                return
            ffmpeg, ffprobe = self._tool("ffmpeg"), None
            if ffmpeg:
                ffprobe = self._tool("ffprobe")
            if not ffmpeg or not ffprobe:
                return
            self._stop = False
            self._worker = threading.Thread(target=self._work_find, args=(todo, ffmpeg, ffprobe), daemon=True)
            self._worker.start()
            self._update_buttons()

        def _work_find(self, todo, ffmpeg, ffprobe):
            found = failed = 0
            for count, n in enumerate(todo, 1):
                if self._stop:
                    break
                path = self.files[n]["path"]
                name = os.path.basename(path)
                self._queue.put(("file", n, {"state": "探しています...", "tag": ""}))
                self._queue.put(("status", f"{count} / {len(todo)} 本目を読んでいます: {name}"))
                self._queue.put(("progress", 0.0))
                self.host.log(LOG_PREFIX + f"探します: {path}")
                try:
                    info = probe(ffprobe, path)
                    silences, cuts, corners = detect(ffmpeg, path, info["duration"],
                                            progress=lambda f: self._queue.put(("progress", f)),
                                            should_stop=lambda: self._stop,
                                            on_process=lambda proc: setattr(self, "_proc", proc))
                    candidates = boundary_candidates(silences, cuts)
                    absent = logo_absent(corners)
                    del corners
                    blocks = [new_block(b["start"], b["end"], [{"time": t} for t in b["bounds"]])
                              for b in find_blocks(candidates, absent)]
                    total = sum(len(b["keep"]) for b in blocks)
                    state = (f"CM らしい所が {len(blocks)} か所(あわせて {total} 本)見つかりました" if blocks
                             else "CM らしい所は、見つかりませんでした(「ブロックを手で足す」で、場所を決められます)")
                    state += "。右上のロゴも手がかりにしました" if absent is not None else "。右上のロゴは見分けられませんでした"
                    update = {"duration": info["duration"], "silences": silences, "cuts": cuts, "candidates": candidates,
                              "logo_absent": absent, "auto_blocks": [list(b["bounds"]) for b in blocks],
                              "blocks": blocks, "state": state, "tag": "", "detected": True}
                    found += len(blocks)
                except CmError as e:
                    if self._stop:                       # 中止は、失敗に数えない
                        update = {"state": "中止しました", "tag": ""}
                    else:
                        update = {"state": "調べられませんでした: " + str(e), "tag": "ng"}
                        failed += 1
                except Exception as e:  # noqa: BLE001
                    update = {"state": f"調べられませんでした: {type(e).__name__}: {e}", "tag": "ng"}
                    failed += 1
                finally:
                    self._proc = None
                self.host.log(LOG_PREFIX + f"{name}: {update['state']}")
                self._queue.put(("file", n, update))
            text = (f"探し終わりました。ブロック {found} か所" + (f" / 調べられなかった {failed} 本" if failed else "")
                    + ("(途中で中止しました)" if self._stop else "")
                    + ("。ブロックを選んで「ブロックを開く」で、境目を確かめてください" if found else ""))
            self._queue.put(("status", text))

        # ---- ② 直す
        def _open_editor(self):
            if self._busy():
                return
            n, b = self._selected()
            if b is None:
                return
            file = self.files[n]
            if not file.get("duration") or not os.path.isfile(file["path"]):
                messagebox.showerror(WINDOW_TITLE, "録画のファイルが見つかりません。", parent=self)
                return
            ffmpeg = self._tool("ffmpeg")
            if not ffmpeg:
                return
            block = file["blocks"][b]

            def done(bounds, keep):
                block.update({"start": bounds[0], "end": bounds[-1], "bounds": bounds, "keep": keep, "confirmed": True,
                              "done": False, "state": "", "tag": ""})
                self._editor = None
                if not self._closed:
                    self._refresh_file(n, keep_selection=f"f{n}b{b}")
                    self.status_var.set("確定しました。「確定したCMを収集する」で、CMライブラリに記録します")
                    self._update_buttons()
            def remove():
                self._editor = None
                if not self._closed and block in file["blocks"]:
                    file["blocks"].remove(block)
                    self._refresh_file(n, keep_selection=f"f{n}")
                    self.status_var.set("CM ではなかったブロックを、一覧から外しました")
                    self._update_buttons()
            self._editor = BlockEditor(self, file, block, ffmpeg, done, remove)

        def _add_block(self):
            if self._busy():
                return
            n, _b = self._selected()
            if n is None:
                return
            file = self.files[n]
            if not file.get("duration"):
                ffprobe = self._tool("ffprobe")
                if not ffprobe:
                    return
                try:
                    file["duration"] = probe(ffprobe, file["path"])["duration"]
                    file["state"] = "まだ探していません(ブロックは、手で足したものだけです)"
                except CmError as e:
                    messagebox.showerror(WINDOW_TITLE, str(e), parent=self)
                    return
            text = simpledialog.askstring(
                WINDOW_TITLE, "CM がつながっている所の、始まりと終わりを入れてください。\n"
                f"例: 12:30-14:30(この録画の長さは {time_text(file['duration'])} です)", parent=self)
            if text is None:
                return
            span = parse_range(text)
            if span is None or span[1] > file["duration"] + 0.5:
                messagebox.showerror(WINDOW_TITLE, "読めませんでした。「12:30-14:30」のように、始まりと終わりを - でつないで入れてください"
                                                   "(終わりは、録画の長さまで)。", parent=self)
                return
            start, end = span[0], min(span[1], file["duration"])
            cuts = file.get("cuts") or []
            block = new_block(snap_time(start, cuts), snap_time(end, cuts),
                              [c for c in file.get("candidates") or [] if c.get("kind") != "カット"])
            block["manual"] = True
            file["blocks"].append(block)
            file["blocks"].sort(key=lambda x: x["start"])
            b = file["blocks"].index(block)
            self._refresh_file(n, keep_selection=f"f{n}b{b}")
            self._update_buttons()

        def _remove_block(self):
            if self._busy():
                return
            n, b = self._selected()
            if b is None:
                return
            del self.files[n]["blocks"][b]
            self._refresh_file(n, keep_selection=f"f{n}")
            self._update_buttons()

        # ---- ③ 収集する
        def _start_collect(self):
            if self._busy():
                return
            todo = self._ready_blocks()
            if not todo:
                return
            library = self.library_var.get().strip()
            if not library:
                messagebox.showinfo(WINDOW_TITLE, "先に、CMライブラリ(記録する場所)のフォルダを決めてください。", parent=self)
                self._choose_library()
                library = self.library_var.get().strip()
                if not library:
                    return
            library = os.path.abspath(library)
            try:
                os.makedirs(library, exist_ok=True)
                load_index(library)
            except (OSError, CmError) as e:
                messagebox.showerror(WINDOW_TITLE, f"CMライブラリを使えません。\n{e}", parent=self)
                return
            ffmpeg = self._tool("ffmpeg")
            if not ffmpeg:
                return
            self._save_options()
            self._check_ocr()
            self._stop = False
            self._worker = threading.Thread(target=self._work_collect, daemon=True,
                                            args=(todo, ffmpeg, library, bool(self.clip_var.get()),
                                                  dict(self.ocr, ffmpeg=ffmpeg) if self.ocr else None))
            self._worker.start()
            self._update_buttons()

        def _work_collect(self, todo, ffmpeg, library, save_clip, ocr):
            def log(line):
                self.host.log(LOG_PREFIX + line)
            jobs = [(n, b, seg) for n, b in todo for seg in BlockModel(
                self.files[n]["blocks"][b]["bounds"], [], self.files[n]["duration"],
                self.files[n]["blocks"][b]["keep"]).segments() if seg["keep"]]
            total = {"new": 0, "duplicate": 0, "ng": 0}
            done_jobs = 0
            for n, b in todo:
                if self._stop:
                    break
                file = self.files[n]
                name = os.path.basename(file["path"])
                meta = program_meta(self.host.app, self.app_module, file["path"])
                counts = {"new": 0, "duplicate": 0, "ng": 0}
                self._queue.put(("block", n, b, {"state": "収集しています...", "tag": ""}))
                for _n, _b, seg in [j for j in jobs if j[0] == n and j[1] == b]:
                    if self._stop:
                        break
                    self._queue.put(("status", f"{done_jobs + 1} / {len(jobs)} 本目を収集しています: {name} "
                                               f"{time_text(seg['start'])}〜({seg['end'] - seg['start']:.1f} 秒)"))
                    try:
                        result = collect_cm(ffmpeg, file["path"], seg["start"], seg["end"], library, meta,
                                            save_clip=save_clip, log=log, should_stop=lambda: self._stop, ocr=ocr)
                        counts[result["status"]] += 1
                    except CmError as e:
                        if self._stop:
                            break
                        counts["ng"] += 1
                        log(f"収集できませんでした({name} {time_text(seg['start'])}〜): {e}")
                    except Exception as e:  # noqa: BLE001
                        counts["ng"] += 1
                        log(f"収集できませんでした({name} {time_text(seg['start'])}〜): {type(e).__name__}: {e}")
                    done_jobs += 1
                    self._queue.put(("progress", done_jobs / max(1, len(jobs))))
                for key in total:
                    total[key] += counts[key]
                text = f"新しい CM {counts['new']} 本 / 重複 {counts['duplicate']} 本" + (f" / 失敗 {counts['ng']} 本" if counts["ng"] else "")
                if self._stop:
                    update = {"state": "中止しました(ここまで: " + text + ")。もう一度収集すると、続きから記録します", "tag": ""}
                elif counts["ng"]:
                    update = {"state": "収集しました: " + text + "(失敗の理由は、本体のログにあります)", "tag": "ng"}
                else:
                    update = {"state": "収集しました: " + text, "tag": "ok", "done": True}
                    try:                                 # 確定した境目を、検出のチェック用の「正解」として残す
                        block = file["blocks"][b]
                        save_truth(library, file["path"], file["duration"], block["bounds"], block["keep"])
                    except Exception as e:  # noqa: BLE001
                        log(f"正解の記録は、残せませんでした: {type(e).__name__}: {e}")
                self._queue.put(("block", n, b, update))
            text = (f"収集が終わりました。新しい CM {total['new']} 本 / 重複(回数だけ更新){total['duplicate']} 本"
                    + (f" / 失敗 {total['ng']} 本" if total["ng"] else "") + ("(途中で中止しました)" if self._stop else ""))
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
                    if kind == "status":
                        self.status_var.set(rest[0])
                    elif kind == "progress":
                        self.progress.configure(value=rest[0] * 100.0)
                    elif kind == "file":
                        n, update = rest
                        if n >= len(self.files):
                            continue                     # 一覧を空にしたあとに届いた、古い知らせ
                        if "blocks" in update:           # 手で足した・確定したブロックは残し、重ならない候補だけを足す
                            mine = [x for x in self.files[n]["blocks"] if x.get("manual") or x.get("confirmed")]
                            update["blocks"] = sorted(mine + [x for x in update["blocks"] if not any(
                                x["start"] < y["end"] and y["start"] < x["end"] for y in mine)], key=lambda x: x["start"])
                        self.files[n].update(update)
                        self._refresh_file(n)
                    elif kind == "block":
                        n, b, update = rest
                        if n >= len(self.files) or b >= len(self.files[n]["blocks"]):
                            continue
                        self.files[n]["blocks"][b].update(update)
                        self._refresh_file(n, keep_selection=(self.tree.selection() or (None,))[0])
            except queue.Empty:
                pass

        def _close(self):
            if self._busy():
                if not messagebox.askyesno("確認", "処理の途中です。中止して閉じますか?\n(作りかけの記録は、残しません)", parent=self):
                    return
                self._request_stop()
                self._worker.join(timeout=10)
            elif self._ready_blocks() and not messagebox.askyesno(
                    "確認", "確定したのに、まだ収集していないブロックがあります。\n収集せずに閉じますか?", parent=self):
                return
            editor = self._editor
            if editor is not None:
                try:
                    editor._close()
                except Exception:  # noqa: BLE001
                    pass
            self._closed = True
            self.destroy()

    return CollectorWindow


def register(host):
    """起動時に、本体から1回呼ばれる"""
    import tkinter as tk
    from tkinter import ttk, messagebox, filedialog, simpledialog

    app_module = sys.modules.get(type(host.app).__module__)
    if app_module is None:                       # 見つからないときは、本体の関数の置き場所から直接たどる
        import types
        app_module = types.SimpleNamespace(**getattr(type(host.app).__init__, "__globals__", {}))
    window_class = _make_window_classes(tk, ttk, messagebox, filedialog, simpledialog)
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
