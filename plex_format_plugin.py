# -*- coding: utf-8 -*-
"""
m2ts-encoder のプラグイン: PLEX で見やすいように、変換済みの動画(mp4 / mkv / ts)を整える

やること(映像・音声は、エンコードしなおしません。中身はそのままコピーします):
  ・対の csv(番組情報)から、メタデータを埋めこむ(mp4 / mkv)
      title=タイトル / show=作品名 / season_number・episode_id・episode_sort=シーズンと話数 / date=放送日 / description=説明
  ・音声の言語を付ける(mp4 / mkv)
      主音声・副音声・主/副 の3本(モノラル二か国語) → jpn / eng / und
      2本(二か国語) → jpn / eng     解説放送 → jpn     1本 → jpn
  ・あらすじのファイル(.summary)を作る
      PLEX が中身を読めない mkv / ts では、動画と同じ名前の .summary を横に置く(各話のあらすじ)。
      mp4 は中に埋めこむので、ふつうは作らない(「mp4 にも作る」にチェックを入れると、mp4 にも作る)。
      同じ作品の説明がどれも同じ文のときは、作品のフォルダに「作品名.summary」も置く(作品のあらすじ)。
      (PLEX の「Extended Personal Media Shows Agent」が読むファイルです)
  ・ファイル名とフォルダを整える
      名前: 番組名だけ / 作品名 - S01E01 / S01E01 - タイトル / S01E01 - 放送日 - タイトル / 変えない
      フォルダ: 保存先の下に「作品名/Season 01」「作品名/S01」「作品名」のどれか
    保存先が空のときは、元の場所で整える(中身を書きかえた mp4 / mkv は、元のファイルを「名前.old」として残す)。
  ・ts は、中身を書きかえません(名前とフォルダ、.summary だけ)。保存先があるときはコピー、無いときは名前だけ変えます。

タイトルと説明は、csv の書き方に合わせて決めます。
  「番組内容」の欄が「#1「サブタイトル」」の形 → タイトル=その欄 / 説明=「内容の詳細」の欄
  それ以外                                       → タイトル=番組名 / 説明=「番組内容」(+「内容の詳細」)

作品名・シーズン・話数・タイトル・音声の言語は、一覧の行をダブルクリックすると直せます。

使い方: 「ツール」→「プラグインフォルダを開く」で開くフォルダにこのファイルを置き、アプリを起動しなおします。
        「ツール」→「プラグイン」→「PLEX用に整形する...」から、整えたい動画を選びます(同じ名前の csv を一緒に置いておきます)。
        ドラッグ&ドロップで足すには、本体のツールの画面と同じく、tkinterdnd2 が必要です(pip install tkinterdnd2)。

本体の内部の関数を借りています: find_ffmpeg / find_ffprobe(ffmpeg の場所を探す)、suggest_series_name / series_key / _is_genre_word(作品名の決め方)、
sanitize_title_for_filename / series_folder_name(名前に使えない文字の置きかえ)。
本体の更新のあとで動かなくなったら、まずここを疑ってください(借りられないときは、自前の探し方に切りかえます)。
"""
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import unicodedata

PLUGIN_API_VERSION = 1
PLUGIN_VERSION = "2026.12.02.2"

MENU_LABEL = "PLEX用に整形する..."
TEMP_SUFFIX = ".plexfmt"                       # 作りかけのファイルに付ける印(名前.plexfmt.mp4)
TARGET_EXTENSIONS = (".mp4", ".mkv", ".ts")
REMUX_EXTENSIONS = (".mp4", ".mkv")            # 中身(メタデータ・言語)を書きかえる種類。ts は書きかえない
NAME_MODES = (("title", "タイトルだけ"), ("plex", "作品名 - S01E01"), ("se_title", "S01E01 - タイトル"),
              ("se_date_title", "S01E01 - 放送日 - タイトル"), ("keep", "変えない"))
FOLDER_MODES = (("season", "作品名\\Season 01"), ("short", "作品名\\S01"), ("flat", "作品名"))
SUMMARY_EXT = ".summary"
SETTING_DEST, SETTING_NAME_MODE = "plex_format_dest", "plex_format_name_mode"
SETTING_FOLDER_MODE, SETTING_PER_SEASON = "plex_format_folder_mode", "plex_format_per_season"
SETTING_EP_SUMMARY, SETTING_SHOW_SUMMARY = "plex_format_episode_summary", "plex_format_show_summary"
SETTING_MP4_SUMMARY = "plex_format_mp4_summary"
SETTING_BREAK_HEADINGS = "plex_format_break_headings"
_CONTENT_IS_TITLE = re.compile(r"\s*(?:[#＃♯]\s*[0-9０-９]+|第\s*[0-9０-９]+\s*[話回])")
CONTENT_TITLE_MAX = 120                         # 「番組内容」の欄をタイトルとみなすのは、この文字数まで(長い文は、説明)
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
_FORBIDDEN = {"\\": "＼", "/": "／", ":": "：", "*": "＊", "?": "？", '"': "”", "<": "＜", ">": "＞", "|": "｜"}
_DATE_TAIL = re.compile(r"[,，_\-\s]*(\d{8})(?:\([^()]*\))*$")


class FormatError(Exception):
    """整えられなかったときの理由(そのまま画面に出す文)"""


# ----------------------------------------------------------------------
# 番組情報を読む・決める(画面を使わない部分)
# ----------------------------------------------------------------------
def read_csv_info(csv_path):
    """
    対の csv(1行目: ファイル名 / 番組名 / 放送日 / 開始時刻 / 放送局 / 番組内容 / 内容の詳細)を読む。
    読めなければ None。2行目から先(ノイズ検査の記録など)は見ない。
    """
    try:
        with open(csv_path, "rb") as f:
            raw = f.read()
    except OSError:
        return None
    text = None
    for encoding in (("utf-16",) if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else ()) + ("utf-8-sig", "cp932"):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    if not text or not text.strip():
        return None
    line = text.splitlines()[0]
    cells = [c.strip() for c in (line.split("\t") if "\t" in line else line.split(","))]
    if len(cells) < 2 or not cells[1]:
        return None
    cells += [""] * (7 - len(cells))
    if iso_date(cells[2]):                     # ふつうの並び(タブ区切り)
        detail = re.sub(r"^\s*番組情報\s*", "", cells[6])   # 「内容の詳細」は、先頭に見出しの「番組情報」が付く
        return {"program": cells[1], "date": cells[2], "channel": cells[4], "content": cells[5], "detail": detail.strip()}
    # 並びが違う csv(ファイル名,番組名,放送局,日付 など)は、日付の形をした欄を探す。番組内容は分からない
    date = next((c for c in cells[2:] if iso_date(c)), "")
    return {"program": cells[1], "date": date, "channel": "", "content": "", "detail": ""}


