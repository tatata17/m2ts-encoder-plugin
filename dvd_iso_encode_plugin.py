# -*- coding: utf-8 -*-
"""
m2ts-encoder のプラグイン: DVD の ISO をエンコードする

DVD-Video の ISO ファイル(中に VIDEO_TS が入っているもの)や、VIDEO_TS フォルダから、タイトル(本編・特典など)を選んで、
mkv / mp4 にします。VOB のファイルを、じかに選ぶこともできます(目次を使わないので、チャプター・言語の名前・字幕は付きません。
VTS_01_1.VOB、VTS_01_2.VOB… をいっしょに選ぶと、つないで1本にします)。ISO は、マウントも展開もせずに、そのまま読みます。元の ISO・フォルダは読むだけで、変更しません。

流れ:
  1. ISO(または VIDEO_TS フォルダ)を足す … 中のタイトルが、長さ・チャプター数・音声・字幕つきで一覧に出ます。
     最初から、ぜんぶのタイトルにチェックが入ります(ほかのタイトルと同じ中身のものは、外しておきます)。
  2. 取り出すタイトルにチェックを入れ、映像の処理を選ぶ
       ・エンコードする(ふつう)          … DVD の映像(インターレース)を、ふつうの映像に直して、本体で選んでいるエンコーダーでエンコード
       ・エンコードする(24コマに戻す)   … アニメ・映画向け。逆テレシネで、もとの 24 コマに戻してからエンコード
                                           (NTSC の DVD だけ。PAL のときは、「ふつう」に切りかえて、そのことを出します)
       ・無変換で mkv に入れる           … エンコードせず、映像と音声をそのまま mkv に移す(劣化なし・速い・大きいまま)。
                                           例外が2つ: LPCM の音声は、mkv に入れられる形(FLAC。劣化なし)に入れかえます。
                                           字幕は、DVD の色を付けるために、同じ形式のまま入れなおします
     DVD の目次には、同じ映像を指すタイトルが、いくつも並んでいることがあります(同じものが2回・「ぜんぶ続けて」と
     「1話ずつ」の両方、など)。そういうタイトルには「タイトル 1 と同じ中身です」「タイトル 3 の一部です」と出します。
  3. 開始 … タイトルごとに1つのファイルにします。
            名前: ISO のときは「ISO の名前」(いくつも選んだときは「ISO の名前_T01」…)。
                  VIDEO_TS フォルダのときは、元の VOB の名前から(VTS_06_1。3本をつないだなら VTS_01_1-3)。
                  「出力名を決める...」で、好きな名前にもできます

残すもの: 音声は全トラック(日本語・英語などの言語の名前つき)、チャプター、字幕(画像の字幕。mkv のときだけ。色は DVD の指定どおり)。
縦横比は、DVD の指定(16:9 / 4:3)を、そのまま付けます(映像は引きのばさず、再生するときに正しい形になります)。

目次(IFO)が壊れている・コピーできなかったとき:
  DVD には、目次の控え(.BUP)が必ず入っているので、IFO が使えなければ BUP を使います。
  どちらも使えないときは、その タイトルセットの VOB(VTS_xx_1.VOB〜)を、そのままつないだ1本として出します
  (チャプター・音声の言語の名前・字幕は付きません。長さは見つもりです)。VOB が無いものは、取り出せません。

目次がまるごと読めない ISO(傷のあるディスクから救い出して、先頭の目次の所が 0 になっているもの、など):
  ディスクの目次(ISO9660 / UDF)も VIDEO_TS.IFO も見つからないときは、ISO をはじめから終わりまで読んで(4GB で1分ほど)、
  映像の場所を探します。DVD の映像には、約0.5秒ごとに「ナビ用のパック」があり、そこに「映像ファイルの先頭から何セクタ目か」が
  書いてあるので、それを使って、映像ファイル(タイトルセット)ごとの始まりを出します。
  タイトルセットの目次(IFO)か、その控え(BUP)が残っていれば、それを使います(チャプター・音声の言語の名前・字幕が付きます)。
  残っていなければ、映像をそのままつないだ1本にします。メニューの映像は、目次で分かるときは外します。
  ISO の隣に、救出のときの記録(「名前.iso.rescue.json」)があれば、読めていない所の割合も出します。

傷のあるディスクから救い出した ISO・フォルダ(読めなかった所が 0 で埋まっているもの):
  無変換の mkv は、読めなかった所で絵や音がとぎれたままのファイルになり、編集ソフトで開けなかったり、mp4 にできなかったりします。
  「エンコードする」を選んで「傷のあるディスク用」にチェックを入れると、壊れたコマ・音を捨てて、絵が抜けた所は前のコマで、
  音が抜けた所は無音で埋め、コマの数が一定の、ふつうのファイルにします(そのぶん、音声は AAC になります。mp4 のときは、
  チャプターも付けません)。

できないもの:
  ・コピーガード(CSS など)のかかった ISO は、読めません。中身が暗号化されているのを見つけたら、そのタイトルは「読めません」と出して、
    手を付けません(ガードを外すことは、しません)。
  ・マルチアングルのタイトルは、1つめのアングルだけを取り出します(うまく取り出せないことがあります)。
  ・ブルーレイの ISO は、対象外です。

時刻のつなぎ: DVD は、場面のかたまりごとに、時刻が 0 に戻ることがあります(録画機で作った DVD では、数分ごと)。
        そのまま ffmpeg に渡すと、音がずれたり、処理が乱れたりすることがあるので、渡す前に、時刻が1本につながるように
        書きかえます(映像・音声・字幕に同じだけ足すので、音ずれは起きません。時刻のほかは、変えません)。

しくみ: ISO の中の VIDEO_TS.IFO / VTS_xx_0.IFO(目次)を自前で読み、タイトルの映像が入っている場所(セクタ)だけを、
        ffmpeg にそのまま流しこみます。チャプターの一覧だけ、Windows の一時フォルダに小さなファイルを作り、終わったら消します。

本体の内部の関数を借りています: find_ffmpeg / find_ffprobe(ffmpeg の場所を探す)、encoder_video_args(映像エンコーダーの引数)、
kill_process_tree(中止)、app._current_encoder()(設定のエンコーダー)。
本体の更新のあとで動かなくなったら、まずここを疑ってください(借りられないときは、自前のやり方に切りかえます)。

使い方: 「ツール」→「プラグインを更新...」から入れるか、プラグインフォルダにこのファイルを置いて、アプリを起動しなおします。
        「ツール」→「プラグイン」→「DVD の ISO をエンコードする...」を開きます。
"""
import json
import os
import queue
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time

PLUGIN_API_VERSION = 1
PLUGIN_VERSION = "2026.12.17.3"

MENU_LABEL = "DVD の ISO をエンコードする..."
LOG_PREFIX = "[DVD] "
SETTINGS_PREFIX = "plugin_dvd_iso_"
SECTOR = 2048
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0

MODE_DEINT, MODE_IVTC, MODE_COPY = "deint", "ivtc", "copy"
MODE_LABELS = ((MODE_DEINT, "エンコードする(ふつう)"), (MODE_IVTC, "エンコードする(24コマに戻す。アニメ・映画向け)"),
               (MODE_COPY, "無変換で mkv に入れる(映像・音声はそのまま。大きいまま)"))
DEFAULT_QP = 22                      # DVD は絵が小さいので、放送の録画より少し細かめ
STALL_SECONDS = 180                  # ffmpeg が、この秒数 まったく進まなければ、止まったとみなして打ちきる
TITLE_MIN_SEC = 5.0
# ffmpeg が、映像のデータの壊れを知らせる文(MPEG-2 の映像を読んでいて、中身がおかしいとき)
DECODE_DAMAGE = re.compile(r"damaged|invalid mb type|mb incr|slice mismatch|skipped MB in I|end mismatch|"
                           r"MVs not available|error while decoding|corrupt decoded frame|concealing", re.IGNORECASE)                  # これより短いタイトル(ロゴ・注意書きなど)は、一覧に出さない
PROBE_MIN, PROBE_MAX = 24 * 1024 * 1024, 600 * 1024 * 1024    # ffmpeg に、最初に調べさせる量(字幕が出てくる所まで)
LANGUAGES = {"ja": "jpn", "en": "eng", "fr": "fra", "de": "deu", "es": "spa", "it": "ita", "zh": "zho", "ko": "kor",
             "pt": "por", "ru": "rus", "nl": "nld", "sv": "swe", "th": "tha", "ar": "ara"}
LANGUAGE_NAMES = {"jpn": "日本語", "eng": "英語", "fra": "フランス語", "deu": "ドイツ語", "spa": "スペイン語", "ita": "イタリア語",
                  "zho": "中国語", "kor": "韓国語", "und": "言語の指定なし"}
AUDIO_CODECS = {0: "AC3", 2: "MPEG", 3: "MPEG", 4: "LPCM", 6: "DTS"}


class DvdError(Exception):
    """処理できなかったときの理由(そのまま画面に出す文)"""


class DvdShort(DvdError):
    """映像のファイル(VOB)が足りず、途中までしか読めなかった(読めた分は、使える)"""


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


