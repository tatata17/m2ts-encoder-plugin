# -*- coding: utf-8 -*-
"""
m2ts-encoder のプラグイン: 読みにくいディスクを ISO に救い出す

傷・汚れ・劣化で、エクスプローラーではコピーできない(途中で止まる・エラーになる)DVD / CD / BD のデータを、
読める所だけでも ISO ファイルに写し取ります。ディスクは読むだけで、書きこみません。

やり方(データ救出の定番の手順です):
  1. 速く読む   … 先頭から大きなかたまりで読む。読めない所に当たったら、そこは後まわしにして、先へ飛ぶ。
                   飛ぶ幅は、読めないのが続くほど大きくする(傷のかたまりを、早く通りぬけるため)
                   「読めない」が、すぐに返ってきたときは、傷ではなく、ドライブがまだ立ちなおっていないだけのことが多いので、
                   先へ飛ばずに、少し待って読みなおす
  2. 細かく読む … 後まわしにした所を、まず、もう一度かたまりで読む(飛びこえた中には、読める所が多い)。
                   それでも読めない所を、1セクタ(2048バイト)ずつ読む。読めない所の両端から、内側へ詰めていく
  3. やり直す   … それでも読めなかったセクタを、決めた回数だけ、読みなおす(何度かやると、読めることがある)
  読めなかった所は、ISO の中では 0 で埋めます。途中で中止しても、そこまでの ISO は使えます。
  同じ出力先でもう一度始めると、続きから(読めた所は読みなおさずに)やります。進みぐあいは「名前.iso.rescue.json」に残します。

  続きにするのは、同じディスクのときだけです。名前と大きさのほか、ディスクごとに違う部分(作った日時など)を読みくらべて確かめます
  (録画機で作ったディスクは、どれも同じ名前になるため)。別のディスクなら、「名前 (2).iso」のように、別の名前で最初から写します。

終わると、読めなかった所が、どのファイルの・どのあたりなのか(VIDEO_TS\\VTS_02_3.VOB の 512MB のあたり、など)を出します。
ファイルの一覧は、ISO9660 という形式の目次から読みます。UDF という形式の目次しか無いディスク(BD や、一部の DVD)では、
読めた量と読めなかった量だけを出し、どのファイルかは出ません。
できた ISO は、「DVD の ISO をエンコードする」に、そのまま渡せます(読めなかった所は、絵や音が乱れます)。
先頭の目次の所が読めなかった ISO も、渡せます(目次が無くても、映像の場所を探して取り出します。2026.12.17.1 から)。

できないこと:
  ・ドライブがディスクを認識しない(エクスプローラーにドライブの中身が出ない・「ディスクを入れてください」と出る)ものは、読めません
  ・コピーガード(CSS・CPRM など)は外しません。暗号化されたディスクは、暗号化されたまま写し取ります
  ・読めないセクタ1つに、ドライブが数十秒かかることがあります。傷が多いと、何時間もかかります(中止は、いつでもできます)
  ・Windows 専用です

本体の内部の関数は、借りていません。

使い方: 「ツール」→「プラグインを更新...」から入れるか、プラグインフォルダにこのファイルを置いて、アプリを起動しなおします。
        「ツール」→「プラグイン」→「読みにくいディスクを ISO に救い出す...」を開きます。
"""
import json
import os
import queue
import re
import struct
import sys
import threading
import time

PLUGIN_API_VERSION = 1
PLUGIN_VERSION = "2026.12.17.1"

MENU_LABEL = "読みにくいディスクを ISO に救い出す..."
LOG_PREFIX = "[ディスク救出] "
SETTINGS_PREFIX = "plugin_disc_rescue_"
SECTOR = 2048
BLOCK = 32                           # 速く読むときの、ひとかたまり(セクタ数。32 = 64KB)
SKIP_MAX = 8192                      # 読めない所で先へ飛ぶ幅の上限(セクタ数。8192 = 16MB)
FAST_FAIL_SEC = 0.3                  # これより早く「読めない」と返ってきたら、傷ではなく、ドライブがまだ準備できていないだけ、とみなす
FAST_RETRIES = 6                     # そのとき、1秒おきに、この回数まで、同じ所を読みなおす
MAP_SAVE_SEC = 30                    # 進みぐあいを、この秒数ごとに保存する
UNTRIED, GOOD, BAD, LATER = 0, 1, 2, 3     # セクタの状態: まだ / 読めた / 読めなかった / 後まわし


class RescueError(Exception):
    """処理できなかったときの理由(そのまま画面に出す文)"""