def title_and_description(csv_info):
    """
    タイトルと説明を、csv の書き方に合わせて決める。
      「番組内容」の欄が、話数で始まる短い1行(#1「サブタイトル」)か、「サブタイトル」だけ → それがタイトル。説明は「内容の詳細」
      それ以外 → タイトルは番組名。説明は「番組内容」(+「内容の詳細」)
    """
    content, detail = csv_info["content"].strip(), csv_info["detail"].strip()
    # 話数で始まる短い1行(#1「…」/ 第1話 …)か、全体が「…」で囲まれた短い1行のときだけ、サブタイトルとみなす。
    # 「〜」で始まるだけの、ふつうの説明文を、タイトルにしてしまわないように
    one_line = bool(content) and "\n" not in content and len(content) <= CONTENT_TITLE_MAX
    bracketed = content.startswith("「") and content.endswith("」") and content.count("「") == 1
    if one_line and (_CONTENT_IS_TITLE.match(content) or bracketed):
        return content, detail
    return csv_info["program"], (content + (("\n" + detail) if detail and detail != content else "")).strip()


def arrange_description(text, break_headings):
    """
    説明(あらすじ)の見た目を整える。break_headings が True なら、見出し(【解説】【監督】【出演】…)の前で改行する。
    放送の番組情報は、もとは見出しごとに改行されているが、csv にするときに1行につながってしまう。
    """
    text = (text or "").strip()
    if not break_headings:
        return text
    text = re.sub(r"[ \t\u3000]*(?<!\n)【(?!声】)", "\n【", text)     # 【声】は、役の名前のすぐ後ろに付くので、切らない
    return re.sub(r"\n{2,}", "\n", text).strip()


def iso_date(text):
    """「2026/10/05」「2026/10/5」「20261005」を「2026-10-05」にする。読めなければ空"""
    m = re.fullmatch(r"\s*(\d{4})[/\-.](\d{1,2})[/\-.](\d{1,2})\s*", text or "") or re.fullmatch(r"\s*(\d{4})(\d{2})(\d{2})\s*", text or "")
    if not m:
        return ""
    year, month, day = (int(x) for x in m.groups())
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return ""
    return f"{year:04d}-{month:02d}-{day:02d}"


def episode_number(title):
    """番組名から話数を読む(＃1 / #12 / 第3話 / 3話。「#1-8」のように続きものなら、最初の話)。読めなければ None"""
    text = unicodedata.normalize("NFKC", title or "")
    for pattern in (r"#\s*(\d{1,4})", r"第\s*(\d{1,4})\s*[話回夜]", r"(?<!\d)(\d{1,4})\s*話"):
        m = re.search(pattern, text)
        if m:
            return int(m.group(1))
    return None


def show_name(program, folder, app_module):
    """
    作品名を決める。作品ごとに仕分けたフォルダの中にあるときは、そのフォルダの名前。
    それ以外は、本体の「作品ごとに仕分け」と同じ決め方(番組名から、話数やサブタイトルを除いたもの)。
    """
    suggest = getattr(app_module, "suggest_series_name", None)
    key = getattr(app_module, "series_key", None)
    parent = os.path.basename(os.path.normpath(folder)) if folder else ""
    genre = getattr(app_module, "_is_genre_word", None)
    try:
        if callable(genre) and genre(parent):          # 「アニメ」「映画」のような分類のフォルダは、作品名にしない
            parent = ""
    except Exception:  # noqa: BLE001
        pass
    if callable(key) and parent:
        try:
            if key(parent) and key(program).startswith(key(parent)) and len(key(parent)) >= 2:
                return parent
        except Exception:  # noqa: BLE001
            pass
    if callable(suggest):
        try:
            name = suggest(program)
            if name:
                return name
        except Exception:  # noqa: BLE001
            pass
    text = re.split(r"[\s　]+|[#＃♯]|第\s*\d+", program.strip(), maxsplit=1)[0]
    return text or program.strip()


def audio_languages(audio_streams):
    """
    音声の言語を決める。
      主音声・副音声・主/副 の3本(モノラル2本+ステレオ1本) → jpn / eng / und
      解説放送の名前が付いた音声 → jpn
      2本 → jpn / eng     1本 → jpn     それより多いとき → 1本目だけ jpn、あとは今のまま
    """
    channels = [s.get("channels") for s in audio_streams]
    titles = [str((s.get("tags") or {}).get("title") or (s.get("tags") or {}).get("handler_name") or "") for s in audio_streams]
    current = [str((s.get("tags") or {}).get("language") or "und") for s in audio_streams]
    if channels == [1, 1, 2]:
        return ["jpn", "eng", "und"]
    result = []
    for index in range(len(audio_streams)):
        if "解説" in titles[index]:
            result.append("jpn")
        elif index == 0:
            result.append("jpn")
        elif index == 1 and len(audio_streams) == 2:
            result.append("eng")
        else:
            result.append(current[index] if re.fullmatch(r"[a-z]{3}", current[index]) else "und")
    return result


def safe_name(text, app_module=None, folder=False):
    """ファイル名・フォルダ名に使えない文字を、全角に置きかえる(本体と同じ置きかえ)"""
    helper = getattr(app_module, "series_folder_name" if folder else "sanitize_title_for_filename", None)
    if callable(helper):
        try:
            result = helper(text)
            if result:
                return result
        except Exception:  # noqa: BLE001
            pass
    cleaned = "".join(_FORBIDDEN.get(c, c) for c in text if ord(c) >= 32)
    return cleaned.strip().rstrip(". ") or "名前なし"