# ----------------------------------------------------------------------
# ISO・フォルダから、ファイルを取り出す
# ----------------------------------------------------------------------
class IsoSource:
    """ISO ファイル。中の VIDEO_TS のファイルが、ISO の中のどこにあるか(場所と大きさ)を調べておく"""

    def __init__(self, path, should_stop=lambda: False, status=lambda text: None):
        self.path = path
        self.name = os.path.splitext(os.path.basename(path))[0]
        self._should_stop, self._status = should_stop, status
        self.files = {}                    # "VTS_01_1.VOB" → (ISO の中での位置, 大きさ)
        self.carved = None                 # 目次が無くて、映像の場所を探したとき: その結果
        self.carve_notes = {}              # タイトルセットの番号 → 探した結果(読めていない所の割合など)
        try:
            with open(path, "rb") as f:
                self._read_iso9660(f)
                if "VIDEO_TS.IFO" not in self.files:
                    self._scan(f)
                if "VIDEO_TS.IFO" not in self.files and not vts_numbers(self.files):
                    self._carve(f)
        except OSError as e:
            raise DvdError(f"ISO を開けませんでした: {e}")
        if not {"VIDEO_TS.IFO", "VIDEO_TS.BUP"} & set(self.files) and not vts_numbers(self.files):
            raise DvdError("DVD-Video の ISO ではないようです(VIDEO_TS.IFO も、VTS_xx_1.VOB も見つかりません)")

    def _read_iso9660(self, f):
        f.seek(16 * SECTOR)
        head = f.read(SECTOR)
        if len(head) < SECTOR or head[1:6] != b"CD001" or head[0] != 1:
            return
        for name, lba, size, is_dir in self._directory(f, *struct.unpack_from("<I4xI", head, 156 + 2)):
            if is_dir and name == "VIDEO_TS":
                for inner, inner_lba, inner_size, inner_dir in self._directory(f, lba, size):
                    if not inner_dir:
                        self.files[inner] = (inner_lba * SECTOR, inner_size)

    @staticmethod
    def _directory(f, lba, size):
        f.seek(lba * SECTOR)
        data = f.read(min(size, 4 * 1024 * 1024))
        pos, result = 0, []
        while pos < len(data):
            length = data[pos]
            if length == 0:                          # このセクタは終わり。次のセクタへ
                pos = (pos // SECTOR + 1) * SECTOR
                continue
            record = data[pos:pos + length]
            pos += length
            if len(record) < 34:
                break
            name = record[33:33 + record[32]].decode("ascii", errors="replace").split(";")[0].rstrip(".").upper()
            if name not in ("\x00", "\x01", ""):
                result.append((name, struct.unpack_from("<I", record, 2)[0], struct.unpack_from("<I", record, 10)[0],
                               bool(record[25] & 2)))
        return result

    def _scan(self, f):
        """ISO9660 の目次が無い ISO(UDF だけ)のとき: 先頭のほうから、VIDEO_TS.IFO の印を探す"""
        f.seek(0)
        for sector in range(0, 64 * 1024 * 1024 // SECTOR):
            block = f.read(SECTOR)
            if len(block) < SECTOR:
                return
            if block[:12] == b"DVDVIDEO-VMG":
                last = struct.unpack_from(">I", block, 0x1C)[0]         # VIDEO_TS.IFO の最後のセクタ
                self.files["VIDEO_TS.IFO"] = (sector * SECTOR, (last + 1) * SECTOR)
                self.vmg_sector = sector
                return

    def _carve(self, f):
        """
        目次(ISO9660 / UDF・VIDEO_TS.IFO)が無い ISO: はじめから終わりまで読んで、映像の場所を探す。
        見つけた タイトルセットを、VTS_01_1.VOB… / VTS_01_0.IFO(.BUP)… という名前で、self.files に入れる
        (あとは、目次のある ISO と同じ流れで読める)。
        """
        total = os.path.getsize(self.path) // SECTOR

        def progress(done):
            self._status(f"ディスクの目次が無いので、映像の場所を探しています … {done * 100 // max(1, total)}%"
                         f"({done * SECTOR // 1048576:,} / {total * SECTOR // 1048576:,} MB)")

        found = carve_dvd(f, total, load_unread(self.path), should_stop=self._should_stop, progress=progress)
        self.carved = found
        for n, ts in enumerate(found["sets"], 1):
            self.files[f"VTS_{n:02d}_1.VOB"] = (ts["start"] * SECTOR, (ts["end"] - ts["start"]) * SECTOR)
            for kind, sector in (("IFO", ts.get("ifo")), ("BUP", ts.get("bup"))):
                if sector is not None:
                    self.files[f"VTS_{n:02d}_0.{kind}"] = (sector * SECTOR, ts["ifo_sectors"] * SECTOR)
            self.carve_notes[n] = ts

    def read(self, name):
        if name not in self.files:
            raise DvdError(f"{name} が見つかりません")
        position, size = self.files[name]
        with open(self.path, "rb") as f:
            f.seek(position)
            return f.read(size)

    def vob_parts(self, vts):
        """本編の VOB(VTS_xx_1.VOB〜)の場所。無ければ空"""
        return [(self.path,) + self.files[n] for n in (f"VTS_{vts:02d}_{i}.VOB" for i in range(1, 10)) if n in self.files]

    def title_set(self, vts, start_sector):
        """
        タイトルセット vts の目次(VTS_xx_0.IFO)と、本編の VOB(VTS_xx_1.VOB〜 をつないだもの)の場所。
        戻り値: (IFO の中身, [(ファイル, その中での位置, 大きさ)…])
        """
        ifo_name = f"VTS_{vts:02d}_0.IFO"
        if ifo_name in self.files or ifo_name[:-3] + "BUP" in self.files or self.vob_parts(vts):
            ifo = read_ifo(self, ifo_name, b"DVDVIDEO-VTS")
            parts = self.vob_parts(vts)
            if not parts:
                raise DvdError(f"VTS_{vts:02d}_1.VOB がありません(映像のファイルが、コピーできていないようです)")
            return ifo, parts
        # 目次が無い ISO: VIDEO_TS.IFO に書いてある「タイトルセットの始まり」から、たどる
        base = getattr(self, "vmg_sector", self.files["VIDEO_TS.IFO"][0] // SECTOR)
        with open(self.path, "rb") as f:
            for sector in (base + start_sector, start_sector):
                f.seek(sector * SECTOR)
                head = f.read(SECTOR)
                if head[:12] == b"DVDVIDEO-VTS":
                    ifo_last = struct.unpack_from(">I", head, 0x1C)[0]
                    vts_last = struct.unpack_from(">I", head, 0x0C)[0]
                    vob_start = struct.unpack_from(">I", head, 0xC4)[0]
                    f.seek(sector * SECTOR)
                    ifo = f.read((ifo_last + 1) * SECTOR)
                    return ifo, [(self.path, (sector + vob_start) * SECTOR, (vts_last + 1 - vob_start) * SECTOR)]
        raise DvdError(f"タイトルセット {vts} の目次が見つかりません")


class FolderSource:
    """VIDEO_TS フォルダ(または、その1つ上のフォルダ)"""

    def __init__(self, path):
        inner = os.path.join(path, "VIDEO_TS")
        self.folder = inner if os.path.isdir(inner) else path
        parent = os.path.dirname(os.path.abspath(self.folder)) if os.path.basename(self.folder).upper() == "VIDEO_TS" else self.folder
        self.name = os.path.basename(os.path.abspath(parent)) or "DVD"
        self.path = self.folder
        try:
            self.files = {n.upper(): os.path.join(self.folder, n) for n in os.listdir(self.folder)}
        except OSError as e:
            raise DvdError(f"フォルダを開けませんでした: {e}")
        if not {"VIDEO_TS.IFO", "VIDEO_TS.BUP"} & set(self.files) and not vts_numbers(self.files):
            raise DvdError("VIDEO_TS フォルダではないようです(VIDEO_TS.IFO も、VTS_xx_1.VOB も見つかりません)")

    def read(self, name):
        if name not in self.files:
            raise DvdError(f"{name} が見つかりません")
        try:
            with open(self.files[name], "rb") as f:
                return f.read()
        except OSError as e:
            raise DvdError(f"{name} を読めませんでした: {e}")

    def vob_parts(self, vts):
        """本編の VOB(VTS_xx_1.VOB〜)の場所。無ければ空"""
        result = []
        for name in (f"VTS_{vts:02d}_{i}.VOB" for i in range(1, 10)):
            if name in self.files:
                try:
                    result.append((self.files[name], 0, os.path.getsize(self.files[name])))
                except OSError:
                    break
        return result

    def title_set(self, vts, start_sector):
        ifo = read_ifo(self, f"VTS_{vts:02d}_0.IFO", b"DVDVIDEO-VTS")
        parts = self.vob_parts(vts)
        if not parts:
            raise DvdError(f"VTS_{vts:02d}_1.VOB がありません(映像のファイルが、コピーできていないようです)")
        return ifo, parts


# ----------------------------------------------------------------------
# 目次の無い ISO から、映像の場所を探す
# ----------------------------------------------------------------------
_CARVE_CHUNK = 8192                   # 1回に読むセクタ数(16MB)
_VOBU_MAX = 4096                      # ナビ用のパックから、そのかたまりの終わりまでのセクタ数の上限(ほんとうは数百。これより大きいのは壊れ)
_IFO_MAX = 4096                       # タイトルセットの目次の大きさの上限(セクタ。ほんとうは数十)
_UNTRIED, _GOOD = 0, 1                # 救出の記録(.rescue.json)の、セクタの状態のうち「まだ」と「読めた」


def load_unread(iso_path):
    """救出の記録(「名前.iso.rescue.json」)から、読めていない所 [(始まり, 終わり(ふくまない))…]。記録が無い・合わなければ None"""
    try:
        with open(iso_path + ".rescue.json", encoding="utf-8") as f:
            data = json.load(f)
        sectors = int(data.get("sectors"))
        if sectors != os.path.getsize(iso_path) // SECTOR:
            return None
        states = bytearray([_UNTRIED]) * sectors
        for start, count, value in data.get("runs", []):
            states[int(start):int(start) + int(count)] = bytes([int(value)]) * int(count)
    except (OSError, ValueError, TypeError):
        return None
    return [(m.start(), m.end()) for m in re.finditer(rb"[^\x01]+", bytes(states))]


def parse_nav(block):
    """
    ナビ用のパック(約0.5秒ごとにある、映像の道しるべ)なら、(NV_PCK_LBN, VOBU_EA, VOB の番号, 始まりの時刻, 終わりの時刻)。
    NV_PCK_LBN は「このパックが、映像ファイル(VOB)の先頭から何セクタ目か」。違うパックなら None
    """
    try:
        return _parse_nav(block)
    except (IndexError, struct.error):
        return None                       # 壊れたパック(長さの書いてある所がおかしい、など)。飛ばす


def _parse_nav(block):
    if len(block) < SECTOR or block[:4] != b"\x00\x00\x01\xba" or (block[4] >> 6) != 1:
        return None
    p = 14 + (block[13] & 7)
    if block[p:p + 4] != b"\x00\x00\x01\xbb":
        return None
    p += 6 + struct.unpack_from(">H", block, p + 4)[0]
    if block[p:p + 4] != b"\x00\x00\x01\xbf" or block[p + 6] != 0:          # PCI
        return None
    if p + 27 > SECTOR:
        return None
    s_ptm, e_ptm = struct.unpack_from(">II", block, p + 7 + 12)
    p += 6 + struct.unpack_from(">H", block, p + 4)[0]
    if p + 40 > SECTOR or block[p:p + 4] != b"\x00\x00\x01\xbf" or block[p + 6] != 1:   # DSI
        return None
    lbn, ea = struct.unpack_from(">II", block, p + 7 + 4)
    return lbn, ea, struct.unpack_from(">H", block, p + 7 + 24)[0], s_ptm, e_ptm


def carve_dvd(f, sectors, unread=None, should_stop=lambda: False, progress=lambda done: None):
    """
    ISO をはじめから読んで、映像ファイル(タイトルセットの本編の VOB)の場所を探す。
    ナビ用のパックのセクタ番号から NV_PCK_LBN を引くと、その映像ファイルの始まりが出る。始まりが同じものを1つにまとめる。
    タイトルセットの目次(IFO)と控え(BUP)の断片も拾って、メニューの映像と本編を見分ける。
    傷のあるディスクが相手なので、壊れたナビ用のパック・目次の断片は、1つずつ飛ばして先へ進む(全体は止めない)。
    should_stop() が真になったら、DvdError("中止しました")。progress(読んだセクタ数) で、進み具合を知らせる。
    戻り値: {"sets": [{"start", "end", "ifo", "bup", "ifo_sectors", "seconds", "unread"}…], "menus": 数}
    """
    groups, ifos = {}, []
    f.seek(0)
    sector = 0
    shown = 0.0
    while sector < sectors:
        if should_stop():
            raise DvdError("中止しました")
        now = time.monotonic()
        if now - shown >= 0.5:
            shown = now
            progress(sector)
        data = f.read(_CARVE_CHUNK * SECTOR)
        if not data:
            break
        count = len(data) // SECTOR
        for k in range(count):
            head = data[k * SECTOR:k * SECTOR + 12]
            if head[:4] == b"\x00\x00\x01\xba":
                if data[k * SECTOR + 14:k * SECTOR + 18] != b"\x00\x00\x01\xbb":
                    continue
                nav = parse_nav(data[k * SECTOR:(k + 1) * SECTOR])
                if nav is None:
                    continue
                lbn, ea, _vob, s_ptm, e_ptm = nav
                here = sector + k
                if lbn > here or ea > _VOBU_MAX:
                    continue                      # ありえない値(壊れたパック)。飛ばす
                g = groups.setdefault(here - lbn, {"start": here - lbn, "end": here - lbn, "seconds": 0.0, "navs": 0})
                g["navs"] += 1
                g["end"] = max(g["end"], here + ea + 1)
                if 0 < e_ptm - s_ptm < 90000 * 5:
                    g["seconds"] += (e_ptm - s_ptm) / 90000
            elif head == b"DVDVIDEO-VTS":
                ifos.append((sector + k, data[k * SECTOR:(k + 1) * SECTOR]))
        sector += count
    sets, menus = {}, set()
    for at, block in ifos:
        last_vts, last_ifo = struct.unpack_from(">I", block, 0x0C)[0], struct.unpack_from(">I", block, 0x1C)[0]
        menu, title = struct.unpack_from(">II", block, 0xC0)
        if not (last_ifo < _IFO_MAX and last_ifo < title <= last_vts and menu <= last_vts and last_vts <= sectors):
            continue                              # 壊れた目次の断片。使わない
        # IFO はタイトルセットの先頭、控え(BUP)は最後にある。どちらとして数えると、見つけた映像ファイルの始まりに合うかで見分ける
        for origin, kind in ((at, "ifo"), (at - (last_vts - last_ifo), "bup")):
            if title and origin + title in groups:
                ts = sets.setdefault(origin + title, {"start": origin + title})
                ts[kind] = at
                ts["ifo_sectors"] = last_ifo + 1
                # 本編の終わりは、目次に書いてある(読めていない所にかかっていても、正しい長さになる)
                ts["end"] = max(groups[origin + title]["end"], origin + last_vts - last_ifo)
                if menu and origin + menu in groups and origin + menu != origin + title:
                    menus.add(origin + menu)
                break
    result = []
    for start in sorted(groups):
        if start in menus or start < 0:
            continue
        g = groups[start]
        if g["navs"] < 2 and start not in sets:
            continue                              # ナビ用のパックが1つだけで、目次も無い: 壊れたパックがたまたま形をなしたもの
        if start not in sets and any(o is not g and o["navs"] > g["navs"] and o["start"] < g["end"] and g["start"] < o["end"]
                                     for o in groups.values()):
            continue                              # もっと大きな映像ファイルと重なる(映像ファイルは重ならない): 壊れたパックの寄せ集め
        ts = sets.get(start, {"start": start})
        ts.setdefault("end", g["end"])
        ts["end"] = min(ts["end"], sectors) if ts["end"] > g["end"] else ts["end"]
        ts["seconds"] = g["seconds"]
        span = max(1, ts["end"] - start)
        ts["unread"] = (sum(max(0, min(ts["end"], b) - max(start, a)) for a, b in unread) / span) if unread else None
        result.append(ts)
    return {"sets": result, "menus": len(menus)}


def carve_note(ts):
    """探して見つけた タイトルセットの、一覧に出す文"""
    bits = ["ディスクの目次が無いので、映像の場所を探して取り出します"]
    if "ifo" not in ts and "bup" not in ts:
        bits.append("このタイトルの目次は残っていません(チャプター・言語の名前・字幕は付きません)")
    elif "ifo" not in ts:
        bits.append("目次の控え(BUP)を使います")
    if ts.get("unread"):
        bits.append(f"読めていない所が {ts['unread'] * 100:.1f}% あります(「傷のあるディスク用」をおすすめします)")
    return " / ".join(bits)


def vts_numbers(files):
    """ファイルの名前から、本編の VOB(VTS_xx_1.VOB)がある タイトルセットの番号を拾う"""
    return sorted({int(m.group(1)) for m in (re.fullmatch(r"VTS_(\d\d)_1\.VOB", name) for name in files) if m})


def read_ifo(source, name, magic):
    """
    目次(IFO)を読む。無い・壊れているときは、DVD に必ず入っている控え(同じ中身の .BUP)を使う。
    どちらも使えなければ DvdError
    """
    reasons = []
    for candidate in (name, name[:-3] + "BUP"):
        if candidate not in source.files:
            reasons.append(f"{candidate} がありません")
            continue
        try:
            data = source.read(candidate)
        except (DvdError, OSError) as e:
            reasons.append(f"{candidate} を読めません({e})")
            continue
        if data[:12] == magic and len(data) >= SECTOR:
            return data
        reasons.append(f"{candidate} が壊れています")
    raise DvdError("目次が使えません: " + " / ".join(reasons))


def _scr_seconds(block):
    """セクタの先頭に入っている時計(SCR)を、秒にする。読めなければ None"""
    if len(block) < 10 or block[:4] != b"\x00\x00\x01\xba" or block[4] >> 6 != 1:
        return None
    base = ((block[4] & 0x38) << 27) | ((block[4] & 0x03) << 28) | (block[5] << 20) | ((block[6] & 0xF8) << 12) \
        | ((block[6] & 0x03) << 13) | (block[7] << 5) | (block[8] >> 3)
    return base / 90000.0


def raw_title(source, vts, number):
    """
    目次(IFO)が使えない タイトルセットを、「VOB をそのままつないだ1本」として扱う。
    チャプター・音声の言語・字幕の色は分からない。長さは、最初と最後の時計の差から見つもる(分からなければ 0)
    """
    parts = source.vob_parts(vts)
    sectors = sum(size for _path, _start, size in parts) // SECTOR
    if sectors <= 0:
        raise DvdError(f"VTS_{vts:02d}_1.VOB がありません(映像のファイルが、コピーできていないようです)")
    first = _scr_seconds(b"".join(read_ranges(parts, [(0, 0)])))
    last = _scr_seconds(b"".join(read_ranges(parts, [(sectors - 1, sectors - 1)])))
    duration = last - first if first is not None and last is not None and 0 < last - first < 12 * 3600 else 0.0
    return {"number": number, "vts": vts, "parts": parts, "angles": 1, "duration": duration, "chapters": [0.0],
            "ranges": [(0, sectors - 1)], "audio": [], "subs": [], "palette": "", "aspect": "", "standard": "", "raw": True,
            "note": "目次(IFO)が使えないので、VOB をそのままつなぎます(チャプター・言語の名前・字幕は付きません)"}


class VobSource:
    """VOB のファイルを、じかに選んだもの(1本、または、つなげて1本にする何本か)。目次(IFO)は使わない"""

    def __init__(self, paths):
        self.paths = list(paths)
        self.path = self.paths[0]
        self.files = {}
        self.name = vob_group_name(self.paths)
        for path in self.paths:
            if not os.path.isfile(path):
                raise DvdError(f"{os.path.basename(path)} が見つかりません")

    def vob_parts(self, _vts=1):
        try:
            return [(path, 0, os.path.getsize(path)) for path in self.paths]
        except OSError as e:
            raise DvdError(f"VOB を読めませんでした: {e}")

    def title(self):
        found = raw_title(self, 1, 1)
        found["note"] = ("VOB をそのまま読みます" if len(self.paths) == 1 else f"VOB {len(self.paths)} 本を、順につなぎます") \
            + "(目次を使わないので、チャプター・言語の名前・字幕は付きません)"
        return found


_VOB_NAME = re.compile(r"(VTS_\d\d)_([1-9])\.VOB", re.IGNORECASE)


def vob_group_name(paths):
    """出力するファイルの名前のもと。VTS_01_1.VOB〜VTS_01_3.VOB なら「VTS_01_1-3」、1本なら、そのファイルの名前"""
    stems = [os.path.splitext(os.path.basename(p))[0] for p in paths]
    matches = [_VOB_NAME.fullmatch(os.path.basename(p)) for p in paths]
    if len(paths) > 1 and all(matches):
        return f"{matches[0].group(1).upper()}_{matches[0].group(2)}-{matches[-1].group(2)}"
    return stems[0] if len(stems) == 1 else f"{stems[0]}-{stems[-1]}"


def group_vobs(paths):
    """
    選んだ VOB を、取り出す単位にまとめる。同じフォルダの VTS_01_1.VOB、VTS_01_2.VOB… は、番号の順につないで1本にする
    (DVD は、1つの映像を 1GB ごとに、こう分けて入れている)。それ以外の名前の VOB(メニューの VTS_01_0.VOB もふくむ)は、1本ずつ。
    戻り値: [[つなぐファイル…]…]
    """
    groups, order = {}, []
    for path in paths:
        match = _VOB_NAME.fullmatch(os.path.basename(path))
        key = (os.path.normcase(os.path.dirname(os.path.abspath(path))), match.group(1).upper()) if match else ("", os.path.normcase(os.path.abspath(path)))
        if key not in groups:
            groups[key] = []
            order.append(key)
        if path not in groups[key]:
            groups[key].append(path)
    return [sorted(groups[key], key=lambda p: os.path.basename(p).upper()) for key in order]


def open_source(path, vobs=None, should_stop=lambda: False, status=lambda text: None):
    if vobs:
        return VobSource(vobs)
    if os.path.isdir(path):
        return FolderSource(path)
    return VobSource([path]) if path.lower().endswith(".vob") else IsoSource(path, should_stop=should_stop, status=status)


def read_ranges(parts, ranges, should_stop=lambda: False, chunk=4 * 1024 * 1024):
    """
    つないだ VOB(parts)の中の、セクタの範囲 ranges = [(始まり, 終わり(ふくむ))…] を、順に読んで返す(少しずつ)。
    """
    handles = {}
    try:
        for first, last in ranges:
            position, left = first * SECTOR, (last - first + 1) * SECTOR
            for path, start, size in parts:
                if left <= 0:
                    break
                if position >= size:
                    position -= size
                    continue
                if path not in handles:
                    try:
                        handles[path] = open(path, "rb")
                    except OSError as e:
                        raise DvdError(f"入力を読めませんでした({os.path.basename(path)}): {e}")
                f = handles[path]
                f.seek(start + position)
                take = min(left, size - position)
                while take > 0:
                    if should_stop():
                        return
                    try:
                        data = f.read(min(chunk, take))
                    except OSError as e:
                        raise DvdError(f"入力を読めませんでした({os.path.basename(path)}): {e}")
                    if not data:
                        raise DvdError(f"入力が途中で終わっています({os.path.basename(path)})。ファイルが欠けているかもしれません")
                    take -= len(data)
                    left -= len(data)
                    yield data
                position = 0
            if left > 0:                                 # VOB が足りない(コピーできていないファイルがある)
                have = sum(size for _path, _start, size in parts)
                raise DvdShort(f"映像のファイル(VOB)が足りません。あるのは {have // 1048576:,} MB ぶんで、"
                               f"このタイトルは {(last + 1) * SECTOR // 1048576:,} MB の所まで使います")
    finally:
        for f in handles.values():
            f.close()


# ----------------------------------------------------------------------
# 時刻をつなぐ
# ----------------------------------------------------------------------
_TICKS = 1 << 33                      # DVD の時刻(1秒 = 90000)は、33ビットで1周する


def _stamp_get(b, at):
    return ((b[at] >> 1) & 7) << 30 | b[at + 1] << 22 | (b[at + 2] >> 1) << 15 | b[at + 3] << 7 | b[at + 4] >> 1


def _stamp_put(b, at, value):
    b[at] = (b[at] & 0xF1) | ((value >> 30) & 7) << 1
    b[at + 1] = (value >> 22) & 0xFF
    b[at + 2] = ((value >> 15) & 0x7F) << 1 | 1
    b[at + 3] = (value >> 7) & 0xFF
    b[at + 4] = (value & 0x7F) << 1 | 1


def continuous_time(chunks, info=None):
    """
    DVD の映像は、場面のかたまり(セル・VOB)ごとに、時刻が 0 に戻ることがある(録画機で作った DVD では、数分ごと)。
    そのまま ffmpeg に渡すと、戻るたびに ffmpeg が時刻を直そうとして、版によっては音がずれたり、処理が乱れたりする。
    そこで、渡す前に、時刻が1本につながるように書きかえる。

    しくみ: DVD は、0.5秒ほどのかたまり(VOBU)ごとに、先頭に案内のセクタ(NAV パック)があり、そのかたまりの絵が
    「いつから・いつまで」出るかが書いてある。前のかたまりの「いつまで」と、次の「いつから」が離れていたら、
    その差を、以後の映像・音声・字幕の時刻ぜんぶに足す(プレーヤーが、つなぎ目でやっているのと同じこと)。
    映像・音声・字幕に同じだけ足すので、音ずれは起きない。データの中身は、時刻のほかは変えない。
    info を渡すと、info["joins"] に、つないだ回数を、info["holes"] に、読めずに 0 で埋まっている区間の数を、
    info["lost"] に、その区間のセクタの合計を入れる。区間の数は、時刻のつなぎかたとは別に、続いている所を1つとして数える
    (区間のあとで時刻が戻っていても、区間がタイトルの終わりまで続いていても、1つ)。
    """
    offset, expected, joins, lost, holes, lost_total = 0, None, 0, 0, 0, 0
    in_hole = False
    for data in chunks:
        if len(data) % SECTOR:
            yield data                                   # セクタの区切りに合っていない(ふつうは無い)。さわらない
            continue
        block = None
        for o in range(0, len(data), SECTOR):
            if data[o + 3] != 0xBA or data[o:o + 3] != b"\x00\x00\x01":
                lost += 1                                # DVD のセクタの形をしていない = 読めずに 0 で埋まった所(傷)
                lost_total += 1
                if not in_hole:
                    holes += 1                           # 新しい区間の始まり(チャンクの切れ目をまたいでも、続きは数えない)
                    in_hole = True
                continue
            in_hole = False
            if data[o + 17] == 0xBB and data[o + 14:o + 17] == b"\x00\x00\x01":
                # 案内のセクタ: 00 00 01 BB(システムヘッダー)のあとに、00 00 01 BF(案内 PCI)が来る
                at = o + 20 + (data[o + 18] << 8 | data[o + 19])
                if data[at:at + 4] == b"\x00\x00\x01\xbf" and data[at + 6] == 0:
                    start = int.from_bytes(data[at + 19:at + 23], "big")
                    end = int.from_bytes(data[at + 23:at + 27], "big")
                    if expected is not None:
                        ahead = start + offset - expected
                        # 読めなかった所をはさんで、そのぶんだけ時刻が先へ進んでいるのは、ほんとうの空き。詰めずに、そのまま残す
                        # (詰めると、映像と音声が、傷のたびにずれていく)。目安は、失ったデータ 1秒 = 60KB 以上、として見る
                        real_gap = lost > 0 and 0 <= ahead <= lost * SECTOR * 90000 // 60000 + 90000
                        if not real_gap and abs(ahead) > 45000:         # 0.5秒より大きく飛んだ(場面のかたまりが変わって、時刻が戻った)
                            offset = expected - start
                            joins += 1
                    lost = 0
                    expected = end + offset
                continue
            if offset == 0 or data[o + 14:o + 17] != b"\x00\x00\x01":
                continue
            if block is None:
                block = bytearray(data)
            at = o + 14
            limit = o + SECTOR - 9
            while at < limit and block[at] == 0 and block[at + 1] == 0 and block[at + 2] == 1:
                kind = block[at + 3]
                length = block[at + 4] << 8 | block[at + 5]
                if (kind == 0xBD or 0xC0 <= kind <= 0xEF) and block[at + 6] & 0xC0 == 0x80:
                    flags = block[at + 7] >> 6
                    if flags >= 2:
                        _stamp_put(block, at + 9, (_stamp_get(block, at + 9) + offset) % _TICKS)
                    if flags == 3:
                        _stamp_put(block, at + 14, (_stamp_get(block, at + 14) + offset) % _TICKS)
                at += 6 + length
        yield bytes(block) if block is not None else data
    if info is not None:
        info["joins"], info["holes"], info["lost"] = joins, holes, lost_total


# ----------------------------------------------------------------------
# 目次(IFO)を読む
# ----------------------------------------------------------------------
def _bcd(value):
    return (value >> 4) * 10 + (value & 15)


def _cell_seconds(raw):
    """再生時間(4バイト。時・分・秒・コマ)を秒にする"""
    hours, minutes, seconds, frames = _bcd(raw[0]), _bcd(raw[1]), _bcd(raw[2]), _bcd(raw[3] & 0x3F)
    whole = hours * 3600 + minutes * 60 + seconds
    if raw[3] >> 6 == 1:                              # 25コマ(PAL)
        return whole + frames / 25
    return (whole * 30 + frames) * 1001 / 30000       # 30コマ(NTSC)。時計より少しだけ遅く進む


def _language(raw):
    code = raw.decode("ascii", errors="ignore").strip("\x00 ").lower()
    return LANGUAGES.get(code, "und")


def _palette_rgb(entry):
    """DVD の色(Y・Cr・Cb)を、RGB の 16進6桁にする"""
    y, cr, cb = entry[1] - 16, entry[2] - 128, entry[3] - 128
    rgb = (1.164 * y + 1.596 * cr, 1.164 * y - 0.813 * cr - 0.391 * cb, 1.164 * y + 2.018 * cb)
    return "".join(f"{max(0, min(255, int(round(v)))):02x}" for v in rgb)


def read_titles(source):
    """
    ディスクの中のタイトルの一覧。
    戻り値: [{"number", "vts", "duration", "chapters": [始まりの秒…], "ranges": [(セクタ, セクタ)…], "parts": VOB の場所,
              "audio": [{"id", "language", "codec", "channels"}…], "subs": [{"id", "language"}…], "palette": "色,色…",
              "aspect": "16:9" / "4:3", "standard": "NTSC" / "PAL", "angles": 数, "note": 文}…]
    """
    if isinstance(source, VobSource):
        return [source.title()]
    try:
        vmg = read_ifo(source, "VIDEO_TS.IFO", b"DVDVIDEO-VMG")
    except DvdError:
        # ディスクぜんたいの目次が使えない: 映像のファイルがある タイトルセットを、1本ずつ並べる
        found = []
        for vts in vts_numbers(source.files):
            number = len(found) + 1
            try:
                found.extend(_read_set_titles(source, vts, number))
            except DvdError as e:
                found.append({"number": number, "vts": vts, "duration": 0.0, "error": str(e)})
        if not found:
            raise
        return found
    table = struct.unpack_from(">I", vmg, 0xC4)[0] * SECTOR
    count = struct.unpack_from(">H", vmg, table)[0]
    sets, titles, raw_done = {}, [], set()
    for number in range(1, count + 1):
        entry = vmg[table + 8 + (number - 1) * 12: table + 8 + number * 12]
        if len(entry) < 12:
            break
        angles, vts, ttn, start_sector = entry[1], entry[6], entry[7], struct.unpack_from(">I", entry, 8)[0]
        try:
            if vts not in sets:
                sets[vts] = source.title_set(vts, start_sector)
            ifo, parts = sets[vts]
            title = _read_title(ifo, ttn)
        except (DvdError, struct.error, IndexError) as e:
            # 目次は使えないが、映像のファイルはある → VOB をそのままつないだ1本として出す(タイトルセットごとに1回)
            if vts in raw_done:
                continue
            try:
                titles.append(raw_title(source, vts, number))
                raw_done.add(vts)
            except DvdError as e2:
                titles.append({"number": number, "vts": vts, "duration": 0.0, "error": str(e2) or str(e) or "目次を読めませんでした"})
                raw_done.add(vts)
            continue
        title.update({"number": number, "vts": vts, "parts": parts, "angles": angles})
        if angles > 1:
            title["note"] = f"マルチアングル({angles})。1つめだけを取り出します"
        titles.append(title)
    return titles


def _read_set_titles(source, vts, number):
    """
    ディスクぜんたいの目次が無いとき: タイトルセットの目次が使えれば、その中のタイトルを、ぜんぶ(番号は number から)。
    タイトルを合わせても中身の大部分にならない(目次が中身と合わない)ときや、目次が使えないときは、VOB をそのままつないだ1本
    """
    try:
        ifo, parts = source.title_set(vts, 0)
        ptt = struct.unpack_from(">I", ifo, 0xC8)[0] * SECTOR
        count = struct.unpack_from(">H", ifo, ptt)[0]
        titles = []
        for ttn in range(1, min(count, 99) + 1):
            title = _read_title(ifo, ttn)
            title.update({"number": number + len(titles), "vts": vts, "parts": parts, "angles": 1})
            titles.append(title)
        whole = sum(size for _p, _s, size in parts) // SECTOR
        if titles and covered_sectors((r for t in titles for r in t["ranges"]), whole) >= whole * 0.9:
            return titles
    except (DvdError, struct.error, IndexError):
        pass
    return [_read_whole_set(source, vts, number)]


def covered_sectors(ranges, whole):
    """(最初, 最後) の区間の並びが、0〜whole-1 のうち何セクタを覆うか。重なりは1回だけ数える(区間のまま数えるので、
    目次の値がおかしくて区間がとても大きくても、メモリは使わない)"""
    total, reach = 0, 0
    for first, last in sorted((max(0, a), min(whole - 1, b)) for a, b in ranges):
        if last < first or last < reach:
            continue
        total += last - max(first, reach) + 1
        reach = last + 1
    return total


def _read_whole_set(source, vts, number):
    """ディスクぜんたいの目次が無いとき: タイトルセットの目次が使えれば、その1つめのタイトル。だめなら VOB をそのまま"""
    try:
        ifo, parts = source.title_set(vts, 0)
        title = _read_title(ifo, 1)
        title.update({"number": number, "vts": vts, "parts": parts, "angles": 1})
        whole = sum(size for _p, _s, size in parts) // SECTOR
        if sum(last - first + 1 for first, last in title["ranges"]) < whole * 0.9:
            return raw_title(source, vts, number)        # 1つめのタイトルが、中身の一部だけ → ぜんぶをつなぐほうにする
        return title
    except (DvdError, struct.error, IndexError):
        return raw_title(source, vts, number)


def _read_title(ifo, ttn):
    if ifo[:12] != b"DVDVIDEO-VTS":
        raise DvdError("タイトルセットの目次の中身が、DVD-Video のものではありません")
    video = ifo[0x200]
    aspect = "16:9" if (video >> 2) & 3 == 3 else "4:3"
    standard = "PAL" if (video >> 4) & 3 == 1 else "NTSC"
    # このタイトルの、チャプターの一覧(どの PGC の、何番めのプログラムか)
    ptt = struct.unpack_from(">I", ifo, 0xC8)[0] * SECTOR
    ptt_count, ptt_end = struct.unpack_from(">H2xI", ifo, ptt)
    if not 1 <= ttn <= ptt_count:
        raise DvdError("タイトルの番号が、目次にありません")
    begin = struct.unpack_from(">I", ifo, ptt + 8 + (ttn - 1) * 4)[0]
    finish = struct.unpack_from(">I", ifo, ptt + 8 + ttn * 4)[0] if ttn < ptt_count else ptt_end + 1
    parts_of_title = [struct.unpack_from(">HH", ifo, ptt + o) for o in range(begin, finish - 3, 4)]
    pgci = struct.unpack_from(">I", ifo, 0xCC)[0] * SECTOR
    pgc_count = struct.unpack_from(">H", ifo, pgci)[0]
    order = []
    for pgcn, _pgn in parts_of_title:
        if pgcn not in order and 1 <= pgcn <= pgc_count:
            order.append(pgcn)
    if not order:
        raise DvdError("タイトルの中身(PGC)が、目次にありません")
    offset_of, program_start, ranges, total = {}, {}, [], 0.0
    audio, subs, palette, skipped = None, None, "", False
    for pgcn in order:
        pgc = pgci + struct.unpack_from(">I", ifo, pgci + 8 + (pgcn - 1) * 8 + 4)[0]
        programs, cells = ifo[pgc + 2], ifo[pgc + 3]
        map_at, cell_at = struct.unpack_from(">H", ifo, pgc + 0xE6)[0], struct.unpack_from(">H", ifo, pgc + 0xE8)[0]
        entry_cells = [ifo[pgc + map_at + i] for i in range(programs)] if map_at else []
        offset_of[pgcn] = total
        for cell in range(1, cells + 1):
            if cell in entry_cells:
                program_start[(pgcn, entry_cells.index(cell) + 1)] = total
            raw = ifo[pgc + cell_at + (cell - 1) * 24: pgc + cell_at + cell * 24]
            if len(raw) < 24:
                break
            if (raw[0] >> 4) & 3 == 1 and (raw[0] >> 6) & 3 != 1:      # アングルのかたまりの、2つめより後ろ
                skipped = True
                continue
            total += _cell_seconds(raw[4:8])
            first, last = struct.unpack_from(">I", raw, 8)[0], struct.unpack_from(">I", raw, 20)[0]
            if ranges and ranges[-1][1] + 1 == first:
                ranges[-1] = (ranges[-1][0], last)
            else:
                ranges.append((first, last))
        if audio is None:                                # 音声・字幕・色は、最初の PGC のものを使う
            audio, subs = [], []
            audio_count = min(8, struct.unpack_from(">H", ifo, 0x202)[0])
            for k in range(audio_count):
                control = struct.unpack_from(">H", ifo, pgc + 0x0C + k * 2)[0]
                if not control & 0x8000:
                    continue
                attr = ifo[0x204 + k * 8: 0x204 + k * 8 + 8]
                codec = AUDIO_CODECS.get(attr[0] >> 5, "?")
                stream = (control >> 8) & 7
                wanted = {"AC3": 0x80, "DTS": 0x88, "LPCM": 0xA0, "MPEG": 0x1C0}.get(codec, 0x80) + stream
                audio.append({"id": wanted, "codec": codec, "channels": (attr[1] & 7) + 1,
                              "language": _language(attr[2:4]) if (attr[0] >> 2) & 3 == 1 else "und",
                              "commentary": attr[5] in (3, 4)})
            sub_count = min(32, struct.unpack_from(">H", ifo, 0x254)[0])
            for k in range(sub_count):
                control = struct.unpack_from(">I", ifo, pgc + 0x1C + k * 4)[0]
                if not control & 0x80000000:
                    continue
                attr = ifo[0x256 + k * 6: 0x256 + k * 6 + 6]
                stream = ((control >> 16) if aspect == "16:9" else (control >> 24)) & 0x1F
                if not any(s["id"] == 0x20 + stream for s in subs):
                    subs.append({"id": 0x20 + stream, "language": _language(attr[2:4]) if attr[0] & 3 == 1 else "und"})
            palette = ",".join(_palette_rgb(ifo[pgc + 0xA4 + i * 4: pgc + 0xA4 + i * 4 + 4]) for i in range(16))
    chapters = sorted({round(program_start[key], 3) for key in parts_of_title if key in program_start})
    if not chapters or chapters[0] > 0.5:
        chapters = [0.0] + chapters
    title = {"duration": total, "chapters": chapters, "ranges": ranges, "audio": audio or [], "subs": subs or [],
             "palette": palette, "aspect": aspect, "standard": standard}
    if skipped:
        title["note"] = "マルチアングル。1つめだけを取り出します"
    return title


def looks_scrambled(title, samples=24):
    """中身が暗号化(コピーガード)されているか。ところどころのセクタを見て、暗号化の印が立っていれば True"""
    sectors = sum(last - first + 1 for first, last in title["ranges"])
    if sectors <= 0:
        return False
    wanted, seen = {int(sectors * i / samples) for i in range(samples)}, 0
    for first, last in title["ranges"]:
        for sector in range(first, last + 1):
            if seen in wanted:
                try:
                    block = b"".join(read_ranges(title["parts"], [(sector, sector)]))
                except DvdError:
                    return False                         # VOB が足りない所。暗号化の判定は、読めた所までで
                if len(block) >= 24 and block[:4] == b"\x00\x00\x01\xba" and block[14:17] == b"\x00\x00\x01" \
                        and (block[17] == 0xBD or 0xC0 <= block[17] <= 0xEF) and (block[20] >> 4) & 3:
                    return True
            seen += 1
            if seen > max(wanted):
                return False
    return False


def available(chunks):
    """VOB が足りないときも、読める所までを返す(足りない所で、だまって終わる)"""
    try:
        yield from chunks
    except DvdShort:
        return


def mark_overlaps(titles):
    """
    中身が重なっているタイトルに、印を付ける。DVD の目次には、同じ映像を指すタイトルが、いくつも並んでいることがある
    (同じものが2回のっている・「ぜんぶ続けて」と「1話ずつ」の両方がある、など)。
      title["same_as"] = 番号 … 前に出てきたタイトルと、まったく同じ場所
      title["inside"]  = 番号 … もっと長いタイトルの一部(その長いタイトルを取り出せば、ふくまれる)
    """
    good = [t for t in titles if not t.get("error") and t.get("ranges")]

    def within(a, b):
        return all(any(first >= low and last <= high for low, high in b["ranges"]) for first, last in a["ranges"])
    for i, title in enumerate(good):
        for other in good[:i]:
            if other["vts"] == title["vts"] and other["ranges"] == title["ranges"] and "same_as" not in other:
                title["same_as"] = other["number"]
                break
    for title in good:
        if "same_as" in title:
            continue
        holders = [o for o in good if o is not title and o["vts"] == title["vts"] and "same_as" not in o
                   and title_bytes(o) > title_bytes(title) and within(title, o)]
        if holders:
            title["inside"] = max(holders, key=title_bytes)["number"]


def overlap_note(title):
    if "same_as" in title:
        return f"タイトル {title['same_as']} と同じ中身です"
    if "inside" in title:
        return f"タイトル {title['inside']} の一部です"
    return ""


def missing_note(title):
    """VOB が足りないタイトルなら、どこまで取り出せるかの文。足りていれば空"""
    have = sum(size for _path, _start, size in title["parts"])
    need_end = max((last + 1) * SECTOR for _first, last in title["ranges"]) if title["ranges"] else 0
    if need_end <= have:
        return ""
    total = title_bytes(title)
    got = sum(max(0, min(have, (last + 1) * SECTOR) - first * SECTOR) for first, last in title["ranges"])
    return f"映像のファイル(VOB)が足りません。全体の {got * 100 // max(1, total)}% まで取り出せます"


def probe_size(title, should_stop=lambda: False):
    """
    ffmpeg に、最初にどこまで調べさせるか(バイト数)。字幕は、最初に出てくる所まで読まないと、気づいてもらえないので、
    字幕の1つめが出てくる所を探す。戻り値: (バイト数, 見つかった字幕の id の集まり)
    """
    wanted = {s["id"] for s in title["subs"]}
    found, position, need = set(), 0, 0
    if wanted:
        for data in available(read_ranges(title["parts"], title["ranges"], should_stop)):
            for offset in range(0, len(data) - 23, SECTOR):
                if data[offset + 17] == 0xBD and data[offset + 14:offset + 17] == b"\x00\x00\x01":
                    at = offset + 23 + data[offset + 22]
                    if at < len(data) and data[at] in wanted and data[at] not in found:
                        found.add(data[at])
                        need = position + offset
            position += len(data)
            if found == wanted or position >= PROBE_MAX:
                break
    return max(PROBE_MIN, min(PROBE_MAX, need + 8 * 1024 * 1024)), found


def probe_streams(ffprobe, title, size, should_stop=lambda: False):
    """先頭の size バイトを ffprobe に流して、実際に入っているストリームを調べる。戻り値: [{"index", "id", "type", "codec"}…]"""
    cmd = [ffprobe, "-v", "error", "-probesize", str(size), "-analyzeduration", "600M", "-f", "mpeg", "-i", "pipe:0",
           "-show_entries", "stream=index,id,codec_type,codec_name", "-of", "json"]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    result = []

    def feed():
        sent = 0
        try:
            for data in continuous_time(read_ranges(title["parts"], title["ranges"], should_stop)):
                proc.stdin.write(data)
                sent += len(data)
                if sent >= size + 4 * 1024 * 1024:
                    break
        except (OSError, ValueError, DvdError):
            pass
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass
    feeder = threading.Thread(target=feed, daemon=True)
    feeder.start()
    out = proc.stdout.read().decode("utf-8", errors="replace")
    proc.wait()
    feeder.join(timeout=10)
    try:
        listed = json.loads(out or "{}").get("streams", [])
    except ValueError:
        listed = []
    for entry in listed:                                 # 名前つきで受けとる(並び順に頼らない)
        try:
            result.append({"index": int(entry["index"]), "codec": str(entry.get("codec_name") or ""),
                           "type": str(entry.get("codec_type") or ""), "id": int(str(entry.get("id") or "0"), 16)})
        except (KeyError, TypeError, ValueError):
            continue
    if not any(s["type"] == "video" for s in result):
        raise DvdError("映像が見つかりませんでした(中身を読めないか、DVD の形ではありません)")
    return result


# ----------------------------------------------------------------------
# 1つのタイトルを、ファイルにする
# ----------------------------------------------------------------------
def chapter_text(chapters, duration):
    """チャプターの一覧を、ffmpeg に渡す形(ffmetadata)にする"""
    lines = [";FFMETADATA1"]
    for number, start in enumerate(chapters, 1):
        end = chapters[number] if number < len(chapters) else max(duration, start + 0.5)
        lines += ["[CHAPTER]", "TIMEBASE=1/1000", f"START={int(start * 1000)}", f"END={int(end * 1000)}",
                  f"title=チャプター {number}"]
    return "\n".join(lines) + "\n"


def ivtc_usable(title):
    """「24コマに戻す」が使えるか(NTSC だけ。PAL は、もともと 25コマで、戻すものが無い)"""
    return title.get("standard") != "PAL"


def safe_name(name):
    """ファイル名に使えない字を _ にし、Windows で困る形(末尾の . や空白、CON などの名前)をさける"""
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name).strip(" .")
    if not name or name.split(".")[0].upper() in {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
                                                  *(f"LPT{i}" for i in range(1, 10))}:
        name = "DVD_" + name
    return name[:150]


def title_bytes(title):
    return sum(last - first + 1 for first, last in title["ranges"]) * SECTOR


def check_output(folder, title, mode):
    """出力先に書けるか・空きが足りそうかを、始める前に確かめる。だめなら DvdError"""
    try:
        handle, test = tempfile.mkstemp(prefix=".dvd_iso_", suffix=".tmp", dir=folder)
        os.close(handle)
        os.remove(test)
    except OSError as e:
        raise DvdError(f"出力先に書きこめません: {e}")
    try:
        free = shutil.disk_usage(folder).free
    except OSError:
        return
    need = title_bytes(title) if mode == MODE_COPY else title_bytes(title) // 3      # エンコードするときは、目安
    if free < need + 64 * 1024 * 1024:
        raise DvdError(f"出力先の空きが足りません(空き {free // 1048576:,} MB / 必要な目安 {need // 1048576:,} MB)")


def video_args(mode, title, encoder_args, repair=False):
    aspect = ["-aspect", title["aspect"]] if title.get("aspect") else []     # 目次が無いときは、映像に書いてある形のまま
    if mode == MODE_COPY:
        return ["-c:v", "copy"] + aspect
    if mode == MODE_IVTC and ivtc_usable(title):
        chain, rate = "fieldmatch,bwdif=mode=send_frame:deint=interlaced,decimate", "24000/1001"
    else:
        chain, rate = "bwdif=mode=send_frame:deint=interlaced", ""
    source_rate = {"NTSC": "30000/1001", "PAL": "25"}.get(title.get("standard"), "")
    fixed = []
    if repair and source_rate:
        # コマの数を一定にする。絵が抜けた所は、先に、前のコマをくり返して埋めておく(埋めずに「24コマに戻す」と、抜けたぶん短くなる)。
        # 1秒あたりのコマ数が途中で変わらないファイルになる
        chain = f"fps={source_rate}," + chain + (f",fps={rate}" if rate else "")
        fixed = ["-fps_mode", "cfr"]
    return ["-vf", chain] + fixed + aspect + list(encoder_args) + ["-pix_fmt", "yuv420p"]


def unique_path(path):
    """同じ名前のファイルがあれば、「名前 (2)」…にする(上書きしない)"""
    if not os.path.exists(path):
        return path
    base, ext = os.path.splitext(path)
    number = 2
    while os.path.exists(f"{base} ({number}){ext}"):
        number += 1
    return f"{base} ({number}){ext}"


def encode_title(ffmpeg, ffprobe, title, dst, mode, encoder_args, to_aac=False, display_name="",
                 progress=lambda f: None, log=lambda s: None, should_stop=lambda: False, on_process=lambda p: None,
                 status=lambda s: None, repair=False):
    """
    タイトル1つを dst(.mkv / .mp4)にする。できたファイルの場所を返す。できなければ DvdError。
    作りかけは「名前.part」に書き、最後まで行ったときだけ、本当の名前にする。
    """
    container = "mp4" if dst.lower().endswith(".mp4") and mode != MODE_COPY else "mkv"
    size, _found = probe_size(title, should_stop)
    if should_stop():
        raise DvdError("中止しました")
    streams = probe_streams(ffprobe, title, size, should_stop)
    by_id = {s["id"]: s for s in streams}
    video = next(s for s in streams if s["type"] == "video")
    audio = [(by_id[a["id"]], a) for a in title["audio"] if by_id.get(a["id"], {}).get("type") == "audio"]
    matched = {stream["index"] for stream, _info in audio}
    audio += [(s, {"language": "und", "codec": s["codec"], "commentary": False})     # 目次に無い・番号が合わない音声も、落とさない
              for s in streams if s["type"] == "audio" and s["index"] not in matched]
    if mode == MODE_IVTC and not ivtc_usable(title):
        log("この DVD は PAL(25コマ)なので、「24コマに戻す」は使えません。「ふつう」でエンコードします")
    subs = [(by_id[x["id"]], x) for x in title["subs"] if by_id.get(x["id"], {}).get("type") == "subtitle"] \
        if container == "mkv" else []
    missing = len(title["subs"]) - len(subs) if container == "mkv" else 0
    if missing:
        log(f"字幕 {missing} 本は、見つからなかったので入れません(かなり後ろで初めて出てくる字幕は、拾えないことがあります)")
    handle, chapter_file = tempfile.mkstemp(prefix="dvd_iso_", suffix=".txt")
    tmp, feed_error = None, []
    try:
        # 作りかけの名前は、ほかと重ならないものにする(同じ名前の出力が、同時に走っても、ぶつからない)
        part_handle, tmp = tempfile.mkstemp(prefix=os.path.basename(dst) + ".", suffix=".part", dir=os.path.dirname(dst) or ".")
        os.close(part_handle)
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as f:
            f.write(chapter_text(title["chapters"] if len(title["chapters"]) > 1 else [], title["duration"]))
        cmd = [ffmpeg, "-hide_banner", "-loglevel", "warning", "-nostdin", "-y", "-nostats", "-progress", "pipe:1",
               "-probesize", str(size), "-analyzeduration", "600M"]
        repair = repair and mode != MODE_COPY
        # 傷のあるディスク用: 壊れたコマ・壊れた音は、止まらずに捨てて先へ進む
        cmd += ["-fflags", "+genpts+discardcorrupt", "-err_detect", "ignore_err"] if repair else ["-fflags", "+genpts"]
        if subs:
            cmd += ["-palette", title["palette"]]         # 字幕の色(DVD の目次に書いてある16色)
        # -thread_queue_size: 入力が2つ(映像と、チャプターの一覧)あると、ffmpeg は入力ごとに読む係を立てて、少しずつ受けわたす。
        # その受けわたしの枠が小さいままだと、無変換でも、何十倍も時間がかかる(測ったら、490MB で 31秒 → 1秒)
        cmd += ["-thread_queue_size", "4096", "-f", "mpeg", "-i", "pipe:0", "-f", "ffmetadata", "-i", chapter_file,
                "-map", f"0:{video['index']}"]
        for stream, _info in audio + subs:
            cmd += ["-map", f"0:{stream['index']}"]
        # 傷のあるディスク用で mp4 にするときは、チャプターを付けない(mp4 のチャプターは、編集ソフトがつまずくことがあるので、素直な形にする)
        cmd += ["-map_metadata", "-1", "-map_chapters", "-1" if repair and container == "mp4" else "1"]
        cmd += video_args(mode, title, encoder_args, repair)
        for number, (stream, info) in enumerate(audio):
            if repair:
                # 音が抜けた所には無音を入れて、映像と長さをそろえる(編集ソフトや mp4 は、時刻のとびに弱いので)
                cmd += [f"-filter:a:{number}", "aresample=async=1:first_pts=0", f"-c:a:{number}", "aac", f"-b:a:{number}", "192k"]
            elif to_aac and mode != MODE_COPY:
                cmd += [f"-c:a:{number}", "aac", f"-b:a:{number}", "192k"]
            elif stream["codec"].startswith("pcm"):       # DVD の LPCM は、そのままでは入れられないので、形だけ変える
                cmd += [f"-c:a:{number}"] + (["flac"] if container == "mkv" else ["aac", f"-b:a:{number}", "256k"])
            else:
                cmd += [f"-c:a:{number}", "copy"]
            cmd += [f"-metadata:s:a:{number}", f"language={info['language']}"]
            if info.get("commentary"):
                cmd += [f"-metadata:s:a:{number}", "title=コメンタリー"]
        if audio:
            cmd += ["-disposition:a:0", "default"]
        for number, (_stream, info) in enumerate(subs):
            cmd += [f"-c:s:{number}", "dvdsub", f"-metadata:s:s:{number}", f"language={info['language']}",
                    f"-disposition:s:{number}", "0"]
        if display_name:
            cmd += ["-metadata", f"title={display_name}"]
        cmd += ["-max_muxing_queue_size", "4096", "-f", "matroska" if container == "mkv" else "mp4"]
        if container == "mp4":
            cmd += ["-movflags", "+faststart"]
        cmd.append(tmp)
        errors = []
        total = max(1, title_bytes(title))
        state = {"fed": 0, "active": time.monotonic(), "out": 0.0, "stalled": False, "shown": 0.0, "logged": 0, "last": ""}
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                creationflags=_NO_WINDOW)
        on_process(proc)

        def feed():
            try:
                for data in continuous_time(read_ranges(title["parts"], title["ranges"], should_stop, chunk=1024 * 1024), state):
                    proc.stdin.write(data)
                    state["fed"] += len(data)
                    state["active"] = time.monotonic()    # ffmpeg が受けとった = 進んでいる
            except DvdShort as e:
                state["short"] = str(e)                   # VOB が足りない: 読めた所までで、ファイルにする
            except DvdError as e:
                feed_error.append(str(e))                 # ISO・VOB を読めなかった(あとで、理由として出す)
            except (OSError, ValueError):
                pass                                      # ffmpeg が先に終わった・止められた
            finally:
                try:
                    proc.stdin.close()
                except OSError:
                    pass

        def read_errors():
            for raw in proc.stderr:
                line = raw.decode("utf-8", errors="replace").rstrip()
                errors.append(line)
                if DECODE_DAMAGE.search(line):
                    state["damage"] = state.get("damage", 0) + 1
                key = re.sub(r"[0-9]+", "#", line)[:60]
                if line.strip() and state["logged"] < 40 and key != state["last"]:    # 手がかりになるので、出たときにログへ(多すぎない程度に)
                    state["logged"] += 1
                    state["last"] = key
                    log("ffmpeg: " + line[:300])

        def watch():
            while proc.poll() is None:
                time.sleep(2)
                if time.monotonic() - state["active"] > STALL_SECONDS and not should_stop():
                    state["stalled"] = True
                    try:
                        proc.kill()
                    except OSError:
                        pass
                    return

        def report():
            now = time.monotonic()
            if now - state["shown"] < 0.5:
                return
            state["shown"] = now
            progress(min(1.0, state["fed"] / total))      # 進みぐあいは、読みこんだ量で出す(時刻の乱れに左右されない)
            status(f"読みこみ {state['fed'] // 1048576:,} / {total // 1048576:,} MB・できた分 {time_text(state['out'])}")

        threading.Thread(target=feed, daemon=True).start()
        reader = threading.Thread(target=read_errors, daemon=True)
        reader.start()
        threading.Thread(target=watch, daemon=True).start()
        for raw in proc.stdout:
            if should_stop():
                proc.kill()
                break
            text = raw.decode("ascii", errors="replace").strip()
            if text.startswith("out_time_ms="):
                try:
                    out = int(text.split("=", 1)[1]) / 1_000_000
                except ValueError:
                    continue
                if out > state["out"]:
                    state["out"] = out
                    state["active"] = time.monotonic()
                report()
        proc.wait()
        reader.join(timeout=10)                           # エラーの文を、最後まで受けとってから見る
        if should_stop():
            raise DvdError("中止しました")
        if state["stalled"]:
            tail = [x for x in errors if x.strip()][-2:]
            raise DvdError(f"ffmpeg が {STALL_SECONDS} 秒間 進まなかったので、止めました(入力の {state['fed'] // 1048576:,} / "
                           f"{total // 1048576:,} MB、{time_text(state['out'])} の所)" + (": " + " / ".join(tail) if tail else ""))
        if feed_error:
            raise DvdError(feed_error[0])
        title["short"] = state.get("short", "")
        title["damaged"] = False
        if title["short"]:
            log("途中までしか取り出せませんでした: " + title["short"])
        if state.get("lost"):
            log(f"読めずに 0 で埋まっている所が {state['holes']} か所(あわせて {state['lost'] * SECTOR / 1048576:,.2f} MB)ありました。"
                + ("壊れたコマ・音は捨てて、絵と音の長さをそろえました" if repair else
                   "そこでは、絵や音が乱れます。編集ソフトや mp4 で困るときは、「傷のあるディスク用」にチェックを入れて、エンコードしなおしてください"))
            title["damaged"] = True
        if state.get("damage") and mode != MODE_COPY:
            # セクタの形はそろっている(0 で埋まってはいない)が、映像の中身が壊れている所。読めたはずの所の乱れや、
            # 元の記録そのものの乱れ。「読めずに 0 で埋まっている所」とは別に出す
            if state.get("lost"):
                log(f"映像のデータが壊れていて、絵が乱れる所がありました(ffmpeg の知らせ {state['damage']:,} 回。"
                    "0 で埋まっている所の前後で出たものも、ふくみます)")
            else:
                log(f"映像のデータが壊れていて、絵が乱れる所がありました(ffmpeg の知らせ {state['damage']:,} 回)。"
                    "読めずに 0 になった所は無いので、ディスクに記録されている中身そのものの乱れかもしれません")
            title["damaged"] = True
        if state.get("joins"):
            log(f"時刻が途中で 0 に戻る所が {state['joins']} か所あったので、1本につないでから渡しました")
        if proc.returncode != 0 or not os.path.isfile(tmp) or os.path.getsize(tmp) == 0:
            tail = [x for x in errors if x.strip()][-3:]
            raise DvdError("ffmpeg が失敗しました: " + (" / ".join(tail) or f"終了コード {proc.returncode}"))
        final = unique_path(dst if container != "mkv" or dst.lower().endswith(".mkv") else os.path.splitext(dst)[0] + ".mkv")
        os.replace(tmp, final)
        progress(1.0)                                     # 最後のひと目盛りまで進める
        return final
    except OSError as e:
        raise DvdError(f"書きこめませんでした: {e}")
    finally:
        for leftover in (chapter_file, tmp):
            try:
                if leftover and os.path.exists(leftover):
                    os.remove(leftover)                   # 作りかけと、チャプターの一時ファイルは残さない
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


def output_name(source, title, selected):
    """
    出力するファイルの名前(拡張子なし)。selected = 同じ ISO・フォルダで、いっしょに取り出すタイトルの一覧
      ・「出力名を決める」で決めたとき、または ISO のとき: その名前(いくつも取り出すときは _T01、_T02…)
      ・VIDEO_TS フォルダのとき: 元の VOB の名前から。VTS_06_1 / 3本をつないだなら VTS_01_1-3
        (同じ VOB の組から、いくつも取り出すときは、さらに _T01…)
    """
    if source.get("named") or os.path.isfile(source["path"]):
        name = source["name"] + (f"_T{title['number']:02d}" if len(selected) > 1 else "")
    else:
        count = len(title["parts"])
        name = f"VTS_{title['vts']:02d}_1" + (f"-{count}" if count > 1 else "")
        if sum(1 for other in selected if other["vts"] == title["vts"]) > 1:
            name += f"_T{title['number']:02d}"
    return safe_name(name)


def stream_summary(title):
    audio = " / ".join(f"{LANGUAGE_NAMES.get(a['language'], a['language'])} {a['codec']} {a['channels']}ch"
                       + ("(コメンタリー)" if a.get("commentary") else "") for a in title["audio"]) or "なし"
    subs = "・".join(LANGUAGE_NAMES.get(s["language"], s["language"]) for s in title["subs"]) or "なし"
    return audio, subs


# ----------------------------------------------------------------------
# 画面
# ----------------------------------------------------------------------
WINDOW_TITLE = "DVD の ISO をエンコードする"
INTRO = ("DVD の ISO(または VIDEO_TS フォルダ)から、タイトルを選んで mkv / mp4 にします。ISO は、そのまま読みます(マウントも展開も要りません。元のファイルは変更しません)。\n"
         "最初から、ぜんぶのタイトルにチェックが入ります(ほかと同じ中身のものは除く)。要らないものは、行をダブルクリック(またはスペースキー)で外してください。")
WRAP = 1040
CHECK_ON, CHECK_OFF = "✔", "—"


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


def _make_window_class(tk, ttk, messagebox, filedialog, simpledialog):
    class DvdWindow(tk.Toplevel):
        def __init__(self, host, app_module):
            super().__init__(host.app)
            self.host, self.app_module = host, app_module
            self.title(WINDOW_TITLE)
            self.geometry("1120x670")
            self.minsize(900, 460)
            self._queue = queue.Queue()
            self._worker = None                    # 本体は、閉じるときにこの2つ(_worker / _request_stop)を見る
            self._stop = False
            self._proc = None
            self._closed = False
            self.sources = []                      # [{"path", "name", "titles": [...], "state"}]
            settings = host.settings
            self.status_var = tk.StringVar(value="ISO・VIDEO_TS フォルダ・VOB のどれかを足してください")
            self.hint_var = tk.StringVar(value="")
            mode = str(settings.get(SETTINGS_PREFIX + "mode", MODE_DEINT))
            self.mode_var = tk.StringVar(value=mode if mode in (MODE_DEINT, MODE_IVTC, MODE_COPY) else MODE_DEINT)
            self.container_var = tk.StringVar(value="mp4" if settings.get(SETTINGS_PREFIX + "container") == "mp4" else "mkv")
            self.aac_var = tk.BooleanVar(value=bool(settings.get(SETTINGS_PREFIX + "aac", False)))
            try:
                qp = int(settings.get(SETTINGS_PREFIX + "qp", DEFAULT_QP))
            except (TypeError, ValueError):
                qp = DEFAULT_QP
            self.qp_var = tk.IntVar(value=max(10, min(40, qp)))
            self.out_var = tk.StringVar(value=str(settings.get(SETTINGS_PREFIX + "out", "") or ""))

            ttk.Label(self, padding=(10, 10, 10, 4), wraplength=WRAP, justify="left", text=INTRO).pack(fill=tk.X)
            box = ttk.LabelFrame(self, text="映像の処理", padding=(8, 4))
            box.pack(fill=tk.X, padx=10, pady=(2, 0))
            for value, label in MODE_LABELS:
                ttk.Radiobutton(box, text=label, value=value, variable=self.mode_var,
                                command=self._on_mode).pack(side=tk.LEFT, padx=(0, 14))
            row = ttk.Frame(self, padding=(10, 6, 10, 0))
            row.pack(fill=tk.X)
            ttk.Label(row, text="ファイルの形:").pack(side=tk.LEFT)
            self.container_box = ttk.Combobox(row, textvariable=self.container_var, values=("mkv", "mp4"), width=5, state="readonly")
            self.container_box.pack(side=tk.LEFT, padx=(4, 0))
            ttk.Label(row, text="(字幕は mkv のときだけ入ります)", foreground="#666666").pack(side=tk.LEFT, padx=(4, 0))
            ttk.Label(row, text="画質(QP。小さいほどきれいで大きい):").pack(side=tk.LEFT, padx=(18, 0))
            self.qp_box = ttk.Spinbox(row, from_=10, to=40, width=4, textvariable=self.qp_var)
            self.qp_box.pack(side=tk.LEFT, padx=(4, 0))
            self.aac_check = ttk.Checkbutton(row, text="音声を AAC にする(チェックなし = DVD の音声のまま)", variable=self.aac_var)
            self.aac_check.pack(side=tk.LEFT, padx=(18, 0))
            row = ttk.Frame(self, padding=(10, 4, 10, 0))
            row.pack(fill=tk.X)
            self.repair_var = tk.BooleanVar(value=bool(settings.get(SETTINGS_PREFIX + "repair", False)))
            self.repair_check = ttk.Checkbutton(
                row, variable=self.repair_var,
                text="傷のあるディスク用(壊れたコマ・音は捨てて、絵と音の長さをそろえる。編集ソフトや mp4 で開けるファイルにします。音声は AAC になります)")
            self.repair_check.pack(side=tk.LEFT)
            row = ttk.Frame(self, padding=(10, 6, 10, 0))
            row.pack(fill=tk.X)
            ttk.Label(row, text="出力先(空 = ISO と同じフォルダ):").pack(side=tk.LEFT)
            ttk.Entry(row, textvariable=self.out_var).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(6, 0))
            ttk.Button(row, text="選ぶ...", command=self._choose_out).pack(side=tk.LEFT, padx=(6, 0))

            mid = ttk.Frame(self, padding=(10, 6))
            mid.pack(fill=tk.BOTH, expand=True)
            columns = (("check", "取り出す", 70), ("length", "長さ", 70), ("chapters", "チャプター", 70), ("video", "映像", 90),
                       ("audio", "音声", 230), ("subs", "字幕", 100), ("state", "状態", 260))
            self.tree = ttk.Treeview(mid, columns=[c[0] for c in columns], show="tree headings", selectmode="extended")
            self.tree.heading("#0", text="ISO / タイトル")
            self.tree.column("#0", width=220, anchor="w")
            for key, label, width in columns:
                self.tree.heading(key, text=label)
                self.tree.column(key, width=width, anchor="w")
            scroll = ttk.Scrollbar(mid, orient="vertical", command=self.tree.yview)
            self.tree.configure(yscrollcommand=scroll.set)
            self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
            scroll.pack(side=tk.LEFT, fill=tk.Y)
            self.tree.tag_configure("ok", background="#c6efce", foreground="#006100")
            self.tree.tag_configure("ng", background="#ffc7ce", foreground="#9c0006")
            self.tree.tag_configure("off", foreground="#888888")
            self.tree.tag_configure("warn", background="#ffeb9c", foreground="#7f6000")
            self.tree.bind("<Double-Button-1>", lambda e: self._toggle())
            self.tree.bind("<space>", lambda e: (self._toggle(), "break")[1])
            enable_range_keys(self.tree)
            ttk.Label(self, textvariable=self.hint_var, padding=(10, 0), foreground="#666666",
                      wraplength=WRAP, justify="left").pack(fill=tk.X)

            ops = ttk.Frame(self, padding=(10, 6))
            ops.pack(fill=tk.X)
            self.iso_button = ttk.Button(ops, text="ISO を選ぶ...", command=self._choose_iso)
            self.iso_button.pack(side=tk.LEFT)
            self.folder_button = ttk.Button(ops, text="VIDEO_TS フォルダを選ぶ...", command=self._choose_folder)
            self.folder_button.pack(side=tk.LEFT, padx=(6, 0))
            self.vob_button = ttk.Button(ops, text="VOB を選ぶ...", command=self._choose_vob)
            self.vob_button.pack(side=tk.LEFT, padx=(6, 0))
            self.toggle_button = ttk.Button(ops, text="選んだ行のチェックを切りかえる", command=self._toggle)
            self.toggle_button.pack(side=tk.LEFT, padx=(6, 0))
            self.name_button = ttk.Button(ops, text="出力名を決める...", command=self._rename)
            self.name_button.pack(side=tk.LEFT, padx=(6, 0))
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

        # ---- 部品
        def _busy(self):
            return self._worker is not None and self._worker.is_alive()

        def _on_mode(self):
            copy = self.mode_var.get() == MODE_COPY
            self.container_box.configure(state="disabled" if copy else "readonly")
            self.qp_box.state(["disabled" if copy else "!disabled"])
            self.aac_check.state(["disabled" if copy else "!disabled"])
            self.repair_check.state(["disabled" if copy else "!disabled"])

        def _checked(self):
            return [(n, k) for n, source in enumerate(self.sources) for k, title in enumerate(source["titles"])
                    if title.get("checked") and not title.get("done") and not title.get("error")]

        def _update_buttons(self):
            busy = self._busy()
            for button in (self.iso_button, self.folder_button, self.vob_button, self.toggle_button, self.clear_button,
                           self.name_button):
                button.state(["disabled" if busy else "!disabled"])
            self.start_button.state(["disabled" if busy or not self._checked() else "!disabled"])
            self.stop_button.state(["!disabled" if busy else "disabled"])

        def _refresh_source(self, n):
            source = self.sources[n]
            iid = f"s{n}"
            if self.tree.exists(iid):
                self.tree.delete(*self.tree.get_children(iid))
                self.tree.item(iid, text=self._source_label(source), values=("", "", "", "", "", "", self._source_state(source)),
                               tags=(("ng",) if source.get("failed") else ()))
            else:
                self.tree.insert("", tk.END, iid=iid, text=self._source_label(source),
                                 open=True, values=("", "", "", "", "", "", self._source_state(source)),
                                 tags=(("ng",) if source.get("failed") else ()))
            for k, title in enumerate(source["titles"]):
                self._put_title(n, k, title)

        def _put_title(self, n, k, title):
            iid = f"s{n}t{k}"
            if title.get("error"):
                values, tags = ("", "", "", "", "", "", "読めません: " + title["error"]), ("ng",)
            else:
                audio, subs = stream_summary(title)
                tag = title.get("tag") or ("" if title.get("checked") else "off")
                values = (CHECK_ON if title.get("checked") else CHECK_OFF,
                          time_text(title["duration"]) if title["duration"] > 0 else "不明", len(title["chapters"]),
                          f"{title['aspect']} {title['standard']}".strip() or "(目次なし)",
                          "(目次なし)" if title.get("raw") else audio, "(目次なし)" if title.get("raw") else subs, title.get("state") or title.get("note", ""))
                tags = (tag,) if tag else ()
            if self.tree.exists(iid):
                self.tree.item(iid, values=values, tags=tags)
            else:
                self.tree.insert(f"s{n}", tk.END, iid=iid, text=f"タイトル {title['number']}", values=values, tags=tags)

        @staticmethod
        def _source_label(source):
            vobs = source.get("vobs")
            if vobs and len(vobs) > 1:
                return f"{os.path.basename(vobs[0])} 〜 {os.path.basename(vobs[-1])}({len(vobs)} 本)"
            return os.path.basename(source["path"].rstrip("\\/")) or source["path"]

        def _source_state(self, source):
            text = source.get("state", "")
            if not source.get("titles"):
                return text
            if source.get("named") or os.path.isfile(source["path"]):
                return text + f" / 出力名: {source['name']}"
            return text + " / 出力名: VOB の名前から(VTS_01_1-3 のように)"

        def _rename(self):
            """選んでいる ISO・フォルダ(または、その中のタイトル)の、出力するファイルの名前を決める"""
            if self._busy():
                return
            chosen = self.tree.selection()
            m = re.match(r"s(\d+)", chosen[0]) if chosen else None
            if not m and len(self.sources) == 1:
                m = re.match(r"s(\d+)", "s0")
            if not m or int(m.group(1)) >= len(self.sources):
                messagebox.showinfo(WINDOW_TITLE, "先に、一覧で ISO(またはフォルダ)の行を選んでください。", parent=self)
                return
            n = int(m.group(1))
            source = self.sources[n]
            name = simpledialog.askstring(
                WINDOW_TITLE, "出力するファイルの名前(拡張子なし)を入れてください。\n"
                "タイトルをいくつも取り出すときは、うしろに _T01、_T02… が付きます。",
                initialvalue=source.get("name", ""), parent=self)
            if name is None:
                return
            name = safe_name(name.strip())
            source["name"], source["named"] = name, True
            self._refresh_source(n)

        def _toggle(self):
            if self._busy():
                return
            for iid in self.tree.selection():
                m = re.fullmatch(r"s(\d+)t(\d+)", iid)
                if not m:
                    continue
                n, k = int(m.group(1)), int(m.group(2))
                title = self.sources[n]["titles"][k]
                if title.get("error"):
                    continue
                title["checked"] = not title.get("checked")
                title["done"], title["state"], title["tag"] = False, "", ""
                self._put_title(n, k, title)
            self._update_buttons()

        def _setup_dnd(self):
            """ドラッグ&ドロップ(本体のツールの画面と同じく、tkinterdnd2 が入っているときだけ使える)"""
            try:
                from tkinterdnd2 import TkinterDnD, DND_FILES  # type: ignore
                TkinterDnD._require(self)
                self.tree.drop_target_register(DND_FILES)
                self.tree.dnd_bind("<<Drop>>", self._on_drop)
                self.hint_var.set("一覧に ISO・VIDEO_TS フォルダ・VOB をドラッグ&ドロップしても追加できます")
            except Exception:  # noqa: BLE001
                self.hint_var.set("ドラッグ&ドロップを使うには、コマンドプロンプトで  pip install tkinterdnd2  を実行して"
                                  "再起動してください(使わなくても、「ISO を選ぶ」から追加できます)")

        def _on_drop(self, event):
            try:
                dropped = list(self.tk.splitlist(event.data))
            except tk.TclError:
                dropped = [event.data]
            self.add_paths(dropped)

        def _choose_iso(self):
            chosen = filedialog.askopenfilenames(parent=self, title="DVD の ISO を選ぶ(複数選べます)",
                                                 filetypes=[("ISO", "*.iso *.img"), ("すべてのファイル", "*.*")])
            self.add_paths(list(chosen or ()))

        def _choose_vob(self):
            chosen = filedialog.askopenfilenames(
                parent=self, title="VOB を選ぶ(複数選べます。VTS_01_1.VOB、VTS_01_2.VOB… は、つないで1本にします)",
                filetypes=[("VOB", "*.vob"), ("すべてのファイル", "*.*")])
            self.add_paths(list(chosen or ()))

        def _choose_folder(self):
            chosen = filedialog.askdirectory(parent=self, title="VIDEO_TS フォルダ(または、その1つ上のフォルダ)を選ぶ")
            if chosen:
                self.add_paths([chosen])

        def _choose_out(self):
            chosen = filedialog.askdirectory(parent=self, title="出力先のフォルダを選ぶ",
                                             initialdir=self.out_var.get().strip() or None)
            if chosen:
                self.out_var.set(os.path.normpath(chosen))

        def add_paths(self, paths):
            if self._busy():
                return
            known = {os.path.normcase(os.path.abspath(s["path"])): n for n, s in enumerate(self.sources)}
            todo = []
            paths = [os.path.normpath(str(path)) for path in paths]
            paths = [path for path in paths if os.path.exists(path)]
            vob_files = [path for path in paths if os.path.isfile(path) and path.lower().endswith(".vob")]
            # VOB は、つなぐ単位にまとめてから足す(VTS_01_1.VOB + VTS_01_2.VOB → 1つ)。ほかは、1つずつ
            entries = [(path, None) for path in paths if path not in vob_files] + [(group[0], group) for group in group_vobs(vob_files)]
            for path, vobs in entries:
                key = os.path.normcase(os.path.abspath(path))
                if key in known:
                    # もう一覧にある場所を、もう一度選んだ: 中身を読みなおす(ディスクを入れかえた・取り出しなおしたい、など)
                    n = known[key]
                    if n not in todo:
                        self.sources[n].update({"titles": [], "state": "中身を調べなおしています...", "failed": False,
                                                "vobs": vobs})
                        self._refresh_source(n)
                        todo.append(n)
                    continue
                known[key] = len(self.sources)
                self.sources.append({"path": path, "name": "", "titles": [], "state": "中身を調べています...", "vobs": vobs})
                self._refresh_source(len(self.sources) - 1)
                todo.append(len(self.sources) - 1)
            if not todo:
                return
            self.progress.configure(value=0)
            self._stop = False
            self._worker = threading.Thread(target=self._work_load, args=(todo,), daemon=True)
            self._worker.start()
            self._update_buttons()

        def _work_load(self, todo):
            for n in todo:
                if self._stop:
                    break
                path = self.sources[n]["path"]
                try:
                    source = open_source(path, self.sources[n].get("vobs"), should_stop=lambda: self._stop,
                                         status=lambda text: self._queue.put(("status", text)))
                    titles = [t for t in read_titles(source) if t.get("error") or t.get("raw") or t["duration"] >= TITLE_MIN_SEC]
                    good = [t for t in titles if not t.get("error")]
                    for title in good:
                        if looks_scrambled(title):
                            title["error"] = "コピーガードがかかっています(暗号化されているので、読めません)"
                    good = [t for t in titles if not t.get("error")]
                    mark_overlaps(titles)
                    for title in good:
                        if getattr(source, "carve_notes", None) and title.get("vts") in source.carve_notes:
                            found = source.carve_notes[title["vts"]]
                            if title.get("raw"):
                                # 目次の無い1本: 長さは、ナビ用のパックの時刻を足したもの(読めた所の分)
                                title["duration"] = found.get("seconds") or title["duration"]
                                title["note"] = ""
                            title["note"] = " / ".join(x for x in (carve_note(found), title.get("note", "")) if x)
                    for title in good:
                        notes = [n for n in (overlap_note(title), missing_note(title), title.get("note", "")) if n]
                        if notes:
                            title["note"] = " / ".join(notes)
                    for title in good:                   # 最初から、ぜんぶにチェック(同じ中身が2回のっているものだけ、外しておく)
                        title["checked"] = "same_as" not in title
                    state = f"タイトル {len(good)} 本" if good else "取り出せるタイトルがありません"
                    update = {"name": source.name, "titles": titles, "state": state, "failed": not good}
                except DvdError as e:
                    if self._stop:
                        update = {"state": "中止しました(もう一度選ぶと、読みなおします)", "failed": True}
                    else:
                        update = {"state": "読めませんでした: " + str(e), "failed": True}
                except Exception as e:  # noqa: BLE001
                    update = {"state": f"読めませんでした: {type(e).__name__}: {e}", "failed": True}
                self.host.log(LOG_PREFIX + f"{path}: {update['state']}")
                self._queue.put(("source", n, update))
            self._queue.put(("status", "取り出すタイトルにチェックを入れて、「開始」を押してください"))

        def _clear(self):
            if self._busy():
                return
            self.sources = []
            self.tree.delete(*self.tree.get_children())
            try:
                while True:
                    self._queue.get_nowait()             # 前の処理の、まだ画面に出していない知らせは捨てる
            except queue.Empty:
                pass
            self.progress.configure(value=0)
            self._update_buttons()

        # ---- エンコード
        def _start(self):
            if self._busy():
                return
            todo = self._checked()
            if not todo:
                return
            ffmpeg = find_tool(self.app_module, "ffmpeg")
            ffprobe = find_tool(self.app_module, "ffprobe")
            if not ffmpeg or not ffprobe:
                messagebox.showerror(WINDOW_TITLE, "ffmpeg / ffprobe が見つかりません。\n「ツール」→「環境セットアップ...」で確かめてください。",
                                     parent=self)
                return
            out = self.out_var.get().strip()
            if out:
                try:
                    os.makedirs(out, exist_ok=True)
                except OSError as e:
                    messagebox.showerror(WINDOW_TITLE, f"出力先のフォルダを作れません。\n{e}", parent=self)
                    return
            mode = self.mode_var.get()
            try:
                qp = max(10, min(40, int(self.qp_var.get())))
            except (tk.TclError, TypeError, ValueError):
                qp = DEFAULT_QP
            container = "mkv" if mode == MODE_COPY else self.container_var.get()
            settings = self.host.settings
            settings[SETTINGS_PREFIX + "mode"], settings[SETTINGS_PREFIX + "container"] = mode, self.container_var.get()
            settings[SETTINGS_PREFIX + "aac"], settings[SETTINGS_PREFIX + "qp"] = bool(self.aac_var.get()), qp
            settings[SETTINGS_PREFIX + "out"] = out
            settings[SETTINGS_PREFIX + "repair"] = bool(self.repair_var.get())
            self._repair = bool(self.repair_var.get())
            try:
                self.host.save_settings()
            except Exception:  # noqa: BLE001
                pass
            args, encoder_name = encoder_args_for(self.host.app, self.app_module, qp)
            self._stop = False
            self._worker = threading.Thread(target=self._work_encode, daemon=True, args=(
                todo, ffmpeg, ffprobe, mode, container, args, encoder_name, bool(self.aac_var.get()), out))
            self._worker.start()
            self._update_buttons()

        def _work_encode(self, todo, ffmpeg, ffprobe, mode, container, args, encoder_name, to_aac, out):
            def log(line):
                self.host.log(LOG_PREFIX + line)
            done = failed = 0
            per_source = {}
            for n, _k in todo:
                per_source[n] = per_source.get(n, 0) + 1
            for count, (n, k) in enumerate(todo, 1):
                if self._stop:
                    break
                source, title = self.sources[n], self.sources[n]["titles"][k]
                name = output_name(source, title, [self.sources[n]["titles"][j] for m, j in todo if m == n])
                folder = out or (os.path.dirname(os.path.abspath(source["path"])) if os.path.isfile(source["path"])
                                 else os.path.dirname(os.path.abspath(source["path"].rstrip("\\/"))))
                dst = os.path.join(folder, name + "." + container)
                self._queue.put(("title", n, k, {"state": "処理しています...", "tag": ""}))
                heading = (f"{count} / {len(todo)} 本目: {name}(タイトル {title['number']}・{time_text(title['duration'])})"
                           + ("" if mode == MODE_COPY else f" エンコーダー: {encoder_name}"))
                self._queue.put(("status", heading))
                self._queue.put(("progress", 0.0))
                log(f"始めます: {source['path']} タイトル {title['number']} → {dst}")
                try:
                    check_output(folder, title, mode)
                    final = encode_title(ffmpeg, ffprobe, title, dst, mode, args, to_aac=to_aac, display_name=source["name"],
                                         progress=lambda f: self._queue.put(("progress", f)), log=log,
                                         should_stop=lambda: self._stop,
                                         on_process=lambda proc: setattr(self, "_proc", proc),
                                         status=lambda text, heading=heading: self._queue.put(("status", heading + " … " + text)),
                                         repair=getattr(self, "_repair", False))
                    update = {"state": "できました: " + os.path.basename(final)
                              + ("(PAL なので、「ふつう」でエンコードしました)" if mode == MODE_IVTC and not ivtc_usable(title) else ""),
                              "tag": "ok", "done": True}
                    if title.get("damaged"):             # 読めなかった所(0 で埋まった所)があった
                        update["state"] += "(読めなかった所があります。くわしくはログに)"
                        update["tag"] = "warn"
                    if title.get("short"):               # VOB が足りず、途中まで
                        update = {"state": "途中までできました: " + os.path.basename(final) + "(" + title["short"] + ")",
                                  "tag": "warn", "done": True}
                    done += 1
                except DvdError as e:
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
                self._queue.put(("title", n, k, update))
            text = (f"終わりました。できた {done} 本" + (f" / できなかった {failed} 本(理由は、一覧の「状態」と本体のログに)" if failed else "")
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
                    elif kind == "source":
                        n, update = rest
                        if n >= len(self.sources):
                            continue                     # 一覧を空にしたあとに届いた、古い知らせ
                        if self.sources[n].get("named"):
                            update.pop("name", None)     # 「出力名を決める」で決めた名前は、読みなおしても残す
                        self.sources[n].update(update)
                        self._refresh_source(n)
                    elif kind == "title":
                        n, k, update = rest
                        if n >= len(self.sources) or k >= len(self.sources[n]["titles"]):
                            continue
                        self.sources[n]["titles"][k].update(update)
                        self._put_title(n, k, self.sources[n]["titles"][k])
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

    return DvdWindow


def register(host):
    """起動時に、本体から1回呼ばれる"""
    import tkinter as tk
    from tkinter import ttk, messagebox, filedialog, simpledialog

    app_module = sys.modules.get(type(host.app).__module__)
    if app_module is None:                       # 見つからないときは、本体の関数の置き場所から直接たどる
        import types
        app_module = types.SimpleNamespace(**getattr(type(host.app).__init__, "__globals__", {}))
    window_class = _make_window_class(tk, ttk, messagebox, filedialog, simpledialog)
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