# ----------------------------------------------------------------------
# ディスクを、セクタの並びとして読む
# ----------------------------------------------------------------------
class FileDevice:
    """ふつうのファイルを、ディスクのかわりに読む(動作の確認用)。bad に入れたセクタは、読めないことにする"""

    def __init__(self, path, bad=(), delay=0.0):
        self.path, self.bad, self.delay = path, set(bad), delay
        self.f = open(path, "rb")
        self.sectors = os.path.getsize(path) // SECTOR
        self.label = os.path.splitext(os.path.basename(path))[0]

    def read(self, sector, count):
        if any(s in self.bad for s in range(sector, sector + count)):
            if self.delay:
                time.sleep(self.delay)
            raise OSError("読めないセクタ(確認用)")
        self.f.seek(sector * SECTOR)
        data = self.f.read(count * SECTOR)
        if len(data) != count * SECTOR:
            raise OSError("短い読みこみ")
        return data

    def cancel(self):
        pass

    def close(self):
        self.f.close()


class WinDevice:
    """Windows のドライブ(G: など)を、ファイルの仕組みを通さずに、じかに読む"""

    def __init__(self, letter):
        import ctypes
        from ctypes import wintypes
        self.ctypes = ctypes
        self.letter = letter[0].upper()
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateFileW.restype = wintypes.HANDLE
        k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
                                    wintypes.DWORD, wintypes.HANDLE]
        k32.ReadFile.restype = wintypes.BOOL
        k32.ReadFile.argtypes = [wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                                 wintypes.LPVOID]
        k32.SetFilePointerEx.restype = wintypes.BOOL
        k32.SetFilePointerEx.argtypes = [wintypes.HANDLE, ctypes.c_longlong, ctypes.POINTER(ctypes.c_longlong), wintypes.DWORD]
        k32.DeviceIoControl.restype = wintypes.BOOL
        k32.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, wintypes.LPVOID,
                                        wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
        k32.CancelIoEx.restype = wintypes.BOOL
        k32.CancelIoEx.argtypes = [wintypes.HANDLE, wintypes.LPVOID]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        self.k32 = k32
        generic_read, share_read_write, open_existing = 0x80000000, 0x00000003, 3
        handle = k32.CreateFileW("\\\\.\\" + self.letter + ":", generic_read, share_read_write, None, open_existing, 0, None)
        if handle is None or handle == wintypes.HANDLE(-1).value:
            code = ctypes.get_last_error()
            raise RescueError(f"ドライブ {self.letter}: を開けませんでした(Windows のエラー {code}: {ctypes.FormatError(code).strip()})。"
                              "ディスクが入っているか・ドライブが認識しているかを、確かめてください")
        self.handle = handle
        self.buffer = ctypes.create_string_buffer(BLOCK * SECTOR)
        self.label = volume_label(self.letter)
        self.sectors = self._size()

    def _size(self):
        ctypes = self.ctypes
        from ctypes import wintypes
        length, got = ctypes.c_longlong(0), wintypes.DWORD(0)
        ioctl_disk_get_length_info = 0x0007405C
        if self.k32.DeviceIoControl(self.handle, ioctl_disk_get_length_info, None, 0, ctypes.byref(length), 8,
                                    ctypes.byref(got), None) and length.value > 0:
            return length.value // SECTOR
        try:                                         # だめなら、ディスクの目次(ISO9660)に書いてある大きさ
            head = self.read(16, 1)
            if head[1:6] == b"CD001":
                return struct.unpack_from("<I", head, 80)[0]
        except OSError:
            pass
        raise RescueError("ディスクの大きさが分かりませんでした(ドライブが、ディスクを認識していないようです)")

    def read(self, sector, count):
        ctypes = self.ctypes
        from ctypes import wintypes
        if not self.k32.SetFilePointerEx(self.handle, sector * SECTOR, None, 0):
            raise OSError(ctypes.get_last_error(), "位置を動かせません")
        got = wintypes.DWORD(0)
        if not self.k32.ReadFile(self.handle, self.buffer, count * SECTOR, ctypes.byref(got), None):
            raise OSError(ctypes.get_last_error(), "読めません")
        if got.value != count * SECTOR:
            raise OSError(0, "短い読みこみ")
        return self.buffer.raw[:count * SECTOR]

    def cancel(self):
        """読みこみの途中(ドライブが、読めないセクタで粘っている最中)でも、打ちきる"""
        try:
            self.k32.CancelIoEx(self.handle, None)
        except Exception:  # noqa: BLE001
            pass

    def close(self):
        try:
            self.k32.CloseHandle(self.handle)
        except Exception:  # noqa: BLE001
            pass


def list_drives():
    """光学ドライブ(CD / DVD / BD)の一覧。[(文字, 表示する名前)…]"""
    if sys.platform != "win32":
        return []
    import ctypes
    k32 = ctypes.WinDLL("kernel32")
    mask, result = k32.GetLogicalDrives(), []
    for i in range(26):
        letter = chr(65 + i)
        if mask >> i & 1 and k32.GetDriveTypeW(letter + ":\\") == 5:
            label = volume_label(letter)
            result.append((letter, f"{letter}: {label}" if label else f"{letter}:(名前を読めません・ディスクなし)"))
    return result