def find_tool(app_module, name):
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
    cmd = [ffprobe, "-v", "error", "-show_entries",
           "stream=index,codec_type,codec_name,codec_tag_string,channels:stream_tags=title,language,handler_name"
           ":format=duration:format_tags", "-of", "json", path]
    try:
        done = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=120, creationflags=_NO_WINDOW)
        data = json.loads(done.stdout.decode("utf-8", errors="replace"))
    except Exception as e:  # noqa: BLE001
        raise FormatError(f"ファイルの中身を調べられませんでした({type(e).__name__}: {e})")
    streams = data.get("streams") or []
    if not streams:
        raise FormatError("ファイルの中身を調べられませんでした(動画ファイルではないか、壊れています)")
    fmt = data.get("format") or {}
    try:
        duration = float(fmt.get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0.0
    return {"streams": streams, "duration": duration, "tags": fmt.get("tags") or {}}


def make_plan(path, ffprobe, app_module=None):
    """1本ぶんの「どう整えるか」を決める(作品名・話数・言語は、あとで画面から直せる)"""
    info = probe(ffprobe, path)
    if not [s for s in info["streams"] if s.get("codec_type") == "video"]:
        raise FormatError("映像がありません")
    base = os.path.splitext(path)[0]
    csv_info = read_csv_info(base + ".csv")
    name = os.path.basename(base)
    tail = _DATE_TAIL.search(name)
    if csv_info:
        program, date, source = csv_info["program"], iso_date(csv_info["date"]), "csv"
        title, description = title_and_description(csv_info)
    else:
        program, description, source = _DATE_TAIL.sub("", name), "", "ファイル名"
        title = program
        date = ""
    if not date and tail:
        date = iso_date(tail.group(1))
    episode = episode_number(program)
    if episode is None and title != program:
        episode = episode_number(title)
    audio = [s for s in info["streams"] if s.get("codec_type") == "audio"]
    return {
        "path": path, "info": info, "source": source,
        "title": title, "show": show_name(program, os.path.dirname(path), app_module),
        "season": 1, "episode": episode, "date": date, "description": description,
        "description_raw": description,            # csv から読んだままの説明(「見出しの前で改行」は、整形のときに当てる)
        "manual": False,                           # 画面で話数を直したら True(シーズンの区切りを当てなおさない)
        "languages": audio_languages(audio),
    }


def season_episode(plan, per_season=0):
    """
    実際に使うシーズンと話数。per_season(何話ごとにシーズンを区切るか)が決めてあれば、通しの話数を区切りなおす
    (26話ごとなら、#27 → シーズン2の第1話)。画面で直した行と、話数の無い行は、そのまま。
    """
    season, episode = int(plan["season"]), plan["episode"]
    if per_season and per_season > 0 and episode is not None and episode >= 1 and not plan.get("manual"):
        return (episode - 1) // per_season + 1, (episode - 1) % per_season + 1
    return season, episode


def output_name(plan, mode, app_module=None, per_season=0):
    """できあがりのファイル名(拡張子つき)"""
    ext = os.path.splitext(plan["path"])[1].lower()
    if mode == "keep":
        return os.path.basename(plan["path"])
    season, episode = season_episode(plan, per_season)
    code = f"S{season:02d}E{episode:02d}" if episode is not None else ""
    show, title = safe_name(plan["show"], app_module), safe_name(plan["title"], app_module)
    if mode == "plex":
        parts = [show, code or plan["date"]]       # 話数が無い番組は、PLEX の「日付の形」(作品名 - 2026-10-05)
        if not parts[1]:
            return title + ext
    elif mode == "se_title":
        parts = [code or plan["date"], title]
    elif mode == "se_date_title":
        parts = [code, plan["date"], title]
    else:
        parts = [title]
    return " - ".join(p for p in parts if p) + ext


def show_folder(plan, dest_root, app_module=None):
    """作品のフォルダ(保存先があるとき)。無いときは None"""
    if not dest_root:
        return None
    return os.path.join(dest_root, safe_name(plan["show"], app_module, folder=True))


def output_path(plan, dest_root, mode, app_module=None, folder_mode="season", per_season=0):
    """できあがりの置き場所。保存先が空なら元のフォルダ。あれば 保存先\\作品名(\\Season 01 / \\S01)"""
    name = output_name(plan, mode, app_module, per_season)
    base = show_folder(plan, dest_root, app_module)
    if base is None:
        return os.path.join(os.path.dirname(plan["path"]), name)
    season = season_episode(plan, per_season)[0]
    if folder_mode == "season":
        base = os.path.join(base, f"Season {season:02d}")
    elif folder_mode == "short":
        base = os.path.join(base, f"S{season:02d}")
    return os.path.join(base, name)


def existing_show_folder(target, plan, app_module=None):
    """
    元の場所で整えたときの、作品のフォルダ。動画が「作品名」か「作品名\\S01(Season 01)」の中にあるときだけ返す。
    いろいろな作品が混ざったフォルダには、作品のあらすじを置かない。
    """
    folder = os.path.dirname(target)
    if re.fullmatch(r"(?:S|Season ?)\d+", os.path.basename(folder), flags=re.IGNORECASE):
        folder = os.path.dirname(folder)
    return folder if os.path.basename(folder) == safe_name(plan["show"], app_module, folder=True) else None


def write_summary(path, text, log=lambda s: None):
    """あらすじのファイルを書く(すでにあるものは、書きかえない)。書いたら True"""
    if not text.strip() or os.path.exists(path):
        return False
    try:
        with open(path, "w", encoding="utf-8", newline="") as f:   # 手で作っていたものと同じ形(UTF-8。BOM なし)
            f.write(text.strip())
    except OSError as e:
        log(f"あらすじのファイルを書けませんでした: {path}({e})")
        return False
    log(f"あらすじを書きました: {path}")
    return True


def shared_show_summaries(plans):
    """作品ごとに、説明がどれも同じ文(2本以上)なら、その文を「作品のあらすじ」とみなす。{作品名: 文}"""
    by_show = {}
    for plan in plans:
        by_show.setdefault(plan["show"], []).append(plan["description"].strip())
    return {show: texts[0] for show, texts in by_show.items() if len(texts) >= 2 and texts[0] and len(set(texts)) == 1}


def build_command(ffmpeg, plan, dst, per_season=0):
    info = plan["info"]
    season, episode = season_episode(plan, per_season)
    is_mp4 = dst.lower().endswith(".mp4")
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-y", "-loglevel", "error", "-nostats", "-progress", "pipe:1",
           "-i", plan["path"], "-map", "0:v", "-map", "0:a?", "-map", "0:s?"]
    if not is_mp4:
        cmd += ["-map", "0:t?"]                  # mkv の添付(フォントなど)も、そのまま写す
    cmd += ["-map_metadata", "0", "-map_chapters", "0", "-c", "copy"]
    tags = [("title", plan["title"]), ("show", plan["show"]), ("season_number", str(season)),
            ("date", plan["date"]), ("description", plan["description"])]
    if episode is not None:
        tags += [("episode_id", str(episode)), ("episode_sort", str(episode))]
    if is_mp4 and plan["description"]:
        tags.append(("synopsis", plan["description"]))     # 長い説明の欄。PLEX は、こちらを先に見る
    for key, value in tags:
        if value:
            cmd += ["-metadata", f"{key}={value}"]
    for index, language in enumerate(plan["languages"]):
        cmd += [f"-metadata:s:a:{index}", f"language={language}"]
    if is_mp4:
        if any(s.get("codec_type") == "video" and s.get("codec_tag_string") == "hvc1" for s in info["streams"]):
            cmd += ["-tag:v", "hvc1"]
        cmd += ["-movflags", "+faststart"]
    return cmd + [dst]


