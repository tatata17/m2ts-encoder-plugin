# -*- coding: utf-8 -*-
"""
m2ts-encoder のプラグイン: スマホから操作する(Tailscale)

外出先のスマホ(Android アプリ「m2ts リモコン」)から、この PC の m2ts-encoder を操作できるようにします。
  ・一覧(番組名・変換済みか・状態)を見る
  ・選んだ録画に設定(おまかせ・プリセット)を割り当てて、エンコードを始める・止める
  ・進み具合とログを見る、終わったことを知る
  ・対象フォルダを選んで、スキャンしなおす
  ・変換済みの録画の、元のファイル(m2ts など)を削除する(この画面で「削除できるようにする」にチェックを入れたときだけ)

つなぎかた:
  ・PC とスマホの両方に Tailscale を入れて、同じアカウントでつないでおきます。
  ・このプラグインは、Tailscale のアドレス(100.x.x.x)でだけ、待ち受けます。家の中の LAN やインターネットからは、つながりません。
    Tailscale のアドレスが見つからないときは、待ち受けを始めません。
  ・スマホのアプリで、この画面に出る QR コードを読み取ると、アドレスと合言葉が入ります(手で入れることもできます)。
  ・つなぐには、この画面に出る「合言葉」が要ります。合言葉を知らない相手の操作は、受けません(まちがいが続いた相手は、しばらく断ります)。

できないようにしてあること:
  ・ファイルの中身を送ること、ファイルを動かすこと、好きなコマンドを動かすこと。
    スマホからできるのは、上に書いた操作だけです(フォルダ選びのために、フォルダの名前は見えます)。
  ・ファイルを消すことは、ふだんはできません。この画面でチェックを入れたときだけ、変換済みの録画の元のファイルを削除できます
    (本体の「変換済みm2tsを削除」と同じ条件: 変換後の mkv/mp4 がいま実際にあるものだけ。mkv/mp4 は消しません)。

本体の内部を借りています: app.tree / app.row_data / app._row_order(一覧)、app.scanning / app.encoding_running / app.status_var(状態)、
app.folder / app.recursive_var / app._apply_folder() / app.start_scan()(スキャン)、app._all_bat_entries()(設定の一覧)、
app._refresh_row_values() / app._begin_encoding() / app.request_stop()(エンコード)、app._append_log(ログを控えるために包みます)、
find_rplsinfo(スキャンの前に、rplsinfo があるか確かめる)、app._is_recording_row() / app._converted_file_exists_now()(削除してよい行か確かめる)。
本体の更新のあとで動かなくなったら、まずここを疑ってください。

「録画便 PC受信」のタブ:
  ・別のアプリ「録画便」(レコーダーの録画をスマホで受け取って PC へ届けるアプリ)の、PC 側の受け口を、この画面のタブで動かせます。
  ・受け口のソフト本体は、このプラグインには入っていません。タブの「入れる」を押すと、録画便の公開ページ(GitHub の
    tatata17/Rokuga-Bin)から取ってきて、プラグインフォルダの中の rokuga_bin フォルダに置きます。入れたあとは、タブの中の
    「アップデートを確認」で新しくできます(このプラグインを出しなおさなくても、録画便の側だけ新しくなります)。
  ・すでに単体で使っている場合は、そのフォルダを選べば、合言葉や保存先をそのまま使えます(単体のほうは閉じてください。同じポートは、
    どちらか片方しか使えません)。
  ・待ち受けは、このプラグインの待ち受けとは別のポート・別の合言葉です(スマホのアプリも別々なので)。

使い方: 「ツール」→「プラグインを更新...」から入れるか、プラグインフォルダにこのファイルを置いて、アプリを起動しなおします。
        「ツール」→「プラグイン」→「スマホから操作する...」を開いて、「スマホからの操作を受ける」にチェックを入れます。
"""
import collections
import hashlib
import hmac
import importlib.machinery
import importlib.util
import io
import ipaddress
import json
import os
import queue
import re
import secrets
import shutil
import socket
import string
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PLUGIN_API_VERSION = 1
PLUGIN_VERSION = "2026.12.22.2"

MENU_LABEL = "スマホから操作する..."
LOG_PREFIX = "[スマホから操作] "
SETTINGS_PREFIX = "plugin_remote_"
API_VERSION = 1                      # スマホのアプリと合わせる、やりとりの形の版
DEFAULT_PORT = 8722
TAILNET = ipaddress.ip_network("100.64.0.0/10")      # Tailscale が配るアドレスの範囲
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"     # 合言葉に使う字(0 と O、1 と I のような、まぎらわしい字を除く)
CODE_LENGTH = 12
MAX_FAILURES, LOCK_SECONDS = 8, 300                   # 合言葉をこの回数まちがえた相手は、この秒数、断る
LOG_KEEP = 3000                                       # 控えておくログの行数
MAX_BODY = 1024 * 1024
UI_TIMEOUT = 15.0                                     # 頼みが、画面のスレッドで始まるのを待つ時間(過ぎたら、その頼みは捨てる)
UI_RUN_TIMEOUT = 60.0                                 # 始まった頼みが、終わるのを待つ時間
SOCKET_TIMEOUT = 20.0                                 # 何も送ってこない相手を、切るまでの時間
MAX_CONNECTIONS = 16                                  # 同時に受ける数(超えたぶんは、すぐ切る)
MAX_IDS = 5000                                        # 1回の頼みで受ける、録画の数
QR_PIXELS = 236                                       # 画面に出す QR コードの大きさ(余白こみ)
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0

# 「録画便 PC受信」のタブで使う、録画便の PC 側ソフトの置き場所と、取ってくる先
ROKUGA_RELEASE_API = "https://api.github.com/repos/tatata17/Rokuga-Bin/releases/latest"
ROKUGA_ASSET = "Rokuga-Bin-PC.zip"
ROKUGA_MAIN = "diga_pc_receiver.pyw"
ROKUGA_FILES = (ROKUGA_MAIN, "rokuga_core.py", "README.md", "requirements.txt", "PYDTCPIP_LICENSE.txt")   # zip から取り出すのは、この名前のファイルだけ
ROKUGA_PACKAGE = "pydtcpip"   # 録画便 0.6.9 から PC 用一式に同梱されている、取得に使うライブラリ(このフォルダごと置く)
ROKUGA_FOLDER = "rokuga_bin"                                                    # プラグインフォルダの中に作る、置き場所
ROKUGA_MODULE = "m2ts_remote_rokuga_receiver"
ROKUGA_MAX_BYTES = 20 * 1024 * 1024


class ApiError(Exception):
    """スマホに返す、できなかった理由(code は HTTP の番号)"""

    def __init__(self, message, code=400):
        super().__init__(message)
        self.code = code


# ----------------------------------------------------------------------
# 合言葉・アドレス
# ----------------------------------------------------------------------
def new_code():
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))


def normalize_code(text):
    """入力された合言葉から、区切り(- や空白)を除いて、大文字にそろえる"""
    return "".join(ch for ch in str(text or "").upper() if ch in CODE_ALPHABET)


def show_code(code):
    """合言葉を、4字ずつ区切って読みやすくする"""
    return "-".join(code[i:i + 4] for i in range(0, len(code), 4))


def same_code(given, real):
    return bool(real) and hmac.compare_digest(normalize_code(given).encode(), normalize_code(real).encode())


def is_tailnet(address):
    try:
        return ipaddress.ip_address(address) in TAILNET
    except ValueError:
        return False


def allowed_client(address):
    """相手のアドレスが、Tailscale の中か、この PC 自身か"""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    return ip in TAILNET or ip.is_loopback


def find_tailscale_exe():
    found = shutil.which("tailscale")
    if found:
        return found
    for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)")):
        if base:
            path = os.path.join(base, "Tailscale", "tailscale.exe")
            if os.path.isfile(path):
                return path
    return None


def tailscale_addresses():
    """
    この PC の Tailscale のアドレス(100.x.x.x)と、名前(MagicDNS。分かれば)を調べる。
    戻り値: (アドレスの一覧, 名前 か "")
    """
    addresses, name = [], ""
    exe = find_tailscale_exe()
    if exe:
        try:
            out = subprocess.run([exe, "ip", "-4"], capture_output=True, text=True, timeout=6, creationflags=_NO_WINDOW).stdout
            addresses = [line.strip() for line in out.splitlines() if is_tailnet(line.strip())]
        except (OSError, subprocess.SubprocessError):
            pass
        try:
            out = subprocess.run([exe, "status", "--json"], capture_output=True, text=True, encoding="utf-8", errors="replace",
                                 timeout=6, creationflags=_NO_WINDOW).stdout
            name = str((json.loads(out).get("Self") or {}).get("DNSName") or "").rstrip(".")
        except (OSError, subprocess.SubprocessError, ValueError, AttributeError):
            pass
    if not addresses:                                # tailscale コマンドが無いとき: この PC に付いているアドレスから探す
        try:
            for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
                if is_tailnet(info[4][0]) and info[4][0] not in addresses:
                    addresses.append(info[4][0])
        except OSError:
            pass
    return addresses, name


