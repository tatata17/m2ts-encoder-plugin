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
PLUGIN_VERSION = "2026.12.11.1"   # 自動更新の一覧(plugins.json)が見る版。中身を変えたら上げる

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


def find_diga_helper_python() -> Optional[str]:
    """pydtcpip を実行できる Python (uv tool の venv) を探す。見つからなければ None"""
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
                        "uv tool の pydtcpip が見つかりませんでした。\n"
                        "コマンドプロンプトで `uv tool install pydtcpip` を実行してから、\n"
                        "この画面を開き直してください。",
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


def _setup_check_uv() -> dict:
    exe = _diga_uv_executable()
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
        return {
            "key": "pydtcpip", "name": "pydtcpip (レコーダー取得)", "state": "ok",
            "status": "導入済み",
            "detail": f"{python}" + (f" / pydtcpip {version}" if version else ""),
            "auto": False,
        }
    return {
        "key": "pydtcpip", "name": "pydtcpip (レコーダー取得)", "state": "missing",
        "status": "未導入 (自動で入れられます)",
        "detail": "uv tool install pydtcpip で入れます (Python 3.13 以上は uv が用意します)",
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


def _setup_check_python313() -> dict:
    found = find_python313_for_tools()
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
    return [
        _setup_check_uv(),
        _setup_check_pydtcpip(),
        _setup_check_python313(),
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


def _setup_reinstall_pydtcpip(uv: str, log, holder) -> int:
    """pydtcpip を、登録ごと入れ直す。だめなら、土台の Python を変えて試す。最後の終了コードを返す

      1) そのまま入れ直す
      2) uv の管理する Python 3.13 を入れ直してから、もう一度
      3) この PC にある Python 3.13 以上(アプリに同梱のものを含む)を土台にして、もう一度
    """
    log("uv tool install pydtcpip --force を実行します (数分かかることがあります)...")
    code = _setup_step([uv, "tool", "install", "pydtcpip", "--force"], log, holder)
    if code == 0 and _setup_pydtcpip_ok():
        return 0
    log("入れ直せなかったため、uv の管理する Python 3.13 を入れ直してから、もう一度試します...")
    _setup_step([uv, "python", "install", "3.13", "--reinstall"], log, holder)
    code = _setup_step([uv, "tool", "install", "pydtcpip", "--force"], log, holder)
    if code == 0 and _setup_pydtcpip_ok():
        return 0
    base = find_python313_for_tools()["path"]
    if base:
        log(f"まだ入れられないため、この PC の Python を土台にして試します: {base}")
        log("(この Python を消したり入れ替えたりしたときは、もう一度ここから入れ直してください)")
        code = _setup_step([uv, "tool", "install", "pydtcpip", "--force", "--python", base], log, holder)
        if code == 0 and _setup_pydtcpip_ok():
            return 0
    return code or 1


def _setup_install_pydtcpip(log, holder) -> None:
    uv = _diga_uv_executable()
    if not uv:
        raise RuntimeError("uv が無いため、pydtcpip を入れられません")
    if find_diga_helper_python() is None:
        log("uv tool install pydtcpip を実行します (Python の用意を含め、数分かかることがあります)...")
        code = _setup_step([uv, "tool", "install", "pydtcpip"], log, holder)
        if code == 0 and _setup_pydtcpip_ok():
            return
    code = _setup_reinstall_pydtcpip(uv, log, holder)
    if code != 0:
        raise RuntimeError(f"pydtcpip を入れられませんでした (終了コード {code})")


def _setup_upgrade_pydtcpip(log, holder) -> None:
    uv = _diga_uv_executable()
    if not uv:
        raise RuntimeError("uv が見つかりません")
    log("uv tool upgrade pydtcpip を実行します...")
    code = _setup_step([uv, "tool", "upgrade", "pydtcpip"], log, holder)
    if code == 0 and _setup_pydtcpip_ok():
        return
    # フォルダはあるのに uv の管理表に載っていない(登録が欠けている)・土台の Python が壊れている、
    # などで更新できないときは、登録ごと入れ直す(中身は最新になる)
    log("更新できなかったため、入れ直します...")
    code = _setup_reinstall_pydtcpip(uv, log, holder)
    if code != 0:
        raise RuntimeError(f"pydtcpip を更新できませんでした (終了コード {code})")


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
    uv = _diga_uv_executable()
    if uv:
        out = _setup_run_text([uv, "tool", "dir"], timeout=15)
        if out and out.splitlines()[0].strip():
            tool = os.path.join(out.splitlines()[0].strip(), "pydtcpip")
    if not tool or not os.path.isdir(tool):
        for base in (os.environ.get("APPDATA") or "", os.environ.get("LOCALAPPDATA") or ""):
            cand = os.path.join(base, "uv", "tools", "pydtcpip") if base else ""
            if cand and os.path.isdir(cand):
                tool = cand
                break
    sources.append(("2_実行環境", tool, "pydtcpip の実行環境(uv の tools\\pydtcpip)"))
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
            text="取得プラグインが使う実行環境 (uv / pydtcpip) がそろっているかを調べます。"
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
        self.upgrade_button = ttk.Button(ops, text="pydtcpip を最新にする", command=self._upgrade)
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
                    self._log("pydtcpip を最新にしました")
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
