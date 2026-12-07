# -*- coding: utf-8 -*-
"""
m2ts-encoder のプラグイン: スマホから操作する(Tailscale)

外出先のスマホ(Android アプリ「m2ts リモコン」)から、この PC の m2ts-encoder を操作できるようにします。
  ・一覧(番組名・変換済みか・状態)を見る
  ・選んだ録画に設定(おまかせ・プリセット)を割り当てて、エンコードを始める・止める
  ・進み具合とログを見る、終わったことを知る
  ・対象フォルダを選んで、スキャンしなおす

つなぎかた:
  ・PC とスマホの両方に Tailscale を入れて、同じアカウントでつないでおきます。
  ・このプラグインは、Tailscale のアドレス(100.x.x.x)でだけ、待ち受けます。家の中の LAN やインターネットからは、つながりません。
    Tailscale のアドレスが見つからないときは、待ち受けを始めません。
  ・つなぐには、この画面に出る「合言葉」が要ります。合言葉を知らない相手の操作は、受けません(まちがいが続いた相手は、しばらく断ります)。

できないようにしてあること:
  ・ファイルの中身を送ること、ファイルを消すこと・動かすこと、好きなコマンドを動かすこと。
    スマホからできるのは、上に書いた操作だけです(フォルダ選びのために、フォルダの名前は見えます)。

本体の内部を借りています: app.tree / app.row_data / app._row_order(一覧)、app.scanning / app.encoding_running / app.status_var(状態)、
app.folder / app.recursive_var / app._apply_folder() / app.start_scan()(スキャン)、app._all_bat_entries()(設定の一覧)、
app._refresh_row_values() / app._begin_encoding() / app.request_stop()(エンコード)、app._append_log(ログを控えるために包みます)、
find_rplsinfo(スキャンの前に、rplsinfo があるか確かめる)。
本体の更新のあとで動かなくなったら、まずここを疑ってください。

使い方: 「ツール」→「プラグインを更新...」から入れるか、プラグインフォルダにこのファイルを置いて、アプリを起動しなおします。
        「ツール」→「プラグイン」→「スマホから操作する...」を開いて、「スマホからの操作を受ける」にチェックを入れます。
"""
import collections
import hmac
import ipaddress
import json
import os
import queue
import secrets
import shutil
import socket
import string
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PLUGIN_API_VERSION = 1
PLUGIN_VERSION = "2026.12.07.1"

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
UI_TIMEOUT = 15.0
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0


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
        if label == "失敗" or status in ("失敗", "エラー", "退避失敗"):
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
                if self.active:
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

    def log_after(self, after):
        with self.lock:
            return {"seq": self.log_seq, "lines": [text for seq, text in self.log_lines if seq > after][-800:]}

    # ---- 画面のスレッドへ渡す
    def call(self, function):
        """待ち受けのスレッドから呼ぶ: function を画面のスレッドで動かして、結果を待つ"""
        job = {"function": function, "done": threading.Event(), "result": None, "error": None}
        self.jobs.put(job)
        if not job["done"].wait(UI_TIMEOUT):
            raise ApiError("PC の画面が、いま応えられません(確認の画面が開いたままになっていませんか)", 503)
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
            try:
                job["result"] = job["function"]()
            except ApiError as e:
                job["error"] = e
            except Exception as e:  # noqa: BLE001
                job["error"] = ApiError(f"PC の側でエラーになりました: {type(e).__name__}: {e}", 500)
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
            "result": self.last_result,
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
        rows = [str(i) for i in (ids or []) if str(i) in self.app.row_data]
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
                    length = int(self.headers.get("Content-Length") or 0)
                    if length > MAX_BODY:
                        raise ApiError("送られたものが、大きすぎます", 413)
                    raw = self.rfile.read(length) if length else b""
                    try:
                        body = json.loads(raw.decode("utf-8")) if raw else {}
                    except ValueError:
                        raise ApiError("送られたものを、読めません")
                    if not isinstance(body, dict):
                        raise ApiError("送られたものを、読めません")
                result = service.route(method, parsed.path, query, body, address)
                self._send(200, {"ok": True, **result})
            except ApiError as e:
                self._send(e.code, {"ok": False, "error": str(e)})
            except (BrokenPipeError, ConnectionError):
                pass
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
                    server = ThreadingHTTPServer((address, port), make_handler(self))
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
            self.note("待ち受けを始めました: " + ", ".join(f"{a}:{port}" for a in self.addresses()))
            self.host.log(f"{LOG_PREFIX}待ち受けを始めました({', '.join(self.addresses())} ポート {port})")
            return True

    def stop(self, for_good=False):
        with self.lock:
            servers, self.servers = self.servers, []
            self.closed = self.closed or for_good
        for _address, server in servers:
            try:
                server.shutdown()
                server.server_close()
            except Exception:  # noqa: BLE001
                pass
        if servers:
            self.note("待ち受けを止めました")
            self.host.log(f"{LOG_PREFIX}待ち受けを止めました")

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
            ids, preset = body.get("ids"), str(body.get("preset") or "")
            result = bridge.call(lambda: bridge.assign(ids, preset))
            self.note(f"{address}: {result['count']}件に、設定を" + ("割り当てました" if preset else "外しました"))
            return result
        if method == "POST" and path == "/api/start":
            ids, preset = body.get("ids"), str(body.get("preset") or "")
            result = bridge.call(lambda: bridge.start(ids, preset))
            self.note(f"{address}: エンコードを始めました({result['count']}件)")
            return result
        if method == "POST" and path == "/api/stop":
            result = bridge.call(bridge.stop)
            self.note(f"{address}: 中止を頼まれました")
            return result
        if method == "POST" and path == "/api/scan":
            folder = str(body.get("folder") or "")
            recursive = body.get("recursive") if isinstance(body.get("recursive"), bool) else None
            result = bridge.call(lambda: bridge.scan(folder, recursive))
            self.note(f"{address}: スキャンを始めました" + (f"({folder})" if folder else ""))
            return result
        raise ApiError("その頼みは、分かりません(スマホのアプリか、このプラグインを、新しい版にしてください)", 404)


