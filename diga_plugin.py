# -*- coding: utf-8 -*-
"""diga_plugin.py - レコーダー (DTCP-IP) から録画を取得するプラグイン

m2ts-encoder のプラグインフォルダ (アプリデータフォルダの plugins) に置く。

やっていること:
- ツールメニューに「レコーダーから取得... (個人用)」を追加し、pydtcpip で録画を
  stream 保存する (本体には取り込まず、埋め込みヘルパーを pydtcpip 側の Python で
  子プロセス実行して JSON で連携する。資格情報は pydtcpip の DeviceStore の既定
  読み込みに任せ、このファイルは値に触れない)
- .ts をスキャン対象に足し、サイドカー (.diga.json) から番組情報を返す
- エンコード後の出力名が rplsinfo で決まらない場合に、行の番組名から名前を返す
"""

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
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import Dict, List, Optional, Tuple

PLUGIN_API_VERSION = 1
PLUGIN_VERSION = "2026.12.12.1"   # 自動更新の一覧(plugins.json)が見る版。中身を変えたら上げる

NO_PROGRAM_INFO = "(番組情報を取得できませんでした)"

_ILLEGAL_CHAR_TO_FULLWIDTH: Dict[str, str] = {
    "\\": "＼",
    "/": "／",
    ":": "：",
    "*": "＊",
    "?": "？",
    '"': "”",
    "<": "＜",
    ">": "＞",
    "|": "｜",
}


# 取得の一覧を途中で止める条件
DIGA_BUSY_LIMIT = 3   # レコーダーが「今は受け付けられない」(HTTP 503)を、この件数続けて返したら止める


def _diga_failure_kind(message: str) -> str:
    """失敗の理由を、やり直す意味があるかで分ける。

    "no_key" … 鍵(credentials.env)が無い・読めない。何度やっても同じなので、一覧ごと止める
    "busy"   … レコーダーが HTTP 503 を返した。続くようなら一覧ごと止める
    ""       … それ以外(今までどおり、やり直してから次へ進む)
    """
    text = message or ""
    if "Place credentials" in text or "PYDTCPIP_CERTIFICATE" in text:
        return "no_key"
    if "HTTP 503" in text:
        return "busy"
    return ""


def _sanitize_title(title: str) -> str:
    """本体の sanitize_title_for_filename と同じ変換 (ファイル名に使えない文字を全角にする)"""
    return "".join(_ILLEGAL_CHAR_TO_FULLWIDTH.get(ch, ch) for ch in title)


def _normalize_date_digits(raw: str) -> str:
    """本体の normalize_date_digits と同じ (数字だけ取り出して YYYYMMDD にする)"""
    digits = re.sub(r"\D", "", raw or "")
    if len(digits) == 6:
        digits = "20" + digits
    elif len(digits) != 8:
        digits = ""
    return digits


def _format_date_digits(date_digits: str) -> str:
    if len(date_digits) != 8:
        return ""
    return f"{date_digits[0:4]}/{date_digits[4:6]}/{date_digits[6:8]}"


def _kill_process_tree(proc) -> None:
    """本体の kill_process_tree と同じ (Windows では taskkill /T で子プロセスごと止める)"""
    if proc is None:
        return
    try:
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW, timeout=15,
            )
        else:
            proc.terminate()
    except Exception:
        pass
    try:
        if proc.poll() is None:
            proc.kill()
    except Exception:
        pass


def _sidecar_path(ts_path: str) -> str:
    return ts_path + ".diga.json"