def volume_label(letter):
    if sys.platform != "win32":
        return ""
    import ctypes
    name = ctypes.create_unicode_buffer(261)
    try:
        if ctypes.WinDLL("kernel32").GetVolumeInformationW(letter + ":\\", name, 261, None, None, None, None, 0):
            return name.value.strip()
    except Exception:  # noqa: BLE001
        pass
    return ""


def open_device(source):
    """source が「G」「G:」ならドライブ、そうでなければ ファイル(確認用)"""
    if sys.platform == "win32" and re.fullmatch(r"[A-Za-z]:?\\?", source or ""):
        return WinDevice(source)
    if not os.path.isfile(source or ""):
        raise RescueError("ドライブを選んでください")
    return FileDevice(source)


# ----------------------------------------------------------------------
# 進みぐあいの記録(どのセクタが読めたか)
# ----------------------------------------------------------------------
_RUNS = re.compile(rb"\x00+|\x01+|\x02+|\x03+")


def runs_of(states):
    """状態の並びを、[始まり, 個数, 状態] のまとまりにする"""
    return [[m.start(), m.end() - m.start(), states[m.start()]] for m in _RUNS.finditer(bytes(states))]


def save_map(path, states, label):
    data = {"version": 1, "sectors": len(states), "label": label, "runs": [r for r in runs_of(states) if r[2] != UNTRIED]}
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def load_map(path, sectors, label=None):
    """前の続きの記録。無い・大きさが違う・ディスクの名前が違う(= 別のディスク)なら None"""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if data.get("sectors") != sectors:
            return None
        if label is not None and str(data.get("label") or "") != label:
            return None
        states = bytearray(sectors)
        for start, count, value in data.get("runs", []):
            states[start:start + count] = bytes([value]) * count
        return states
    except (OSError, ValueError, TypeError):
        return None


IDENTITY_SECTORS = (16, 17, 18, 256, 257)      # ディスクごとに違う中身が入っている所(作った日時・名前など)


def same_disc(device, iso_path, states):
    """
    前に途中まで写した ISO と、いまドライブに入っているディスクが、同じものか。
    名前と大きさが同じでも、別のディスクのことがある(録画機で作ったディスクは、どれも同じ名前になる)。
    そこで、ディスクごとに中身が違うセクタ(作った日時などが入っている)を、ISO に写してある分と読みくらべる。
    1つでも違えば、別のディスク。くらべられるセクタが1つも無ければ(そこが読めないディスク)、同じとみなす。
    """
    try:
        with open(iso_path, "rb") as f:
            for sector in IDENTITY_SECTORS:
                if sector >= len(states) or states[sector] != GOOD:
                    continue
                try:
                    now = device.read(sector, 1)
                except OSError:
                    continue
                f.seek(sector * SECTOR)
                if f.read(SECTOR) != now:
                    return False
    except OSError:
        return False
    return True


def counts(states):
    return {"good": states.count(GOOD), "bad": states.count(BAD), "later": states.count(LATER),
            "untried": states.count(UNTRIED), "total": len(states)}