# ----------------------------------------------------------------------
# QR コード(スマホのアプリに、アドレスと合言葉を読み取らせるため)
# ----------------------------------------------------------------------
# 外のライブラリを使わずに作る。8ビットのデータ、誤り訂正は M、大きさは 1〜10 型(足りる中で、いちばん小さい型)。
_QR_ECC_PER_BLOCK = (10, 16, 26, 18, 24, 16, 18, 22, 22, 26)        # 1〜10 型の、ブロックごとの誤り訂正の語の数(M)
_QR_BLOCKS = (1, 1, 1, 2, 2, 4, 4, 4, 5, 5)                        # 1〜10 型の、ブロックの数(M)


def _qr_total_codewords(version):
    bits = (16 * version + 128) * version + 64
    if version >= 2:
        align = version // 7 + 2
        bits -= (25 * align - 10) * align - 55
        if version >= 7:
            bits -= 36
    return bits // 8


def _qr_data_capacity(version):
    """version 型に入る、データの語の数"""
    return _qr_total_codewords(version) - _QR_ECC_PER_BLOCK[version - 1] * _QR_BLOCKS[version - 1]


def _gf_multiply(x, y):
    z = 0
    for i in range(7, -1, -1):
        z = (z << 1) ^ ((z >> 7) * 0x11D)
        z ^= ((y >> i) & 1) * x
    return z


def _rs_divisor(degree):
    result = [0] * (degree - 1) + [1]
    root = 1
    for _ in range(degree):
        for j in range(degree):
            result[j] = _gf_multiply(result[j], root)
            if j + 1 < degree:
                result[j] ^= result[j + 1]
        root = _gf_multiply(root, 0x02)
    return result


def _rs_remainder(data, divisor):
    result = [0] * len(divisor)
    for byte in data:
        factor = byte ^ result.pop(0)
        result.append(0)
        for i, coefficient in enumerate(divisor):
            result[i] ^= _gf_multiply(coefficient, factor)
    return result


def _qr_codewords(data, version):
    """データ(bytes)を、誤り訂正を付けて並べかえた、語の列にする"""
    capacity = _qr_data_capacity(version)
    bits = [0, 1, 0, 0]                                               # 8ビットのデータ、のしるし
    count_bits = 8 if version <= 9 else 16
    bits += [(len(data) >> i) & 1 for i in range(count_bits - 1, -1, -1)]
    for byte in data:
        bits += [(byte >> i) & 1 for i in range(7, -1, -1)]
    bits += [0] * min(4, capacity * 8 - len(bits))
    bits += [0] * (-len(bits) % 8)
    words = [int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8)]
    pad = 0xEC
    while len(words) < capacity:
        words.append(pad)
        pad ^= 0xEC ^ 0x11
    blocks, ecc_len = _QR_BLOCKS[version - 1], _QR_ECC_PER_BLOCK[version - 1]
    total = _qr_total_codewords(version)
    short_blocks = blocks - total % blocks
    short_len = total // blocks - ecc_len
    divisor = _rs_divisor(ecc_len)
    data_blocks, ecc_blocks, position = [], [], 0
    for i in range(blocks):
        size = short_len + (0 if i < short_blocks else 1)
        block = words[position:position + size]
        position += size
        data_blocks.append(block)
        ecc_blocks.append(_rs_remainder(block, divisor))
    result = []
    for i in range(short_len + 1):
        for block in data_blocks:
            if i < len(block):
                result.append(block[i])
    for i in range(ecc_len):
        for block in ecc_blocks:
            result.append(block[i])
    return result


def _qr_alignment_positions(version):
    if version == 1:
        return []
    count = version // 7 + 2
    step = (version * 4 + count * 2 + 1) // (count * 2 - 2) * 2
    size = version * 4 + 17
    return [6] + sorted(size - 7 - i * step for i in range(count - 1))