# ----------------------------------------------------------------------
# 画面
# ----------------------------------------------------------------------
def _make_window_class(tk, ttk, messagebox):
    class RemoteWindow(tk.Toplevel):
        _worker = None

        def __init__(self, host, service):
            super().__init__(host.app)
            self.host, self.service = host, service
            self.title("スマホから操作する")
            self.geometry("820x520")
            self.minsize(680, 420)
            self._closed = False

            pad = ttk.Frame(self, padding=12)
            pad.pack(fill=tk.BOTH, expand=True)
            ttk.Label(pad, justify="left", wraplength=780, text=(
                "外出先のスマホ(Android アプリ「m2ts リモコン」)から、この PC の一覧を見て、エンコードを始められるようにします。\n"
                "PC とスマホの両方で Tailscale をつないでおいてください。Tailscale の中からだけ、合言葉を知っている相手だけが、操作できます。"
            )).pack(anchor="w")

            self.enabled_var = tk.BooleanVar(value=service.enabled())
            ttk.Checkbutton(pad, text="スマホからの操作を受ける(アプリを起動している間、待ち受けます)", variable=self.enabled_var,
                            command=self._toggle).pack(anchor="w", pady=(12, 4))

            box = ttk.LabelFrame(pad, text="スマホのアプリに入れるもの", padding=10)
            box.pack(fill=tk.X, pady=(6, 0))
            self.address_var, self.code_var = tk.StringVar(), tk.StringVar()
            for row, (label, var) in enumerate((("PC のアドレス", self.address_var), ("合言葉", self.code_var))):
                ttk.Label(box, text=label + ":").grid(row=row, column=0, sticky="w", pady=3)
                entry = ttk.Entry(box, textvariable=var, state="readonly", width=64, font=("Consolas", 12))
                entry.grid(row=row, column=1, sticky="we", padx=(8, 0), pady=3)
            box.columnconfigure(1, weight=1)
            ttk.Button(box, text="合言葉を作りなおす", command=self._renew).grid(row=1, column=2, padx=(8, 0))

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
            bottom = ttk.Frame(pad)
            bottom.pack(fill=tk.X, pady=(8, 0))
            ttk.Button(bottom, text="閉じる", command=self._close).pack(side=tk.RIGHT)
            ttk.Label(bottom, foreground="#666666",
                      text="この画面を閉じても、チェックが入っている間は、待ち受けを続けます。").pack(side=tk.LEFT)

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
                self.service.stop()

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
                self.service.stop()
                threading.Thread(target=self.service.start, daemon=True).start()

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
                    status = "待ち受けています。スマホのアプリに、下のアドレスと合言葉を入れてください。"
                    address = " または ".join([f"{a}:{port}" for a in addresses] + ([f"{service.name}:{port}"] if service.name else []))
                else:
                    status, address = service.problem or "待ち受けを始めています...", ""
                shown = (status, address, service.code() if service.enabled() else "", tuple(service.notes))
                if shown != self._shown:
                    self._shown = shown
                    self.status_var.set(status)
                    self.address_var.set(address)
                    self.code_var.set(show_code(shown[2]) if shown[2] else "")
                    self.notes.delete(0, tk.END)
                    for text in reversed(shown[3]):
                        self.notes.insert(tk.END, text)
            except Exception:  # noqa: BLE001
                pass
            finally:
                if not self._closed:
                    try:
                        self.after(700, self._refresh)
                    except Exception:  # noqa: BLE001
                        pass

        def _close(self):
            self._closed = True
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
        state["window"] = window_class(host, service)

    def stop():
        state["stopped"] = True
        service.stop(for_good=True)
        bridge.close()

    _ACTIVE["stop"] = stop
    host.add_tool_menu_item(MENU_LABEL, open_window)
    app.after(120, pump)
    if service.enabled():
        threading.Thread(target=service.start, daemon=True).start()


_ACTIVE = {"stop": None}


def unregister(host):
    """
    本体が、このプラグインを外すとき(アプリを起動しなおさずに、新しい版へ入れかえるとき)に呼ぶ。
    待ち受けを止めて、本体に足したもの(ログの控え)を元に戻す。これをしないと、前の版の待ち受けが残って、新しい版がポートを使えない。
    """
    stop, _ACTIVE["stop"] = _ACTIVE["stop"], None
    if stop is not None:
        stop()