def strip_of(states, columns=400):
    """進みぐあいの帯(横 columns 個)。それぞれ、いちばん悪い状態で代表させる: 読めなかった > 後まわし > まだ > 読めた"""
    total = len(states)
    result = bytearray(columns)
    for c in range(columns):
        part = states[total * c // columns: max(total * c // columns + 1, total * (c + 1) // columns)]
        result[c] = BAD if BAD in part else LATER if LATER in part else UNTRIED if UNTRIED in part else GOOD
    return bytes(result)


# ----------------------------------------------------------------------
# 救い出す
# ----------------------------------------------------------------------
def rescue(device, iso_path, retries=2, states=None, report=lambda phase, states: None, should_stop=lambda: False,
           log=lambda s: None, reading=lambda sector: None):
    """
    device のセクタを、iso_path に写し取る。states(前の続き)があれば、読めた所は読みなおさない。
    戻り値: states(セクタごとの状態)。中止しても、そこまでの states を返す。
    """
    total = device.sectors
    if states is None or len(states) != total:
        states = bytearray(total)
    map_path = iso_path + ".rescue.json"
    out = open(iso_path, "r+b" if os.path.exists(iso_path) else "w+b")
    saved = [time.monotonic()]

    def keep(force=False):
        if force or time.monotonic() - saved[0] >= MAP_SAVE_SEC:
            out.flush()
            save_map(map_path, states, device.label)
            saved[0] = time.monotonic()

    def write(sector, data):
        out.seek(sector * SECTOR)
        out.write(data)

    failures = [0]
    in_vain = [0]            # 待って読みなおしても、だめだった回数(続けて)。多いときは、待つのをやめる

    def try_read(sector, count, patient=True):
        """
        読めたら True。patient のときは、「すぐに」読めないと返ってきた場合に、少し待って読みなおす。
        傷のあるセクタは、ドライブが何秒も粘ってから「読めない」と返す。すぐ返ってくるのは、たいてい、直前の傷のせいで
        ドライブがまだ立ちなおっていないだけ(回転を落としている・位置を合わせなおしている)。そこで先へ飛ぶと、
        読めるはずの所まで、まとめて後まわしにしてしまう。
        """
        reading(sector)                                  # いま、どこを読もうとしているか(ドライブが粘っているとき、画面に出す)
        # 待っても毎回だめなドライブ(読めないセクタを、いつも、すぐ「読めない」と返すもの)では、待つだけ時間のむだなので、やめる
        patient = patient and in_vain[0] < 5
        for attempt in range(FAST_RETRIES + 1 if patient else 1):
            started = time.monotonic()
            try:
                data = device.read(sector, count)
            except OSError as e:
                took = time.monotonic() - started
                failures[0] += 1
                if failures[0] <= 12:                    # 手がかりになるので、最初のいくつかは、理由をログに残す
                    log(f"読めませんでした: {sector * SECTOR // 1048576:,} MB の所({count} セクタ)・{took:.1f} 秒・"
                        f"Windows のエラー {getattr(e, 'errno', None)}" + ("(すぐ返ってきたので、待って読みなおします)"
                                                                      if patient and took < FAST_FAIL_SEC and attempt < FAST_RETRIES else ""))
                if not patient or took >= FAST_FAIL_SEC or attempt >= FAST_RETRIES or should_stop():
                    if patient and took < FAST_FAIL_SEC and attempt >= FAST_RETRIES:
                        in_vain[0] += 1
                    return False
                for _ in range(10):                      # 1秒待つ(中止は、すぐ効くように)
                    if should_stop():
                        return False
                    time.sleep(0.1)
                continue
            write(sector, data)
            states[sector:sector + count] = bytes([GOOD]) * count
            in_vain[0] = 0
            return True
        return False

    try:
        report("ISO の入れものを作っています(出力先によっては、少しかかります)", states)
        out.truncate(total * SECTOR)                    # 先に、ディスクと同じ大きさにしておく(読めない所は 0 のまま)
        report("速く読んでいます", states)
        # ---- 1. 速く読む
        position, skip = 0, BLOCK
        while position < total and not should_stop():
            count = min(BLOCK, total - position)
            part = states[position:position + count]
            if UNTRIED not in part:
                position += count
                continue
            if try_read(position, count):
                position += count
                skip = BLOCK
            elif should_stop():
                break
            else:
                jump = min(skip, total - position)       # 読めなかった: ここから jump ぶんを後まわしにして、先へ
                for s in range(position, position + jump):
                    if states[s] == UNTRIED:
                        states[s] = LATER
                position += jump
                skip = min(SKIP_MAX, skip * 2)
            report("速く読んでいます", states)
            keep()
        # ---- 1.5 後まわしにした所を、もう一度、かたまりで読む(飛びこえた中には、ふつうに読める所が多い。1セクタずつより、ずっと速い)
        for start, count, value in runs_of(states):
            if value != LATER or should_stop():
                continue
            position = start
            while position < start + count and not should_stop():
                size = min(BLOCK, start + count - position)
                try_read(position, size)   # 読めなかったかたまりは、後まわしのまま。次の「細かく読む」で
                position += size
                report("後まわしにした所を、まとめて読みなおしています", states)
                keep()
        # ---- 2. 細かく読む(後まわしにした所を、両端から1セクタずつ)
        for start, count, value in runs_of(states):
            if value != LATER or should_stop():
                continue
            low, high = start, start + count - 1
            while low <= high and not should_stop():     # 前から。読めなくなるまで
                if not try_read(low, 1):
                    break
                low += 1
                report("細かく読んでいます", states)
                keep()
            while high >= low and not should_stop():     # 後ろから。読めなくなるまで
                if not try_read(high, 1):
                    break
                high -= 1
                report("細かく読んでいます", states)
                keep()
            for sector in range(low, high + 1):          # 残り(読めない所にはさまれた部分)を、1つずつ
                if should_stop():
                    break
                if not try_read(sector, 1) and not should_stop():
                    states[sector] = BAD
                report("細かく読んでいます", states)
                keep()
        # ---- 3. やり直す
        for attempt in range(1, retries + 1):
            bad = [s for start, count, value in runs_of(states) if value == BAD for s in range(start, start + count)]
            if not bad or should_stop():
                break
            if attempt % 2 == 0:
                bad.reverse()                            # 1回おきに、逆の順で(ヘッドの動き方を変えると、読めることがある)
            got = 0
            for sector in bad:
                if should_stop():
                    break
                got += 1 if try_read(sector, 1) else 0
                report(f"読めなかった所を、読みなおしています({attempt} / {retries} 回目)", states)
                keep()
            log(f"読みなおし {attempt} 回目: {len(bad)} セクタのうち {got} セクタが読めました")
    finally:
        try:
            keep(force=True)
        finally:
            out.close()
    return states


# ----------------------------------------------------------------------
# 読めなかった所が、どのファイルか
# ----------------------------------------------------------------------
def iso_files(iso_path):
    """ISO の中のファイルの一覧 [(名前, 始まりのセクタ, セクタ数)…](ISO9660 の目次から。読めなければ空)"""
    result = []
    try:
        with open(iso_path, "rb") as f:
            f.seek(16 * SECTOR)
            head = f.read(SECTOR)
            if len(head) < SECTOR or head[1:6] != b"CD001" or head[0] != 1:
                return []
            todo = [("", struct.unpack_from("<I", head, 158)[0], struct.unpack_from("<I", head, 166)[0])]
            seen = set()
            while todo and len(seen) < 5000:
                folder, lba, size = todo.pop()
                if lba in seen:
                    continue
                seen.add(lba)
                f.seek(lba * SECTOR)
                data = f.read(min(size, 8 * 1024 * 1024))
                pos = 0
                while pos < len(data):
                    length = data[pos]
                    if length == 0:
                        pos = (pos // SECTOR + 1) * SECTOR
                        continue
                    record = data[pos:pos + length]
                    pos += length
                    if len(record) < 34:
                        break
                    name = record[33:33 + record[32]].decode("ascii", errors="replace").split(";")[0].rstrip(".")
                    if name in ("\x00", "\x01", ""):
                        continue
                    extent, bytes_ = struct.unpack_from("<I", record, 2)[0], struct.unpack_from("<I", record, 10)[0]
                    path = (folder + "\\" + name) if folder else name
                    if record[25] & 2:
                        todo.append((path, extent, bytes_))
                    else:
                        result.append((path, extent, -(-bytes_ // SECTOR)))
    except (OSError, struct.error, IndexError):
        return []
    return sorted(result, key=lambda item: item[1])


def has_disc_toc(iso_path):
    """ISO の先頭に、ディスクの目次(ISO9660 か UDF)の印があるか"""
    try:
        with open(iso_path, "rb") as f:
            f.seek(16 * SECTOR)
            pvd = f.read(6)
            f.seek(256 * SECTOR)
            anchor = f.read(2)
    except OSError:
        return False
    return pvd[1:6] == b"CD001" or anchor == b"\x02\x00"


def summary(states, iso_path):
    """結果の文(読めた割合と、読めなかった所が、どのファイルの・どのあたりか)"""
    c = counts(states)
    lost = c["bad"] + c["later"] + c["untried"]
    lines = [f"ぜんたい {c['total']:,} セクタ({c['total'] * SECTOR / 1048576:,.0f} MB)のうち、"
             f"読めた {c['good']:,} セクタ({c['good'] * 100 / max(1, c['total']):.3f}%)",
             f"読めなかった {c['bad']:,} セクタ / まだ試していない {c['later'] + c['untried']:,} セクタ"
             f"(あわせて {lost * SECTOR / 1048576:,.2f} MB)"]
    if lost == 0:
        return "\n".join(lines + ["ぜんぶ読めました。"])
    if c["later"] + c["untried"]:
        lines.append(f"まだ細かく読みなおしていない所が {(c['later'] + c['untried']) * SECTOR / 1048576:,.1f} MB あります。"
                     "同じ出力先でもう一度始めると、続きから(そこだけ)読みなおします")
    holes = [(start, count) for start, count, value in runs_of(states) if value != GOOD]
    files = iso_files(iso_path)
    if not files:
        lines.append("どのファイルかは、出せません(ISO9660 の目次が無い = UDF だけのディスクか、目次のある所が読めませんでした)。")
        if not has_disc_toc(iso_path):
            lines.append("")
            lines.append("ディスクの目次(ISO9660 / UDF)が読めていないので、この ISO は、ディスクとしては開けません。")
            lines.append("DVD の映像なら、「DVD の ISO をエンコードする」に、この ISO をそのまま渡してください。"
                         "目次が無くても、映像の場所を探して取り出します(残っていれば、タイトルごとの目次も使います)。")
        return "\n".join(lines)
    lines.append("")
    lines.append("読めなかった所があるファイル:")
    touched = 0
    for name, first, size in files:
        parts = [(max(start, first), min(start + count, first + size)) for start, count in holes
                 if start < first + size and first < start + count]
        if not parts:
            continue
        touched += 1
        amount = sum(b - a for a, b in parts)
        where = "、".join(f"{(a - first) * SECTOR // 1048576:,}MB" for a, _b in parts[:6]) + ("…" if len(parts) > 6 else "")
        lines.append(f"  {name}: {len(parts)} か所・あわせて {amount * SECTOR / 1048576:,.2f} MB(先頭から {where} のあたり)")
    covered = sum(min(start + count, first + size) - max(start, first) for start, count in holes for _n, first, size in files
                  if start < first + size and first < start + count)
    if touched == 0:
        lines.append("  ファイルの中には、ありません(ファイルの無い、空きの部分だけです)")
    elif covered < lost:
        lines.append(f"  (このほか、ファイルの無い部分に {(lost - covered) * SECTOR / 1048576:,.2f} MB)")
    return "\n".join(lines)


# ----------------------------------------------------------------------
# 画面
# ----------------------------------------------------------------------
WINDOW_TITLE = "読みにくいディスクを ISO に救い出す"
INTRO = ("傷や劣化でコピーできないディスクを、読める所だけでも ISO ファイルに写し取ります(ディスクは読むだけです)。\n"
         "読めない所は後まわしにして先に全体を読み、あとから細かく読みなおします。途中で中止しても、そこまでの ISO は使えます。"
         "同じ出力先でもう一度始めると、続きからやります。")
WRAP = 900
COLORS = {GOOD: "#3cb44b", BAD: "#d00000", LATER: "#f0a000", UNTRIED: "#cccccc"}
LEGEND = "緑 = 読めた / 灰 = まだ / だいだい = 後まわし(あとで細かく読む) / 赤 = 読めなかった"


def _make_window_class(tk, ttk, messagebox, filedialog):
    class RescueWindow(tk.Toplevel):
        def __init__(self, host):
            super().__init__(host.app)
            self.host = host
            self.title(WINDOW_TITLE)
            self.geometry("960x520")
            self.minsize(760, 440)
            self._queue = queue.Queue()
            self._worker = None                    # 本体は、閉じるときにこの2つ(_worker / _request_stop)を見る
            self._stop = False
            self._device = None
            self._closed = False
            self._last_summary = ""
            self._reading = None                   # (読もうとしているセクタ, 読みはじめた時刻)
            self._phase = ""
            self.test_source = None                # 確認用: ドライブのかわりに読むファイル
            settings = host.settings
            self.drive_var = tk.StringVar(value="")
            self.out_var = tk.StringVar(value=str(settings.get(SETTINGS_PREFIX + "folder", "") or ""))
            try:
                retries = int(settings.get(SETTINGS_PREFIX + "retries", 2))
            except (TypeError, ValueError):
                retries = 2
            self.retries_var = tk.IntVar(value=max(0, min(20, retries)))
            self.status_var = tk.StringVar(value="ドライブと、ISO を置くフォルダを選んで、「開始」を押してください")
            self.count_var = tk.StringVar(value="")

            ttk.Label(self, padding=(10, 10, 10, 4), wraplength=WRAP, justify="left", text=INTRO).pack(fill=tk.X)
            row = ttk.Frame(self, padding=(10, 4))
            row.pack(fill=tk.X)
            ttk.Label(row, text="ドライブ:").pack(side=tk.LEFT)
            self.drive_box = ttk.Combobox(row, textvariable=self.drive_var, state="readonly", width=44)
            self.drive_box.pack(side=tk.LEFT, padx=(6, 0))
            self.refresh_button = ttk.Button(row, text="見なおす", command=self._refresh_drives)
            self.refresh_button.pack(side=tk.LEFT, padx=(6, 0))
            ttk.Label(row, text="読めなかった所を読みなおす回数:").pack(side=tk.LEFT, padx=(18, 0))
            self.retries_box = ttk.Spinbox(row, from_=0, to=20, width=4, textvariable=self.retries_var)
            self.retries_box.pack(side=tk.LEFT, padx=(4, 0))
            row = ttk.Frame(self, padding=(10, 4))
            row.pack(fill=tk.X)
            ttk.Label(row, text="ISO を置くフォルダ:").pack(side=tk.LEFT)
            ttk.Entry(row, textvariable=self.out_var).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(6, 0))
            self.out_button = ttk.Button(row, text="選ぶ...", command=self._choose_out)
            self.out_button.pack(side=tk.LEFT, padx=(6, 0))

            self.canvas = tk.Canvas(self, height=36, background="#ffffff", highlightthickness=1, highlightbackground="#999999")
            self.canvas.pack(fill=tk.X, padx=10, pady=(8, 0))
            ttk.Label(self, padding=(10, 0), foreground="#666666", text=LEGEND).pack(fill=tk.X)
            ttk.Label(self, padding=(10, 6, 10, 0), textvariable=self.count_var, wraplength=WRAP, justify="left").pack(fill=tk.X)

            self.text = tk.Text(self, height=8, wrap="word", state="disabled")
            self.text.pack(fill=tk.BOTH, expand=True, padx=10, pady=(6, 0))

            ops = ttk.Frame(self, padding=(10, 6))
            ops.pack(fill=tk.X)
            self.start_button = ttk.Button(ops, text="開始(続きがあれば、続きから)", command=self._start)
            self.start_button.pack(side=tk.LEFT)
            self.stop_button = ttk.Button(ops, text="中止", command=self._request_stop)
            self.stop_button.pack(side=tk.LEFT, padx=(6, 0))
            self.save_button = ttk.Button(ops, text="結果を保存...", command=self._save_summary)
            self.save_button.pack(side=tk.LEFT, padx=(6, 0))
            ttk.Button(ops, text="閉じる", command=self._close).pack(side=tk.RIGHT)
            ttk.Label(self, padding=(10, 0, 10, 10), textvariable=self.status_var, wraplength=WRAP, justify="left").pack(fill=tk.X)

            self.protocol("WM_DELETE_WINDOW", self._close)
            self._strip = bytes([UNTRIED]) * 400
            self.canvas.bind("<Configure>", lambda e: self._draw())
            self._refresh_drives()
            self._update_buttons()
            self.after(150, self._poll)

        def _busy(self):
            return self._worker is not None and self._worker.is_alive()

        def _update_buttons(self):
            busy = self._busy()
            for widget in (self.start_button, self.refresh_button, self.out_button):
                widget.state(["disabled" if busy else "!disabled"])
            self.stop_button.state(["!disabled" if busy else "disabled"])
            self.save_button.state(["!disabled" if self._last_summary and not busy else "disabled"])

        def _refresh_drives(self):
            self._drives = list_drives()
            names = [name for _letter, name in self._drives]
            self.drive_box.configure(values=names)
            if names and self.drive_var.get() not in names:
                self.drive_var.set(names[0])
            if not names:
                self.drive_var.set("")
                self.status_var.set("光学ドライブが見つかりません(Windows 専用です)")

        def _choose_out(self):
            chosen = filedialog.askdirectory(parent=self, title="ISO を置くフォルダを選ぶ",
                                             initialdir=self.out_var.get().strip() or None)
            if chosen:
                self.out_var.set(os.path.normpath(chosen))

        def _draw(self):
            c = self.canvas
            c.delete("all")
            try:
                width = max(100, int(c.winfo_width()))
            except (tk.TclError, TypeError, ValueError):
                width = 900
            strip, n = self._strip, len(self._strip)
            start = 0
            while start < n:                             # 同じ色が続く所は、1つの四角で
                end = start
                while end < n and strip[end] == strip[start]:
                    end += 1
                c.create_rectangle(width * start / n, 0, width * end / n, 40, fill=COLORS[strip[start]], outline="")
                start = end

        def _show(self, text):
            self.text.configure(state="normal")
            self.text.delete("1.0", tk.END)
            self.text.insert("1.0", text)
            self.text.configure(state="disabled")

        # ---- 始める
        def _start(self):
            if self._busy():
                return
            chosen = self.drive_var.get()
            source = self.test_source or next((letter for letter, name in getattr(self, "_drives", []) if name == chosen), "")
            folder = self.out_var.get().strip()
            if not source:
                messagebox.showinfo(WINDOW_TITLE, "ドライブを選んでください。", parent=self)
                return
            if not folder:
                messagebox.showinfo(WINDOW_TITLE, "ISO を置くフォルダを選んでください。", parent=self)
                self._choose_out()
                folder = self.out_var.get().strip()
                if not folder:
                    return
            try:
                os.makedirs(folder, exist_ok=True)
                retries = max(0, min(20, int(self.retries_var.get())))
            except OSError as e:
                messagebox.showerror(WINDOW_TITLE, f"フォルダを作れません。\n{e}", parent=self)
                return
            except (tk.TclError, TypeError, ValueError):
                retries = 2
            self.host.settings[SETTINGS_PREFIX + "folder"] = folder
            self.host.settings[SETTINGS_PREFIX + "retries"] = retries
            try:
                self.host.save_settings()
            except Exception:  # noqa: BLE001
                pass
            self._stop = False
            self._last_summary = ""
            self._show("")
            self._worker = threading.Thread(target=self._work, args=(source, folder, retries), daemon=True)
            self._worker.start()
            self._update_buttons()

        def _work(self, source, folder, retries):
            def log(line):
                self.host.log(LOG_PREFIX + line)
            device = None
            try:
                self._queue.put(("status", "ドライブを開いています..."))
                device = open_device(source)
                self._device = device
                name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", device.label).strip(" .") or "DISC"
                iso_path = os.path.join(folder, name + ".iso")
                states = load_map(iso_path + ".rescue.json", device.sectors, device.label) if os.path.exists(iso_path) else None
                if states is not None and not same_disc(device, iso_path, states):
                    log("同じ名前・同じ大きさの ISO がありますが、中身が別のディスクのものでした。続きにはせず、別の名前で最初から写します")
                    states = None
                if states is None and os.path.exists(iso_path):
                    number = 2                           # 別のディスクの ISO がある: 上書きしないで、別の名前に
                    while os.path.exists(os.path.join(folder, f"{name} ({number}).iso")):
                        number += 1
                    iso_path = os.path.join(folder, f"{name} ({number}).iso")
                need = device.sectors * SECTOR
                try:
                    import shutil
                    free = shutil.disk_usage(folder).free + (os.path.getsize(iso_path) if os.path.exists(iso_path) else 0)
                    if free < need:
                        raise RescueError(f"出力先の空きが足りません(空き {free // 1048576:,} MB / 必要 {need // 1048576:,} MB)")
                except OSError:
                    pass
                log(f"始めます: {source} → {iso_path}({need // 1048576:,} MB)" + ("。続きから" if states is not None else ""))
                shown = [0.0, ""]

                def report(phase, current):
                    now = time.monotonic()
                    if now - shown[0] < 1.0 and phase == shown[1]:
                        return                           # 1秒に1回まで(段階が変わったときは、すぐ出す)
                    shown[0], shown[1] = now, phase
                    self._queue.put(("progress", phase, counts(current), strip_of(current)))
                states = rescue(device, iso_path, retries=retries, states=states, report=report,
                                should_stop=lambda: self._stop, log=log,
                                reading=lambda sector: setattr(self, "_reading", (sector, time.monotonic())))
                self._queue.put(("progress", "", counts(states), strip_of(states)))
                text = summary(states, iso_path)
                c = counts(states)
                done = c["bad"] + c["later"] + c["untried"] == 0
                if done:
                    try:
                        os.remove(iso_path + ".rescue.json")     # ぜんぶ読めたら、続き用の記録は要らない
                    except OSError:
                        pass
                head = ("中止しました。そこまでの ISO は使えます。同じ出力先で始めなおすと、続きからやります。" if self._stop
                        else "終わりました。" if done else "終わりました(読めなかった所があります。もう一度始めると、そこだけ読みなおします)。")
                self._queue.put(("done", head + "\n" + iso_path + "\n\n" + text, head))
                log(head + " " + iso_path)
                for line in text.splitlines()[:2]:
                    log(line)
            except RescueError as e:
                self._queue.put(("done", "", "できませんでした: " + str(e)))
                log("できませんでした: " + str(e))
            except Exception as e:  # noqa: BLE001
                self._queue.put(("done", "", f"できませんでした: {type(e).__name__}: {e}"))
                log(f"できませんでした: {type(e).__name__}: {e}")
            finally:
                self._device = None
                self._reading = None
                if device is not None:
                    device.close()

        def _request_stop(self):
            """中止(本体を閉じるときにも呼ばれる)。ドライブが読めないセクタで粘っている最中でも、打ちきる"""
            if self._busy():
                self._stop = True
                self.status_var.set("中止しています...(ドライブが止まるまで、少しかかることがあります)")
                device = self._device
                if device is not None:
                    device.cancel()

        def _save_summary(self):
            if not self._last_summary:
                return
            path = filedialog.asksaveasfilename(parent=self, title="結果を保存", defaultextension=".txt",
                                                filetypes=[("テキスト", "*.txt")], initialfile="ディスク救出の結果.txt")
            if not path:
                return
            try:
                with open(path, "w", encoding="utf-8-sig", newline="\r\n") as f:
                    f.write(self._last_summary + "\n")
            except OSError as e:
                messagebox.showerror(WINDOW_TITLE, f"保存できませんでした。\n{e}", parent=self)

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
            reading = self._reading
            if reading is not None and not self._stop and time.monotonic() - reading[1] >= 3.0:
                # ドライブが、読めない所で粘っている: 止まったわけではないことを、出しておく
                self.status_var.set(f"{self._phase or '読んでいます'}... {reading[0] * SECTOR // 1048576:,} MB の所で、ドライブの返事を "
                                    f"{int(time.monotonic() - reading[1])} 秒 待っています(傷のある所では、1か所に数十秒かかることがあります)")
            try:
                while True:
                    kind, *rest = self._queue.get_nowait()
                    if kind == "status":
                        self.status_var.set(rest[0])
                    elif kind == "progress":
                        phase, c, strip = rest
                        self._strip = strip
                        self._draw()
                        self.count_var.set(
                            f"読めた {c['good'] * SECTOR / 1048576:,.0f} / {c['total'] * SECTOR / 1048576:,.0f} MB"
                            f"({c['good'] * 100 / max(1, c['total']):.2f}%)   読めなかった {c['bad']:,} セクタ   "
                            f"後まわし・まだ {c['later'] + c['untried']:,} セクタ")
                        if phase:
                            self._phase = phase
                            self.status_var.set(phase + "...")
                    elif kind == "done":
                        text, head = rest
                        self._last_summary = text
                        if text:
                            self._show(text)
                        self.status_var.set(head)
            except queue.Empty:
                pass

        def _close(self):
            if self._busy():
                if not messagebox.askyesno("確認", "処理の途中です。中止して閉じますか?\n(そこまでの ISO は残ります。あとで続きからやれます)",
                                           parent=self):
                    return
                self._request_stop()
                self._worker.join(timeout=15)
            self._closed = True
            self.destroy()

    return RescueWindow


def register(host):
    """起動時に、本体から1回呼ばれる"""
    import tkinter as tk
    from tkinter import ttk, messagebox, filedialog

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
        state["window"] = window_class(host)

    host.add_tool_menu_item(MENU_LABEL, open_window)