_QR_MASKS = (
    lambda x, y: (x + y) % 2 == 0, lambda x, y: y % 2 == 0, lambda x, y: x % 3 == 0, lambda x, y: (x + y) % 3 == 0,
    lambda x, y: (x // 3 + y // 2) % 2 == 0, lambda x, y: x * y % 2 + x * y % 3 == 0,
    lambda x, y: (x * y % 2 + x * y % 3) % 2 == 0, lambda x, y: ((x + y) % 2 + x * y % 3) % 2 == 0,
)


def _qr_penalty(modules):
    """模様のかたより(読み取りにくさ)の点。小さいほど良い"""
    size, score = len(modules), 0
    lines = [row for row in modules] + [[modules[y][x] for y in range(size)] for x in range(size)]
    for line in lines:
        run, previous = 0, None
        for value in line:
            if value == previous:
                run += 1
                if run == 5:
                    score += 3
                elif run > 5:
                    score += 1
            else:
                run, previous = 1, value
        text = "".join("1" if v else "0" for v in line)
        score += 40 * (text.count("10111010000") + text.count("00001011101"))
    for y in range(size - 1):
        for x in range(size - 1):
            if modules[y][x] == modules[y][x + 1] == modules[y + 1][x] == modules[y + 1][x + 1]:
                score += 3
    dark = sum(sum(1 for v in row if v) for row in modules)
    score += 10 * (abs(dark * 20 - size * size * 10) // (size * size))
    return score


def make_qr(text):
    """
    text の QR コードを作る。戻り値: 正方形の一覧(True = 黒)。まわりの余白は、入っていない。
    長すぎて 10 型に入らないときは、ValueError。
    """
    data = text.encode("utf-8")
    version = next((v for v in range(1, 11) if len(data) + (2 if v <= 9 else 3) <= _qr_data_capacity(v)), None)
    if version is None:
        raise ValueError("QR コードにするには、長すぎます")
    size = version * 4 + 17
    modules = [[False] * size for _ in range(size)]
    fixed = [[False] * size for _ in range(size)]                     # 決まった模様の場所(データを置かない)

    def put(x, y, dark):
        modules[y][x], fixed[y][x] = dark, True

    for i in range(size):                                             # タイミング(点線)
        put(6, i, i % 2 == 0)
        put(i, 6, i % 2 == 0)
    for cx, cy in ((3, 3), (size - 4, 3), (3, size - 4)):             # 位置の目印(3つの角)と、そのまわりの白
        for dy in range(-4, 5):
            for dx in range(-4, 5):
                x, y = cx + dx, cy + dy
                if 0 <= x < size and 0 <= y < size:
                    distance = max(abs(dx), abs(dy))
                    put(x, y, distance not in (2, 4))
    positions = _qr_alignment_positions(version)
    for cy in positions:                                              # 位置合わせの小さい目印
        for cx in positions:
            if (cx, cy) in ((6, 6), (6, size - 7), (size - 7, 6)):
                continue
            for dy in range(-2, 3):
                for dx in range(-2, 3):
                    put(cx + dx, cy + dy, max(abs(dx), abs(dy)) != 1)

    def put_format(mask):
        value = mask                                                  # 誤り訂正 M(00)と、マスクの番号
        rem = value
        for _ in range(10):
            rem = (rem << 1) ^ ((rem >> 9) * 0x537)
        bits = ((value << 10) | rem) ^ 0x5412
        bit = lambda i: (bits >> i) & 1 != 0
        for i in range(6):
            put(8, i, bit(i))
        put(8, 7, bit(6))
        put(8, 8, bit(7))
        put(7, 8, bit(8))
        for i in range(9, 15):
            put(14 - i, 8, bit(i))
        for i in range(8):
            put(size - 1 - i, 8, bit(i))
        for i in range(8, 15):
            put(8, size - 15 + i, bit(i))
        put(8, size - 8, True)

    put_format(0)                                                     # まず場所を取る(中身は、あとで入れなおす)
    if version >= 7:                                                  # 型の番号
        rem = version
        for _ in range(12):
            rem = (rem << 1) ^ ((rem >> 11) * 0x1F25)
        bits = (version << 12) | rem
        for i in range(18):
            dark = (bits >> i) & 1 != 0
            a, b = size - 11 + i % 3, i // 3
            put(a, b, dark)
            put(b, a, dark)

    codewords = _qr_codewords(data, version)                          # データを、右下から、2列ずつ、上下に折り返して置く
    stream = [(byte >> i) & 1 != 0 for byte in codewords for i in range(7, -1, -1)]
    index, right = 0, size - 1
    while right >= 1:
        if right == 6:
            right = 5
        for vertical in range(size):
            for j in range(2):
                x = right - j
                upward = ((right + 1) & 2) == 0
                y = size - 1 - vertical if upward else vertical
                if not fixed[y][x] and index < len(stream):
                    modules[y][x] = stream[index]
                    index += 1
        right -= 2

    best, best_score = None, None
    for mask, rule in enumerate(_QR_MASKS):                           # いちばん読み取りやすい模様(マスク)を選ぶ
        trial = [[modules[y][x] != (rule(x, y) and not fixed[y][x]) for x in range(size)] for y in range(size)]
        saved = modules
        modules = trial
        put_format(mask)
        modules = saved
        score = _qr_penalty(trial)
        if best_score is None or score < best_score:
            best, best_score = trial, score
    return best

LINK_SCHEME = "m2tsremote"


def connect_link(address, code):
    """スマホのアプリが読み取る、つなぎ先(アドレスと合言葉)を1つにまとめた文字"""
    return f"{LINK_SCHEME}://connect?" + urllib.parse.urlencode({"a": address, "c": code})


# ----------------------------------------------------------------------
# フォルダ選び
# ----------------------------------------------------------------------
def list_folders(path):
    """
    path の中のフォルダの名前を返す(スマホで対象フォルダを選ぶため)。path が空なら、ドライブの一覧。
    戻り値: {"path": 今の場所, "parent": 1つ上(無ければ ""), "folders": [{"name", "path"}]}
    """
    if not path:
        if sys.platform == "win32":
            drives = [f"{letter}:\\" for letter in string.ascii_uppercase if os.path.isdir(f"{letter}:\\")]
        else:
            drives = ["/"]
        return {"path": "", "parent": "", "folders": [{"name": d, "path": d} for d in drives]}
    path = os.path.abspath(path)
    if not os.path.isdir(path):
        raise ApiError("そのフォルダは、見つかりません", 404)
    folders = []
    try:
        with os.scandir(path) as entries:
            for entry in entries:
                try:
                    if entry.is_dir() and not entry.name.startswith((".", "$")) and entry.name != "System Volume Information":
                        folders.append({"name": entry.name, "path": entry.path})
                except OSError:
                    continue
    except OSError as e:
        raise ApiError(f"そのフォルダは、開けません: {e}", 403)
    folders.sort(key=lambda f: f["name"].lower())
    parent = os.path.dirname(path)
    return {"path": path, "parent": "" if parent == path else parent, "folders": folders[:2000]}


def summarize_rows(rows):
    """
    エンコードが終わったあとの行(本体の row_data)から、結果の数をまとめる。
    done = できた / failed = 失敗・エラー / check = できたが「要確認」など / left = 手を付けなかった(中止など)
    """
    done = failed = check = left = 0
    failed_names = []
    for row in rows:
        label, status = str(row.get("diag_label", "-")), str(row.get("status", ""))
        if label == "失敗" or status in ("失敗", "エラー", "退避失敗", "空き容量不足"):
            failed += 1
            failed_names.append(str(row.get("program_name") or os.path.basename(str(row.get("path", "")))))
        elif label == "-":
            left += 1
        else:
            done += 1
            if label != "OK":
                check += 1
    return {"total": len(rows), "done": done, "failed": failed, "check": check, "left": left, "failed_names": failed_names[:10]}


# ----------------------------------------------------------------------
# 本体とのやりとり(画面のスレッドで動かす)
# ----------------------------------------------------------------------
class Bridge:
    """
    スマホからの頼みを、本体の画面のスレッドで実行する。
    待ち受けは別のスレッドで動くので、本体の部品には、じかに触らない。頼みを列に入れて、画面のスレッドが順に片づける。
    """

    def __init__(self, host, app_module):
        self.host = host
        self.app = host.app
        self.app_module = app_module
        self.jobs = queue.Queue()
        self.log_lines = collections.deque(maxlen=LOG_KEEP)      # (通し番号, 行)
        self.log_seq = 0
        self.lock = threading.Lock()
        self.job_lock = threading.Lock()
        self.keep_log = False             # 待ち受けている間だけ、ログを控える
        self.was_encoding = False
        self.run_ids = []                 # いまのエンコードで、対象にした行
        self.last_result = None           # 最後に終わったエンコードの結果(スマホの通知に使う)
        self.result_serial = 0
        self._summary_original = None
        self.active = True
        self._log_wrapper = self._log_original = None
        self._wrap_log()

    # ---- ログの控え
    def _wrap_log(self):
        original = getattr(self.app, "_append_log", None)
        if not callable(original):
            return

        def append(line):
            try:
                if self.active and self.keep_log:
                    with self.lock:
                        self.log_seq += 1
                        self.log_lines.append((self.log_seq, str(line)))
            except Exception:  # noqa: BLE001
                pass
            return original(line)
        self._log_wrapper, self._log_original = append, original
        self.app._append_log = append

    def close(self):
        """プラグインを外すとき: 本体に足したものを、元に戻す"""
        self.active = False
        self._restore_summary()
        try:
            if getattr(self.app, "_append_log", None) is self._log_wrapper:
                self.app._append_log = self._log_original
        except Exception:  # noqa: BLE001
            pass

    def set_keep_log(self, on):
        """待ち受けを始めた・止めたとき: 止めている間は、ログを控えない(控えてあったものも、捨てる。通し番号は、続きから)"""
        with self.lock:
            self.keep_log = bool(on)
            if not on:
                self.log_lines.clear()

    def log_after(self, after):
        with self.lock:
            return {"seq": self.log_seq, "lines": [text for seq, text in self.log_lines if seq > after][-800:]}

    # ---- 画面のスレッドへ渡す
    def call(self, function):
        """
        待ち受けのスレッドから呼ぶ: function を画面のスレッドで動かして、結果を待つ。
        UI_TIMEOUT のうちに始まらなかった頼みは「捨てた」と印を付ける(pump は、印の付いた頼みを動かさない)。
        スマホに「できませんでした」と返した頼みが、あとから動いてしまう(たとえば、あとから削除が走る)ことが、ないように。
        """
        job = {"function": function, "done": threading.Event(), "result": None, "error": None, "state": "queued"}
        self.jobs.put(job)
        if not job["done"].wait(UI_TIMEOUT):
            with self.job_lock:
                if job["state"] == "queued":
                    job["state"] = "dropped"
            if job["state"] == "dropped":
                raise ApiError("PC の画面が、いま応えられません(確認の画面が開いたままになっていませんか)。頼みは、取り消しました", 503)
            # ちょうど動きはじめていた: 終わるのを待つ(取り消せないので、結果をそのまま返す)
            if not job["done"].wait(UI_RUN_TIMEOUT):
                raise ApiError("PC で、頼みを始めましたが、まだ終わっていません。結果は、一覧を読みなおして確かめてください", 504)
        if job["error"] is not None:
            raise job["error"]
        return job["result"]

    def pump(self):
        """画面のスレッドで、くり返し呼ぶ: 列にたまった頼みを片づける。エンコードが終わったのにも、ここで気づく"""
        try:
            self._watch_encoding()
        except Exception:  # noqa: BLE001
            pass
        while True:
            try:
                job = self.jobs.get_nowait()
            except queue.Empty:
                break
            with self.job_lock:
                if job["state"] != "queued":
                    continue                     # 待ちきれずに捨てられた頼み(動かさない)
                job["state"] = "running"
            try:
                job["result"] = job["function"]()
            except ApiError as e:
                job["error"] = e
            except Exception as e:  # noqa: BLE001
                job["error"] = ApiError(f"PC の側でエラーになりました: {type(e).__name__}: {e}", 500)
            job["state"] = "done"
            job["done"].set()

    def _watch_encoding(self):
        app = self.app
        running = bool(getattr(app, "encoding_running", False))
        if running and not self.was_encoding:
            if not self.run_ids:                 # PC の画面から始めたとき
                self.run_ids = [iid for iid in self._ordered() if app.row_data[iid].get("bat_path")]
        elif not running and self.was_encoding:
            rows = [app.row_data[iid] for iid in self.run_ids if iid in app.row_data]
            self.result_serial += 1
            self.last_result = dict(summarize_rows(rows), serial=self.result_serial, time=int(time.time()),
                                    stopped=bool(getattr(app, "stop_requested", False)))
            self.run_ids = []
            self._restore_summary()
        self.was_encoding = running

    # ---- 終わったときの「完了」の画面
    def _quiet_summary(self):
        """
        スマホから始めたエンコードでは、終わったときの「完了しました」の確認の画面を出さない(ログに1行出すだけ)。
        PC の前にだれもいないので、出したままになって、次の操作のじゃまになるため。問題があったときの診断結果の画面は、これまでどおり出す。
        """
        app = self.app
        original = getattr(app, "_show_diagnostic_summary", None)
        if not callable(original) or self._summary_original is not None:
            return
        self._summary_original = original

        def summary():
            if getattr(app, "diagnostic_report", None):
                return original()
            self.host.log(f"{LOG_PREFIX}エンコードが終わりました(失敗やノイズの疑いは、ありませんでした)")
        app._show_diagnostic_summary = summary

    def _restore_summary(self):
        if self._summary_original is not None:
            self.app._show_diagnostic_summary = self._summary_original
            self._summary_original = None

    # ---- 読む
    def _ordered(self):
        app = self.app
        return [iid for iid in getattr(app, "_row_order", []) if iid in app.row_data] or list(app.tree.get_children())

    def presets(self):
        try:
            return [str(entry["name"]) for entry in self.app._all_bat_entries()]
        except Exception:  # noqa: BLE001
            return []

    def state(self):
        app = self.app
        rows = []
        for iid in self._ordered():
            data = app.row_data[iid]
            try:
                diag = str(app.tree.set(iid, "diag"))
            except Exception:  # noqa: BLE001
                diag = str(data.get("diag_label", "-"))
            rows.append({
                "id": str(iid), "file": os.path.basename(str(data.get("path", ""))),
                "program": str(data.get("program_name") or ""), "channel": str(data.get("channel") or ""),
                "date": str(data.get("broadcast_date") or ""), "converted": bool(data.get("converted")),
                "preset": str(data.get("bat_name") or ""), "status": str(data.get("status") or ""), "diag": diag,
                "deletable": self._deletable(data),
            })
        try:
            status_text = str(app.status_var.get())
        except Exception:  # noqa: BLE001
            status_text = ""
        try:
            recursive = bool(app.recursive_var.get())
        except Exception:  # noqa: BLE001
            recursive = False
        return {
            "api": API_VERSION, "plugin": PLUGIN_VERSION, "app": str(getattr(self.app_module, "APP_VERSION", "")),
            "pc": socket.gethostname(), "folder": str(getattr(app, "folder", "")), "recursive": recursive,
            "scanning": bool(getattr(app, "scanning", False)), "encoding": bool(getattr(app, "encoding_running", False)),
            "stopping": bool(getattr(app, "encoding_running", False) and getattr(app, "stop_requested", False)),
            "status": status_text, "presets": self.presets(), "rows": rows, "log_seq": self.log_seq,
            "result": self.last_result, "can_delete": self.delete_allowed(),
            "delete_to_bin": self.to_bin(),          # スマホの確認の画面に、ごみ箱へ入るかを出すため
        }

    # ---- 変える
    def _busy_check(self):
        if getattr(self.app, "scanning", False):
            raise ApiError("いま、スキャン中です。終わってから、もう一度ためしてください", 409)
        if getattr(self.app, "encoding_running", False):
            raise ApiError("いま、エンコード中です。終わってから、もう一度ためしてください", 409)

    def _preset_path(self, name):
        for entry in self.app._all_bat_entries():
            if entry["name"] == name:
                return entry["path"]
        raise ApiError("その設定は、PC にありません。一覧を読みなおしてください", 404)

    def _known(self, ids):
        rows = [i for i in clean_ids(ids) if i in self.app.row_data]
        if not rows:
            raise ApiError("選んだ録画が、PC の一覧にありません。一覧を読みなおしてください", 404)
        return rows

    def assign(self, ids, preset):
        """選んだ行に設定を割り当てる(preset が空なら、外す)"""
        self._busy_check()
        rows = self._known(ids)
        path = self._preset_path(preset) if preset else None
        for iid in rows:
            self.app.row_data[iid]["bat_path"] = path
            self.app.row_data[iid]["bat_name"] = preset if preset else None
            self.app._refresh_row_values(iid)
        return {"count": len(rows)}

    def start(self, ids, preset):
        """エンコードを始める。ids と preset があれば、先に割り当てる。対象は、設定が割り当ててある行ぜんぶ(PC の「エンコード開始」と同じ)"""
        self._busy_check()
        if ids:
            if not preset:
                raise ApiError("設定を選んでください")
            self.assign(ids, preset)
        queue_items = [iid for iid in self._ordered() if self.app.row_data[iid].get("bat_path")]
        if not queue_items:
            raise ApiError("設定を割り当てた録画が、ありません")
        self.run_ids = list(queue_items)
        self._quiet_summary()
        self.host.log(f"{LOG_PREFIX}スマホから、エンコードを始めます({len(queue_items)}件)")
        self.app._begin_encoding(queue_items)
        return {"count": len(queue_items)}

    # ---- 変換済みの元ファイルを削除する
    def delete_allowed(self):
        return str(self.host.settings.get(SETTINGS_PREFIX + "allow_delete", "0")) == "1"

    def to_bin(self):
        """本体の「録画の削除は、ごみ箱へ入れる」が ON か(この設定の無い、前の版の本体では、いつも False)"""
        ask = getattr(self.app, "delete_to_bin", None)
        return bool(callable(ask) and callable(getattr(self.app_module, "delete_file", None)) and ask())

    def _deletable(self, data):
        """本体の「変換済みm2tsを削除」と同じ条件: 変換済みで、録画そのもののファイルで、ノイズ検査の途中でない"""
        if not data.get("converted") or data.get("noise_state") in ("pending", "interrupted"):
            return False
        try:
            return bool(self.app._is_recording_row(data))
        except Exception:  # noqa: BLE001
            return False

    def delete(self, ids):
        """
        選んだ行のうち、変換済みのものの、元のファイル(m2ts など)を削除する。変換後の mkv/mp4 は消さない。
        ids は必ず要る(「ぜんぶ」という頼みかたは、受けない)。変換後のファイルがいま実際にあるかを、1件ずつ確かめてから消す。
        """
        if not self.delete_allowed():
            raise ApiError("PC の側で、スマホからの削除が許されていません。PC の「スマホから操作する」の画面で、"
                           "「変換済みの元ファイルを削除できるようにする」にチェックを入れてください", 403)
        self._busy_check()
        app = self.app
        exists_now = getattr(app, "_converted_file_exists_now", None)
        if not callable(exists_now) or not callable(getattr(app, "_is_recording_row", None)):
            raise ApiError("PC の m2ts-encoder が古いので、削除できません。PC のアプリを新しい版にしてください", 501)
        to_bin = self.to_bin()
        deleted, skipped, errors = [], [], []
        for iid in self._known(ids):
            data = app.row_data[iid]
            path = str(data.get("path", ""))
            name = os.path.basename(path)
            if not self._deletable(data):
                skipped.append({"file": name, "reason": "変換済みではありません" if not data.get("converted") else "いまは削除できません"})
                continue
            if not exists_now(data):
                # 「変換済み」の印はスキャンしたときのもの。変換後のファイルがもう無いなら、元のファイルは消さない
                data["converted"] = False
                try:
                    app.tree.set(iid, "converted", "✕")
                    app.tree.item(iid, tags=("converted_no",))
                except Exception:  # noqa: BLE001
                    pass
                skipped.append({"file": name, "reason": "変換後のファイル(mkv/mp4)が見つかりません"})
                continue
            try:
                if to_bin:
                    self.app_module.delete_file(path, True, interactive=False)     # 入らないものは、消さずに OSError になる
                else:
                    os.remove(path)
            except OSError as error:
                errors.append({"file": name, "reason": str(error)})
                continue
            deleted.append(name)
            self.host.log(f"{LOG_PREFIX}スマホから、変換済みの元ファイルを{'ごみ箱へ入れました' if to_bin else '削除しました'}: {path}")
            try:
                app.tree.delete(iid)
            except Exception:  # noqa: BLE001
                pass
            del app.row_data[iid]
        if deleted:
            try:
                app.status_var.set(f"{len(deleted)}件の元のファイルを削除しました(スマホから)。")
            except Exception:  # noqa: BLE001
                pass
        return {"deleted": len(deleted), "deleted_names": deleted[:20], "skipped": skipped[:20], "errors": errors[:20],
                "skipped_count": len(skipped), "error_count": len(errors)}

    def stop(self):
        if not getattr(self.app, "encoding_running", False):
            raise ApiError("いま、エンコードはしていません", 409)
        self.host.log(f"{LOG_PREFIX}スマホから、中止が頼まれました")
        self.app.request_stop()
        return {}

    def scan(self, folder, recursive):
        """対象フォルダを変えて(folder があれば)、スキャンしなおす"""
        self._busy_check()
        app = self.app
        finder = getattr(self.app_module, "find_rplsinfo", None)
        if callable(finder) and not finder():
            raise ApiError("PC に rplsinfo.exe が見つからないので、スキャンできません")
        if folder and not os.path.isdir(folder):
            raise ApiError("そのフォルダは、PC にありません", 404)
        app._sub_prompted = True          # 「サブフォルダも検索しますか」の確認を出さない(PC の前に、だれもいないため)
        if recursive is not None and bool(app.recursive_var.get()) != bool(recursive):
            app.recursive_var.set(bool(recursive))
            app.settings["recursive"] = "1" if recursive else "0"
            self.host.save_settings()
        if folder:
            self.host.log(f"{LOG_PREFIX}スマホから、対象フォルダを変えます: {folder}")
            app._apply_folder(os.path.normpath(folder))     # この中で、スキャンも始まる
        else:
            app.start_scan()
        return {}


def clean_ids(ids, required=False):
    """
    スマホから届いた「録画の一覧」を確かめる。文字列の並びだけを受ける(数・入れ子・長すぎるものは、断る)。
    None は「指定なし」(required のときは、断る)。同じものが重なっていたら、1つにする。
    """
    if ids is None and not required:
        return []
    if not isinstance(ids, list) or (required and not ids):
        raise ApiError("録画を、選んでください")
    if len(ids) > MAX_IDS:
        raise ApiError("一度に選べる数を、超えています", 413)
    seen, out = set(), []
    for item in ids:
        if not isinstance(item, str) or not item or len(item) > 200:
            raise ApiError("送られたものを、読めません")
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def clean_preset(value):
    """設定の名前(無ければ空)。文字列だけを受ける"""
    if value is None or value == "":
        return ""
    if not isinstance(value, str) or len(value) > 300:
        raise ApiError("送られたものを、読めません")
    return value


def read_length(value):
    """Content-Length を読む。数字でない・負の数・大きすぎるものは、断る(負の数を通すと、相手が切るまで読みつづけてしまう)"""
    text = str(value or "0").strip()
    if not text.isdigit():
        raise ApiError("送られたものを、読めません")
    length = int(text)
    if length > MAX_BODY:
        raise ApiError("送られたものが、大きすぎます", 413)
    return length


class LimitedServer(ThreadingHTTPServer):
    """同時に受ける数に、上限のある待ち受け。上限を超えた相手は、すぐ切る(つなぎっぱなしで、スレッドを増やされないように)"""
    daemon_threads = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._slots = threading.BoundedSemaphore(MAX_CONNECTIONS)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:  # noqa: BLE001
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


# ----------------------------------------------------------------------
# 待ち受け
# ----------------------------------------------------------------------
class Guard:
    """合言葉をまちがえ続ける相手を、しばらく断る"""

    def __init__(self):
        self.failures = {}        # 相手のアドレス → (まちがえた回数, 最後の時刻)
        self.lock = threading.Lock()

    def locked(self, address, now=None):
        now = time.time() if now is None else now
        with self.lock:
            count, last = self.failures.get(address, (0, 0.0))
            if count >= MAX_FAILURES and now - last < LOCK_SECONDS:
                return True
            if count and now - last >= LOCK_SECONDS:
                self.failures.pop(address, None)
            return False

    def failed(self, address, now=None):
        now = time.time() if now is None else now
        with self.lock:
            count, _last = self.failures.get(address, (0, 0.0))
            self.failures[address] = (count + 1, now)

    def passed(self, address):
        with self.lock:
            self.failures.pop(address, None)


def make_handler(service):
    class Handler(BaseHTTPRequestHandler):
        server_version = "m2ts-remote"
        protocol_version = "HTTP/1.1"
        timeout = SOCKET_TIMEOUT               # 何も送ってこない相手・途中で止まった相手は、切る

        def log_message(self, *args):          # 標準エラーには、何も書かない
            pass

        def _send(self, code, payload):
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _handle(self, method):
            address = self.client_address[0]
            try:
                if not allowed_client(address):
                    raise ApiError("Tailscale の中からだけ、つなげます", 403)
                if service.guard.locked(address):
                    raise ApiError("合言葉のまちがいが続いたので、しばらく受けつけません", 429)
                if not same_code(self.headers.get("X-Code", ""), service.code()):
                    service.guard.failed(address)
                    service.note(f"{address}: 合言葉がちがいます")
                    raise ApiError("合言葉がちがいます", 401)
                service.guard.passed(address)
                parsed = urllib.parse.urlsplit(self.path)
                query = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
                body = {}
                if method == "POST":
                    length = read_length(self.headers.get("Content-Length"))
                    raw = self.rfile.read(length) if length else b""
                    if len(raw) != length:
                        raise ApiError("送られたものを、読めません")
                    try:
                        body = json.loads(raw.decode("utf-8")) if raw else {}
                    except ValueError:
                        raise ApiError("送られたものを、読めません")
                    if not isinstance(body, dict):
                        raise ApiError("送られたものを、読めません")
                result = service.route(method, parsed.path, query, body, address)
                self._send(200, {"ok": True, **result})
            except ApiError as e:
                if e.code in (400, 413):
                    self.close_connection = True     # 本文を読みきっていないかもしれないので、このつなぎは使いまわさない
                self._send(e.code, {"ok": False, "error": str(e)})
            except (BrokenPipeError, ConnectionError, TimeoutError):
                self.close_connection = True
            except Exception as e:  # noqa: BLE001
                try:
                    self._send(500, {"ok": False, "error": f"PC の側でエラーになりました: {type(e).__name__}"})
                except Exception:  # noqa: BLE001
                    pass

        def do_GET(self):
            self._handle("GET")

        def do_POST(self):
            self._handle("POST")

    return Handler


class Service:
    """待ち受けの本体。設定(オン・オフ、ポート、合言葉)と、サーバーの始め・止めを持つ"""

    def __init__(self, host, bridge):
        self.host = host
        self.bridge = bridge
        self.guard = Guard()
        self.servers = []                 # [(アドレス, サーバー)]
        self.name = ""                    # Tailscale での PC の名前(分かれば)
        self.problem = ""                 # 待ち受けられない理由(画面に出す)
        self.notes = collections.deque(maxlen=60)       # 最近のできごと(画面に出す)
        self.last_try = 0.0
        self.closed = False               # プラグインが外された
        self.lock = threading.Lock()

    # ---- 設定
    def enabled(self):
        return self.host.settings.get(SETTINGS_PREFIX + "enabled") == "1"

    def port(self):
        try:
            port = int(self.host.settings.get(SETTINGS_PREFIX + "port", DEFAULT_PORT))
        except (TypeError, ValueError):
            port = DEFAULT_PORT
        return port if 1024 <= port <= 65535 else DEFAULT_PORT

    def code(self):
        code = normalize_code(self.host.settings.get(SETTINGS_PREFIX + "code", ""))
        if len(code) != CODE_LENGTH:
            code = new_code()
            self.host.settings[SETTINGS_PREFIX + "code"] = code
            self.host.save_settings()
        return code

    def renew_code(self):
        self.host.settings[SETTINGS_PREFIX + "code"] = new_code()
        self.host.save_settings()
        self.note("合言葉を作りなおしました(前の合言葉では、つながらなくなります)")

    def note(self, text):
        self.notes.append(time.strftime("%H:%M:%S ") + text)

    # ---- サーバー
    def addresses(self):
        return [address for address, _server in self.servers]

    def start(self):
        """待ち受けを始める(すでに始まっていれば、何もしない)。Tailscale のアドレスが無ければ、始めない"""
        with self.lock:
            if self.servers:
                return True
            if self.closed:
                return False                     # プラグインが外された(あとから始めない)
            self.last_try = time.time()
            addresses, self.name = tailscale_addresses()
            if not addresses:
                self.problem = ("Tailscale のアドレスが見つかりません。この PC で Tailscale を起動して、つないでください"
                                "(見つかるまで、待ち受けは始めません)")
                return False
            port, errors = self.port(), []
            for address in addresses:
                try:
                    server = LimitedServer((address, port), make_handler(self))
                except OSError as e:
                    errors.append(f"{address}:{port} … {e}")
                    continue
                server.daemon_threads = True
                threading.Thread(target=server.serve_forever, daemon=True).start()
                self.servers.append((address, server))
            if not self.servers:
                self.problem = "待ち受けを始められません(ポートを、ほかのソフトが使っていませんか): " + " / ".join(errors)
                return False
            self.problem = ""
            self.bridge.set_keep_log(True)
            self.note("待ち受けを始めました: " + ", ".join(f"{a}:{port}" for a in self.addresses()))
            self.host.log(f"{LOG_PREFIX}待ち受けを始めました({', '.join(self.addresses())} ポート {port})")
            return True

    def stop(self, for_good=False):
        with self.lock:
            servers, self.servers = self.servers, []
            self.closed = self.closed or for_good
        self.bridge.set_keep_log(False)
        for _address, server in servers:
            try:
                server.shutdown()
                server.server_close()
            except Exception:  # noqa: BLE001
                pass
        if servers:
            self.note("待ち受けを止めました")
            self.host.log(f"{LOG_PREFIX}待ち受けを止めました")

    def stop_later(self, then_start=False):
        """
        画面から止めるとき: 別のスレッドで止める。待ち受けを始めている最中(Tailscale のアドレスを調べている間)は、
        止めるのが数秒待たされるので、画面のスレッドでは待たない。then_start なら、止めたあとで、始めなおす(ポートを変えたとき)。
        """
        def work():
            self.stop()
            if then_start and self.enabled():
                self.start()
        threading.Thread(target=work, daemon=True).start()

    def tick(self):
        """画面のスレッドで、くり返し呼ぶ: オンなのに待ち受けていなければ、ときどき、もう一度ためす"""
        if self.enabled() and not self.closed and not self.servers and time.time() - self.last_try > 30:
            threading.Thread(target=self.start, daemon=True).start()
            self.last_try = time.time()

    # ---- 頼みの振り分け
    def route(self, method, path, query, body, address):
        bridge = self.bridge
        if method == "GET" and path == "/api/state":
            return bridge.call(bridge.state)
        if method == "GET" and path == "/api/log":
            try:
                after = int(query.get("after", 0))
            except ValueError:
                after = 0
            return bridge.log_after(after)
        if method == "GET" and path == "/api/folders":
            return list_folders(query.get("path", ""))
        if method == "POST" and path == "/api/assign":
            ids, preset = clean_ids(body.get("ids"), required=True), clean_preset(body.get("preset"))
            result = bridge.call(lambda: bridge.assign(ids, preset))
            self.note(f"{address}: {result['count']}件に、設定を" + ("割り当てました" if preset else "外しました"))
            return result
        if method == "POST" and path == "/api/start":
            ids, preset = clean_ids(body.get("ids")), clean_preset(body.get("preset"))
            result = bridge.call(lambda: bridge.start(ids, preset))
            self.note(f"{address}: エンコードを始めました({result['count']}件)")
            return result
        if method == "POST" and path == "/api/stop":
            result = bridge.call(bridge.stop)
            self.note(f"{address}: 中止を頼まれました")
            return result
        if method == "POST" and path == "/api/scan":
            folder = body.get("folder") or ""
            if not isinstance(folder, str) or len(folder) > 1000:
                raise ApiError("送られたものを、読めません")
            recursive = body.get("recursive") if isinstance(body.get("recursive"), bool) else None
            result = bridge.call(lambda: bridge.scan(folder, recursive))
            self.note(f"{address}: スキャンを始めました" + (f"({folder})" if folder else ""))
            return result
        if method == "POST" and path == "/api/delete":
            ids = clean_ids(body.get("ids"), required=True)
            result = bridge.call(lambda: bridge.delete(ids))
            self.note(f"{address}: 変換済みの元ファイルを {result['deleted']}件、削除しました"
                      + (f"(見送り {result['skipped_count'] + result['error_count']}件)" if result["skipped_count"] + result["error_count"] else ""))
            return result
        raise ApiError("その頼みは、分かりません(スマホのアプリか、このプラグインを、新しい版にしてください)", 404)


# ----------------------------------------------------------------------
# 画面
# ----------------------------------------------------------------------
class RokugaError(Exception):
    """録画便の PC 側ソフトを、入れられなかった・読みこめなかった理由"""


def check_rokuga_digest(data, digest):
    """取ってきた zip が、公開ページ(GitHub)に記録された SHA-256 と同じかを確かめる。ちがう・記録が無いときは RokugaError。

    確かめられるのは、途中でこわれた・別のファイルが届いた、だけ。記録も、ダウンロードの場所と同じ所(GitHub の API)から受けとるので、
    公開ページそのものが書きかえられたときは、見つけられない(作った人の署名を確かめるものではない)。
    """
    match = re.fullmatch(r"sha256:([0-9a-f]{64})", str(digest or "").strip().lower())
    if not match:
        raise RokugaError("録画便の公開ページに、確かめるための記録(SHA-256)が無いので、入れるのをやめました")
    if hashlib.sha256(data).hexdigest() != match.group(1):
        raise RokugaError("取ってきたファイルが、公開ページの記録(SHA-256)と一致しません。少し待ってから、もう一度ためしてください")


def rokuga_download(folder, fetch=None):
    """
    録画便の公開ページから PC 側のソフトを取ってきて、folder に置く。戻り値は、公開ページの版の名前(例: "v0.6.5")。
    置く前に、zip として読めること・本体が入っていること・Python として読めることを確かめる。だめなら、何も書きかえない。
    取り出すのは、決まった名前のファイルだけ(zip の中のフォルダの指定は捨てるので、folder の外には書かない)。設定や鍵には触らない。
    """
    def default_fetch(url, limit, accept):
        request = urllib.request.Request(url, headers={"User-Agent": "m2ts-encoder-plugin", "Accept": accept})
        with urllib.request.urlopen(request, timeout=30) as response:
            data = response.read(limit + 1)
        if len(data) > limit:
            raise RokugaError("取ってきたファイルが大きすぎます")
        return data

    fetch = fetch or default_fetch
    try:
        release = json.loads(fetch(ROKUGA_RELEASE_API, 2 * 1024 * 1024, "application/vnd.github+json").decode("utf-8"))
    except RokugaError:
        raise
    except Exception as e:  # noqa: BLE001
        raise RokugaError(f"録画便の公開ページを見られませんでした({type(e).__name__})。インターネットにつながっているか、確かめてください") from None
    asset = next((a for a in release.get("assets") or [] if a.get("name") == ROKUGA_ASSET), {})
    url = str(asset.get("browser_download_url") or "")
    if not url:
        raise RokugaError("録画便の公開ページに、PC 用のファイルが見つかりませんでした")
    try:
        data = fetch(url, ROKUGA_MAX_BYTES, "application/octet-stream")
        check_rokuga_digest(data, asset.get("digest"))
        archive = zipfile.ZipFile(io.BytesIO(data))
    except RokugaError:
        raise
    except zipfile.BadZipFile:
        raise RokugaError("取ってきたファイルが、こわれています") from None
    except Exception as e:  # noqa: BLE001
        raise RokugaError(f"PC 用のファイルを取ってこられませんでした({type(e).__name__})") from None
    contents = {}
    package = {}   # 同梱の pydtcpip(「pydtcpip/」より下の相対パス → 中身)
    for member in archive.infolist():
        path = member.filename.replace("\\", "/")
        name = path.rsplit("/", 1)[-1]
        if member.is_dir():
            continue
        if member.file_size > 5 * 1024 * 1024:
            raise RokugaError("取ってきたファイルの大きさが、不自然です")
        parts = [p for p in path.split("/") if p]
        if ROKUGA_PACKAGE in parts:
            # pydtcpip の中は、ふつうの .py だけを受け取る(「..」や隠しファイル、__pycache__ は捨てる)
            rest = parts[parts.index(ROKUGA_PACKAGE) + 1:]
            if (rest and rest[-1].endswith(".py") and ":" not in path and not path.startswith("/")
                    and not any(p in ("..", ".", "__pycache__") or p.startswith(".") for p in rest)):
                package.setdefault("/".join(rest), archive.read(member))
            continue
        if name not in ROKUGA_FILES or name in contents:
            continue
        contents[name] = archive.read(member)
    if ROKUGA_MAIN not in contents:
        raise RokugaError("取ってきたファイルに、本体が入っていません")
    for name in (ROKUGA_MAIN, "rokuga_core.py"):
        if name in contents:
            try:
                compile(contents[name].decode("utf-8"), name, "exec")
            except (UnicodeDecodeError, SyntaxError, ValueError):
                raise RokugaError(f"取ってきたファイル({name})を、読みこめません") from None
    if "def build_panel" not in contents[ROKUGA_MAIN].decode("utf-8"):
        raise RokugaError("公開中の録画便が古く、この画面に組みこめません(0.6.5 から、組みこめます)")
    if package:
        if "__init__.py" not in package or len(package) > 400:
            raise RokugaError("取ってきたファイルの pydtcpip が、そろっていません")
        for relative, data in package.items():
            try:
                compile(data.decode("utf-8"), relative, "exec")
            except (UnicodeDecodeError, SyntaxError, ValueError):
                raise RokugaError(f"取ってきたファイル(pydtcpip/{relative})を、読みこめません") from None
    os.makedirs(folder, exist_ok=True)
    for name, data in contents.items():                 # まず全部を仮の名前で書き、そろってから入れかえる
        with open(os.path.join(folder, name + ".new"), "wb") as f:
            f.write(data)
    staged = os.path.join(folder, ROKUGA_PACKAGE + ".new")
    if package:
        shutil.rmtree(staged, ignore_errors=True)
        for relative, data in package.items():
            out = os.path.join(staged, *relative.split("/"))
            os.makedirs(os.path.dirname(out), exist_ok=True)
            with open(out, "wb") as f:
                f.write(data)
    for name in contents:
        os.replace(os.path.join(folder, name + ".new"), os.path.join(folder, name))
    if package:
        current, old = os.path.join(folder, ROKUGA_PACKAGE), os.path.join(folder, ROKUGA_PACKAGE + ".bak")
        shutil.rmtree(old, ignore_errors=True)
        if os.path.isdir(current):
            os.replace(current, old)                    # 前の版は pydtcpip.bak に残す
        os.replace(staged, current)
    return str(release.get("tag_name") or "")


class Rokuga:
    """録画便の PC 側ソフト(受け口)を、このプラグインの中で動かす係。画面を開いていなくても、待ち受けは続ける"""

    def __init__(self, host):
        self.host = host
        self.module = None          # 読みこんだ、録画便の PC 側ソフト
        self.runtime = None         # 動いている待ち受け(止めている間は None)
        self.problem = ""           # 動かせない理由(画面に出す)
        self.busy = ""              # いま裏でやっていること(画面に出す。無ければ空)
        self.serial = 0             # 状態が変わるたびに増える(画面が、作りなおす合図に使う)
        self._lock = threading.Lock()

    def _changed(self):
        self.serial += 1

    def enabled(self):
        return self.host.settings.get(SETTINGS_PREFIX + "rokuga_enabled", "0") == "1"

    def set_enabled(self, on):
        self.host.settings[SETTINGS_PREFIX + "rokuga_enabled"] = "1" if on else "0"
        self.host.save_settings()

    def home(self):
        chosen = str(self.host.settings.get(SETTINGS_PREFIX + "rokuga_home", "") or "")
        return chosen or os.path.join(os.path.dirname(os.path.abspath(__file__)), ROKUGA_FOLDER)

    def set_home(self, folder):
        self.host.settings[SETTINGS_PREFIX + "rokuga_home"] = folder
        self.host.save_settings()

    def installed(self):
        return os.path.isfile(os.path.join(self.home(), ROKUGA_MAIN))

    def version(self):
        return str(getattr(self.module, "APP_VERSION", "")) if self.module is not None else ""

    def _load(self):
        """置いてある PC 側ソフトを読みこむ(読みこみずみなら、何もしない)"""
        if self.module is not None:
            return
        path = os.path.join(self.home(), ROKUGA_MAIN)
        if not os.path.isfile(path):
            raise RokugaError("録画便の PC 側ソフトが、まだ入っていません")
        sys.modules.pop(ROKUGA_MODULE, None)
        try:
            loader = importlib.machinery.SourceFileLoader(ROKUGA_MODULE, path)
            spec = importlib.util.spec_from_loader(ROKUGA_MODULE, loader)
            module = importlib.util.module_from_spec(spec)
            sys.modules[ROKUGA_MODULE] = module
            loader.exec_module(module)
        except Exception as e:  # noqa: BLE001
            sys.modules.pop(ROKUGA_MODULE, None)
            raise RokugaError(f"録画便の PC 側ソフトを、読みこめませんでした({type(e).__name__}: {e})") from None
        if not (hasattr(module, "build_panel") and hasattr(module, "Runtime")):
            sys.modules.pop(ROKUGA_MODULE, None)
            raise RokugaError("置いてある録画便の PC 側ソフトが古く、この画面に組みこめません。「最新版を入れなおす」を押してください")
        self.module = module

    def start(self):
        """待ち受けを始める(読みこみも、ここでする)。裏のスレッドから呼ぶ"""
        with self._lock:
            if self.runtime is not None:
                return
            try:
                self._load()
                module = self.module
                runtime = module.Runtime(module.load_config(), script_path=module.SCRIPT_PATH)
                runtime.start()
                self.runtime, self.problem = runtime, ""
                self.host.log(f"{LOG_PREFIX}録画便の受け口を動かしました(版 {self.version() or '不明'})")
            except RokugaError as e:
                self.problem = str(e)
            except Exception as e:  # noqa: BLE001
                self.problem = f"録画便の受け口を、動かせませんでした({type(e).__name__}: {e})"
            self._changed()

    def stop(self):
        with self._lock:
            runtime, self.runtime = self.runtime, None
            if runtime is not None:
                try:
                    runtime.stop()
                except Exception:  # noqa: BLE001
                    pass
            self._changed()

    def reload(self):
        """ファイルを入れかえたあとに呼ぶ。動いていたら止めて、新しいほうを読みこみなおして、また動かす"""
        was_running = self.runtime is not None
        self.stop()
        self.module = None
        sys.modules.pop(ROKUGA_MODULE, None)
        if was_running or self.enabled():
            self.start()
        else:
            self._changed()

    def install(self):
        """公開ページから取ってきて入れる(入れなおす)。裏のスレッドから呼ぶ"""
        self.busy = "録画便の PC 側ソフトを、取ってきています..."
        self._changed()
        try:
            tag = rokuga_download(self.home())
            self.problem = ""
            self.host.log(f"{LOG_PREFIX}録画便の PC 側ソフトを入れました({tag})")
        except RokugaError as e:
            self.problem = str(e)
        except OSError as e:
            self.problem = f"録画便の PC 側ソフトを、置けませんでした({e})"
        finally:
            self.busy = ""
        self.reload()


def _make_window_class(tk, ttk, messagebox):
    class RemoteWindow(tk.Toplevel):
        _worker = None

        def __init__(self, host, service, rokuga=None):
            super().__init__(host.app)
            self.host, self.service, self.rokuga = host, service, rokuga
            self.title("スマホから操作する")
            self.geometry("900x720")
            self.minsize(760, 460)
            self._closed = False

            # 下の「閉じる」は、どのタブでも見えるように、タブの外に置く
            bottom = ttk.Frame(self, padding=(12, 0, 12, 10))
            bottom.pack(side=tk.BOTTOM, fill=tk.X)
            ttk.Button(bottom, text="閉じる", command=self._close).pack(side=tk.RIGHT)
            ttk.Label(bottom, foreground="#666666",
                      text="この画面を閉じても、チェックが入っている間は、待ち受けを続けます。").pack(side=tk.LEFT)
            book = ttk.Notebook(self)
            book.pack(fill=tk.BOTH, expand=True, padx=8, pady=(8, 6))
            pad = ttk.Frame(book, padding=12)
            book.add(pad, text="  m2ts リモコン  ")
            self._rokuga_tab = ttk.Frame(book, padding=(12, 10, 12, 4))
            if rokuga is not None:
                book.add(self._rokuga_tab, text="  録画便 PC受信  ")
                self._build_rokuga_tab()
            ttk.Label(pad, justify="left", wraplength=780, text=(
                "外出先のスマホ(Android アプリ「m2ts リモコン」)から、この PC の一覧を見て、エンコードを始められるようにします。\n"
                "PC とスマホの両方で Tailscale をつないでおいてください。Tailscale の中からだけ、合言葉を知っている相手だけが、操作できます。"
            )).pack(anchor="w")

            self.enabled_var = tk.BooleanVar(value=service.enabled())
            ttk.Checkbutton(pad, text="スマホからの操作を受ける(アプリを起動している間、待ち受けます)", variable=self.enabled_var,
                            command=self._toggle).pack(anchor="w", pady=(12, 4))

            self.delete_var = tk.BooleanVar(value=str(host.settings.get(SETTINGS_PREFIX + "allow_delete", "0")) == "1")
            ttk.Checkbutton(pad, variable=self.delete_var, command=self._toggle_delete,
                            text="スマホから、変換済みの元ファイル(m2ts など)を削除できるようにする(mkv/mp4 は消しません)"
                            ).pack(anchor="w", pady=(0, 4))

            row = ttk.Frame(pad)
            row.pack(fill=tk.X, pady=(6, 0))
            qr_box = ttk.LabelFrame(row, text="QR コード", padding=6)
            qr_box.pack(side=tk.RIGHT, anchor="n", padx=(10, 0))
            self.qr_canvas = tk.Canvas(qr_box, width=QR_PIXELS, height=QR_PIXELS, background="#ffffff", highlightthickness=0)
            self.qr_canvas.pack()
            ttk.Label(qr_box, text="アプリの「QR コードを読み取る」で", justify="center").pack()
            box = ttk.LabelFrame(row, text="スマホのアプリに入れるもの(QR コードを使わないとき)", padding=10)
            box.pack(side=tk.LEFT, fill=tk.X, expand=True, anchor="n")
            self.address_var, self.code_var = tk.StringVar(), tk.StringVar()
            for row, (label, var) in enumerate((("PC のアドレス", self.address_var), ("合言葉", self.code_var))):
                ttk.Label(box, text=label + ":").grid(row=row, column=0, sticky="w", pady=3)
                entry = ttk.Entry(box, textvariable=var, state="readonly", width=40, font=("Consolas", 12))
                entry.grid(row=row, column=1, sticky="we", padx=(8, 0), pady=3)
            box.columnconfigure(1, weight=1)
            ttk.Button(box, text="合言葉を作りなおす", command=self._renew).grid(row=2, column=1, sticky="w", padx=(8, 0), pady=(6, 0))

            line = ttk.Frame(pad)
            line.pack(fill=tk.X, pady=(10, 0))
            ttk.Label(line, text="ポート:").pack(side=tk.LEFT)
            self.port_var = tk.StringVar(value=str(service.port()))
            ttk.Entry(line, textvariable=self.port_var, width=7).pack(side=tk.LEFT, padx=(4, 6))
            ttk.Button(line, text="このポートにする", command=self._set_port).pack(side=tk.LEFT)
            ttk.Label(line, foreground="#666666", text="(ふつうは、そのままで大丈夫です)").pack(side=tk.LEFT, padx=(8, 0))

            self.status_var = tk.StringVar()
            ttk.Label(pad, textvariable=self.status_var, wraplength=780, justify="left").pack(anchor="w", pady=(12, 4))
            ttk.Label(pad, text="最近のできごと:").pack(anchor="w")
            frame = ttk.Frame(pad)
            frame.pack(fill=tk.BOTH, expand=True)
            self.notes = tk.Listbox(frame, height=6, activestyle="none")
            scroll = ttk.Scrollbar(frame, orient="vertical", command=self.notes.yview)
            self.notes.configure(yscrollcommand=scroll.set)
            self.notes.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
            scroll.pack(side=tk.LEFT, fill=tk.Y)

            self.protocol("WM_DELETE_WINDOW", self._close)
            self._shown = None
            self._refresh()

        def _toggle(self):
            on = bool(self.enabled_var.get())
            self.host.settings[SETTINGS_PREFIX + "enabled"] = "1" if on else "0"
            self.host.save_settings()
            if on:
                self.service.code()
                threading.Thread(target=self.service.start, daemon=True).start()
            else:
                self.service.stop_later()

        def _toggle_delete(self):
            on = bool(self.delete_var.get())
            if on and not messagebox.askyesno(
                    "確認", "スマホから、変換済みの録画の元のファイル(m2ts など)を削除できるようにしますか?\n\n"
                    + ("・本体の設定のとおり、ごみ箱へ入れます。\n" if self.service.bridge.to_bin() else
                       "・削除したファイルは、ごみ箱に入らず、元に戻せません(本体のメニュー「設定」で、ごみ箱へ入れるようにもできます)。\n") +
                    "・対象は、変換後の mkv/mp4 がいま実際にある録画だけです(mkv/mp4 は消しません)。\n"
                    "・合言葉を知っている相手なら、だれでも削除できるようになります。", icon="warning", parent=self):
                self.delete_var.set(False)
                return
            self.host.settings[SETTINGS_PREFIX + "allow_delete"] = "1" if on else "0"
            self.host.save_settings()
            self.service.note("スマホからの削除を、" + ("できるようにしました" if on else "できないようにしました"))

        def _renew(self):
            if messagebox.askyesno("確認", "合言葉を作りなおしますか?\nスマホのアプリにも、新しい合言葉を入れなおす必要があります。", parent=self):
                self.service.renew_code()

        def _set_port(self):
            try:
                port = int(self.port_var.get())
                if not 1024 <= port <= 65535:
                    raise ValueError
            except ValueError:
                messagebox.showinfo("ポート", "1024 から 65535 までの数字を入れてください。", parent=self)
                return
            self.host.settings[SETTINGS_PREFIX + "port"] = str(port)
            self.host.save_settings()
            if self.service.enabled():
                self.service.stop_later(then_start=True)

        def _refresh(self):
            if self._closed:
                return
            try:
                service = self.service
                port = service.port()
                addresses = service.addresses()
                if not service.enabled():
                    status, address = "いまは、待ち受けていません(チェックを入れると、始めます)。", ""
                elif addresses:
                    status = "待ち受けています。スマホのアプリで、QR コードを読み取ってください(アドレスと合言葉を、手で入れることもできます)。"
                    address = " または ".join([f"{a}:{port}" for a in addresses] + ([f"{service.name}:{port}"] if service.name else []))
                else:
                    status, address = service.problem or "待ち受けを始めています...", ""
                shown = (status, address, service.code() if service.enabled() else "", tuple(service.notes))
                if shown != self._shown:
                    self._shown = shown
                    self.status_var.set(status)
                    self.address_var.set(address)
                    self.code_var.set(show_code(shown[2]) if shown[2] else "")
                    self._draw_qr(connect_link(f"{addresses[0]}:{port}", shown[2]) if addresses and shown[2] else "")
                    self.notes.delete(0, tk.END)
                    for text in reversed(shown[3]):
                        self.notes.insert(tk.END, text)
            except Exception:  # noqa: BLE001
                pass
            finally:
                try:
                    self._refresh_rokuga()
                except Exception:  # noqa: BLE001
                    pass
                if not self._closed:
                    try:
                        self.after(700, self._refresh)
                    except Exception:  # noqa: BLE001
                        pass

        # ---- 「録画便 PC受信」のタブ

        def _build_rokuga_tab(self):
            tab, rokuga = self._rokuga_tab, self.rokuga
            ttk.Label(tab, justify="left", wraplength=820, text=(
                "別のアプリ「録画便」(レコーダーの録画をスマホで受け取って、PC へ届けるアプリ)の、PC 側の受け口です。\n"
                "上の「m2ts リモコン」とは、別のポート・別の合言葉で待ち受けます。"
            )).pack(anchor="w")
            self.rokuga_enabled_var = tk.BooleanVar(self, value=rokuga.enabled())
            self._rokuga_check = ttk.Checkbutton(tab, text="録画便からの受信を受ける(アプリを起動している間、待ち受けます)",
                                                 variable=self.rokuga_enabled_var, command=self._toggle_rokuga)
            self._rokuga_check.pack(anchor="w", pady=(8, 4))
            self._rokuga_body = ttk.Frame(tab)
            self._rokuga_body.pack(fill=tk.BOTH, expand=True)
            self._rokuga_panel = None
            self._rokuga_shown = None

        def _toggle_rokuga(self):
            on = bool(self.rokuga_enabled_var.get())
            self.rokuga.set_enabled(on)
            threading.Thread(target=self.rokuga.start if on else self.rokuga.stop, daemon=True).start()

        def _rokuga_install(self):
            if self.rokuga.busy:
                return
            threading.Thread(target=self.rokuga.install, daemon=True).start()

        def _rokuga_choose(self):
            from tkinter import filedialog
            chosen = filedialog.askdirectory(title="録画便の PC 側ソフト(diga_pc_receiver.pyw)があるフォルダを選ぶ", parent=self)
            if not chosen:
                return
            chosen = os.path.normpath(chosen)
            if not os.path.isfile(os.path.join(chosen, ROKUGA_MAIN)):
                messagebox.showinfo("録画便", f"このフォルダには、{ROKUGA_MAIN} がありません。", parent=self)
                return
            self.rokuga.set_home(chosen)
            threading.Thread(target=self.rokuga.reload, daemon=True).start()

        def _refresh_rokuga(self):
            """状態が変わったときだけ、タブの中身を作りなおす(ちらつきを避ける)"""
            rokuga = self.rokuga
            if rokuga is None or self._closed:
                return
            shown = (rokuga.serial, rokuga.installed(), rokuga.enabled(), rokuga.busy, rokuga.problem, id(rokuga.runtime))
            if shown == self._rokuga_shown:
                return
            self._rokuga_shown = shown
            self.rokuga_enabled_var.set(rokuga.enabled())
            if self._rokuga_panel is not None:
                self._rokuga_panel.close()
                self._rokuga_panel = None
            for child in self._rokuga_body.winfo_children():
                child.destroy()
            body = self._rokuga_body
            installed = rokuga.installed()
            self._rokuga_check.state(["!disabled"] if installed and not rokuga.busy else ["disabled"])
            if rokuga.busy:
                ttk.Label(body, text=rokuga.busy).pack(anchor="w", pady=(10, 0))
                return
            if rokuga.runtime is not None and rokuga.module is not None and not rokuga.problem:
                # 動いているときは、録画便の PC 側ソフトの画面を、そのままここに出す
                self._rokuga_panel = rokuga.module.build_panel(
                    body, rokuga.runtime, embedded=True,
                    on_updated=lambda: threading.Thread(target=rokuga.reload, daemon=True).start())
                return
            if rokuga.problem:
                ttk.Label(body, foreground="#b00020", justify="left", wraplength=820, text=rokuga.problem).pack(anchor="w", pady=(8, 6))
            if not installed:
                ttk.Label(body, justify="left", wraplength=820, text=(
                    "録画便の PC 側ソフトは、まだ入っていません。\n"
                    "「入れる」を押すと、録画便の公開ページ(GitHub)から取ってきて、プラグインフォルダの中に置きます。\n"
                    "すでに単体で使っている場合は、「使っているフォルダを選ぶ」で、合言葉や保存先をそのまま使えます"
                    "(単体のほうは閉じてください)。"
                )).pack(anchor="w", pady=(6, 8))
                row = ttk.Frame(body)
                row.pack(anchor="w")
                ttk.Button(row, text="入れる(ダウンロード)", command=self._rokuga_install).pack(side=tk.LEFT)
                ttk.Button(row, text="使っているフォルダを選ぶ...", command=self._rokuga_choose).pack(side=tk.LEFT, padx=(8, 0))
                return
            ttk.Label(body, justify="left", wraplength=820, text=(
                "録画便の PC 側ソフトは、入っています(場所: " + rokuga.home() + ")。\n"
                "上のチェックを入れると、待ち受けを始めて、ここに設定の画面が出ます。"
            )).pack(anchor="w", pady=(6, 8))
            row = ttk.Frame(body)
            row.pack(anchor="w")
            ttk.Button(row, text="最新版を入れなおす", command=self._rokuga_install).pack(side=tk.LEFT)
            ttk.Button(row, text="別のフォルダを選ぶ...", command=self._rokuga_choose).pack(side=tk.LEFT, padx=(8, 0))

        def _draw_qr(self, text):
            """QR コードを描く(待ち受けていないときは、消す)。まわりに、読み取りに要る白い余白を取る"""
            canvas = self.qr_canvas
            canvas.delete("all")
            if not text:
                canvas.create_text(QR_PIXELS // 2, QR_PIXELS // 2, text="待ち受けを始めると\nここに出ます", fill="#888888", justify="center")
                return
            try:
                modules = make_qr(text)
            except ValueError:
                canvas.create_text(QR_PIXELS // 2, QR_PIXELS // 2, text="QR コードにできません\n(手で入れてください)", fill="#888888", justify="center")
                return
            cell = max(2, QR_PIXELS // (len(modules) + 8))            # 余白は、左右に4こ分ずつ
            offset = (QR_PIXELS - cell * len(modules)) // 2
            for y, line in enumerate(modules):
                x = 0
                while x < len(line):                                  # 横に続く黒を、1つの四角にまとめて描く
                    if line[x]:
                        end = x
                        while end + 1 < len(line) and line[end + 1]:
                            end += 1
                        canvas.create_rectangle(offset + x * cell, offset + y * cell, offset + (end + 1) * cell, offset + (y + 1) * cell,
                                                fill="#000000", width=0)
                        x = end
                    x += 1

        def _close(self):
            self._closed = True
            if getattr(self, "_rokuga_panel", None) is not None:
                self._rokuga_panel.close()
            self.destroy()

    return RemoteWindow


def register(host):
    """起動時に、本体から1回呼ばれる"""
    import tkinter as tk
    from tkinter import ttk, messagebox

    app = host.app                               # 本体のウインドウ(待ち受けは、画面を開いていなくても動かすので、ここで覚える)
    app_module = sys.modules.get(type(app).__module__)
    if app_module is None:                       # 見つからないときは、本体の関数の置き場所から直接たどる
        import types
        app_module = types.SimpleNamespace(**getattr(type(app).__init__, "__globals__", {}))
    bridge = Bridge(host, app_module)
    service = Service(host, bridge)
    rokuga = Rokuga(host)
    window_class = _make_window_class(tk, ttk, messagebox)
    state = {"window": None, "stopped": False}

    def pump():
        if state["stopped"]:
            return                               # プラグインが外された
        try:
            bridge.pump()
            service.tick()
        finally:
            try:
                app.after(120, pump)
            except Exception:  # noqa: BLE001
                pass                             # 本体が閉じた

    def open_window():
        window = state["window"]
        try:
            if window is not None and window.winfo_exists():
                window.lift()
                window.focus_force()
                return
        except tk.TclError:
            pass
        state["window"] = window_class(host, service, rokuga)

    def stop():
        state["stopped"] = True
        service.stop(for_good=True)
        rokuga.stop()
        bridge.close()

    _ACTIVE["stop"] = stop
    host.add_tool_menu_item(MENU_LABEL, open_window)
    app.after(120, pump)
    if service.enabled():
        threading.Thread(target=service.start, daemon=True).start()
    if rokuga.enabled() and rokuga.installed():
        threading.Thread(target=rokuga.start, daemon=True).start()


_ACTIVE = {"stop": None}


def unregister(host):
    """
    本体が、このプラグインを外すとき(アプリを起動しなおさずに、新しい版へ入れかえるとき)に呼ぶ。
    待ち受けを止めて、本体に足したもの(ログの控え)を元に戻す。これをしないと、前の版の待ち受けが残って、新しい版がポートを使えない。
    """
    stop, _ACTIVE["stop"] = _ACTIVE["stop"], None
    if stop is not None:
        stop()