def _read_sidecar(ts_path: str) -> Optional[dict]:
    try:
        with open(_sidecar_path(ts_path), "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return None


def _write_sidecar(ts_path: str, data: dict) -> None:
    try:
        with open(_sidecar_path(ts_path), "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
    except Exception:
        pass


class RangeSelect:
    """
    Treeviewの複数選択を、エクスプローラーと同じ動きにする。
    標準のTreeviewは、Shift+クリックの範囲の起点を「フォーカス中の行」にし、Ctrl+クリックではフォーカスを
    動かさない。そのため、キーボード(Shift+↑↓)で選択を広げたあとや、Ctrl+クリックのあとに
    Shift+クリックすると、思った起点にならなかった。ここでは起点(アンカー)を1つだけ持ち、
    マウスもキーボードも同じ起点から範囲を作る。
      ・通常クリック / Ctrl+クリック … その行が新しい起点になる
      ・Shift+クリック … 起点からクリックした行までを選択(Ctrl併用なら今の選択に追加)
      ・Shift+↑↓ … 起点からフォーカス行を1つ動かした所までを選択
    """

    PAGE = 10  # Shift+PageUp/Down で動く行数

    def __init__(self, tree):
        self.tree = tree
        self.anchor: Optional[str] = None
        tree.bind("<Button-1>", self._on_click, add="+")
        tree.bind("<Control-Button-1>", self._on_ctrl_click, add="+")
        tree.bind("<Shift-Button-1>", self._on_shift_click)
        tree.bind("<Shift-Down>", lambda e: self._extend(1))
        tree.bind("<Shift-Up>", lambda e: self._extend(-1))
        tree.bind("<Shift-Next>", lambda e: self._extend(self.PAGE))
        tree.bind("<Shift-Prior>", lambda e: self._extend(-self.PAGE))
        tree.bind("<Shift-End>", lambda e: self._extend(len(self.tree.get_children(""))))
        tree.bind("<Shift-Home>", lambda e: self._extend(-len(self.tree.get_children(""))))
        # Shiftを押さない移動キー(↑↓・Home/End・PageUp/Down)は、移動先の行が新しい起点になる
        for key in ("Up", "Down", "Home", "End", "Prior", "Next"):
            tree.bind(f"<{key}>", self._on_plain_key, add="+")

    def _valid_anchor(self, children) -> Optional[str]:
        if self.anchor in children:
            return self.anchor
        return None

    def _on_click(self, event):
        if not (event.state & 0x0001) and not (event.state & 0x0004):  # Shift=0x1, Control=0x4
            row = self.tree.identify_row(event.y)
            if row:
                self.anchor = row
        # 選択とフォーカスの移動は標準の処理に任せる

    def _on_plain_key(self, event):
        if event.state & 0x0001 or event.state & 0x0004:  # Shift / Ctrl が押されているときは対象外
            return
        # 標準の処理で選択・フォーカスが動いたあとの行を、新しい起点にする
        self.tree.after_idle(self._sync_anchor)

    def _sync_anchor(self):
        focus = self.tree.focus()
        if focus:
            self.anchor = focus

    def _on_ctrl_click(self, event):
        row = self.tree.identify_row(event.y)
        if row and not (event.state & 0x0001):
            self.anchor = row
            self.tree.focus(row)  # 標準ではCtrl+クリックでフォーカスが動かない

    def _on_shift_click(self, event):
        row = self.tree.identify_row(event.y)
        if not row:
            return "break"
        children = self.tree.get_children("")
        anchor = self._valid_anchor(children)
        if anchor is None:
            focus = self.tree.focus()
            selection = self.tree.selection()
            anchor = focus if focus in children else (selection[0] if selection else row)
            self.anchor = anchor
        start, end = sorted((children.index(anchor), children.index(row)))
        rng = children[start:end + 1]
        if event.state & 0x0004:  # Ctrl+Shift: 今の選択に範囲を追加
            self.tree.selection_add(rng)
        else:
            self.tree.selection_set(rng)
        self.tree.focus(row)
        return "break"

    def _extend(self, direction: int):
        children = self.tree.get_children("")
        if not children:
            return "break"
        current = self.tree.focus()
        if current not in children:
            selection = self.tree.selection()
            current = selection[-1] if selection else children[0]
        anchor = self._valid_anchor(children)
        if anchor is None:
            anchor = current
            self.anchor = anchor
        idx_next = max(0, min(len(children) - 1, children.index(current) + direction))
        next_iid = children[idx_next]
        start, end = sorted((children.index(anchor), idx_next))
        self.tree.selection_set(children[start:end + 1])
        self.tree.focus(next_iid)
        self.tree.see(next_iid)
        return "break"



# ---------------------------------------------------------------------------
# レコーダー取得 (個人ビルド専用): pydtcpip ヘルパーの起動まわり
# ---------------------------------------------------------------------------
# pydtcpip は Python 3.13 以上が必須のため、本体には取り込まず、
# 埋め込みヘルパーを pydtcpip 側の Python で子プロセス実行して JSON で連携する。
# 資格情報は %APPDATA%\pydtcpip\credentials.env を pydtcpip が読むだけで、
# 本体・ヘルパーとも値には触れない。

DIGA_HELPER_SOURCE = r'''# -*- coding: utf-8 -*-
"""diga_helper.py - m2ts_encoder_diga (個人ビルド) 専用の pydtcpip 連携ヘルパー。

本体 (.pyw) から子プロセスとして起動され、結果を標準出力へ JSON で返す。
  servers : 発見した機器の一覧を {"servers": [...]} の1行 JSON で返す
  browse  : 指定フォルダの子要素を {"entries": [...]} の1行 JSON で返す
  save    : 録画を stream 保存する。進捗は JSON Lines ({"type": "progress", ...})、
            最後に {"type": "done", ...} か {"type": "error", ...} を返す
ログは標準エラーへ出す。資格情報は pydtcpip の DeviceStore の既定動作
(Windows では %APPDATA%\\pydtcpip\\credentials.env) に任せ、
このスクリプト自体は資格情報の値に触れない。
"""

import argparse
import asyncio
import json
import sys
import time


def emit(obj) -> None:
    # Windows の標準出力のコードページに左右されないよう、UTF-8 のバイト列で直接書く
    sys.stdout.buffer.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
    sys.stdout.buffer.flush()


def _recording_entry(rec) -> dict:
    original = None
    try:
        original = rec.original_resource
    except Exception:
        original = None
    size = None
    duration = rec.duration
    if original is not None:
        size = getattr(original, "cleartext_size", None) or getattr(original, "size", None)
        if not duration:
            duration = getattr(original, "duration", None)
    if size is None and rec.resources:
        sizes = [
            getattr(r, "cleartext_size", None) or getattr(r, "size", None) or 0
            for r in rec.resources
        ]
        size = max(sizes) if sizes else None
        if not duration:
            duration = getattr(rec.resources[0], "duration", None)
    copies = None
    try:
        pv = rec.protection.remaining_copy_count
        if pv.status == "known":
            copies = pv.value
    except Exception:
        copies = None
    quality = None
    if original is None and rec.resources:
        best = _largest_candidate(rec)
        if best is not None:
            quality = _quality_label(best[1])
    return {
        "kind": "recording",
        "id": rec.id,
        "title": rec.title,
        "date": rec.date,
        "duration": duration,
        "channel": rec.channel_name,
        "size": size,
        "copies": copies,
        "original": original is not None,
        "quality": quality,
    }


def _fallback_candidates(recording):
    """保存に使える (Move 専用でない) DTCP リソースを (番号, resource) で返す"""
    candidates = []
    for i, resource in enumerate(recording.resources):
        protocol = getattr(resource, "protocol_info", None)
        if getattr(protocol, "is_dtcp", None) is False:
            continue
        variant = getattr(resource, "variant", None)
        if variant is not None and getattr(variant, "is_move_only", False):
            continue
        candidates.append((i + 1, resource))
    return candidates


def _largest_candidate(recording):
    candidates = _fallback_candidates(recording)
    if not candidates:
        return None
    return max(
        candidates,
        key=lambda t: (
            getattr(t[1], "cleartext_size", None) or getattr(t[1], "size", None) or 0
        ),
    )


def _quality_label(resource):
    """変換リソースの画質表示 (例: 1080p / 6Mbps)。分からなければ None"""
    resolution = getattr(resource, "resolution", None)
    if resolution and "x" in str(resolution):
        height = str(resolution).rsplit("x", 1)[-1].strip()
        if height.isdigit():
            return f"{height}p"
    bitrate = getattr(resource, "bitrate", None)
    if bitrate:
        return f"{bitrate * 8 / 1_000_000:.0f}Mbps"
    return None


def _choose_resource(recording):
    """保存に使うリソースを選ぶ。(resource, index, fallback) を返す。

    まずオリジナル画質を試し、無い場合は保存できる DTCP リソースの中で
    一番大きいもの (変換画質) にフォールバックする。保存できるリソースが
    1つも無ければ ResourceSelectionError をそのまま送出する。
    """
    from pydtcpip.operations import ResourceSelectionError, select_resource

    try:
        target = select_resource(recording)
        return target, recording.resources.index(target) + 1, False
    except ResourceSelectionError:
        best = _largest_candidate(recording)
        if best is None:
            raise
        index, resource = best
        return resource, index, True


async def _servers() -> list:
    from pydtcpip import DLNAClient

    async with DLNAClient() as dlna:
        servers = await dlna.discover(timeout=4.0)
        result = []
        for server in servers:
            desc = server.description
            result.append(
                {
                    "name": desc.friendly_name,
                    "manufacturer": desc.manufacturer,
                    "model": desc.model_name,
                    "location": desc.location,
                    "profile": server.profile.name,
                    "unverified": bool(server.profile.is_unverified),
                }
            )
        return result


async def _browse(location: str, object_id: str) -> list:
    from pydtcpip import Container, DLNAClient, Recording

    async with DLNAClient() as dlna:
        server = await dlna.get_server(location)
        objects = None
        last_error = None
        # DIGA 側の一時的な状態で Browse が UPnP 720 になることがあるため、間隔を置いて再試行する
        for attempt in range(3):
            try:
                objects = await server.browse_all(object_id)
                break
            except Exception as ex:  # noqa: BLE001 - エラー内容は呼び出し元へ返す
                last_error = ex
                if attempt < 2:
                    await asyncio.sleep(2.0)
        if objects is None:
            raise RuntimeError(str(last_error))
        entries = []
        for obj in objects:
            if isinstance(obj, Container):
                entries.append(
                    {
                        "kind": "container",
                        "id": obj.id,
                        "title": obj.title,
                        "child_count": obj.child_count,
                    }
                )
            elif isinstance(obj, Recording):
                entries.append(_recording_entry(obj))
        return entries


async def _save(location: str, recording_id: str, out_path: str):
    from pydtcpip import DTCPClient, DLNAClient, Recording
    from pydtcpip.store import DeviceStore

    store = DeviceStore()
    credentials = store.load_credentials(None)

    async with DLNAClient() as dlna:
        server = await dlna.get_server(location)
        recording = await server.get_metadata(recording_id)
        if not isinstance(recording, Recording):
            raise RuntimeError("指定された ID は録画ではありませんでした")
        target, resource_index, fallback = _choose_resource(recording)
        if fallback:
            emit(
                {
                    "type": "notice",
                    "message": (
                        "オリジナル画質のリソースが無いため、"
                        f"変換画質 (Resource {resource_index}) で保存します"
                    ),
                }
            )
        async with DTCPClient(
            credentials, srm=store.load_srm(), on_srm_update=store.save_srm
        ) as client:
            written = await _pump(client, target, out_path)
        expected_seconds = _diga_parse_duration(getattr(recording, "duration", None))
        report = await asyncio.to_thread(_verify_ts, out_path, expected_seconds)
        for line in report:
            emit({"type": "notice", "message": line})
        return written, resource_index, fallback


def _diga_parse_duration(text):
    if not text:
        return None
    try:
        seconds = 0.0
        for part in str(text).split(":"):
            seconds = seconds * 60 + float(part)
        return seconds
    except (TypeError, ValueError):
        return None


def _detect_ts_layout(fh, size):
    """TS のパケット配置 (間隔, 最初の同期バイトの位置) を実物から判定する。

    ファイルサイズの割り切れ方だけで 188 / 192 (TTS) を決めると、両方で
    割り切れるサイズのときに取り違えて全パケットを異常と誤報する。
    ここでは同期バイト 0x47 が等間隔に並ぶ位相を、先頭と中ほどで実際に
    確かめてから決める。判定できなければ None。
    """
    head = fh.read(1 << 16)
    if len(head) < 188 * 8:
        return None
    for packet_size in (188, 192):
        for base in range(packet_size):
            if base + packet_size * 7 >= len(head):
                break
            if not all(head[base + packet_size * k] == 0x47 for k in range(8)):
                continue
            mid = size // 2
            mid -= (mid - base) % packet_size
            fh.seek(mid)
            probe = fh.read(packet_size * 4)
            n = len(probe) // packet_size
            if n >= 2 and all(probe[packet_size * k] == 0x47 for k in range(n)):
                return packet_size, base
    return None


def _verify_ts(path, expected_seconds):
    """保存した TS の簡易検証。結果の文章 (リスト) を返す。

    ハッシュの正解は機器側に無いので照合はできない。代わりに
    「全部取れたか」を TS の構造から確かめる: パケット境界、同期バイト、
    エラー表示 (TEI)、PID ごとの continuity counter の欠落、最初と最後の
    PCR から求めた長さと番組の長さの一致。問題があってもファイルは
    消さず、警告として報告するだけにする。
    """
    from pathlib import Path

    path = Path(path)
    size = path.stat().st_size
    packets = 0
    sync_errors = 0
    tei_errors = 0
    cc_errors = 0
    last_cc = {}
    first_pcr = None
    last_pcr = None
    with open(path, "rb") as fh:
        layout = _detect_ts_layout(fh, size)
        if layout is None:
            return ["検証: TS の形式を判定できませんでした（検証をスキップしました）"]
        packet_size, sync_offset = layout
        fh.seek(sync_offset)
        while True:
            buf = fh.read(packet_size * 8192)
            if not buf:
                break
            count = len(buf) // packet_size
            for i in range(count):
                off = i * packet_size
                if buf[off] != 0x47:
                    sync_errors += 1
                    continue
                packets += 1
                tei = buf[off + 1] & 0x80
                pid = ((buf[off + 1] & 0x1F) << 8) | buf[off + 2]
                afc = (buf[off + 3] >> 4) & 0x03
                cc = buf[off + 3] & 0x0F
                if tei:
                    tei_errors += 1
                if pid != 0x1FFF:
                    if afc in (2, 3) and buf[off + 4] >= 1 and (buf[off + 5] & 0x80):
                        # discontinuity_indicator がある所は CC が飛んでも正常
                        last_cc.pop(pid, None)
                    if afc in (1, 3):
                        prev = last_cc.get(pid)
                        if prev is not None and cc != (prev + 1) & 0x0F and cc != prev:
                            cc_errors += 1
                        last_cc[pid] = cc
                    if afc in (2, 3) and buf[off + 4] >= 7 and (buf[off + 5] & 0x10):
                        base = (
                            (buf[off + 6] << 25)
                            | (buf[off + 7] << 17)
                            | (buf[off + 8] << 9)
                            | (buf[off + 9] << 1)
                            | (buf[off + 10] >> 7)
                        )
                        if first_pcr is None:
                            first_pcr = base
                        last_pcr = base
    lines = []
    problems = []
    if sync_errors:
        problems.append(f"同期バイト異常 {sync_errors} 件")
    if tei_errors:
        problems.append(f"エラーパケット {tei_errors} 件")
    if cc_errors:
        problems.append(f"パケット欠落の疑い {cc_errors} 件")
    duration = None
    if first_pcr is not None and last_pcr is not None and last_pcr > first_pcr:
        duration = (last_pcr - first_pcr) / 90000.0
    if duration is not None and expected_seconds:
        diff = abs(duration - expected_seconds)
        if diff > max(15.0, expected_seconds * 0.05):
            problems.append(
                f"長さが合いません (取得 {duration / 60:.0f} 分 / 番組 {expected_seconds / 60:.0f} 分)"
            )
    if problems:
        lines.append("検証: " + "、".join(problems) + " — ファイルは保存してあります")
    elif duration is not None:
        lines.append(
            f"検証OK: 長さ {int(duration) // 60} 分 {int(duration) % 60} 秒 / 欠落なし ({packets} パケット)"
        )
    else:
        lines.append(f"検証: 欠落なし ({packets} パケット)。長さは判定できませんでした")
    return lines


async def _pump(client, target, out_path) -> int:
    """operations.save_stream の代わりに使う保存処理。

    save_stream は「機器の申告サイズ (cleartext_size) と実績が1バイトでも違えば
    失敗」にしているが、CATV STB の変換リソースのように申告が実物と違う機器では
    正常な保存まで捨ててしまう。ここでは:
    - 実績が申告より小さい (途中で切れた疑い) → 失敗のまま
    - 実績が申告より大きい → 申告の誤りとして受け入れ、notice で知らせる
    - 実績が申告の3倍を超えた → ループ配信などの異常とみなして中止する
    """
    from pathlib import Path

    from pydtcpip.errors import DTCPError
    from pydtcpip.events import MediaInfoReceived, TransferProgressed, TransferStarted
    from pydtcpip.sinks import FileSink

    dest = Path(out_path)
    if dest.exists():
        raise DTCPError(f"保存先に同じ名前のファイルが既にあります: {dest.name}")
    sink = FileSink(dest)
    # 前回の中断で残った .part は未完成の残りなので、消してから始める
    # (残っていると FileSink が排他作成で失敗して、再試行できなくなる)
    try:
        sink.pending_path.unlink(missing_ok=True)
    except OSError:
        pass
    expected = getattr(target, "cleartext_size", None)
    cap = (expected * 3 + 256 * 1024 * 1024) if expected else None
    total = expected or getattr(target, "size", None)
    state = {"last_emit": 0.0, "written": 0}

    async def handle_event(event) -> None:
        nonlocal total
        if isinstance(event, MediaInfoReceived) and event.method == "GET":
            media = event.media_info
            is_chunked = any(
                name.lower() == "transfer-encoding" and "chunked" in value.lower()
                for name, value in media.headers.items()
            )
            if expected is None and media.content_length is None and not is_chunked:
                raise DTCPError(
                    "The source did not report enough information to verify receipt of the full recording."
                )
        if isinstance(event, TransferStarted):
            if event.total_content_bytes:
                total = event.total_content_bytes
            emit({"type": "progress", "written": 0, "total": total})
        elif isinstance(event, TransferProgressed):
            now = time.monotonic()
            if now - state["last_emit"] >= 0.5 or (total and event.written_bytes >= total):
                state["last_emit"] = now
                emit({"type": "progress", "written": event.written_bytes, "total": total})

    async def write_cb(chunk: bytes) -> None:
        state["written"] += len(chunk)
        if cap is not None and state["written"] > cap:
            raise DTCPError(
                "機器の申告サイズを大きく超えたため、異常とみなして中止しました"
            )
        await sink.write(chunk)

    try:
        written = await client.stream(target, write_cb, on_event=handle_event)
        if written == 0 or (expected is not None and written < expected):
            raise DTCPError("The stream ended without delivering the expected recording data.")
        if expected is not None and written > expected:
            emit(
                {
                    "type": "notice",
                    "message": (
                        f"機器の申告サイズ ({expected / 1024 ** 2:.0f} MB) より大きい "
                        f"{written / 1024 ** 2:.0f} MB で保存されました (申告が実物と違う機器のようです)"
                    ),
                }
            )
        await sink.persist()
    except BaseException:
        await sink.discard()
        raise
    commit = asyncio.create_task(sink.commit())
    try:
        await asyncio.shield(commit)
    except asyncio.CancelledError:
        await commit
    return written


async def _play(location: str, recording_id: str) -> None:
    """録画を復号しながら標準出力へ流す (VLC の標準入力に渡すためのプレビュー用)。
    標準出力はメディアデータ専用なので、エラーは標準エラーへ出す。"""
    from pydtcpip import DTCPClient, DLNAClient, Recording
    from pydtcpip.store import DeviceStore

    store = DeviceStore()
    credentials = store.load_credentials(None)

    async with DLNAClient() as dlna:
        server = await dlna.get_server(location)
        recording = await server.get_metadata(recording_id)
        if not isinstance(recording, Recording):
            raise RuntimeError("指定された ID は録画ではありませんでした")
        target, _index, _fallback = _choose_resource(recording)
        out = sys.stdout.buffer

        async def write_cb(chunk: bytes) -> None:
            out.write(chunk)

        async with DTCPClient(
            credentials, srm=store.load_srm(), on_srm_update=store.save_srm
        ) as client:
            await client.stream(target, write_cb)
        out.flush()


def main() -> int:
    parser = argparse.ArgumentParser(description="pydtcpip helper for m2ts_encoder_diga")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("servers")
    p_browse = sub.add_parser("browse")
    p_browse.add_argument("--server", required=True)
    p_browse.add_argument("--id", required=True)
    p_save = sub.add_parser("save")
    p_save.add_argument("--server", required=True)
    p_save.add_argument("--id", required=True)
    p_save.add_argument("--out", required=True)
    p_play = sub.add_parser("play")
    p_play.add_argument("--server", required=True)
    p_play.add_argument("--id", required=True)
    args = parser.parse_args()

    if args.command == "play":
        try:
            asyncio.run(_play(args.server, args.id))
            return 0
        except Exception as ex:  # noqa: BLE001 - 標準出力はメディア専用なので標準エラーへ
            print(f"{type(ex).__name__}: {ex}", file=sys.stderr, flush=True)
            return 1

    try:
        if args.command == "servers":
            emit({"servers": asyncio.run(_servers())})
        elif args.command == "browse":
            emit({"entries": asyncio.run(_browse(args.server, args.id))})
        elif args.command == "save":
            written, resource_index, fallback = asyncio.run(
                _save(args.server, args.id, args.out)
            )
            emit(
                {
                    "type": "done",
                    "written": written,
                    "path": args.out,
                    "resource_index": resource_index,
                    "fallback": fallback,
                }
            )
        return 0
    except Exception as ex:  # noqa: BLE001 - エラー内容は呼び出し元へ返す
        emit({"type": "error", "message": f"{type(ex).__name__}: {ex}"})
        return 1


if __name__ == "__main__":
    sys.exit(main())
'''


def _diga_uv_executable() -> Optional[str]:
    cand = os.path.join(os.path.expanduser("~"), ".local", "bin", "uv.exe")
    if os.path.isfile(cand):
        return cand
    return shutil.which("uv") or shutil.which("uv.exe")


# pydtcpip は PyPI から消えたため、このプラグインに同梱している(ファイルの最後、BUNDLED_PYDTCPIP_ZIP)。
# 同梱版は、プラグイン専用の環境に入れて使う。pydtcpip が求める周辺ライブラリ(PyPI に残っているもの):
PYDTCPIP_REQUIREMENTS = (
    "aiohttp>=3.14.5",
    "cryptography>=50.0.2",
    "ecdsa>=0.19.2,<1.0.0",
    "ifaddr>=0.2.0",
    "pydantic>=2.14.3",
    "pydantic-settings>=2.16.2",
    "rich>=15.0.0",
    "typer>=0.29.1",
)


def _bundled_env_dir() -> str:
    """同梱版 pydtcpip を入れる、このプラグイン専用の環境の場所"""
    local = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Local")
    return os.path.join(local, "m2ts_encoder", "pydtcpip_env")


def _env_python(env_dir: str) -> str:
    if sys.platform == "win32":
        return os.path.join(env_dir, "Scripts", "python.exe")
    return os.path.join(env_dir, "bin", "python")


def find_diga_helper_python() -> Optional[str]:
    """pydtcpip を実行できる Python を探す。見つからなければ None

    1) このプラグインの専用環境(同梱版 pydtcpip を入れたもの)
    2) 以前のやり方で入れた uv tool の pydtcpip
    """
    own = _env_python(_bundled_env_dir())
    if os.path.isfile(own):
        return own
    candidates: List[str] = []
    uv = _diga_uv_executable()
    if uv:
        try:
            creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
            result = subprocess.run(
                [uv, "tool", "dir"], capture_output=True, timeout=15, creationflags=creationflags
            )
            lines = result.stdout.decode("utf-8", errors="replace").strip().splitlines()
            if lines and lines[0].strip():
                candidates.append(
                    os.path.join(lines[0].strip(), "pydtcpip", "Scripts", "python.exe")
                )
        except Exception:
            pass
    for base in (os.environ.get("APPDATA") or "", os.environ.get("LOCALAPPDATA") or ""):
        if base:
            candidates.append(os.path.join(base, "uv", "tools", "pydtcpip", "Scripts", "python.exe"))
    for cand in candidates:
        if cand and os.path.isfile(cand):
            return cand
    return None


def diga_helper_python_works(python: Optional[str]) -> bool:
    """見つけた Python で、実際に pydtcpip を読みこめるかを確かめる。

    ファイルがあっても、土台の Python が壊れている・消えていると動かない
    (uv の管理する Python を Windows が通さない、など)。そのときは False。
    """
    return diga_helper_python_error(python) == ""


def diga_helper_python_error(python: Optional[str]) -> str:
    """見つけた Python で pydtcpip を読みこんでみて、だめだった理由を返す。動けば空文字。"""
    if not python or not os.path.isfile(python):
        return "Python のファイルがありません"
    try:
        result = subprocess.run(
            [python, "-c", "import pydtcpip"], capture_output=True, timeout=120,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
    except subprocess.TimeoutExpired:
        return "2分待っても応答がありませんでした"
    except Exception as e:
        return f"起動できませんでした ({type(e).__name__}: {e})"
    if result.returncode == 0:
        return ""
    text = (result.stderr or b"").decode("utf-8", errors="replace").strip() or (result.stdout or b"").decode("utf-8", errors="replace").strip()
    last = text.splitlines()[-1].strip() if text else ""
    return (last or "理由は出力されませんでした")[:300] + f" (終了コード {result.returncode})"


def extract_diga_helper() -> str:
    """埋め込みヘルパーを一時ファイルへ書き出して、そのパスを返す"""
    fd, path = tempfile.mkstemp(prefix="diga_helper_", suffix=".py")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(DIGA_HELPER_SOURCE)
    return path


def _diga_date_digits(date_text: Optional[str]) -> str:
    """レコーダーの日時文字列 (例: 2025-04-18T06:40:02) から YYYYMMDD を取り出す"""
    digits = re.sub(r"\D", "", (date_text or "")[:10])
    return digits if len(digits) == 8 else ""


def _diga_format_size(size: Optional[int]) -> str:
    if not size:
        return ""
    if size >= 1024 ** 3:
        return f"{size / 1024 ** 3:.2f} GB"
    if size >= 1024 ** 2:
        return f"{size / 1024 ** 2:.1f} MB"
    return f"{size / 1024:.0f} KB"


def _diga_parse_duration(text) -> float:
    """'0:05:02' のような長さを秒に直す。読めないものは -1 (先頭側に寄せる)"""
    if not text:
        return -1.0
    try:
        seconds = 0.0
        for part in str(text).split(":"):
            seconds = seconds * 60 + float(part)
        return seconds
    except (TypeError, ValueError):
        return -1.0


DIGA_VERSION_LABEL = "3.27"  # 3.16/3.17 は GPT 側フォークの番号と重なるため欠番


def _diga_scan_saved_rows(dest: str) -> List[dict]:
    """保存先フォルダ (サブフォルダ含む) の .ts を読み取り、一覧用の行を作る。

    .diga.json サイドカーがあれば番組名・チャンネル・放送日を使い、
    無ければファイル名 (タイトル,YYYYMMDD.ts) から拾う。
    """
    rows: List[dict] = []
    for root, _dirs, files in os.walk(dest):
        for name in sorted(files):
            if not name.lower().endswith(".ts"):
                continue
            path = os.path.join(root, name)
            try:
                size = os.path.getsize(path)
            except OSError:
                continue
            stem = name[:-3]
            title = stem
            date = ""
            channel = ""
            recording_id = ""
            meta = None
            try:
                with open(path + ".diga.json", "r", encoding="utf-8") as fh:
                    meta = json.load(fh)
            except Exception:
                meta = None
            if isinstance(meta, dict):
                title = meta.get("program_name") or title
                date = meta.get("broadcast_date") or ""
                channel = meta.get("channel") or ""
                recording_id = meta.get("recording_id") or ""
            if not date:
                head, sep, tail = stem.rpartition(",")
                if sep and len(tail) == 8 and tail.isdigit():
                    if title == stem:
                        title = head
                    date = f"{tail[0:4]}/{tail[4:6]}/{tail[6:8]}"
            rows.append(
                {
                    "kind": "saved",
                    "id": path,
                    "title": title,
                    "date": date,
                    "duration": "",
                    "size": size,
                    "copies": None,
                    "channel": channel,
                    "recording_id": recording_id,
                    "filename": name,
                    "path": path,
                }
            )
    rows.sort(key=lambda r: (r["date"], r["title"]))
    return rows


def _diga_write_saved_csv(rows: List[dict], csv_path: str) -> None:
    """保存済み一覧を CSV に書き出す (Excel で開けるよう BOM 付き UTF-8)。"""
    import csv as _csv

    with open(csv_path, "w", encoding="utf-8-sig", newline="") as fh:
        w = _csv.writer(fh)
        w.writerow(
            [
                "タイトル",
                "放送日",
                "チャンネル",
                "サイズ (GB)",
                "サイズ (バイト)",
                "ファイル名",
                "パス",
                "録画ID",
            ]
        )
        for r in rows:
            size = r.get("size") or 0
            w.writerow(
                [
                    r.get("title", ""),
                    r.get("date", ""),
                    r.get("channel", ""),
                    f"{size / (1024 ** 3):.2f}",
                    size,
                    r.get("filename", ""),
                    r.get("path", ""),
                    r.get("recording_id", ""),
                ]
            )


class DigaWindow(tk.Toplevel):
    """レコーダー (DTCP-IP) から録画を取得する画面 (個人ビルド専用)"""

    def __init__(self, host):
        super().__init__(host.app)
        self.host = host
        self.app = host.app
        self.title(f"レコーダーから取得 (個人用・非公開) v{DIGA_VERSION_LABEL}")
        # v3.13: 880x580 固定だと列幅合計 874px + 縦スクロールバー + 余白で
        # 右端 (「残り回数」列・進捗表示) が切れた (BRG2020 実機 2026-11-21)。
        # 画面幅に合わせて開き、最小幅も列が収まる 940px にする。
        try:
            _sw = self.winfo_screenwidth()
            _sh = self.winfo_screenheight()
            _w = max(960, min(1200, int(_sw * 0.85)))
            _h = max(580, min(760, int(_sh * 0.8)))
        except Exception:
            _w, _h = 1020, 620
        self.geometry(f"{_w}x{_h}")
        self.minsize(940, 460)
        # v3.19: v3.14 で入れた transient + toolwindow 化は取りやめ (Ta の希望)。
        # 取得ウィンドウは通常のウィンドウとして扱い、本体と同じアプリの
        # ウィンドウとしてタスクバーのプレビューに並ぶ形にする (エクスプローラー式)。

        self.helper_python: Optional[str] = None
        self._helper_checking = True        # 実行環境を確かめている途中(開いてすぐの数秒〜数十秒)
        self._search_after_ready = False    # その途中で「探す」を押された(終わったら自動で探す)
        self.helper_path: Optional[str] = None
        self.servers: List[dict] = []
        self.current_location: Optional[str] = None
        self._tabs: List[dict] = []
        self._tab_seq = 0
        # v3.20: 保存リスト (フォルダをまたいで貯めてからまとめて取得する)
        self._save_list: List[dict] = []
        self._save_list_tab_key = None
        self._batch_path_ids: dict = {}
        # v3.22: 保存済み一覧 (保存先フォルダの .ts を読み取る)
        self._saved_tab_key = None
        self._scanning_saved = False
        self._batch: Optional[dict] = None
        self.queue: "queue.Queue" = queue.Queue()
        self.busy = False
        self.downloading = False
        self.cancel_requested = False
        self._proc: Optional[subprocess.Popen] = None
        self._status_base = "準備中"
        self._anim_dots = 0
        self._anim_running = False
        self._write_sidecar = True
        self._play_helper: Optional[subprocess.Popen] = None
        self._play_vlc: Optional[subprocess.Popen] = None
        self._play_stderr: List[str] = []

        top = ttk.Frame(self, padding=8)
        top.pack(fill=tk.X)
        self.search_button = ttk.Button(top, text="レコーダーを探す", command=self._search_servers)
        self.search_button.pack(side=tk.LEFT)
        self.server_var = tk.StringVar()
        self.server_combo = ttk.Combobox(
            top, textvariable=self.server_var, state="readonly", width=52
        )
        self.server_combo.pack(side=tk.LEFT, padx=(8, 0))
        self.server_combo.bind("<<ComboboxSelected>>", self._on_server_selected)
        self.status_var = tk.StringVar(value="準備中...")
        ttk.Label(self, textvariable=self.status_var, padding=(8, 0)).pack(fill=tk.X)

        path_frame = ttk.Frame(self, padding=(8, 2))
        path_frame.pack(fill=tk.X)
        self.up_button = ttk.Button(path_frame, text="← 上のフォルダへ", command=self._go_up)
        self.up_button.pack(side=tk.LEFT)
        self.path_var = tk.StringVar(value="場所: (未接続)")
        ttk.Label(path_frame, textvariable=self.path_var).pack(side=tk.LEFT, padx=(8, 0))
        self.close_tab_button = ttk.Button(
            path_frame, text="タブを閉じる", command=self._close_current_tab, state="disabled"
        )
        self.close_tab_button.pack(side=tk.RIGHT)
        # 保存リストのタブを開いている間だけ出すボタン (通常は隠しておく)
        self.list_remove_button = ttk.Button(
            path_frame, text="リストから削除", command=self._remove_from_savelist
        )
        self.list_clear_button = ttk.Button(
            path_frame, text="リストを空にする", command=self._clear_savelist
        )
        # 保存済み一覧のタブを開いている間だけ出すボタン
        self.csv_button = ttk.Button(
            path_frame, text="CSVに書き出す", command=self._export_saved_csv
        )

        self._heading_labels = {
            "title": "名前",
            "kind": "種類",
            "date": "日時",
            "duration": "長さ",
            "size": "サイズ",
            "copies": "残り回数",
        }
        self._sort_column: Optional[str] = None
        self._sort_reverse = False
        self.notebook = ttk.Notebook(self)
        self.notebook.pack(fill=tk.BOTH, expand=True, padx=8, pady=2)
        self.notebook.bind("<<NotebookTabChanged>>", self._on_tab_changed)
        self._create_tab()

        dest_frame = ttk.Frame(self, padding=8)
        dest_frame.pack(fill=tk.X)
        ttk.Label(dest_frame, text="保存先:").pack(side=tk.LEFT)
        self.dest_var = tk.StringVar(value=self.app.folder)
        ttk.Entry(dest_frame, textvariable=self.dest_var, width=64).pack(side=tk.LEFT, padx=(6, 6))
        ttk.Button(dest_frame, text="参照...", command=self._choose_dest).pack(side=tk.LEFT)

        opt_frame = ttk.Frame(self, padding=(8, 0))
        opt_frame.pack(fill=tk.X)
        self.sidecar_var = tk.BooleanVar(
            value=self.app.settings.get("diga_sidecar", "1") != "0"
        )
        ttk.Checkbutton(
            opt_frame,
            text="番組情報を .diga.json に保存する (オフだと一覧で番組名が出ません)",
            variable=self.sidecar_var,
            command=self._on_sidecar_toggle,
        ).pack(side=tk.LEFT)
        ttk.Button(
            opt_frame, text="資格情報フォルダを開く", command=self._open_credentials_folder
        ).pack(side=tk.RIGHT)
        self.savelist_button = ttk.Button(
            opt_frame, text="保存リスト (0)", command=self._open_savelist_tab
        )
        self.savelist_button.pack(side=tk.RIGHT, padx=(0, 6))
        ttk.Button(
            opt_frame, text="リストに追加", command=self._add_to_save_list
        ).pack(side=tk.RIGHT, padx=(0, 6))
        ttk.Button(
            opt_frame, text="保存済みを確認", command=self._start_saved_scan
        ).pack(side=tk.RIGHT, padx=(0, 6))

        bottom = ttk.Frame(self, padding=(8, 0, 8, 8))
        bottom.pack(fill=tk.X)
        self.download_button = ttk.Button(
            bottom, text="選択した番組を取得", command=self._start_download
        )
        self.download_button.pack(side=tk.LEFT)
        ttk.Button(bottom, text="全選択", command=self._select_all).pack(side=tk.LEFT, padx=(10, 0))
        ttk.Button(bottom, text="選択解除", command=self._deselect_all).pack(side=tk.LEFT, padx=(6, 0))
        self.play_button = ttk.Button(bottom, text="VLCで再生", command=self._toggle_play)
        self.play_button.pack(side=tk.LEFT, padx=(10, 0))
        self.progress = ttk.Progressbar(bottom, mode="determinate", length=260)
        self.progress.pack(side=tk.LEFT, padx=(10, 6))
        self.progress_var = tk.StringVar(value="")
        ttk.Label(bottom, textvariable=self.progress_var).pack(side=tk.LEFT)
        self.cancel_button = ttk.Button(
            bottom, text="キャンセル", command=self._cancel_download, state="disabled"
        )
        self.cancel_button.pack(side=tk.RIGHT)
        ttk.Button(bottom, text="閉じる", command=self._close).pack(side=tk.RIGHT, padx=(0, 6))

        self.protocol("WM_DELETE_WINDOW", self._close)
        self.after(100, self._poll)
        self.after(200, self._init_helper)
        # v3.26: タスクバーのアプリ ID 操作は全廃した。本体は起動時に
        # プロセス ID (tatata17.m2ts-encoder) を設定済みで、プラグイン側の
        # 後付け設定は ID の綴り違い (ハイフンなし) で本体と競合していた。

    # ------------------------------------------------------------------
    # タブ管理 (フォルダごとにタブを開き、タブをまたいで選択できる)
    # ------------------------------------------------------------------
    @property
    def tree(self):
        tab = self._active_tab()
        return tab["tree"] if tab else None

    @property
    def entries(self):
        tab = self._active_tab()
        return tab["entries"] if tab else {}

    @entries.setter
    def entries(self, value):
        tab = self._active_tab()
        if tab is not None:
            tab["entries"] = value

    @property
    def path_stack(self):
        tab = self._active_tab()
        return tab["path_stack"] if tab else []

    @path_stack.setter
    def path_stack(self, value):
        tab = self._active_tab()
        if tab is not None:
            tab["path_stack"] = value

    def _create_tab(self, path_stack=None, title="トップ"):
        self._tab_seq += 1
        key = self._tab_seq
        frame = ttk.Frame(self.notebook)
        columns = ("title", "kind", "date", "duration", "size", "copies")
        tree = ttk.Treeview(frame, columns=columns, show="headings", selectmode="extended")
        for col, label, width in (
            ("title", "名前", 380),
            ("kind", "種類", 124),
            ("date", "日時", 130),
            ("duration", "長さ", 80),
            ("size", "サイズ", 90),
            ("copies", "残り回数", 70),
        ):
            tree.heading(col, text=label, command=lambda c=col: self._sort_by(c))
            # v3.13: 「名前」列だけ伸縮させ、他の列は固定幅にする。
            # ウィンドウを広げても「残り回数」列が右に逃げず、狭めても
            # 横スクロールバーで右端に到達できる。
            tree.column(
                col,
                width=width,
                minwidth=160 if col == "title" else width,
                stretch=(col == "title"),
                anchor=tk.W if col == "title" else tk.CENTER,
            )
        vsb = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        hsb = ttk.Scrollbar(frame, orient="horizontal", command=tree.xview)
        tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        vsb.pack(side=tk.RIGHT, fill=tk.Y)
        hsb.pack(side=tk.BOTTOM, fill=tk.X)
        tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        tree.bind("<Double-1>", lambda _e, k=key: self._on_double_click(k))
        tab = {
            "key": key,
            "frame": frame,
            "tree": tree,
            "entries": {},
            "is_savelist": False,
            "is_savedlist": False,
            "path_stack": list(path_stack or []),
            # メイン画面とまったく同じ範囲選択の動きにする (Shift/Ctrl+クリック、Shift+↑↓)
            "range_select": RangeSelect(tree),
        }
        self._tabs.append(tab)
        self.notebook.add(frame, text=(title or "トップ")[:16])
        self._update_tab_controls()
        return tab

    def _active_tab(self):
        if not self._tabs:
            return None
        try:
            current = self.notebook.select()
        except tk.TclError:
            current = ""
        for tab in self._tabs:
            if str(tab["frame"]) == current:
                return tab
        return self._tabs[0]

    def _tab_by_key(self, key):
        for tab in self._tabs:
            if tab["key"] == key:
                return tab
        return None

    def _update_tab_controls(self):
        state = "!disabled" if len(self._tabs) > 1 else "disabled"
        try:
            self.close_tab_button.state([state])
        except Exception:
            pass

    def _close_current_tab(self):
        if len(self._tabs) <= 1:
            return
        tab = self._active_tab()
        if tab is None:
            return
        if tab.get("is_savelist"):
            # リストのタブを閉じても中身は保持する (ボタンから開き直せる)
            self._save_list_tab_key = None
        if tab.get("is_savedlist"):
            self._saved_tab_key = None
        self.notebook.forget(tab["frame"])
        self._tabs.remove(tab)
        self._update_tab_controls()
        self._on_tab_changed()

    def _on_tab_changed(self, _event=None):
        tab = self._active_tab()
        if tab is None:
            return
        self._update_path_label(tab)
        self._update_heading_marks(tab["tree"])
        self._update_tab_controls()
        # 保存リストのタブを開いている間だけ、リスト操作ボタンを出す
        try:
            if tab.get("is_savelist"):
                self.list_remove_button.pack(side=tk.RIGHT, padx=(0, 6))
                self.list_clear_button.pack(side=tk.RIGHT)
            else:
                self.list_remove_button.pack_forget()
                self.list_clear_button.pack_forget()
            if tab.get("is_savedlist"):
                self.csv_button.pack(side=tk.RIGHT, padx=(0, 6))
            else:
                self.csv_button.pack_forget()
        except Exception:
            pass

    def _update_path_label(self, tab):
        if tab.get("is_savedlist"):
            self.path_var.set("場所: 保存済み一覧 (保存先フォルダの中の .ts ファイル)")
            try:
                self.notebook.tab(tab["frame"], text="保存済み")
            except tk.TclError:
                pass
            return
        if tab.get("is_savelist"):
            self.path_var.set("場所: 保存リスト (フォルダをまたいで貯めた取得候補)")
            try:
                self.notebook.tab(tab["frame"], text="保存リスト")
            except tk.TclError:
                pass
            return
        if tab["path_stack"]:
            label = " / ".join(title for _oid, title in tab["path_stack"])
        else:
            label = "トップ"
        self.path_var.set(f"場所: {label}")
        try:
            self.notebook.tab(tab["frame"], text=(label.split(" / ")[-1] or "トップ")[:16])
        except tk.TclError:
            pass

    def _update_heading_marks(self, tree=None):
        tree = tree or self.tree
        if tree is None:
            return
        for col, label in self._heading_labels.items():
            mark = ""
            if col == self._sort_column:
                mark = " ▼" if self._sort_reverse else " ▲"
            tree.heading(col, text=label + mark)

    # ------------------------------------------------------------------
    # ステータス表示 (読み込み中は . → .. → ... とアニメーションする)
    # ------------------------------------------------------------------
    def _set_status(self, text: str):
        self._status_base = text
        self.status_var.set(text)

    def _start_anim(self):
        if not self._anim_running:
            self._anim_running = True
            self._anim_dots = 0
            self._tick_anim()

    def _tick_anim(self):
        try:
            if not self.winfo_exists():
                self._anim_running = False
                return
        except tk.TclError:
            self._anim_running = False
            return
        if self.busy or self.downloading:
            self._anim_dots = self._anim_dots % 3 + 1
            self.status_var.set(self._status_base + "." * self._anim_dots)
            self.after(450, self._tick_anim)
        else:
            self._anim_running = False
            self.status_var.set(self._status_base)

    def _on_sidecar_toggle(self):
        self.app.settings["diga_sidecar"] = "1" if self.sidecar_var.get() else "0"
        self.host.save_settings()

    def _select_all(self):
        self.tree.selection_set(self.tree.get_children(""))

    def _deselect_all(self):
        self.tree.selection_remove(self.tree.get_children(""))

    # ------------------------------------------------------------------
    # 資格情報フォルダ / VLC 再生 (プレビュー)
    # ------------------------------------------------------------------
    def _open_credentials_folder(self):
        """pydtcpip の資格情報が入っているフォルダをエクスプローラーで開く。
        開くのはフォルダだけで、この画面が資格情報の値に触れることはない。"""
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
        folder = os.path.join(base, "pydtcpip")
        try:
            os.makedirs(folder, exist_ok=True)
            if sys.platform == "win32":
                os.startfile(folder)  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", folder])
            else:
                subprocess.Popen(["xdg-open", folder])
        except Exception as e:
            messagebox.showerror("エラー", f"フォルダを開けませんでした: {e}", parent=self)

    def _find_player(self) -> Optional[str]:
        """本体の _get_player_path と同じ順序で再生ソフトを探す (設定 → VLC)"""
        for key in ("player_path", "vlc_path"):
            path = self.app.settings.get(key)
            if path and os.path.isfile(path):
                return path
        found = shutil.which("vlc") or shutil.which("vlc.exe")
        if found:
            return found
        for cand in (
            r"C:\Program Files\VideoLAN\VLC\vlc.exe",
            r"C:\Program Files (x86)\VideoLAN\VLC\vlc.exe",
        ):
            if os.path.isfile(cand):
                return cand
        return None

    def _toggle_play(self):
        if self._play_helper is not None or self._play_vlc is not None:
            self._stop_playback()
            return
        if self.downloading:
            messagebox.showinfo("情報", "取得が終わってから再生してください。", parent=self)
            return
        if not self.current_location:
            messagebox.showinfo("情報", "先にレコーダーを選んでください。", parent=self)
            return
        if not self.helper_python:
            messagebox.showerror(
                "エラー",
                "pydtcpip の実行環境を確かめている途中です。少し待ってから押してください。"
                if self._helper_checking else "pydtcpip の実行環境が見つかっていないため、再生できません。",
                parent=self,
            )
            return
        target = None
        focus = self.tree.focus()
        if focus and self.entries.get(focus, {}).get("kind") == "recording":
            target = self.entries[focus]
        else:
            for iid in self.tree.selection():
                entry = self.entries.get(iid)
                if entry and entry.get("kind") == "recording":
                    target = entry
                    break
        if target is None:
            messagebox.showinfo("情報", "再生する録画を選んでください。", parent=self)
            return
        player = self._find_player()
        if not player:
            messagebox.showerror(
                "エラー",
                "再生ソフト (VLC) が見つかりませんでした。\n"
                "VLC を入れるか、メイン画面の設定で再生ソフトを選んでください。",
                parent=self,
            )
            return
        creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        try:
            helper = subprocess.Popen(
                self._helper_command(
                    "play", "--server", self.current_location, "--id", target.get("id", "")
                ),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                creationflags=creationflags,
            )
            vlc = subprocess.Popen(
                [player, "-"], stdin=helper.stdout, creationflags=creationflags
            )
        except Exception as e:
            messagebox.showerror("エラー", f"再生を開始できませんでした: {e}", parent=self)
            return
        if helper.stdout is not None:
            helper.stdout.close()  # 親側のコピーを閉じる (VLC へだけ流す)
        self._play_helper = helper
        self._play_vlc = vlc
        self._play_stderr = []
        self.play_button.configure(text="再生を止める")
        self._set_status(f"再生中: {target.get('title', '')}")
        threading.Thread(target=self._play_watch, args=(helper,), daemon=True).start()
        threading.Thread(target=self._play_drain, args=(helper,), daemon=True).start()

    def _play_drain(self, helper: subprocess.Popen):
        try:
            if helper.stderr is not None:
                for raw in helper.stderr:
                    line = raw.decode("utf-8", errors="replace").strip()
                    if line:
                        self._play_stderr.append(line)
        except Exception:
            pass

    def _play_watch(self, helper: subprocess.Popen):
        started = time.monotonic()
        rc = helper.wait()
        self.queue.put(("play_ended", rc, time.monotonic() - started))

    def _stop_playback(self):
        if self._play_helper is not None:
            _kill_process_tree(self._play_helper)
            self._play_helper = None
        if self._play_vlc is not None:
            try:
                self._play_vlc.terminate()
            except Exception:
                pass
            self._play_vlc = None
        self.play_button.configure(text="VLCで再生")
        self._set_status("再生を止めました")

    # ------------------------------------------------------------------
    # ヘルパー起動
    # ------------------------------------------------------------------
    def _init_helper(self):
        def worker():
            python = find_diga_helper_python()
            reason = diga_helper_python_error(python) if python else ""
            if python and reason:
                self.queue.put(("helper_broken", python, reason))
            elif python:
                self.queue.put(("helper_ready", python, extract_diga_helper()))
            else:
                self.queue.put(("helper_missing",))

        threading.Thread(target=worker, daemon=True).start()

    def _helper_command(self, *args: str) -> List[str]:
        return [self.helper_python or "", self.helper_path or "", *args]

    def _run_helper_json(self, *args: str, timeout: float = 300.0) -> dict:
        creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        proc = subprocess.run(
            self._helper_command(*args),
            capture_output=True,
            timeout=timeout,
            creationflags=creationflags,
        )
        out = proc.stdout.decode("utf-8", errors="replace").strip()
        if not out:
            detail = proc.stderr.decode("utf-8", errors="replace").strip()[-300:]
            raise RuntimeError(f"ヘルパーから応答がありませんでした。{detail}")
        data = json.loads(out.splitlines()[-1])
        if isinstance(data, dict) and data.get("type") == "error":
            raise RuntimeError(data.get("message", "ヘルパーでエラーが発生しました"))
        return data

    # ------------------------------------------------------------------
    # 発見と一覧
    # ------------------------------------------------------------------
    def _search_servers(self):
        if self.busy or self.downloading:
            return
        if not self.helper_python and self._helper_checking:
            # 開いた直後は、pydtcpip が動くかを確かめている途中。終わったら自動で探す
            self._search_after_ready = True
            self._set_status("pydtcpip の実行環境を確かめています。終わったら、自動でレコーダーを探します")
            self._start_anim()
            return
        if not self.helper_python:
            problem = getattr(self, "_helper_problem", "")
            messagebox.showerror(
                "エラー",
                ("pydtcpip の実行環境が壊れているため、探せません。\n理由: " + problem + "\n\n"
                 "「プラグイン環境セットアップ」の「不足しているものを入れる」で入れ直してください。")
                if problem else "pydtcpip の実行環境が見つかっていないため、まだ探せません。",
                parent=self,
            )
            return
        self.busy = True
        self._set_status("レコーダーを探しています")
        self._start_anim()

        def worker():
            try:
                data = self._run_helper_json("servers", timeout=60.0)
                self.queue.put(("servers", data.get("servers", [])))
            except Exception as e:
                self.queue.put(("error", f"発見に失敗しました: {e}"))

        threading.Thread(target=worker, daemon=True).start()

    def _on_server_selected(self, _event=None):
        index = self.server_combo.current()
        if index < 0 or index >= len(self.servers):
            return
        self.current_location = self.servers[index]["location"]
        for tab in list(self._tabs):
            self.notebook.forget(tab["frame"])
        self._tabs = []
        # レコーダーが変わると録画 ID の意味も変わるため、保存リストは引き継がない
        self._save_list_tab_key = None
        self._saved_tab_key = None
        if self._save_list:
            self._save_list = []
            self._update_savelist_button()
        tab = self._create_tab()
        self._browse("0", tab_key=tab["key"])

    def _browse(self, object_id: str, tab_key=None):
        if not self.current_location or self.busy or self.downloading:
            return
        tab = self._tab_by_key(tab_key) or self._active_tab()
        if tab is None:
            return
        self.busy = True
        self._set_status("一覧を取得しています")
        self._start_anim()

        def worker():
            try:
                data = self._run_helper_json(
                    "browse", "--server", self.current_location or "", "--id", object_id
                )
                self.queue.put(("browse", tab["key"], data.get("entries", [])))
            except Exception as e:
                self.queue.put(("error", f"一覧の取得に失敗しました: {e}"))

        threading.Thread(target=worker, daemon=True).start()

    def _render_entries(self, entries: List[dict], tab_key=None):
        tab = self._tab_by_key(tab_key) or self._active_tab()
        if tab is None:
            return
        tree = tab["tree"]
        for iid in tree.get_children():
            tree.delete(iid)
        tab["entries"] = {}
        for entry in entries:
            if entry.get("kind") == "container":
                values = (entry.get("title", ""), "フォルダ", "", "", "", "")
            else:
                if entry.get("kind") == "saved":
                    kind_label = "保存済み"
                elif entry.get("original", True):
                    kind_label = "録画"
                elif entry.get("quality"):
                    kind_label = f"録画 (変換 {entry['quality']})"
                else:
                    kind_label = "録画 (変換のみ)"
                values = (
                    entry.get("title", ""),
                    kind_label,
                    (entry.get("date") or "").replace("T", " ")[:19],
                    entry.get("duration") or "",
                    _diga_format_size(entry.get("size")),
                    "" if entry.get("copies") is None else str(entry.get("copies")),
                )
            iid = tree.insert("", tk.END, values=values)
            tab["entries"][iid] = entry
        self._apply_sort(tab)
        if tab is self._active_tab():
            self._update_path_label(tab)
            self._set_status(
                f"{len(entries)} 件を表示しています。フォルダはダブルクリックで新しいタブに開きます。"
            )

    _SORT_FIRST_DESC = {"date", "duration", "size", "copies"}

    def _sort_by(self, column: str):
        """見出しクリックで並び替え。同じ見出しをもう一度押すと昇順/降順が入れ替わる"""
        if self._sort_column == column:
            self._sort_reverse = not self._sort_reverse
        else:
            self._sort_column = column
            self._sort_reverse = column in self._SORT_FIRST_DESC
        self._apply_sort()

    def _apply_sort(self, tab=None):
        if not self._sort_column:
            return
        tab = tab or self._active_tab()
        if tab is None:
            return
        tree = tab["tree"]
        column = self._sort_column

        def sort_key(item):
            _iid, entry = item
            return (
                self._entry_sort_value(entry, column),
                (entry.get("title") or "").lower(),
            )

        items = [(iid, tab["entries"].get(iid, {})) for iid in tree.get_children("")]
        containers = [it for it in items if it[1].get("kind") == "container"]
        recordings = [it for it in items if it[1].get("kind") != "container"]
        containers.sort(key=sort_key, reverse=self._sort_reverse)
        recordings.sort(key=sort_key, reverse=self._sort_reverse)
        for index, (iid, _entry) in enumerate(containers + recordings):
            tree.move(iid, "", index)
        self._update_heading_marks(tree)

    @staticmethod
    def _entry_sort_value(entry: dict, column: str):
        if column == "title":
            return (entry.get("title") or "").lower()
        if column == "kind":
            return 0 if entry.get("original", True) else 1
        if column == "date":
            return entry.get("date") or ""
        if column == "duration":
            return _diga_parse_duration(entry.get("duration"))
        if column == "size":
            return entry.get("size") or -1
        if column == "copies":
            copies = entry.get("copies")
            return -1 if copies is None else copies
        return ""

    def _on_double_click(self, tab_key=None):
        tab = self._tab_by_key(tab_key) or self._active_tab()
        if tab is None:
            return
        selection = tab["tree"].selection()
        if not selection:
            return
        entry = tab["entries"].get(selection[0])
        if not entry or entry.get("kind") != "container":
            return
        if len(self._tabs) >= 10:
            self._set_status("タブは10個までです。不要なタブを閉じてください。")
            return
        # フォルダは新しいタブで開く (元のタブの選択はそのまま残る)
        new_stack = list(tab["path_stack"]) + [(entry["id"], entry.get("title", ""))]
        new_tab = self._create_tab(
            path_stack=new_stack, title=entry.get("title", "") or "フォルダ"
        )
        self.notebook.select(new_tab["frame"])
        self._browse(entry["id"], tab_key=new_tab["key"])

    def _go_up(self):
        tab = self._active_tab()
        if tab is None or not tab["path_stack"] or self.busy or self.downloading:
            return
        tab["path_stack"].pop()
        parent_id = tab["path_stack"][-1][0] if tab["path_stack"] else "0"
        self._browse(parent_id, tab_key=tab["key"])

    # ------------------------------------------------------------------
    # 取得 (stream 保存)
    # ------------------------------------------------------------------
    def _choose_dest(self):
        path = filedialog.askdirectory(initialdir=self.dest_var.get() or self.app.folder, parent=self)
        if path:
            self.dest_var.set(path)

    def _selected_recordings(self) -> List[dict]:
        """全タブの選択を集める (同じ録画が複数タブで選ばれていても1回だけ)。
        保存リストのタブは選択の収集先にしない (中身は _download_entries で足す)。"""
        chosen: List[dict] = []
        seen = set()
        for tab in self._tabs:
            if tab.get("is_savelist") or tab.get("is_savedlist"):
                continue
            for iid in tab["tree"].selection():
                entry = tab["entries"].get(iid)
                if (
                    entry
                    and entry.get("kind") == "recording"
                    and entry.get("id") not in seen
                ):
                    seen.add(entry.get("id"))
                    chosen.append(entry)
        return chosen

    # ------------------------------------------------------------------
    # 保存リスト (v3.20): フォルダをまたいで候補を貯め、まとめて取得する
    # ------------------------------------------------------------------
    def _update_savelist_button(self):
        try:
            self.savelist_button.configure(text=f"保存リスト ({len(self._save_list)})")
        except Exception:
            pass

    def _add_to_save_list(self):
        tab = self._active_tab()
        if tab is None:
            return
        if tab.get("is_savelist"):
            self._set_status("保存リストの内容は、すでに全件リストに入っています")
            return
        if tab.get("is_savedlist"):
            self._set_status("保存済み一覧からは追加できません (すでに保存済みです)")
            return
        have = {e.get("id") for e in self._save_list}
        added = 0
        for iid in tab["tree"].selection():
            entry = tab["entries"].get(iid)
            if (
                entry
                and entry.get("kind") == "recording"
                and entry.get("id") not in have
            ):
                have.add(entry.get("id"))
                self._save_list.append(entry)
                added += 1
        if added:
            self._update_savelist_button()
            self._set_status(
                f"保存リストに {added} 件追加しました (合計 {len(self._save_list)} 件)"
            )
        else:
            self._set_status(
                "追加できる録画が選ばれていません (フォルダと追加済みは対象外です)"
            )

    def _open_savelist_tab(self):
        tab = (
            self._tab_by_key(self._save_list_tab_key)
            if self._save_list_tab_key is not None
            else None
        )
        if tab is None:
            tab = self._create_tab(title="保存リスト")
            tab["is_savelist"] = True
            self._save_list_tab_key = tab["key"]
        self.notebook.select(tab["frame"])
        self._render_savelist()
        self._on_tab_changed()

    def _render_savelist(self):
        if self._save_list_tab_key is None:
            return
        if self._tab_by_key(self._save_list_tab_key) is None:
            return
        self._render_entries(list(self._save_list), tab_key=self._save_list_tab_key)

    def _remove_from_savelist(self):
        tab = self._active_tab()
        if tab is None or not tab.get("is_savelist"):
            return
        ids = set()
        for iid in tab["tree"].selection():
            entry = tab["entries"].get(iid)
            if entry:
                ids.add(entry.get("id"))
        if not ids:
            self._set_status("リストから外す録画を選んでください")
            return
        self._save_list = [e for e in self._save_list if e.get("id") not in ids]
        self._update_savelist_button()
        self._render_savelist()
        self._set_status(
            f"{len(ids)} 件を保存リストから外しました (残り {len(self._save_list)} 件)"
        )

    def _clear_savelist(self):
        if not self._save_list:
            self._set_status("保存リストは空です")
            return
        if not messagebox.askyesno(
            "確認",
            f"保存リストの {len(self._save_list)} 件をすべて外しますか?",
            parent=self,
        ):
            return
        self._save_list = []
        self._update_savelist_button()
        self._render_savelist()
        self._set_status("保存リストを空にしました")

    def _download_entries(self) -> List[dict]:
        """取得対象 = 全タブの選択 + 保存リスト (重複は1回だけ)。"""
        chosen = self._selected_recordings()
        seen = {e.get("id") for e in chosen}
        for entry in self._save_list:
            if entry.get("id") not in seen:
                seen.add(entry.get("id"))
                chosen.append(entry)
        return chosen

    def _prune_save_list(self, saved, skipped):
        """取得が終わった分 (成功・スキップ) を保存リストから外す。"""
        if not self._batch_path_ids:
            return
        done_paths = set(saved) | set(skipped)
        done_ids = {
            pid for p, pid in self._batch_path_ids.items() if p in done_paths and pid
        }
        self._batch_path_ids = {}
        if done_ids and self._save_list:
            self._save_list = [
                e for e in self._save_list if e.get("id") not in done_ids
            ]
            self._update_savelist_button()
            self._render_savelist()

    # ------------------------------------------------------------------
    # 保存済み一覧 (v3.22): 保存先の .ts を読み取って一覧化し、CSV に出す
    # ------------------------------------------------------------------
    def _start_saved_scan(self):
        if self._scanning_saved:
            return
        dest = self.dest_var.get().strip()
        if not dest or not os.path.isdir(dest):
            messagebox.showerror(
                "エラー",
                "保存先フォルダが見つかりません。保存先を確認してください。",
                parent=self,
            )
            return
        self._scanning_saved = True
        self._set_status("保存済みの番組を調べています...")

        def worker():
            try:
                rows = _diga_scan_saved_rows(dest)
                self.queue.put(("saved_scan_done", rows))
            except Exception as e:
                self.queue.put(("saved_scan_error", str(e)))

        threading.Thread(target=worker, daemon=True).start()

    def _open_saved_tab(self, rows):
        tab = (
            self._tab_by_key(self._saved_tab_key)
            if self._saved_tab_key is not None
            else None
        )
        if tab is None:
            tab = self._create_tab(title="保存済み")
            tab["is_savedlist"] = True
            self._saved_tab_key = tab["key"]
        self.notebook.select(tab["frame"])
        self._render_entries(rows, tab_key=tab["key"])
        total = sum(r.get("size") or 0 for r in rows)
        self._set_status(
            f"保存先に {len(rows)} 件の .ts がありました (合計 {_diga_format_size(total)})"
        )
        self._on_tab_changed()

    def _export_saved_csv(self):
        tab = (
            self._tab_by_key(self._saved_tab_key)
            if self._saved_tab_key is not None
            else None
        )
        rows = list(tab["entries"].values()) if tab else []
        if not rows:
            messagebox.showinfo("情報", "書き出す保存済み一覧がありません。", parent=self)
            return
        path = filedialog.asksaveasfilename(
            parent=self,
            title="保存済み一覧を CSV に書き出す",
            initialfile="取り込み済み一覧.csv",
            defaultextension=".csv",
            filetypes=[("CSV ファイル", "*.csv")],
        )
        if not path:
            return
        try:
            _diga_write_saved_csv(rows, path)
        except OSError as e:
            messagebox.showerror("エラー", f"CSV を書き出せませんでした: {e}", parent=self)
            return
        self._set_status(f"保存済み一覧を CSV に書き出しました: {path}")

    def _start_download(self):
        if self.downloading or self.busy:
            return
        if not self.current_location:
            messagebox.showinfo("情報", "先にレコーダーを選んでください。", parent=self)
            return
        recordings = self._download_entries()
        if not recordings:
            messagebox.showinfo("情報", "録画が選ばれていません (タブで選ぶか、保存リストに追加してください)。", parent=self)
            return
        dest = self.dest_var.get().strip()
        if not dest:
            messagebox.showerror("エラー", "保存先を指定してください。", parent=self)
            return
        try:
            os.makedirs(dest, exist_ok=True)
        except OSError as e:
            messagebox.showerror("エラー", f"保存先フォルダを作れませんでした: {e}", parent=self)
            return

        tasks = []
        for entry in recordings:
            digits = _diga_date_digits(entry.get("date"))
            stem = _sanitize_title(entry.get("title", "") or "番組")
            if digits:
                stem = f"{stem},{digits}"
            out_path = os.path.join(dest, stem + ".ts")
            tasks.append((entry, out_path))

        # 完了後に保存リストから片付けるため、保存先と録画 ID の対応を覚える
        self._batch_path_ids = {out_path: entry.get("id") for entry, out_path in tasks}
        list_ids = {e.get("id") for e in self._save_list}
        list_count = sum(1 for e in recordings if e.get("id") in list_ids)
        if list_count:
            try:
                self.host.log(
                    f"[レコーダー取得] 保存リストの {list_count} 件を含めて取得します"
                )
            except Exception:
                pass

        self.downloading = True
        self._write_sidecar = self.sidecar_var.get()
        self.cancel_requested = False
        self._start_anim()
        self.download_button.state(["disabled"])
        self.cancel_button.state(["!disabled"])
        self._set_status(f"取得を開始します ({len(tasks)} 件)")
        threading.Thread(target=self._download_worker, args=(tasks,), daemon=True).start()

    def _download_worker(self, tasks: List[Tuple[dict, str]]):
        saved: List[str] = []
        problems: List[str] = []
        skipped: List[str] = []
        fallback_count = 0
        # v3.18: 開始前に保存済みをまとめて確認し、進捗の合計から外す。
        # 従来は番が来た時点で1件ずつ判定していたため、合計サイズと
        # 残り時間が保存済みの分まで含んで大きく出ていた (Ta の指摘)。
        to_download: List[Tuple[dict, str]] = []
        pre_skipped: List[Tuple[dict, str]] = []
        for entry, out_path in tasks:
            if os.path.exists(out_path):
                pre_skipped.append((entry, out_path))
            else:
                to_download.append((entry, out_path))
        if all(entry.get("size") is not None for entry, _p in to_download):
            total_bytes = sum(entry.get("size") or 0 for entry, _p in to_download)
        else:
            total_bytes = None
        self.queue.put(("batch_start", len(to_download), total_bytes))
        for entry, out_path in pre_skipped:
            skipped.append(out_path)
            self.queue.put(("file_skipped", entry.get("title", ""), out_path, None))
        if pre_skipped:
            self.queue.put(
                (
                    "notice",
                    f"{len(tasks)} 件中 {len(pre_skipped)} 件は保存済みのためスキップします。"
                    f"実際に取得するのは {len(to_download)} 件です",
                )
            )
        busy_in_a_row = 0
        for index, (entry, out_path) in enumerate(to_download, start=1):
            title = entry.get("title", "")
            if self.cancel_requested:
                problems.append(f"キャンセル: {title}")
                break
            if os.path.exists(out_path):
                # バッチ内の重複などで、開始前チェックの後にできた場合
                skipped.append(out_path)
                self.queue.put(("file_skipped", title, out_path, entry.get("size")))
                continue
            self.queue.put(("file_start", index, len(tasks), title, entry.get("size")))
            result = self._save_with_retry(entry, out_path)
            if result.get("ok"):
                self.queue.put(
                    ("file_bytes_done", result.get("written") or entry.get("size") or 0)
                )
                digits = _diga_date_digits(entry.get("date"))
                if self._write_sidecar:
                    _write_sidecar(
                    out_path,
                    {
                        "program_name": title,
                        "channel": entry.get("channel") or "",
                        "broadcast_date": _format_date_digits(digits),
                        "recording_id": entry.get("id", ""),
                        "source": "diga",
                    },
                )
                saved.append(out_path)
                if result.get("fallback"):
                    fallback_count += 1
                self.queue.put(
                    (
                        "file_done",
                        title,
                        out_path,
                        bool(result.get("fallback")),
                        result.get("resource_index"),
                    )
                )
            else:
                message = result.get("message", "")
                if self.cancel_requested:
                    partial = os.path.join(
                        os.path.dirname(out_path), "." + os.path.basename(out_path) + ".part"
                    )
                    if os.path.isfile(partial):
                        message = f"中断しました。部分ファイルが残っています: {partial}"
                    else:
                        message = "中断しました"
                problems.append(f"{title}: {message}")
                self.queue.put(("file_error", title, message))
                if self.cancel_requested:
                    continue
                kind = _diga_failure_kind(message)
                busy_in_a_row = busy_in_a_row + 1 if kind == "busy" else 0
                stop_reason = ""
                if kind == "no_key":
                    stop_reason = (
                        "鍵(credentials.env)が見つからないため、残りの取得を止めました。"
                        "「資格情報フォルダを開く」で、ファイルがあるか確かめてください"
                    )
                elif busy_in_a_row >= DIGA_BUSY_LIMIT:
                    stop_reason = (
                        f"レコーダーが {busy_in_a_row} 件続けて応じなかった(HTTP 503)ため、残りの取得を止めました。"
                        "ほかの機器で再生・取得していないか、録画やダビングの最中でないかを確かめて、時間をおいてから試してください"
                    )
                if stop_reason:
                    rest = len(to_download) - index
                    if rest:
                        problems.append(f"未実行 {rest} 件(保存リストに残しています)")
                    self.queue.put(("notice", stop_reason))
                    break
            if result.get("ok"):
                busy_in_a_row = 0
        self.queue.put(("all_done", saved, problems, fallback_count, skipped))

    def _save_with_retry(self, entry: dict, out_path: str) -> dict:
        """保存に失敗したら間隔を置いて最大3回まで試す (v3.15)。

        保存先ドライブへの一時的な書き込み失敗 (OSError Errno 22 など) や
        レコーダー側の一時的な切断は、時間を置くと通ることが多いための再試行。
        キャンセル時と「保存先に同じ名前のファイルが既にあります」は再試行しない。
        進捗は試行ごとに 0 から数え直すので、全体進捗の表示も自然に戻る。
        """
        title = entry.get("title", "")
        wait_seconds = getattr(self, "_retry_wait_seconds", 10)
        attempt = 0
        while True:
            attempt += 1
            try:
                result = self._run_helper_save(entry, out_path)
            except Exception as e:
                result = {"ok": False, "message": f"{type(e).__name__}: {e}"}
            if result.get("ok") or self.cancel_requested:
                return result
            message = result.get("message") or ""
            if "既にあります" in message:
                return result
            if _diga_failure_kind(message) == "no_key":
                return result  # 鍵が無いのは、待ってやり直しても直らない
            if attempt >= 3:
                result = dict(result)
                result["message"] = message + " (3回試行しました)"
                return result
            self.queue.put(
                (
                    "notice",
                    f"保存に失敗しました ({message}) — {wait_seconds}秒後に再試行します ({attempt + 1}/3 回目): {title}",
                )
            )
            waited = 0.0
            while waited < wait_seconds and not self.cancel_requested:
                time.sleep(0.5)
                waited += 0.5

    def _run_helper_save(self, entry: dict, out_path: str) -> dict:
        creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        self._proc = subprocess.Popen(
            self._helper_command(
                "save",
                "--server", self.current_location or "",
                "--id", entry.get("id", ""),
                "--out", out_path,
            ),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
        )
        result: dict = {"ok": False, "message": ""}
        proc = self._proc
        try:
            if proc.stdout is not None:
                for raw in proc.stdout:
                    line = raw.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    try:
                        data = json.loads(line)
                    except Exception:
                        continue
                    if data.get("type") == "progress":
                        self.queue.put(
                            ("progress", data.get("written") or 0, data.get("total"))
                        )
                    elif data.get("type") == "notice":
                        self.queue.put(("notice", data.get("message", "")))
                    elif data.get("type") == "done":
                        result = {
                            "ok": True,
                            "message": "",
                            "fallback": bool(data.get("fallback")),
                            "resource_index": data.get("resource_index"),
                            "written": data.get("written"),
                        }
                    elif data.get("type") == "error":
                        result = {"ok": False, "message": data.get("message", "")}
            proc.wait()
        finally:
            self._proc = None
        if not result["ok"] and not result["message"]:
            result["message"] = f"ヘルパーが終了しました (code {proc.returncode})"
        return result

    def _cancel_download(self):
        self.cancel_requested = True
        if self._proc is not None:
            _kill_process_tree(self._proc)
        self._set_status("キャンセルしています")

    # ------------------------------------------------------------------
    # キュー処理と終了
    # ------------------------------------------------------------------
    def _poll(self):
        try:
            while True:
                item = self.queue.get_nowait()
                kind = item[0]
                if kind in ("helper_ready", "helper_broken", "helper_missing"):
                    self._helper_checking = False
                    if kind != "helper_ready":
                        self._search_after_ready = False
                if kind == "helper_ready":
                    self.helper_python, self.helper_path = item[1], item[2]
                    self._set_status("準備ができました。「レコーダーを探す」を押してください。")
                    if self._search_after_ready:
                        self._search_after_ready = False
                        self._search_servers()
                elif kind == "helper_broken":
                    self._helper_problem = item[2]
                    self._set_status(f"pydtcpip の実行環境が壊れています: {item[2]}")
                    self.host.log(f"[レコーダー取得] pydtcpip を動かせません: {item[1]} / {item[2]}")
                    messagebox.showerror(
                        "pydtcpip を動かせません",
                        "pydtcpip は入っていますが、動かせませんでした。\n"
                        f"場所: {item[1]}\n理由: {item[2]}\n\n"
                        "「プラグイン環境セットアップ」を開き、「不足しているものを入れる」で\n"
                        "入れ直してから、この画面を開き直してください。",
                        parent=self,
                    )
                elif kind == "helper_missing":
                    self._set_status("pydtcpip の実行環境が見つかりません")
                    messagebox.showerror(
                        "pydtcpip が見つかりません",
                        "pydtcpip の実行環境が見つかりませんでした。\n"
                        "「プラグイン環境セットアップ」で「不足しているものを入れる」を押してから、\n"
                        "この画面を開き直してください(pydtcpip はこのプラグインに同梱しています)。",
                        parent=self,
                    )
                elif kind == "servers":
                    self.busy = False
                    self.servers = item[1]
                    labels = [
                        f"{s.get('name', '')} ({s.get('model', '')})" for s in self.servers
                    ]
                    self.server_combo["values"] = labels
                    if labels:
                        self.server_combo.current(0)
                        self._set_status(f"{len(labels)} 台見つかりました")
                        self._on_server_selected()
                    else:
                        self._set_status(
                            "見つかりませんでした。レコーダーの電源と LAN 接続を確認してください。"
                        )
                elif kind == "browse":
                    self.busy = False
                    self._render_entries(item[2], tab_key=item[1])
                elif kind == "error":
                    self.busy = False
                    self._set_status(item[1])
                elif kind == "batch_start":
                    self._batch = {
                        "count": item[1],
                        "total": item[2],
                        "done": 0,
                        "index": 0,
                        "started": time.time(),
                    }
                elif kind == "file_bytes_done":
                    if self._batch:
                        self._batch["done"] += item[1]
                elif kind == "file_start":
                    _k, index, total, title, _size = item
                    if self._batch:
                        self._batch["index"] = index
                    self.progress["value"] = 0
                    self.progress_var.set(f"{index}/{total} 本目")
                    self._set_status(f"取得中 {index}/{total} 本目: {title}")
                elif kind == "progress":
                    _k, written, total = item
                    batch = self._batch
                    prefix = ""
                    if batch and batch.get("index"):
                        prefix = f"{batch['index']}/{batch['count']} 本目 ・ "
                    if batch and batch.get("total"):
                        overall = batch["done"] + written
                        total_all = batch["total"]
                        self.progress["maximum"] = total_all
                        self.progress["value"] = min(overall, total_all)
                        pct = overall * 100 // total_all if total_all else 0
                        text = f"{prefix}全体 {overall / 1024 ** 3:.2f} / {total_all / 1024 ** 3:.2f} GB ({pct}%)"
                        elapsed = time.time() - batch["started"]
                        if elapsed > 5 and overall > 0:
                            remain = (total_all - overall) * elapsed / overall
                            if remain >= 60:
                                text += f" ・ 残り約{round(remain / 60)}分"
                            elif remain > 0:
                                text += " ・ 残り約1分未満"
                        self.progress_var.set(text)
                    elif total:
                        self.progress["maximum"] = total
                        self.progress["value"] = min(written, total)
                        if written > total:
                            self.progress_var.set(
                                f"{prefix}{written / 1024 ** 2:.0f} MB (申告 {total / 1024 ** 2:.0f} MB を超過)"
                            )
                        else:
                            self.progress_var.set(
                                f"{prefix}{written / 1024 ** 2:.0f} / {total / 1024 ** 2:.0f} MB"
                            )
                    else:
                        self.progress_var.set(f"{prefix}{written / 1024 ** 2:.0f} MB")
                elif kind == "play_ended":
                    _k, rc, elapsed = item
                    was_playing = self._play_helper is not None
                    self._play_helper = None
                    if rc != 0 and elapsed < 10 and self._play_stderr:
                        self.host.log(
                            f"[レコーダー取得] 再生できませんでした: {self._play_stderr[-1]}"
                        )
                        if was_playing:
                            self._set_status("再生できませんでした (ログを確認してください)")
                    elif was_playing:
                        self._set_status("再生が終わりました")
                    if rc != 0 and self._play_vlc is not None:
                        try:
                            self._play_vlc.terminate()
                        except Exception:
                            pass
                        self._play_vlc = None
                    self.play_button.configure(text="VLCで再生")
                elif kind == "notice":
                    self.host.log(f"[レコーダー取得] {item[1]}")
                    self._set_status(item[1])
                elif kind == "file_done":
                    if item[3]:
                        self.host.log(
                            f"[レコーダー取得] 保存しました (変換画質 Resource {item[4]}): {item[2]}"
                        )
                    else:
                        self.host.log(f"[レコーダー取得] 保存しました: {item[2]}")
                elif kind == "file_error":
                    self.host.log(f"[レコーダー取得] 失敗: {item[1]}: {item[2]}")
                elif kind == "file_skipped":
                    if self._batch and len(item) > 3 and item[3]:
                        self._batch["done"] += item[3]
                    self.host.log(
                        f"[レコーダー取得] スキップしました (保存済み): {item[2]}"
                    )
                elif kind == "saved_scan_done":
                    self._scanning_saved = False
                    self._open_saved_tab(item[1])
                elif kind == "saved_scan_error":
                    self._scanning_saved = False
                    self._set_status("保存済みの確認に失敗しました")
                    messagebox.showerror(
                        "エラー", f"保存済みの確認に失敗しました: {item[1]}", parent=self
                    )
                elif kind == "all_done":
                    self._batch = None
                    self.downloading = False
                    self.download_button.state(["!disabled"])
                    self.cancel_button.state(["disabled"])
                    saved, problems = item[1], item[2]
                    fallback_count = item[3] if len(item) > 3 else 0
                    skipped = item[4] if len(item) > 4 else []
                    summary = f"取得が終わりました (成功 {len(saved)} 件"
                    if fallback_count:
                        summary += f"、うち変換画質 {fallback_count} 件"
                    if skipped:
                        summary += f"、スキップ {len(skipped)} 件"
                    if problems:
                        summary += f"、問題 {len(problems)} 件"
                    summary += ")"
                    self._set_status(summary)
                    for line in problems:
                        self.host.log(f"[レコーダー取得] {line}")
                    # 保存リストの片付け: 成功・スキップ分はリストから外し、
                    # 失敗分は次に試せるよう残す
                    self._prune_save_list(saved, skipped)
                    if saved and os.path.abspath(self.dest_var.get()) == os.path.abspath(
                        self.app.folder
                    ):
                        self.host.log(
                            "[レコーダー取得] 対象フォルダへ保存したため、一覧を再スキャンします"
                        )
                        self.app.start_scan()
                    messagebox.showinfo("取得結果", summary, parent=self)
        except queue.Empty:
            pass
        if self.winfo_exists():
            self.after(120, self._poll)

    def _close(self):
        if self._play_helper is not None or self._play_vlc is not None:
            self._stop_playback()
        if self.downloading:
            if not messagebox.askyesno(
                "確認", "取得の途中です。中断して閉じますか?", parent=self
            ):
                return
            self._cancel_download()
        self.destroy()



# ---------------------------------------------------------------------------
# プラグイン環境セットアップ (v3.27)
# 取得プラグインが使う実行環境 (uv / pydtcpip) の検出と導入を行う。
# 本体側の「環境セットアップ」(2026.11.23.1) にはプラグイン項目の
# 拡張ポイントが無かったため、プラグイン独自の画面として実装する。
# 鍵ツール用は状態表示のみ (Python 3.13 以上の有無と、専用 venv の
# 依存ライブラリが揃っているか)。venv の作成と依存の導入は再生成
# プラグイン自身が初回実行時に行う。資格情報には一切触れない。
# ---------------------------------------------------------------------------
from tkinter import scrolledtext as _scrolledtext

_SETUP_KEYREGEN_IMPORTS = "curl_cffi, elftools, pydantic, pydtcpip, rich, typer, unicorn"


def _setup_run_text(cmd, timeout=30.0) -> str:
    """コマンドの標準出力を短く返す。失敗したら空文字"""
    try:
        creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        result = subprocess.run(
            cmd, capture_output=True, timeout=timeout, creationflags=creationflags
        )
        return result.stdout.decode("utf-8", errors="replace").strip()
    except Exception:
        return ""


def _setup_check_uv(py313: Optional[dict] = None) -> dict:
    exe = _diga_uv_executable()
    if not exe and (py313 or {}).get("path"):
        return {
            "key": "uv", "name": "uv (Python ツール管理)", "state": "info",
            "status": "無くても動きます (表示のみ)",
            "detail": "Python 3.13 以上が見つかったので、uv が無くても pydtcpip の環境を作れます",
            "auto": False,
        }
    if exe:
        version = _setup_run_text([exe, "--version"], timeout=15)
        return {
            "key": "uv", "name": "uv (Python ツール管理)", "state": "ok",
            "status": "導入済み",
            "detail": f"{exe}" + (f" / {version}" if version else ""),
            "auto": False,
        }
    return {
        "key": "uv", "name": "uv (Python ツール管理)", "state": "missing",
        "status": "未導入 (自動で入れられます)",
        "detail": "公式インストーラで入れます",
        "auto": True,
    }


def _setup_check_pydtcpip() -> dict:
    python = find_diga_helper_python()
    reason = diga_helper_python_error(python) if python else ""
    if python and reason:
        # ファイルはあるが動かない。「導入済み」とは出さず、入れ直せるようにする
        return {
            "key": "pydtcpip", "name": "pydtcpip (レコーダー取得)", "state": "missing",
            "status": "壊れています (入れ直せます)",
            "detail": f"理由: {reason} / {python}",
            "auto": True,
        }
    if python:
        version = _setup_run_text(
            [python, "-c", "import importlib.metadata as m; print(m.version('pydtcpip'))"],
            timeout=20,
        )
        bundled = os.path.normcase(python) == os.path.normcase(_env_python(_bundled_env_dir()))
        return {
            "key": "pydtcpip", "name": "pydtcpip (レコーダー取得)", "state": "ok",
            "status": "導入済み (同梱版)" if bundled else "導入済み (以前のやり方で入れたもの)",
            "detail": f"{python}" + (f" / pydtcpip {version}" if version else ""),
            "auto": False,
        }
    return {
        "key": "pydtcpip", "name": "pydtcpip (レコーダー取得)", "state": "missing",
        "status": "未導入 (自動で入れられます)",
        "detail": f"このプラグインに同梱の pydtcpip {BUNDLED_PYDTCPIP_VERSION} で入れます(周辺ライブラリはインターネットから)",
        "auto": True,
    }


# ==== Python 3.13 以上の探し方 (共通) ここから ====================================
# diga_plugin(環境セットアップ画面)と diga_keyregen_plugin(実際に環境を作る側)に、
# 同じ中身を置いています。直すときは、両方を同じにしてください。
#
# 「見つかった」とするのは、3.13 以上で、しかも仮想環境(venv)を作れる Python だけです。
# インストーラー版(exe 版)に同梱の Python は、軽くするために ensurepip などを抜いてあり、
# 3.13 以上でも環境作りには使えないので、ここでは選びません。
_PY313_PROBE = (
    "import sys, os, importlib.util as u\n"
    "full = all(u.find_spec(m) is not None for m in ('venv', 'ensurepip'))\n"
    "if full and os.name == 'nt':\n"
    "    import venv\n"
    "    full = os.path.isdir(os.path.join(os.path.dirname(venv.__file__), 'scripts', 'nt'))\n"
    "print('%d.%d' % sys.version_info[:2])\n"
    "print(sys.executable)\n"
    "print(1 if full else 0)\n"
)


def _py313_run(cmd, timeout=15.0) -> str:
    try:
        result = subprocess.run(
            cmd, capture_output=True, timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if result.returncode != 0:
            return ""
        return result.stdout.decode("utf-8", errors="replace").strip()
    except Exception:
        return ""


def _py313_uv() -> str:
    cand = os.path.join(os.path.expanduser("~"), ".local", "bin", "uv.exe")
    if os.path.isfile(cand):
        return cand
    return shutil.which("uv") or shutil.which("uv.exe") or ""


def _py313_console_exe(path: str) -> str:
    """pythonw.exe なら、となりの python.exe に読みかえる(裏で動かして結果を受け取るため)"""
    folder, name = os.path.split(path or "")
    if name.lower() == "pythonw.exe":
        other = os.path.join(folder, "python.exe")
        if os.path.isfile(other):
            return other
    return path or ""


def _py313_probe(exe: str):
    """その Python を実際に動かして確かめる。動かなければ None"""
    exe = _py313_console_exe(exe)
    if not exe or not os.path.isfile(exe):
        return None
    if "windowsapps" in exe.lower():
        return None  # Microsoft Store の入口(中身が無いことがある)は対象にしない
    lines = _py313_run([exe, "-c", _PY313_PROBE]).splitlines()
    if len(lines) < 3:
        return None
    try:
        version = tuple(int(x) for x in lines[0].strip().split(".")[:2])
    except ValueError:
        return None
    return {"path": lines[1].strip() or exe, "version": version, "full": lines[2].strip() == "1"}


def _py313_candidates():
    """(見つけた場所の名前, パス) を、試す順に返す"""
    found = []
    found.append(("アプリを動かしている Python", sys.executable or ""))
    uv = _py313_uv()
    if uv:
        out = _py313_run([uv, "python", "find", ">=3.13"], timeout=20)
        if out:
            found.append(("uv が見つけた Python", out.splitlines()[-1].strip()))
    if sys.platform == "win32":
        launcher = shutil.which("py") or shutil.which("py.exe")
        if launcher:
            for flag in ("-3", "-3.13"):
                out = _py313_run([launcher, flag, "-c", "import sys; print(sys.executable)"])
                if out:
                    found.append(("py ランチャー", out.splitlines()[-1].strip()))
    for command in ("python", "python3", "python3.13"):
        path = shutil.which(command)
        if path:
            found.append(("PATH", path))
    if sys.platform == "win32":
        import glob
        roots = [
            os.path.join(os.environ.get("LOCALAPPDATA") or "", "Programs", "Python"),
            os.environ.get("ProgramFiles") or "",
        ]
        for root in roots:
            if root:
                for path in sorted(glob.glob(os.path.join(root, "Python3*", "python.exe")), reverse=True):
                    found.append(("ふつうのインストール先", path))
    return found


def find_python313_for_tools() -> dict:
    """鍵ツールの環境作りに使える Python 3.13 以上を探す。

    返すもの: {"path": 見つかったパス(無ければ ""), "source": 見つけた場所の名前,
               "version": "3.13" など, "skipped": [使えなかった候補の説明, ...], "uv": uv のパス(無ければ "")}
    """
    result = {"path": "", "source": "", "version": "", "skipped": [], "uv": _py313_uv()}
    seen = set()
    for source, path in _py313_candidates():
        key = os.path.normcase(os.path.abspath(_py313_console_exe(path))) if path else ""
        if not key or key in seen:
            continue
        seen.add(key)
        info = _py313_probe(path)
        if info is None:
            continue
        label = "%d.%d" % info["version"]
        if info["version"] < (3, 13):
            result["skipped"].append(f"{info['path']} ({label}: 3.13 より古い)")
            continue
        if not info["full"]:
            result["skipped"].append(f"{info['path']} ({label}: 環境作りの部品が入っていない)")
            continue
        result.update(path=info["path"], source=source, version=label)
        return result
    return result
# ==== Python 3.13 以上の探し方 (共通) ここまで ====================================


def _setup_find_python313() -> Optional[str]:
    """鍵ツールの環境作りに使える Python 3.13 以上を探す (再生成プラグインと同じ探し方)"""
    return find_python313_for_tools()["path"] or None


def _setup_check_python313(found: Optional[dict] = None) -> dict:
    found = found or find_python313_for_tools()
    name = "Python 3.13 以上 (鍵ツール用)"
    skipped = (" / 使えなかったもの: " + "、".join(found["skipped"])) if found["skipped"] else ""
    if found["path"]:
        return {
            "key": "python313", "name": name, "state": "ok",
            "status": "あります",
            "detail": f"{found['path']} / Python {found['version']} ({found['source']})",
            "auto": False,
        }
    if found["uv"]:
        return {
            "key": "python313", "name": name, "state": "info",
            "status": "uv が用意します (表示のみ)",
            "detail": "再生成プラグインの初回実行時に、uv が Python 3.13 を用意します" + skipped,
            "auto": False,
        }
    return {
        "key": "python313", "name": name, "state": "info",
        "status": "見つかりません (表示のみ)",
        "detail": "Python 3.13 以上か uv を入れると、再生成プラグインが使えます" + skipped,
        "auto": False,
    }


def _setup_keyregen_venv_python() -> str:
    local_app_data = os.environ.get("LOCALAPPDATA")
    if not local_app_data:
        local_app_data = os.path.join(os.path.expanduser("~"), "AppData", "Local")
    root = os.path.join(local_app_data, "m2ts_encoder", "keyregen_venv")
    if sys.platform == "win32":
        return os.path.join(root, "Scripts", "python.exe")
    return os.path.join(root, "bin", "python")


def _setup_check_keyregen_libs() -> dict:
    python = _setup_keyregen_venv_python()
    if not os.path.isfile(python):
        return {
            "key": "keyregen", "name": "鍵ツールの依存ライブラリ", "state": "info",
            "status": "専用環境は未作成 (表示のみ)",
            "detail": "再生成プラグインの初回実行時に自動で作られます",
            "auto": False,
        }
    try:
        creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        result = subprocess.run(
            [python, "-c", f"import {_SETUP_KEYREGEN_IMPORTS}"],
            capture_output=True, timeout=60, creationflags=creationflags,
        )
        ok = result.returncode == 0
    except Exception:
        ok = False
    if ok:
        return {
            "key": "keyregen", "name": "鍵ツールの依存ライブラリ", "state": "ok",
            "status": "揃っています",
            "detail": python,
            "auto": False,
        }
    return {
        "key": "keyregen", "name": "鍵ツールの依存ライブラリ", "state": "info",
        "status": "一部不足しています (表示のみ)",
        "detail": "再生成プラグインの初回実行時に自動で補われます",
        "auto": False,
    }


def _setup_checks() -> List[dict]:
    py313 = find_python313_for_tools()
    return [
        _setup_check_uv(py313),
        _setup_check_pydtcpip(),
        _setup_check_python313(py313),
        _setup_check_keyregen_libs(),
    ]


class _SetupCancelled(Exception):
    """環境セットアップを途中で止めたときの例外"""


def _setup_stream(cmd, log, holder) -> int:
    """コマンドを実行し、出力を1行ずつ log へ流す。終了コードを返す"""
    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        creationflags=creationflags,
    )
    holder["proc"] = proc
    try:
        if proc.stdout is not None:
            for raw in proc.stdout:
                line = raw.decode("utf-8", errors="replace").rstrip()
                if line:
                    log(line)
        return proc.wait()
    finally:
        holder["proc"] = None


def _setup_install_uv(log, holder) -> None:
    if sys.platform != "win32":
        raise RuntimeError("uv の自動インストールは Windows 専用です")
    log("uv の公式インストーラを実行します...")
    code = _setup_stream(
        [
            "powershell", "-ExecutionPolicy", "ByPass",
            "-c", "irm https://astral.sh/uv/install.ps1 | iex",
        ],
        log, holder,
    )
    if code != 0 or not _diga_uv_executable():
        log("公式インストーラで入れられなかったため、winget で試します...")
        code = _setup_stream(
            [
                "winget", "install", "--id", "astral-sh.uv", "-e",
                "--accept-source-agreements", "--accept-package-agreements",
            ],
            log, holder,
        )
    if not _diga_uv_executable():
        raise RuntimeError(f"uv を入れられませんでした (終了コード {code})")


def _setup_step(cmd, log, holder) -> int:
    """コマンドを1つ動かす。「中止」が押されていたら、次へ進まずに止める"""
    if holder.get("stop"):
        raise _SetupCancelled()
    code = _setup_stream(cmd, log, holder)
    if holder.get("stop"):
        raise _SetupCancelled()
    return code


def _setup_pydtcpip_ok() -> bool:
    return diga_helper_python_works(find_diga_helper_python())


def _bundled_zip_bytes() -> bytes:
    """同梱の pydtcpip(zip)を取り出す。こわれていたら止める"""
    import base64
    import hashlib

    data = base64.b64decode("".join(BUNDLED_PYDTCPIP_ZIP))
    if hashlib.sha256(data).hexdigest() != BUNDLED_PYDTCPIP_SHA256:
        raise RuntimeError("このプラグインに同梱の pydtcpip がこわれています。プラグインを入れ直してください")
    return data


def _bundled_unpack(site_packages: str) -> None:
    """同梱の pydtcpip を、環境の site-packages に置く(pip で入れたのと同じように見えるよう、版の情報も置く)"""
    import zipfile
    import io

    with zipfile.ZipFile(io.BytesIO(_bundled_zip_bytes())) as zf:
        license_text = zf.read("PYDTCPIP_LICENSE.txt")
        for info in zf.infolist():
            name = info.filename
            if info.is_dir() or not name.startswith("pydtcpip/") or ".." in name.split("/"):
                continue
            out = os.path.join(site_packages, *name.split("/"))
            os.makedirs(os.path.dirname(out), exist_ok=True)
            with open(out, "wb") as f:
                f.write(zf.read(info))
    info_dir = os.path.join(site_packages, f"pydtcpip-{BUNDLED_PYDTCPIP_VERSION}.dist-info")
    os.makedirs(info_dir, exist_ok=True)
    with open(os.path.join(info_dir, "METADATA"), "w", encoding="utf-8") as f:
        f.write(f"Metadata-Version: 2.1\nName: pydtcpip\nVersion: {BUNDLED_PYDTCPIP_VERSION}\nLicense: MIT\n"
                "Summary: bundled with m2ts-encoder diga_plugin\n")
    with open(os.path.join(info_dir, "INSTALLER"), "w", encoding="utf-8") as f:
        f.write("m2ts-encoder diga_plugin\n")
    with open(os.path.join(info_dir, "LICENSE.txt"), "wb") as f:
        f.write(license_text)


def _setup_install_bundled(log, holder) -> None:
    """同梱の pydtcpip で、このプラグイン専用の環境を作る(作り直す)。PyPI の pydtcpip は使わない。

    1) Python 3.13 以上で環境を作る(無ければ uv に Python 3.13 ごと用意してもらう)
    2) 周辺ライブラリ(aiohttp など)を入れる
    3) 同梱の pydtcpip を置き、読みこめることを確かめる
    4) 確かめられたら、今の環境と入れかえる(作っている途中で失敗しても、今の環境はそのまま)
    """
    _bundled_zip_bytes()   # 先に、同梱の中身がこわれていないことを確かめる
    final = _bundled_env_dir()
    work = final + ".new"
    shutil.rmtree(work, ignore_errors=True)
    os.makedirs(os.path.dirname(final), exist_ok=True)
    uv = _diga_uv_executable()
    base = find_python313_for_tools()["path"]
    if base:
        log(f"Python {base} で、専用の環境を作ります...")
        code = _setup_step([base, "-m", "venv", work], log, holder)
    elif uv:
        log("Python 3.13 以上が見つからないため、uv に Python 3.13 ごと用意してもらいます(数分かかることがあります)...")
        code = _setup_step([uv, "venv", "--python", "3.13", "--seed", work], log, holder)
    else:
        raise RuntimeError("環境を作れる Python 3.13 以上も uv も見つかりません。先に uv を入れてください")
    python = _env_python(work)
    if code != 0 or not os.path.isfile(python):
        raise RuntimeError(f"専用の環境を作れませんでした (終了コード {code})")
    log("周辺ライブラリ(aiohttp など)を入れます(インターネットから。数分かかることがあります)...")
    code = 1
    if uv:
        code = _setup_step([uv, "pip", "install", "--python", python, *PYDTCPIP_REQUIREMENTS], log, holder)
    if code != 0:
        code = _setup_step([python, "-m", "pip", "install", "--disable-pip-version-check", *PYDTCPIP_REQUIREMENTS], log, holder)
    if code != 0:
        raise RuntimeError(f"周辺ライブラリを入れられませんでした (終了コード {code})")
    site = _setup_run_text([python, "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])"], timeout=60)
    if not site or not os.path.isdir(site.splitlines()[-1].strip()):
        raise RuntimeError("専用の環境の、ライブラリの置き場所が分かりませんでした")
    log(f"同梱の pydtcpip {BUNDLED_PYDTCPIP_VERSION} を置きます...")
    _bundled_unpack(site.splitlines()[-1].strip())
    reason = diga_helper_python_error(python)
    if reason:
        raise RuntimeError(f"pydtcpip を読みこめませんでした: {reason}")
    if holder.get("stop"):
        raise _SetupCancelled()
    old = final + ".old"
    shutil.rmtree(old, ignore_errors=True)
    if os.path.isdir(final):
        try:
            os.replace(final, old)
        except OSError:
            raise RuntimeError("今の環境を入れかえられませんでした。レコーダーからの取得や再生を止めてから、もう一度試してください") from None
    os.replace(work, final)
    shutil.rmtree(old, ignore_errors=True)
    log(f"できました: {_env_python(final)}")


def _setup_install_pydtcpip(log, holder) -> None:
    _setup_install_bundled(log, holder)


def _setup_upgrade_pydtcpip(log, holder) -> None:
    # PyPI からは更新できなくなったので、同梱版で作り直す
    _setup_install_bundled(log, holder)


# ---------------------------------------------------------------------------
# pydtcpip まわりのバックアップ (2026.12.11.1)
# 中身は読まずに、ファイルをそのまま zip に入れるだけ。元の場所には何もしない。
# ---------------------------------------------------------------------------
_BACKUP_SKIP_DIRS = {"__pycache__"}


def _backup_sources(app=None) -> List[Tuple[str, str, str]]:
    """バックアップする場所の一覧。(zip の中のフォルダ名, 元の場所, 説明)"""
    appdata = os.environ.get("APPDATA") or os.path.expanduser("~")
    sources = [("1_鍵などのフォルダ", os.path.join(appdata, "pydtcpip"),
                "pydtcpip の鍵(credentials.env)などのフォルダ")]
    tool = ""
    own = _bundled_env_dir()
    if os.path.isdir(own):
        tool = own
    uv = _diga_uv_executable()
    if uv and not tool:
        out = _setup_run_text([uv, "tool", "dir"], timeout=15)
        if out and out.splitlines()[0].strip():
            tool = os.path.join(out.splitlines()[0].strip(), "pydtcpip")
    if not tool or not os.path.isdir(tool):
        for base in (os.environ.get("APPDATA") or "", os.environ.get("LOCALAPPDATA") or ""):
            cand = os.path.join(base, "uv", "tools", "pydtcpip") if base else ""
            if cand and os.path.isdir(cand):
                tool = cand
                break
    sources.append(("2_実行環境", tool, "pydtcpip の実行環境"))
    # 録画便の PC 受信を m2ts-encoder の中で動かしている場合の、読み込んだ鍵
    home = ""
    try:
        home = str((getattr(app, "settings", {}) or {}).get("plugin_remote_rokuga_home", "") or "")
    except Exception:
        home = ""
    home = home or os.path.join(os.path.dirname(os.path.abspath(__file__)), "rokuga_bin")
    sources.append(("3_録画便が読み込んだ鍵", os.path.join(home, "rokuga_data", "pydtcpip"),
                    "録画便の PC 受信で読み込んだ鍵"))
    return sources


def _backup_make_zip(zip_path: str, sources, log, stop=lambda: False) -> dict:
    """sources を zip にまとめる。作りかけは「名前.part」に書き、終わったら本当の名前にする。

    返すもの: {"files": 入れた数, "missing": 無かった場所の説明, "failed": 読めなかったファイル}
    """
    import zipfile
    from datetime import datetime

    result = {"files": 0, "missing": [], "failed": []}
    part = zip_path + ".part"
    notes = ["pydtcpip のバックアップ", f"作った日時: {datetime.now():%Y-%m-%d %H:%M}", ""]
    try:
        with zipfile.ZipFile(part, "w", zipfile.ZIP_DEFLATED) as zf:
            for name, folder, label in sources:
                if not folder or not os.path.isdir(folder):
                    result["missing"].append(label)
                    log(f"ありません(飛ばします): {label} {folder}")
                    notes.append(f"{name}: (ありませんでした) {label} / {folder}")
                    continue
                log(f"まとめています: {label} {folder}")
                count = 0
                for root, dirs, files in os.walk(folder):
                    dirs[:] = [d for d in dirs if d not in _BACKUP_SKIP_DIRS]
                    for file in files:
                        if stop():
                            raise _SetupCancelled()
                        path = os.path.join(root, file)
                        arc = os.path.join(name, os.path.relpath(path, folder))
                        try:
                            zf.write(path, arc)
                            count += 1
                        except OSError as e:
                            result["failed"].append(f"{path} ({e.strerror or e})")
                result["files"] += count
                notes.append(f"{name}: {label} / 元の場所: {folder} / {count} ファイル")
            notes += [
                "",
                "戻すときは、それぞれのフォルダの中身を「元の場所」へコピーしてください。",
                "2_実行環境 は、Python の場所が変わると動かないことがあります。そのときは、",
                "「プラグイン環境セットアップ」の「不足しているものを入れる」で入れ直すほうが確実です。",
                "このファイルには鍵が入っています。人に渡したり、公開の場所に置いたりしないでください。",
            ]
            zf.writestr("説明.txt", "\r\n".join(notes))
        os.replace(part, zip_path)
    except BaseException:
        try:
            os.remove(part)
        except OSError:
            pass
        raise
    return result


class DigaSetupWindow(tk.Toplevel):
    """プラグイン環境セットアップの画面 (本体の環境セットアップとは別画面)"""

    def __init__(self, host):
        super().__init__(host.app)
        self.host = host
        self.app = host.app
        self.title(f"プラグイン環境セットアップ (diga_plugin v{DIGA_VERSION_LABEL})")
        self.geometry("920x580")
        self.minsize(760, 460)
        self.queue: "queue.Queue" = queue.Queue()
        self.rows: List[dict] = []
        self.busy = False
        self.stop_requested = False
        self._holder: Dict[str, object] = {"proc": None}

        top = ttk.Frame(self, padding=(10, 10, 10, 4))
        top.pack(fill=tk.X)
        ttk.Label(
            top, wraplength=880, justify="left",
            text="取得プラグインが使う実行環境 (pydtcpip など) がそろっているかを調べます。pydtcpip はこのプラグインに同梱しています。"
                 "不足しているものは、ボタンを押したときにだけ入れます (インターネットへの接続が必要です)。"
                 "鍵ツール用の項目は状態の表示だけです。資格情報には触れません。",
        ).pack(anchor="w")

        mid = ttk.Frame(self, padding=(10, 4))
        mid.pack(fill=tk.X)
        cols = ("name", "status", "detail")
        self.tree = ttk.Treeview(mid, columns=cols, show="headings", selectmode="browse", height=5)
        for c, label, w in (("name", "必要なもの", 220), ("status", "状態", 210), ("detail", "詳細", 460)):
            self.tree.heading(c, text=label)
            self.tree.column(c, width=w, anchor="w")
        self.tree.pack(fill=tk.X)
        self.tree.tag_configure("ok", background="#c6efce", foreground="#006100")
        self.tree.tag_configure("missing", background="#ffc7ce", foreground="#9c0006")
        self.tree.tag_configure("info", foreground="#666666")

        ops = ttk.Frame(self, padding=(10, 6))
        ops.pack(fill=tk.X)
        self.recheck_button = ttk.Button(ops, text="もう一度調べる", command=self._recheck)
        self.recheck_button.pack(side=tk.LEFT)
        self.install_button = ttk.Button(ops, text="不足しているものを入れる", command=self._install)
        self.install_button.pack(side=tk.LEFT, padx=(6, 0))
        self.upgrade_button = ttk.Button(ops, text="pydtcpip を入れ直す", command=self._upgrade)
        self.upgrade_button.pack(side=tk.LEFT, padx=(6, 0))
        self.backup_button = ttk.Button(ops, text="バックアップを作る...", command=self._backup)
        self.backup_button.pack(side=tk.LEFT, padx=(6, 0))
        self.cancel_button = ttk.Button(ops, text="中止", command=self._cancel)
        self.cancel_button.pack(side=tk.LEFT, padx=(6, 0))
        ttk.Button(ops, text="閉じる", command=self._close).pack(side=tk.RIGHT)

        prog = ttk.Frame(self, padding=(10, 0))
        prog.pack(fill=tk.X)
        self.progress = ttk.Progressbar(prog, mode="indeterminate")
        self.progress.pack(fill=tk.X)
        self.status_var = tk.StringVar(value="")
        ttk.Label(prog, textvariable=self.status_var).pack(anchor="w", pady=(2, 0))

        logf = ttk.Frame(self, padding=(10, 6, 10, 10))
        logf.pack(fill=tk.BOTH, expand=True)
        ttk.Label(logf, text="ログ:").pack(anchor="w")
        self.log_text = _scrolledtext.ScrolledText(logf, height=10, wrap="word", state="disabled")
        self.log_text.pack(fill=tk.BOTH, expand=True)

        self.protocol("WM_DELETE_WINDOW", self._close)
        self._set_busy(False)
        self.after(100, self._poll)
        self._recheck()

    # ---- 表示まわり
    def _log(self, line: str):
        self.queue.put(("log", str(line)))

    def _set_busy(self, busy: bool):
        self.busy = busy
        state = ["disabled"] if busy else ["!disabled"]
        for button in (self.recheck_button, self.install_button, self.upgrade_button, self.backup_button):
            button.state(state)
        self.cancel_button.state(["!disabled"] if busy else ["disabled"])
        if busy:
            self.progress.start(12)
        else:
            self.progress.stop()

    def _render_rows(self):
        for item in self.tree.get_children():
            self.tree.delete(item)
        for row in self.rows:
            tag = row["state"] if row["state"] in ("ok", "missing", "info") else "info"
            self.tree.insert("", "end", values=(row["name"], row["status"], row["detail"]), tags=(tag,))

    def _poll(self):
        try:
            while True:
                kind, *rest = self.queue.get_nowait()
                if kind == "log":
                    self.log_text.configure(state="normal")
                    self.log_text.insert("end", rest[0] + "\n")
                    self.log_text.see("end")
                    self.log_text.configure(state="disabled")
                elif kind == "rows":
                    self.rows = rest[0]
                    self._render_rows()
                    self._set_busy(False)
                    self.status_var.set("調べ終わりました")
                elif kind == "done":
                    ok, message = rest
                    self._set_busy(False)
                    self.status_var.set(message)
                    if ok:
                        messagebox.showinfo("環境セットアップ", message, parent=self)
                    else:
                        messagebox.showerror("環境セットアップ", message, parent=self)
                    self._recheck()
        except queue.Empty:
            pass
        if self.winfo_exists():
            self.after(120, self._poll)

    # ---- 操作
    def _recheck(self):
        if self.busy:
            return
        self._set_busy(True)
        self.status_var.set("調べています...")

        def worker():
            try:
                rows = _setup_checks()
            except Exception as e:  # noqa: BLE001
                rows = [{
                    "key": "error", "name": "検出", "state": "info",
                    "status": "調べられませんでした",
                    "detail": f"{type(e).__name__}: {e}", "auto": False,
                }]
            self.queue.put(("rows", rows))

        threading.Thread(target=worker, daemon=True).start()

    def _install(self):
        if self.busy:
            return
        targets = [r for r in self.rows if r.get("auto")]
        if not targets:
            messagebox.showinfo("環境セットアップ", "ここから入れられるものは、もうありません。", parent=self)
            return
        if not messagebox.askyesno(
            "確認",
            "次を入れます: " + "、".join(r["name"] for r in targets)
            + "\nインターネットへの接続が必要です。続けますか?",
            parent=self,
        ):
            return
        self._run_job("install")

    def _upgrade(self):
        if self.busy:
            return
        self._run_job("upgrade")

    def _backup(self):
        if self.busy:
            return
        from datetime import datetime

        path = filedialog.asksaveasfilename(
            parent=self,
            title="pydtcpip のバックアップを保存する場所",
            initialfile=f"pydtcpipバックアップ_{datetime.now():%Y%m%d-%H%M}.zip",
            defaultextension=".zip",
            filetypes=[("zip ファイル", "*.zip")],
        )
        if not path:
            return
        self._set_busy(True)
        self.stop_requested = False
        self.status_var.set("バックアップを作っています...")
        sources = _backup_sources(self.app)

        def worker():
            try:
                result = _backup_make_zip(path, sources, self._log, stop=lambda: self.stop_requested)
                for line in result["failed"]:
                    self._log(f"読めなかったファイル: {line}")
                message = f"バックアップを作りました ({result['files']} ファイル)。\n{path}"
                if result["missing"]:
                    message += "\n\n無かったので入れていないもの: " + "、".join(result["missing"])
                if result["failed"]:
                    message += f"\n\n読めなかったファイルが {len(result['failed'])} 個あります(ログを見てください)"
                message += "\n\nこのファイルには鍵が入っています。人に渡したり、公開の場所に置いたりしないでください。"
                self._log(f"バックアップを作りました: {path}")
                self.queue.put(("done", True, message))
            except _SetupCancelled:
                self.queue.put(("done", False, "中止しました。"))
            except Exception as e:  # noqa: BLE001
                self._log(f"失敗: {type(e).__name__}: {e}")
                self.queue.put(("done", False, f"バックアップを作れませんでした。\n\n{type(e).__name__}: {e}"))

        threading.Thread(target=worker, daemon=True).start()

    def _run_job(self, mode: str):
        self._set_busy(True)
        self.stop_requested = False
        self._holder["stop"] = False
        self.status_var.set("入れています..." if mode == "install" else "更新しています...")

        def worker():
            try:
                if mode == "install":
                    keys = {r["key"] for r in self.rows if r.get("auto")}
                    if "uv" in keys:
                        _setup_install_uv(self._log, self._holder)
                        self._log("uv を入れました")
                        keys.discard("uv")
                    if "pydtcpip" in keys:
                        _setup_install_pydtcpip(self._log, self._holder)
                        self._log("pydtcpip を入れました")
                else:
                    _setup_upgrade_pydtcpip(self._log, self._holder)
                    self._log("pydtcpip を入れ直しました")
                if self.stop_requested:
                    raise _SetupCancelled()
                self.queue.put(("done", True, "終わりました。状態を調べ直します。"))
            except _SetupCancelled:
                self.queue.put(("done", False, "中止しました。"))
            except Exception as e:  # noqa: BLE001
                if self.stop_requested:
                    self.queue.put(("done", False, "中止しました。"))
                else:
                    self._log(f"失敗: {type(e).__name__}: {e}")
                    self.queue.put(("done", False, f"入れられませんでした。\n\n{type(e).__name__}: {e}"))

        threading.Thread(target=worker, daemon=True).start()

    def _cancel(self):
        self.stop_requested = True
        self._holder["stop"] = True      # 動かしている途中の手順のあとに、次の手順へ進まないようにする
        proc = self._holder.get("proc")
        if proc is not None:
            _kill_process_tree(proc)

    def _close(self):
        if self.busy:
            if not messagebox.askyesno("確認", "処理の途中です。中断して閉じますか?", parent=self):
                return
            self._cancel()
        self.destroy()


# ---------------------------------------------------------------------------
# プラグインの登録
# ---------------------------------------------------------------------------
def _diga_info_provider(path: str) -> Optional[Dict[str, str]]:
    """スキャン時、.ts のサイドカーから番組情報を返す (本体のスキャンスレッドから呼ばれる)"""
    if not path.lower().endswith(".ts"):
        return None
    sidecar = _read_sidecar(path)
    if not sidecar:
        return None
    return {
        "program_name": sidecar.get("program_name", "") or "",
        "channel": sidecar.get("channel", "") or "",
        "broadcast_date": sidecar.get("broadcast_date", "") or "",
    }


def _diga_output_name_fallback(row: dict, output_path: str) -> Optional[str]:
    """rplsinfo で出力名が決まらない .ts について、行の番組名から付けたい名前を返す。
    実際のリネームは本体が行う (同名ファイルがある場合は本体が変えずに終わる)。"""
    src = (row or {}).get("path") or ""
    if not src.lower().endswith(".ts"):
        return None
    name = ((row or {}).get("program_name") or "").strip()
    if not name or name == NO_PROGRAM_INFO:
        return None
    digits = _normalize_date_digits((row or {}).get("broadcast_date", ""))
    title = _sanitize_title(name)
    stem = f"{title},{digits}" if digits else title
    out_dir, out_file = os.path.split(output_path)
    _, ext = os.path.splitext(out_file)
    if stem + ext == out_file:
        return output_path
    target = os.path.join(out_dir, stem + ext)
    if os.path.exists(target):
        return None
    return target


_window_holder: Dict[str, object] = {}


def _open_diga_window(host) -> None:
    win = _window_holder.get("win")
    if win is not None:
        try:
            if win.winfo_exists():
                win.lift()
                return
        except Exception:
            pass
    _window_holder["win"] = DigaWindow(host)


_setup_window_holder: Dict[str, object] = {}


def _open_setup_window(host) -> None:
    win = _setup_window_holder.get("win")
    if win is not None:
        try:
            if win.winfo_exists():
                win.lift()
                return
        except Exception:
            pass
    _setup_window_holder["win"] = DigaSetupWindow(host)


def _retire_old_copies(host) -> None:
    """名前に版が付いていた頃のファイル(diga_plugin_v3.27.py など)が同じフォルダに残っていたら、
    「名前.py.bak」に変えて読みこまれないようにする(同じ項目が2つ出るのを防ぐ。消しはしない)"""
    try:
        here = os.path.abspath(__file__)
        folder = os.path.dirname(here)
        for name in os.listdir(folder):
            path = os.path.join(folder, name)
            if not re.fullmatch(r"diga_plugin_v[0-9.]+\.py", name, re.IGNORECASE) or os.path.normcase(path) == os.path.normcase(here):
                continue
            os.replace(path, path + ".bak")
            host.log(f"[レコーダー取得] 前の名前のファイルを {name}.bak に変えました。メニューに同じ項目が2つ出ているときは、アプリを起動しなおすと1つになります")
    except Exception as e:
        try:
            host.log(f"[レコーダー取得] 前の名前のファイルを片づけられませんでした: {e}")
        except Exception:
            pass


def register(host) -> None:
    _retire_old_copies(host)
    host.register_scan_extension(".ts", default=True)
    host.register_program_info_provider(_diga_info_provider)
    host.register_output_name_fallback(_diga_output_name_fallback)
    host.add_tool_menu_item(
        "レコーダーから取得... (個人用)", lambda: _open_diga_window(host)
    )
    host.add_tool_menu_item(
        "プラグイン環境セットアップ... (個人用)", lambda: _open_setup_window(host)
    )
    host.log(
        f"[レコーダー取得] プラグイン v{DIGA_VERSION_LABEL} を読み込みました ({__file__})"
    )


# 同梱している pydtcpip: Copyright (c) 2026 tsukumi / MIT License。
# ライセンスの全文は、埋めこんだ zip の PYDTCPIP_LICENSE.txt にあり、専用環境に入れるときにも一緒に置きます。
# ==== 同梱の pydtcpip (tools/embed_pydtcpip.py が書きます。手で直さないこと) ここから ====
BUNDLED_PYDTCPIP_VERSION = "1.0.3"
BUNDLED_PYDTCPIP_SHA256 = "ff8bfbce4e1e3b04e3957d551c9ef7a848d9a6220ff086be08adef5cba5303f4"
BUNDLED_PYDTCPIP_ZIP = (
    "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"
    "qXTXU7c7QRwCdYSkJbsThBPYCeIRiIIYGoEThOTu9iNCorw9RUjeyJ4hJM9h2wjJc9g4YBbtE1XSSEvOrXl9QkR28Dkm5EYOjveM"
    "SOd0i0BUcvD0GdHTwfGekjdyNYSkposTMr2nG7PbJOukeQOl0zWdQGxeMwjE5jWTQGxeswjE5rUJgdi89kgg7qY2JdBFOCOQI7QJ"
    "7G50n0+D3cZGN+56Gt0bGUQQByNtIojTDRjp00GVjDmBuB0WTcftsIieDnoIcQYDH86wiJ4uroxF9HRxZSyip4srQ7zOcHFlLKKn"
    "izeyiJ7dhBhEOrdbGZrerQxN71aGPIfbuQ1tHt3mm4Nwj6ieLupJ38hFPelruqincd9Ng6Oehkcg6mmSN+KoJ/FPEz1ZJ78IJnqy"
    "rtNI9GTyi2B2nkx+EczOk4kg5gz3iJi/OcM9IuZvonvrxL1NdG+duLeJ7q0T9zbRvXXi3ia6t07c2+ycgbi3iZauE/c20dJ14t4m"
    "WrpO3Nu0u40jetrdbhI90dJ14t5m50vEvc3Ol4h7m50vEfc2O18iW2x2vkTG2+x8iYy32flSM97/9v4DUEsDBBQAAAAIAAAAIVz5"
    "rOe1thkAAN9jAAAXAAAAcHlkdGNwaXAvZGxuYS9jbGllbnQucHnNPWtz47iR3/0rkNkPoiayyluXurpTHZNz7Jk9V3nWPtuztzmP"
    "w8AkZGGHIhQAtK3Mzn+/6saDAAnK8maTOn3YMUk8+92NbuybN29OuSrFI5Pk9Pz7Y7JmFadEMfnIpCKiIZSsxJqRhuknIT8T2lTk"
    "XoonxYhkpZAVbx7U/M2bNwcHfL0RUhOqtk3JhXusxcMDbx7co2QHSynWpBR1zUrNRaPm9L4k9vMxdD7TTFIt5Iyc0Lqm97Xv02j2"
    "rGt+HzV/98z1tabl56jVI5XKNTsxr36g0jSpqGaar5n7/vHmZOZfmiZ6u2G+/42kJbun5eeb7ab7zpsH1+Ca1UvzvpV1ze/nGyqV"
    "H76V9U+CNx2EuFhpvTEdNtuKNpp7CPyRKvZBVKyewbKX/OGUl/rAt9Xlhm/mVd1Q10GpapP4PK+YKiXfAIhd01P2yEt22n2YkWsm"
    "4d1ZsxQzgqsuKmxVBP2Tw/OqduPafryqUy3Zs2aNAky79h+YphXV9J37MiOlZFSzwrdNDbSRYsnrDi2X5nlGFANaKuz3VFdVbqoO"
    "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"
    "LviabRYsVU1blZasjLOc0zgDmQpWKlZw1/nSLOSUr4uhHrBXwCUruIxxfa7XG6uhE1fd6QtCFEK61ouzty9PsCQi77msSiyE7GWK"
    "cujyTu8dLkZ25/pXBeIQ1T8/0LyCiFy4HTw6Olqef7hYHr97e3Xx7owkJKgEn8t0CzsqZ3K2ElTOCrGZ272bf1ye34jjgitR5PPg"
    "aHl5/Ppk8f7sZLG8ODl+d7E4fftrd5S9FN0xLtMtZFUOWS3JPDg6OkpzKiX5+ObMyXuqYBfWWzWdHxFCyGQyeckJU7AjjBPKCc0y"
    "hmqheYNCAbIsuISI3DK1JYVgG4YN1gzyjHC6A6nhS5USbFUph0qcQKtymWpYkMTDR7gWxR/AkytRwdS0ZdmcSCXIv8nbgoMu0lPI"
    "OVFVmcN1R/VxHH/SrQS9Xe53ue5thspgTTagljfYMpSQryMtqG4yJbOfvYmMJqw26u9oo0RtgayZkIrsqEq3aKdm0asDYUqSvEhp"
    "TgpBYF9SnkGGCtcTxUf1SC/FRjZz4AcbkBAlmZNfaiVGRFbpFi3NsMKlokItqAKcQOKP86vLI09AVQneGdlbFXnn9knBXkU4CJaT"
    "2y1wUuyYUpC1Vl7/WBfCLpNxgrqL7Ta0pmJr0yjWq0kSsyrXVZfGoqRCaTyFwX0wvf7uk2vYHktvol6P7a337ahTpVHhkI2s6PBw"
    "AbLK1SC4Gzg3VKvV2WbaiEgoqUBlaypAqwSuFkxAqgpxIMUKLY4qzURPQ7eCXY3kjl16WKZiUyHryjnJWKqupRIRbquplUUlUoNi"
    "/duIBdmSqnlD532b8JRWU2bYI9FGb+9KqzXFVA6znEkVEZqqiuYzDcXWefW5AsFAauDQ7AaEYhKyzhmlFycPPNXGuVwzni2ppmBr"
    "nynlGcM11Foyf2sNGC1p6zU13tlhWgyb8iXkkCrNbjeU5RQPUTMz2jHauJU0kL74KS3piuVMMZAPmnMjOAkfEnzuDjtSClizvaNN"
    "I4rhUcZ1JQjgKVpTBuIRkx9TRT2ZN4cqCOM3xe8wbvhGtMj1YNzflzbX2PETwxEaiMI/4mO9x7ZZaAaedjnEjcIk4YXqELL7+H5D"
    "QugtZao1KVK9HWjptQ1t2bQ3IFt7C/RFNqWyL4LHQ3ZUp6OGpiiTMOJhhMHVFkgGeq1ZAWa1Ndo0CgV8rkAqyDyuqg9hM1ccTLuW"
    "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"
    "rjyZmSScy931yPKM7siPSPIkuVodLEQ0RUQgwACgaI6i+9nvqUc/0QAp25Oc69msTaDR766ux6+qfv3rX1/KapkVSS6yopHVPJlJ"
    "MS8rcVOVmzorbkUlZ2WVyqoeiayoV3LWmKdZcVuLpEjFsryHp7W8l1WS22+zQtTy72tZzOT417/+9cFBtlyVVSOSelvMslL9zMvb"
    "26y4VT/rba3+uS6yWZnKNGmSg3lVLsWszHPoRVnU4+RmJrjccZLnyU0uVaGikR+aPLtR719AgycfsuaiSWZ3VAoqneVJXctaFdOP"
    "RmKeyTzVBWWTLaUq9f7yeKQfUpFV0iys5t4lzYJeNNsVzI3qJtT9U1Id0Msqmy3Gs7Koy1xX/n1VrlcjcS6LVFYwpMvtSlrFG3im"
    "Cl+aMdNL+aHR7+SHhvsgPzRrWGN6Ie9l0dQjURYjsSmrO6fQOFmt9KStViNxXC5XZS3PZb3O3frGN1mRWoP7jn6O1D9Mx9UHsC5J"
    "VshKT/gPZZX9DE/zkfhJVk02s/91MavKPPfrwM2VNHoSjvUTt2RaZfeyUqVe4i+3RLOQZlUv4Yf3PluaCi7hh/t+k6W3Uk/4n/FX"
    "qIQe7sukSXDNRuJVWTayGonTYrVuRuIsuZH5SLxdwdY+y+pmJM6z2eKsvB2JiyZpslmw4nGJH8R5Vut+UB28xVbbtJmtstV4lmey"
    "0GVeXh6/O8YnXrE0LxJVqK7TVeC1X9XZmxdU1Ui8lmmWXMhKz7T7YSrrWZVh99TXq6SqZZzK+2wGf+n33ueyqkqza95tof+n707g"
    "qV8Sd7detCop6rmsTu7bQ12Wqcxrs4t4b47Eu6psiMb8lORrCYeRKZr1z9eySYBcwKO6XFcz6VVfrmSVIKFSTUQHQghFweJleS/j"
    "paoFX8kPWQ0Elt6V62a1bmp6ldXxTVUm6SypG/1kRR2VKT3JyySNK1mvlzKus1TOkirwokkaSY//vpbVNp6VK/h/64Lr1eSbOxAD"
    "bVOvTBX243WBPTa/qCD9rpN7+KSSyXJ0MPQmqW7KSp/Al7gLLuCRV6xZZ5pEZ/UqT7btAuN6Vknpz/aLNOVq8S116bt108DiVlmi"
    "Rn28KL1Cx2Uxz6rlSdFUW+fJ6/LeKajWXz3zx4h9ayyCdXH54vL9RXz24ruTs4uR+NNaruVpI5cHBwfx2dvvvz85F1N1J45vZXNW"
    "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"
    "IwAAAAAAAAAAAAAApAGh4gAAcHlkdGNwaXAvZGxuYS9wcm9maWxlcy9zdGJfYW05MDAucHlQSwECFAMUAAAACAAAACFcQCVNa68B"
    "AAA0AwAAJgAAAAAAAAAAAAAApAEz5AAAcHlkdGNwaXAvZGxuYS9wcm9maWxlcy9zdGJfaGlrYXJpdHYucHlQSwECFAMUAAAACAAA"
    "ACFci5SkCVIBAACbAgAAJQAAAAAAAAAAAAAApAEm5gAAcHlkdGNwaXAvZGxuYS9wcm9maWxlcy9zdGJfc3R3MjAwMC5weVBLAQIU"
    "AxQAAAAIAAAAIVw6U8220AQAAPQMAAAhAAAAAAAAAAAAAACkAbvnAABweWR0Y3BpcC9kbG5hL3Byb2ZpbGVzL3Rvc2hpYmEucHlQ"
    "SwECFAMUAAAACAAAACFchQxE/gsCAABpBAAAKgAAAAAAAAAAAAAApAHK7AAAcHlkdGNwaXAvZGxuYS9wcm9maWxlcy90b3NoaWJh"
    "X3JlZ3phX3R2LnB5UEsBAhQDFAAAAAgAAAAhXBcO/3sRAwAATwgAAB4AAAAAAAAAAAAAAKQBHe8AAHB5ZHRjcGlwL2RsbmEvcHJv"
    "dG9jb2xfaW5mby5weVBLAQIUAxQAAAAIAAAAIVysphr+bAMAAKoJAAAVAAAAAAAAAAAAAACkAWryAABweWR0Y3BpcC9kbG5hL3Nj"
    "cGQucHlQSwECFAMUAAAACAAAACFcqhfKefUGAAA6EwAAFQAAAAAAAAAAAAAApAEJ9gAAcHlkdGNwaXAvZGxuYS9zb2FwLnB5UEsB"
    "AhQDFAAAAAgAAAAhXNPkppEDFgAAoVQAABUAAAAAAAAAAAAAAKQBMf0AAHB5ZHRjcGlwL2RsbmEvc3NkcC5weVBLAQIUAxQAAAAI"
    "AAAAIVzAUXZPOAEAAPUCAAAZAAAAAAAAAAAAAACkAWcTAQBweWR0Y3BpcC9kdGNwL19faW5pdF9fLnB5UEsBAhQDFAAAAAgAAAAh"
    "XFbYzTHiFAAAgUwAABQAAAAAAAAAAAAAAKQB1hQBAHB5ZHRjcGlwL2R0Y3AvYWtlLnB5UEsBAhQDFAAAAAgAAAAhXMjccqQ8CgAA"
    "xBoAABcAAAAAAAAAAAAAAKQB6ikBAHB5ZHRjcGlwL2R0Y3AvY3J5cHRvLnB5UEsBAhQDFAAAAAgAAAAhXMOd3cS8EAAAAEEAABUA"
    "AAAAAAAAAAAAAKQBWzQBAHB5ZHRjcGlwL2R0Y3AvbW92ZS5weVBLAQIUAxQAAAAIAAAAIVwnV8L9aQYAAMYRAAAUAAAAAAAAAAAA"
    "AACkAUpFAQBweWR0Y3BpcC9kdGNwL3BjcC5weVBLAQIUAxQAAAAIAAAAIVxuw14AtwUAALgQAAAUAAAAAAAAAAAAAACkAeVLAQBw"
    "eWR0Y3BpcC9kdGNwL3NybS5weVBLAQIUAxQAAAAIAAAAIVwHUgRixB0AADpfAAAQAAAAAAAAAAAAAACkAc5RAQBweWR0Y3BpcC9k"
    "dW1wLnB5UEsBAhQDFAAAAAgAAAAhXKE7xHuNAwAA0AkAABIAAAAAAAAAAAAAAKQBwG8BAHB5ZHRjcGlwL2Vycm9ycy5weVBLAQIU"
    "AxQAAAAIAAAAIVyp3q+u1QcAAKMZAAASAAAAAAAAAAAAAACkAX1zAQBweWR0Y3BpcC9ldmVudHMucHlQSwECFAMUAAAACAAAACFc"
    "OCbPtsMFAADPEAAAFAAAAAAAAAAAAAAApAGCewEAcHlkdGNwaXAvbWV0YWRhdGEucHlQSwECFAMUAAAACAAAACFcUr9CvXsWAAD+"
    "UwAAEgAAAAAAAAAAAAAApAF3gQEAcHlkdGNwaXAvbW9kZWxzLnB5UEsBAhQDFAAAAAgAAAAhXOtpP/FFEgAApz4AABYAAAAAAAAA"
    "AAAAAKQBIpgBAHB5ZHRjcGlwL29wZXJhdGlvbnMucHlQSwECFAMUAAAACAAAACFcrOzOnZYnAAC+lQAAFAAAAAAAAAAAAAAApAGb"
    "qgEAcHlkdGNwaXAvcmVjZWl2ZXIucHlQSwECFAMUAAAACAAAACFc0hpEQMcFAABXEgAAEQAAAAAAAAAAAAAApAFj0gEAcHlkdGNw"
    "aXAvc2lua3MucHlQSwECFAMUAAAACAAAACFcG/QemHkGAACaEQAAEQAAAAAAAAAAAAAApAFZ2AEAcHlkdGNwaXAvc3RvcmUucHlQ"
    "SwECFAMUAAAACAAAACFcwBPjj8kJAACWIgAAFAAAAAAAAAAAAAAApAEB3wEAcHlkdGNwaXAvdHJhbnNmZXIucHlQSwECFAMUAAAA"
    "CAAAACFc4zixZ7wCAADgBwAAGAAAAAAAAAAAAAAApAH86AEAcHlkdGNwaXAvdHVpL19faW5pdF9fLnB5UEsBAhQDFAAAAAgAAAAh"
    "XNvsVa9OSgAAnDYBABMAAAAAAAAAAAAAAKQB7usBAHB5ZHRjcGlwL3R1aS9hcHAucHlQSwECFAMUAAAACAAAACFcfMcduxkRAACF"
    "PwAAFwAAAAAAAAAAAAAApAFtNgIAcHlkdGNwaXAvdHVpL2Rpc3BsYXkucHlQSwECFAMUAAAACAAAACFcdRd+LpMBAABZAwAAFgAA"
    "AAAAAAAAAAAApAG7RwIAcHlkdGNwaXAvdHVpL2RyaXZlci5weVBLAQIUAxQAAAAIAAAAIVxn9G/eHw0AAP4vAAAXAAAAAAAAAAAA"
    "AACkAYJJAgBweWR0Y3BpcC90dWkvc2NyZWVucy5weVBLAQIUAxQAAAAIAAAAIVwC4ZSikQkAAFQkAAAVAAAAAAAAAAAAAACkAdZW"
    "AgBweWR0Y3BpcC90dWkvc3RhdGUucHlQSwECFAMUAAAACAAAACFcSLyUGXUCAAAyBAAAFAAAAAAAAAAAAAAApAGaYAIAUFlEVENQ"
    "SVBfTElDRU5TRS50eHRQSwUGAAAAADkAOQAMEAAAQWMCAAAA"
)
# ==== 同梱の pydtcpip ここまで ====