def verify(ffprobe, dst, plan):
    info = probe(ffprobe, dst)
    for kind, label in (("video", "映像"), ("audio", "音声"), ("subtitle", "字幕")):
        before = len([s for s in plan["info"]["streams"] if s.get("codec_type") == kind])
        after = len([s for s in info["streams"] if s.get("codec_type") == kind])
        if before != after:
            raise FormatError(f"できたファイルの{label}の本数が、元と違います(元 {before} / できたもの {after})")
    duration = plan["info"]["duration"]
    if duration > 0 and abs(info["duration"] - duration) > max(2.0, duration * 0.01):
        raise FormatError(f"できたファイルの長さが、元と違います(元 {duration:.0f}秒 / できたもの {info['duration']:.0f}秒)")
    title = str(info["tags"].get("title") or info["tags"].get("TITLE") or "")
    if plan["title"] and title != plan["title"]:
        raise FormatError("できたファイルに、番組名が入っていません")


def backup_path_for(path):
    candidate = path + ".old"
    number = 1
    while os.path.exists(candidate):
        candidate = f"{path}.old{number}"
        number += 1
    return candidate


def format_file(plan, ffmpeg, ffprobe, dest_root="", mode="title", app_module=None, log=lambda s: None,
                progress=lambda fraction: None, should_stop=lambda: False, on_process=lambda proc: None,
                folder_mode="season", per_season=0, episode_summary=True, summary_for_mp4=False):
    """
    1本を整える。戻り値: (できたファイル, 残した元のファイル or None)。整えられなければ FormatError。
    ・mp4 / mkv は、メタデータと言語を書いた新しいファイルを作る。
        保存先があるとき: 元のファイルにさわらない。
        保存先が無いとき: できたものを確かめてから、元を「名前.old」にして入れかえる。
    ・ts は、中身を書きかえない。保存先があるときはコピー、無いときは名前だけ変える。
    ・mkv / ts には、動画と同じ名前の .summary(各話のあらすじ)を横に置く(episode_summary が True のとき)。
      mp4 は中に埋めこむので、ふつうは作らない。summary_for_mp4 が True なら、mp4 にも作る。
    すでにある別のファイルは、上書きしない。
    """
    src = plan["path"]
    if not os.path.isfile(src):
        raise FormatError("ファイルが見つかりません")
    remux = src.lower().endswith(REMUX_EXTENSIONS)
    target = output_path(plan, dest_root, mode, app_module, folder_mode, per_season)
    in_place = not dest_root
    same_file = os.path.normcase(os.path.abspath(target)) == os.path.normcase(os.path.abspath(src))
    if os.path.exists(target) and not (in_place and same_file):
        raise FormatError(f"同じ名前のファイルが、すでにあります: {target}")
    folder = os.path.dirname(target)
    try:
        os.makedirs(folder, exist_ok=True)
        if remux or not in_place:
            free = shutil.disk_usage(folder).free
            need = os.path.getsize(src) + 64 * 1024 * 1024
            if free < need:
                raise FormatError(f"空き容量が足りません(必要 約{need // (1024 * 1024)} MB / 空き {free // (1024 * 1024)} MB): {folder}")
    except OSError as e:
        raise FormatError(f"保存先のフォルダを使えません: {e}")
    base, ext = os.path.splitext(target)
    tmp = base + TEMP_SUFFIX + ext
    backup = None
    try:
        if remux:
            _remux(plan, ffmpeg, ffprobe, tmp, per_season, log, progress, should_stop, on_process)
            if in_place:
                backup = backup_path_for(src)
                os.rename(src, backup)             # 元のファイルを「名前.old」に
                try:
                    os.rename(tmp, target)
                except OSError:
                    os.rename(backup, src)         # 入れかえられなければ、元に戻す
                    raise
            else:
                if os.path.exists(target):
                    raise FormatError(f"同じ名前のファイルが、すでにあります: {target}")
                os.rename(tmp, target)
        elif in_place:
            if not same_file:
                log(f"名前を変えます: {os.path.basename(src)} → {os.path.basename(target)}")
                os.rename(src, target)             # ts は中身を変えないので、名前だけ
        else:
            log(f"コピーします: {src} → {target}")
            _copy_file(src, tmp, progress, should_stop)
            if os.path.getsize(tmp) != os.path.getsize(src):
                raise FormatError("コピーしたファイルの大きさが、元と違います")
            os.rename(tmp, target)
    except FormatError:
        raise
    except OSError as e:
        raise FormatError(f"ファイルを扱えませんでした: {e}")
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)                     # 作りかけは残さない
        except OSError:
            pass
    if episode_summary and (summary_for_mp4 or not target.lower().endswith(".mp4")):
        write_summary(base + SUMMARY_EXT, plan["description"], log)
    return target, backup


def _copy_file(src, dst, progress, should_stop):
    total = max(os.path.getsize(src), 1)
    done = 0
    with open(src, "rb") as fin, open(dst, "wb") as fout:
        while True:
            if should_stop():
                raise FormatError("中止しました")
            chunk = fin.read(8 * 1024 * 1024)
            if not chunk:
                break
            fout.write(chunk)
            done += len(chunk)
            progress(min(1.0, done / total))
    shutil.copystat(src, dst)


def _remux(plan, ffmpeg, ffprobe, tmp, per_season, log, progress, should_stop, on_process):
    """メタデータと言語を書いた新しいファイルを tmp に作り、確かめる(映像・音声・字幕はコピー)"""
    cmd = build_command(ffmpeg, plan, tmp, per_season)
    log("実行: " + subprocess.list2cmdline(cmd))
    errors = []
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            creationflags=_NO_WINDOW)
    on_process(proc)
    reader = threading.Thread(target=lambda: errors.extend(
        line.decode("utf-8", errors="replace").rstrip() for line in proc.stderr), daemon=True)
    reader.start()
    duration = plan["info"]["duration"]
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
        raise FormatError("中止しました")
    if proc.returncode != 0:
        raise FormatError("ffmpeg が失敗しました: " + (" / ".join(errors[-3:]) or f"終了コード {proc.returncode}"))
    verify(ffprobe, tmp, plan)


def expand_dropped_paths(paths):
    """選んだ・ドロップしたものから、整える候補(mp4 / mkv / ts)の一覧を作る。フォルダは直下だけ。戻り値: (ファイル, 足さなかった個数)"""
    files, ignored = [], 0

    def wanted(path):
        name = os.path.basename(path).lower()
        return name.endswith(TARGET_EXTENSIONS) and TEMP_SUFFIX + "." not in name and ".monofix." not in name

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


def parse_languages(text, count):
    """「jpn, eng, und」のような入力を、音声の本数ぶんの一覧にする。形がおかしければ None"""
    parts = [p.strip().lower() for p in re.split(r"[,\s/、]+", text or "") if p.strip()]
    if len(parts) != count or any(not re.fullmatch(r"[a-z]{3}", p) for p in parts):
        return None
    return parts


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
    class EditDialog(tk.Toplevel):
        """1行ぶんの 作品名・シーズン・話数・番組名・音声の言語 を直す"""

        def __init__(self, parent, plan):
            super().__init__(parent)
            self.title("整えかたを直す")
            self.transient(parent)
            self.resizable(True, False)
            self.plan = plan
            self.result = None
            body = ttk.Frame(self, padding=12)
            body.pack(fill=tk.BOTH, expand=True)
            body.columnconfigure(1, weight=1)
            episode = "" if plan["episode"] is None else str(plan["episode"])
            self.vars = {}
            rows = (("show", "作品名", plan["show"]), ("season", "シーズン", str(plan["season"])),
                    ("episode", "話数(無ければ空)", episode), ("title", "番組名(タイトル)", plan["title"]),
                    ("date", "放送日(2026-10-05 の形)", plan["date"]),
                    ("languages", f"音声の言語({len(plan['languages'])}本。例: jpn, eng, und)", ", ".join(plan["languages"])))
            for row, (key, label, value) in enumerate(rows):
                ttk.Label(body, text=label).grid(row=row, column=0, sticky="w", padx=(0, 8), pady=3)
                var = tk.StringVar(value=value)
                self.vars[key] = var
                ttk.Entry(body, textvariable=var, width=60).grid(row=row, column=1, sticky="ew", pady=3)
            buttons = ttk.Frame(body)
            buttons.grid(row=len(rows), column=0, columnspan=2, sticky="e", pady=(10, 0))
            ttk.Button(buttons, text="OK", command=self._ok).pack(side=tk.LEFT)
            ttk.Button(buttons, text="キャンセル", command=self.destroy).pack(side=tk.LEFT, padx=(6, 0))
            self.bind("<Return>", lambda e: self._ok())
            self.bind("<Escape>", lambda e: self.destroy())
            self.grab_set()

        def _ok(self):
            values = {k: v.get().strip() for k, v in self.vars.items()}
            problems = []
            if not values["show"]:
                problems.append("作品名を入れてください。")
            if not values["title"]:
                problems.append("番組名を入れてください。")
            if not values["season"].isdigit():
                problems.append("シーズンは、数字で入れてください。")
            if values["episode"] and not values["episode"].isdigit():
                problems.append("話数は、数字で入れてください(無ければ空にします)。")
            if values["date"] and not iso_date(values["date"]):
                problems.append("放送日は、2026-10-05 の形で入れてください(無ければ空にします)。")
            languages = parse_languages(values["languages"], len(self.plan["languages"]))
            if self.plan["languages"] and languages is None:
                problems.append(f"音声の言語は、3文字の記号を {len(self.plan['languages'])} 個、カンマで区切って入れてください(jpn / eng / und など)。")
            if problems:
                messagebox.showerror("整えかたを直す", "\n".join(problems), parent=self)
                return
            self.result = {"show": values["show"], "title": values["title"], "season": int(values["season"]),
                           "episode": int(values["episode"]) if values["episode"] else None,
                           "date": iso_date(values["date"]) if values["date"] else "",
                           "languages": languages or []}
            self.destroy()

    class PlexFormatWindow(tk.Toplevel):
        def __init__(self, host, app_module):
            super().__init__(host.app)
            self.host = host
            self.app_module = app_module
            self.title("PLEX用に整形する")
            self.geometry("1220x730")
            self.minsize(980, 520)
            self._queue = queue.Queue()
            self._worker = None                    # 本体は、閉じるときにこの2つ(_worker / _request_stop)を見る
            self._stop = False
            self._proc = None
            self._closed = False
            self.plans = []                        # 一覧の行と同じ並び。調べられなかった行は None
            self.paths = []
            self.done = set()
            mode = str(host.settings.get(SETTING_NAME_MODE, "title"))
            self.dest_var = tk.StringVar(value=str(host.settings.get(SETTING_DEST, "") or ""))
            self.mode_var = tk.StringVar(value=mode if mode in dict(NAME_MODES) else "title")
            folder_mode = str(host.settings.get(SETTING_FOLDER_MODE, "season"))
            self.folder_var = tk.StringVar(value=folder_mode if folder_mode in dict(FOLDER_MODES) else "season")
            self.per_season_var = tk.StringVar(value=str(host.settings.get(SETTING_PER_SEASON, "") or ""))
            self.ep_summary_var = tk.BooleanVar(value=bool(host.settings.get(SETTING_EP_SUMMARY, True)))
            self.show_summary_var = tk.BooleanVar(value=bool(host.settings.get(SETTING_SHOW_SUMMARY, True)))
            self.mp4_summary_var = tk.BooleanVar(value=bool(host.settings.get(SETTING_MP4_SUMMARY, False)))
            self.break_var = tk.BooleanVar(value=bool(host.settings.get(SETTING_BREAK_HEADINGS, False)))
            self.status_var = tk.StringVar(value="整えたい mp4 / mkv / ts を「ファイルを選ぶ」から選んでください(同じ名前の csv から番組情報を読みます)。")
            self.hint_var = tk.StringVar(value="")

            ttk.Label(
                self, padding=(10, 10, 10, 4), wraplength=1080, justify="left",
                text="対の csv から、番組名・作品名・話数・放送日・番組内容を動画に埋めこみ、音声の言語を付けます。"
                     "映像と音声は、エンコードしなおしません。行をダブルクリックすると、作品名・話数・言語を直せます。",
            ).pack(fill=tk.X)

            opts = ttk.Frame(self, padding=(10, 2))
            opts.pack(fill=tk.X)
            ttk.Label(opts, text="保存先:").pack(side=tk.LEFT)
            ttk.Entry(opts, textvariable=self.dest_var).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(4, 4))
            ttk.Button(opts, text="選ぶ...", command=self._pick_dest).pack(side=tk.LEFT)
            ttk.Button(opts, text="空にする", command=lambda: self.dest_var.set("")).pack(side=tk.LEFT, padx=(4, 0))
            self.dest_hint = tk.StringVar(value="")
            ttk.Label(self, textvariable=self.dest_hint, padding=(10, 0), foreground="#666666",
                      wraplength=1080, justify="left").pack(fill=tk.X)
            names = ttk.Frame(self, padding=(10, 2))
            names.pack(fill=tk.X)
            ttk.Label(names, text="ファイル名:").pack(side=tk.LEFT)
            for value, label in NAME_MODES:
                ttk.Radiobutton(names, text=label, value=value, variable=self.mode_var,
                                command=self._refresh_rows).pack(side=tk.LEFT, padx=(8, 0))
            folders = ttk.Frame(self, padding=(10, 2))
            folders.pack(fill=tk.X)
            ttk.Label(folders, text="フォルダ(保存先があるとき):").pack(side=tk.LEFT)
            for value, label in FOLDER_MODES:
                ttk.Radiobutton(folders, text=label, value=value, variable=self.folder_var,
                                command=self._refresh_rows).pack(side=tk.LEFT, padx=(8, 0))
            ttk.Label(folders, text="シーズンの区切り:").pack(side=tk.LEFT, padx=(24, 0))
            ttk.Entry(folders, textvariable=self.per_season_var, width=5).pack(side=tk.LEFT, padx=(4, 4))
            ttk.Label(folders, text="話ごと(空=区切らない。26 なら #27 が S02E01)").pack(side=tk.LEFT)
            extras = ttk.Frame(self, padding=(10, 2))
            extras.pack(fill=tk.X)
            ttk.Label(extras, text="あらすじ(.summary):").pack(side=tk.LEFT)
            ttk.Checkbutton(extras, text="各話のあらすじを、動画の横に作る(mkv / ts)",
                            variable=self.ep_summary_var).pack(side=tk.LEFT, padx=(8, 0))
            ttk.Checkbutton(extras, text="mp4 にも作る(中にも埋めこみます)",
                            variable=self.mp4_summary_var).pack(side=tk.LEFT, padx=(12, 0))
            ttk.Checkbutton(extras, text="作品のあらすじを作る(説明が全話おなじ文のとき)",
                            variable=self.show_summary_var).pack(side=tk.LEFT, padx=(12, 0))
            texts = ttk.Frame(self, padding=(10, 2))
            texts.pack(fill=tk.X)
            ttk.Label(texts, text="説明の文:").pack(side=tk.LEFT)
            ttk.Checkbutton(texts, text="見出し(【解説】【監督】【出演】など)の前で改行する(埋めこむ説明と .summary の両方)",
                            variable=self.break_var).pack(side=tk.LEFT, padx=(8, 0))
            self.dest_var.trace_add("write", lambda *a: self._refresh_rows())
            self.per_season_var.trace_add("write", lambda *a: self._refresh_rows())

            mid = ttk.Frame(self, padding=(10, 4))
            mid.pack(fill=tk.BOTH, expand=True)
            columns = (("file", "ファイル", 230), ("show", "作品名", 170), ("se", "S/E", 60), ("lang", "音声の言語", 110),
                       ("out", "できあがり", 280), ("state", "状態", 190))
            self.tree = ttk.Treeview(mid, columns=[c[0] for c in columns], show="headings", selectmode="extended")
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
            self.tree.bind("<Double-1>", self._edit_selected)
            ttk.Label(self, textvariable=self.hint_var, padding=(10, 0), foreground="#666666",
                      wraplength=1080, justify="left").pack(fill=tk.X)

            ops = ttk.Frame(self, padding=(10, 6))
            ops.pack(fill=tk.X)
            self.add_button = ttk.Button(ops, text="ファイルを選ぶ...", command=self._choose)
            self.add_button.pack(side=tk.LEFT)
            self.edit_button = ttk.Button(ops, text="選んだ行を直す...", command=self._edit_selected)
            self.edit_button.pack(side=tk.LEFT, padx=(6, 0))
            self.clear_button = ttk.Button(ops, text="一覧を空にする", command=self._clear)
            self.clear_button.pack(side=tk.LEFT, padx=(6, 0))
            self.start_button = ttk.Button(ops, text="整形する", command=self._start)
            self.start_button.pack(side=tk.LEFT, padx=(18, 0))
            self.stop_button = ttk.Button(ops, text="中止", command=self._request_stop)
            self.stop_button.pack(side=tk.LEFT, padx=(6, 0))
            ttk.Button(ops, text="閉じる", command=self._close).pack(side=tk.RIGHT)

            bottom = ttk.Frame(self, padding=(10, 0, 10, 10))
            bottom.pack(fill=tk.X)
            self.progress = ttk.Progressbar(bottom, mode="determinate", maximum=100)
            self.progress.pack(fill=tk.X)
            ttk.Label(bottom, textvariable=self.status_var, wraplength=1080, justify="left").pack(anchor="w", pady=(2, 0))

            self.protocol("WM_DELETE_WINDOW", self._close)
            self._setup_dnd()
            self._refresh_rows()
            self._update_buttons()
            self.after(150, self._poll)

        # ---- 部品
        def _busy(self):
            return self._worker is not None and self._worker.is_alive()

        def _update_buttons(self):
            busy = self._busy()
            for button in (self.add_button, self.clear_button, self.edit_button):
                button.state(["disabled" if busy else "!disabled"])
            ready = any(p is not None for p in self.plans)
            self.start_button.state(["disabled" if (busy or not ready) else "!disabled"])
            self.stop_button.state(["!disabled" if busy else "disabled"])

        def _dest(self):
            return self.dest_var.get().strip().strip('"')

        def _per_season(self):
            text = unicodedata.normalize("NFKC", self.per_season_var.get()).strip()
            return int(text) if text.isdigit() else 0

        def _row_values(self, index, state=None):
            plan = self.plans[index]
            name = os.path.basename(self.paths[index])
            current = self.tree.set(str(index), "state") if state is None and self.tree.exists(str(index)) else (state or "")
            if plan is None:
                return (name, "", "", "", "", current)
            season, episode = season_episode(plan, self._per_season())
            target = output_path(plan, self._dest(), self.mode_var.get(), self.app_module,
                                 self.folder_var.get(), self._per_season())
            shown = os.path.relpath(target, self._dest()) if self._dest() else os.path.basename(target)
            return (name, plan["show"], f"{season:02d}/" + ("-" if episode is None else f"{episode:02d}"),
                    ", ".join(plan["languages"]) or "(音声なし)", shown, current)

        def _refresh_rows(self):
            self.dest_hint.set(
                "→ 保存先の中に、作品ごとのフォルダを作って入れます。元のファイルは、そのまま残ります(ts はコピーします)。"
                if self._dest() else
                "→ 保存先が空なので、元の場所で整えます(mp4 / mkv は、元のファイルが「名前.old」として残ります。ts は名前だけ変えます)。")
            for index in range(len(self.paths)):
                if self.tree.exists(str(index)):
                    self.tree.item(str(index), values=self._row_values(index))

        def _pick_dest(self):
            chosen = filedialog.askdirectory(parent=self, title="保存先のフォルダ(この中に、作品ごとのフォルダを作ります)",
                                             initialdir=self._dest() or None)
            if chosen:
                self.dest_var.set(os.path.normpath(chosen))

        def _setup_dnd(self):
            try:
                from tkinterdnd2 import TkinterDnD, DND_FILES  # type: ignore
                TkinterDnD._require(self)
                self.tree.drop_target_register(DND_FILES)
                self.tree.dnd_bind("<<Drop>>", self._on_drop)
                self.hint_var.set("一覧に mp4 / mkv / ts(またはフォルダ)をドラッグ&ドロップしても追加できます")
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
                parent=self, title="整えたい動画を選ぶ(複数選べます)",
                filetypes=[("動画ファイル", "*.mp4 *.mkv *.ts"), ("すべてのファイル", "*.*")])
            self.add_paths(list(chosen or ()))

        def add_paths(self, paths):
            if self._busy():
                return
            ffprobe = find_tool(self.app_module, "ffprobe")
            if not ffprobe:
                messagebox.showerror("PLEX用に整形する", "ffprobe が見つかりません。\n「ツール」→「環境セットアップ...」で確かめてください。",
                                     parent=self)
                return
            files, ignored = expand_dropped_paths(paths)
            new = []
            for path in files:
                if path in self.paths:
                    continue
                index = len(self.paths)
                self.paths.append(path)
                self.plans.append(None)
                self.tree.insert("", tk.END, iid=str(index), values=self._row_values(index, "調べています..."))
                new.append(index)
            if new or ignored:
                self.status_var.set(f"{len(new)} 本を足しました。中身を調べています..."
                                    + (f"(mp4 / mkv / ts ではない {ignored} 個は足していません)" if ignored else ""))
            if new:
                # 中身を調べるのは時間がかかる(NAS の上のファイルだと特に)ので、画面を止めずに、別のところで行う
                self._stop = False
                self._worker = threading.Thread(target=self._probe_worker, args=(new, ffprobe), daemon=True)
                self._worker.start()
            self._update_buttons()

        def _probe_worker(self, indexes, ffprobe):
            for index in indexes:
                if self._stop:
                    self._queue.put(("plan", index, None, "調べるのを中止しました", "ng"))
                    continue
                try:
                    plan = make_plan(self.paths[index], ffprobe, self.app_module)
                    state, tag = ("まだ整えていません", "") if plan["source"] == "csv" \
                        else ("csv が無いので、ファイル名から決めました", "warn")
                    self._queue.put(("plan", index, plan, state, tag))
                except FormatError as e:
                    self._queue.put(("plan", index, None, "整えられません: " + str(e), "ng"))
                except Exception as e:  # noqa: BLE001
                    self._queue.put(("plan", index, None, f"整えられません: {type(e).__name__}: {e}", "ng"))
            self._queue.put(("status", "調べ終わりました。行をダブルクリックすると、作品名・話数・言語を直せます。"))

        def _clear(self):
            if self._busy():
                return
            self.paths, self.plans, self.done = [], [], set()
            self.tree.delete(*self.tree.get_children())
            try:
                while True:
                    self._queue.get_nowait()             # 前の処理の、まだ画面に出していない知らせは捨てる
            except queue.Empty:
                pass
            self.progress.configure(value=0)
            self._update_buttons()

        def _edit_selected(self, event=None):
            if self._busy():
                return
            selected = [int(i) for i in self.tree.selection() if self.plans[int(i)] is not None]
            if not selected:
                return
            dialog = EditDialog(self, self.plans[selected[0]])
            self.wait_window(dialog)
            if not dialog.result:
                return
            first = self.plans[selected[0]]
            if (dialog.result["season"], dialog.result["episode"]) != (first["season"], first["episode"]):
                first["manual"] = True                 # 手で直した話数は、シーズンの区切りで動かさない
            first.update(dialog.result)
            for index in selected[1:]:                 # まとめて選んだときは、作品名とシーズンだけを同じにする
                self.plans[index]["show"] = dialog.result["show"]
                if self.plans[index]["season"] != dialog.result["season"]:
                    self.plans[index]["season"] = dialog.result["season"]
                    self.plans[index]["manual"] = True     # 手で決めたシーズンは、「何話ごと」の区切りで動かさない
            for index in selected:
                self.done.discard(index)
                self.tree.item(str(index), values=self._row_values(index, "直しました(まだ整えていません)"), tags=())

        # ---- 整形する
        def _start(self):
            if self._busy():
                return
            ffmpeg = find_tool(self.app_module, "ffmpeg")
            ffprobe = find_tool(self.app_module, "ffprobe")
            if not ffmpeg or not ffprobe:
                messagebox.showerror("PLEX用に整形する", "ffmpeg / ffprobe が見つかりません。\n「ツール」→「環境セットアップ...」で確かめてください。",
                                     parent=self)
                return
            dest, mode = self._dest(), self.mode_var.get()
            if dest and not os.path.isdir(dest):
                messagebox.showerror("PLEX用に整形する", f"保存先のフォルダが見つかりません。\n{dest}", parent=self)
                return
            todo = [i for i, p in enumerate(self.plans) if p is not None and i not in self.done]
            if not todo:
                messagebox.showinfo("PLEX用に整形する", "整えるファイルがありません。", parent=self)
                return
            where = f"保存先: {dest}\n元のファイルは、そのまま残ります(ts はコピーします)。" if dest else \
                "保存先が空なので、元の場所で整えます。\nmp4 / mkv は、元のファイルが「名前.old」として残ります(確かめたあと、手で消してください)。\n" \
                "ts は、名前だけを変えます。"
            if not messagebox.askyesno("PLEX用に整形する", f"{len(todo)} 本を整えます。\n\n{where}\n\nはじめますか?", parent=self):
                return
            options = {"dest": dest, "mode": mode, "folder_mode": self.folder_var.get(), "per_season": self._per_season(),
                       "episode_summary": bool(self.ep_summary_var.get()), "show_summary": bool(self.show_summary_var.get()),
                       "summary_for_mp4": bool(self.mp4_summary_var.get()),
                       "break_headings": bool(self.break_var.get())}
            self.host.settings[SETTING_DEST] = dest
            self.host.settings[SETTING_NAME_MODE] = mode
            self.host.settings[SETTING_FOLDER_MODE] = options["folder_mode"]
            self.host.settings[SETTING_PER_SEASON] = options["per_season"] or ""
            self.host.settings[SETTING_EP_SUMMARY] = options["episode_summary"]
            self.host.settings[SETTING_SHOW_SUMMARY] = options["show_summary"]
            self.host.settings[SETTING_MP4_SUMMARY] = options["summary_for_mp4"]
            self.host.settings[SETTING_BREAK_HEADINGS] = options["break_headings"]
            for index in todo:                         # 説明の整えかたを、今回の設定で決める
                plan = self.plans[index]
                plan["description"] = arrange_description(plan.get("description_raw", plan["description"]), options["break_headings"])
            try:
                self.host.save_settings()
            except Exception:  # noqa: BLE001
                pass
            self._stop = False
            self._worker = threading.Thread(target=self._work, args=(todo, ffmpeg, ffprobe, options), daemon=True)
            self._worker.start()
            self._update_buttons()

        def _work(self, todo, ffmpeg, ffprobe, options):
            fixed = failed = 0

            def log(line):
                self.host.log("[PLEX整形] " + line)
            show_folders = {}                          # {作品名: できたファイルのあるフォルダ}(作品のあらすじの置き場所)
            for count, index in enumerate(todo, 1):
                if self._stop:
                    break
                plan = self.plans[index]
                name = os.path.basename(plan["path"])
                self._queue.put(("row", index, "整えています...", ""))
                self._queue.put(("status", f"{count} / {len(todo)} 本目: {name}"))
                self._queue.put(("progress", 0.0))
                log(f"開始: {plan['path']}")
                try:
                    target, backup = format_file(
                        plan, ffmpeg, ffprobe, options["dest"], options["mode"], self.app_module, log=log,
                        progress=lambda fraction: self._queue.put(("progress", fraction)),
                        should_stop=lambda: self._stop,
                        on_process=lambda proc: setattr(self, "_proc", proc),
                        folder_mode=options["folder_mode"], per_season=options["per_season"],
                        episode_summary=options["episode_summary"], summary_for_mp4=options["summary_for_mp4"])
                    fixed += 1
                    where = show_folder(plan, options["dest"], self.app_module) \
                        or existing_show_folder(target, plan, self.app_module)
                    if where:
                        show_folders.setdefault(plan["show"], where)
                    note = f"(元は {os.path.basename(backup)})" if backup else ""
                    self._queue.put(("done", index, "整えました" + note))
                    log(f"完了: {target}" + (f"(元のファイル: {backup})" if backup else ""))
                except FormatError as e:
                    if self._stop:                     # 中止は、失敗に数えない(行は「まだ」の扱いに戻す)
                        self._queue.put(("row", index, "中止しました", ""))
                    else:
                        failed += 1
                        self._queue.put(("row", index, "整えられませんでした: " + str(e), "ng"))
                    log(f"{name}: {e}")
                except Exception as e:  # noqa: BLE001
                    failed += 1
                    self._queue.put(("row", index, f"整えられませんでした: {type(e).__name__}: {e}", "ng"))
                    log(f"{name}: {type(e).__name__}: {e}")
                finally:
                    self._proc = None
            if options["show_summary"] and not self._stop:
                # 作品のあらすじ: 今回の一覧の中で、その作品の説明がどれも同じ文のときだけ書く(各話で違うなら、作品の文ではない)
                shared = shared_show_summaries([self.plans[i] for i in todo])
                for show, folder in show_folders.items():
                    if show in shared:
                        write_summary(os.path.join(folder, safe_name(show, self.app_module, folder=True) + SUMMARY_EXT),
                                      shared[show], log)
            summary = f"終わりました。整えた {fixed} 本" + (f" / 整えられなかった {failed} 本" if failed else "") \
                + ("(途中で中止しました)" if self._stop else "")
            self._queue.put(("status", summary))
            log(summary)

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
                    if kind in ("row", "done"):
                        index, text = rest[0], rest[1]
                        tag = "ok" if kind == "done" else rest[2]
                        if kind == "done":
                            self.done.add(index)
                        self.tree.item(str(index), values=self._row_values(index, text), tags=((tag,) if tag else ()))
                        self.tree.see(str(index))
                    elif kind == "plan":
                        index, plan, text, tag = rest
                        self.plans[index] = plan
                        self.tree.item(str(index), values=self._row_values(index, text), tags=((tag,) if tag else ()))
                    elif kind == "status":
                        self.status_var.set(rest[0])
                    elif kind == "progress":
                        self.progress.configure(value=rest[0] * 100.0)
            except queue.Empty:
                pass

        def _close(self):
            if self._busy():
                if not messagebox.askyesno("確認", "処理の途中です。中止して閉じますか?\n(途中のファイルは、元のまま残ります)",
                                           parent=self):
                    return
                self._request_stop()
                self._worker.join(timeout=10)
            self._closed = True
            self.destroy()

    return PlexFormatWindow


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
