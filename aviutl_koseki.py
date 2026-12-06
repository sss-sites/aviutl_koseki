#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
aviutl_koseki.py - Aviutl戸籍謄本

.aup ファイルが参照している素材ファイル（画像・動画・音声など）を
フォルダ別に一覧表示し、選んだ素材を別のフォルダへ移動して、
.aup 内の参照パスも一緒に書き換える。

主な用途:
    ダウンロードフォルダなど「いつの間にか消える場所」に置かれた素材を
    プロジェクト用のフォルダへ避難させること。

仕組み:
    .aup 内のファイルパスは Shift_JIS の固定長フィールド（256バイト等）に
    NUL 詰めで格納されている。このツールはバイナリからパス文字列を検出し、
    移動時は同じフィールド長の中で新しいパスに置き換える（ファイルサイズや
    オフセットは変わらない）。新しいパスがフィールドに収まらない場合は
    移動前にエラーとして止める。

依存:
    Python 3.9+ 標準ライブラリのみで動作する。
    Pillow があると jpg 等のサムネイルも表示できる（無くても動く）。
    ffmpeg が PATH にあると動画のサムネイルも表示できる（無くても動く）。
"""

import hashlib
import json
import ntpath
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field

# --------------------------------------------------------------------------
# 定数
# --------------------------------------------------------------------------

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".jfif", ".gif", ".bmp", ".webp",
              ".tif", ".tiff", ".tga", ".psd", ".heic"}
VIDEO_EXTS = {".mp4", ".avi", ".mov", ".mkv", ".webm", ".wmv", ".mpg", ".mpeg",
              ".m4v", ".mts", ".m2ts", ".ts", ".flv", ".3gp"}
AUDIO_EXTS = {".mp3", ".wav", ".ogg", ".oga", ".m4a", ".aac", ".flac", ".wma",
              ".opus", ".aif", ".aiff"}
OTHER_EXTS = {".exo", ".anm", ".obj", ".cam", ".scn", ".lua", ".ttf", ".otf", ".txt"}
ALL_EXTS = IMAGE_EXTS | VIDEO_EXTS | AUDIO_EXTS | OTHER_EXTS

# 「消えやすい」フォルダ名（小文字で比較）
RISKY_FOLDER_NAMES = {"downloads", "ダウンロード", "temp", "tmp"}

# .aup 内のパス用フィールド長（拡張編集の各エフェクトは 256、音声は 260）
FIELD_CAP = 256

# パスの構成要素（区切り文字・禁止文字・制御文字以外。Shift_JIS のバイト列も含む）
_SEG = rb'[^\\/:*?"<>|;\x00-\x1f]+'
_TERM = rb'(?=[\x00"\';]|$)'

# exedit.ini から読み込んだ拡張子の種類（優先して使う）
EXT_KIND = {}
_RE_PLAIN = _RE_ESCAPED = _RE_RELATIVE = _RE_REL_PATH = _RE_BARE = None


def _ext_alt(exts):
    names = sorted({e.lstrip(".") for e in exts}, key=len, reverse=True)
    return rb"(?:" + b"|".join(re.escape(n.encode("ascii")) for n in names) + rb")"


def _build_patterns():
    """現在の拡張子一覧から検出用正規表現を作り直す。"""
    global _RE_PLAIN, _RE_ESCAPED, _RE_RELATIVE, _RE_REL_PATH, _RE_BARE
    ext_alt = _ext_alt(ALL_EXTS)
    media_alt = _ext_alt(IMAGE_EXTS | VIDEO_EXTS | AUDIO_EXTS | {".exo"})
    # 通常形式: C:\folder\file.png / C:/folder/file.png
    _RE_PLAIN = re.compile(
        rb"(?<![A-Za-z0-9])[A-Za-z]:(?:[\\/]" + _SEG + rb")+\." + ext_alt + _TERM,
        re.IGNORECASE)
    # スクリプトパラメータ形式: file="C:\\folder\\file.png"
    _RE_ESCAPED = re.compile(
        rb"(?<![A-Za-z0-9])[A-Za-z]:(?:\\\\" + _SEG + rb")+\." + ext_alt + _TERM,
        re.IGNORECASE)
    # 相対パス形式: .\file.png / ..\folder\file.png
    _RE_RELATIVE = re.compile(
        rb"(?<![A-Za-z0-9.])\.{1,2}(?:\\" + _SEG + rb")+\." + ext_alt + _TERM,
        re.IGNORECASE)
    # フォルダ付き相対パス: 素材\file.png
    _RE_REL_PATH = re.compile(
        rb"(?<![A-Za-z0-9_.\x80-\xff\\/ \[({])(?:" + _SEG + rb"[\\/])+"
        + _SEG + rb"\." + media_alt + _TERM, re.IGNORECASE)
    # ファイル名のみ: file.png（NUL終端フィールド全体がファイル名の場合）
    _RE_BARE = re.compile(
        rb"(?<![A-Za-z0-9_.\x80-\xff\\/ \[({])" + _SEG + rb"\."
        + media_alt + rb"(?=\x00)", re.IGNORECASE)


_build_patterns()


_KIND_BY_LABEL = {
    "画像ファイル": "image",
    "動画ファイル": "video",
    "音声ファイル": "audio",
}


def load_exedit_ini(path: str):
    """
    exedit.ini の [extension] セクションを読む。
    戻り値: {拡張子（.png形式）: 種類の集合}
    """
    with open(path, "rb") as f:
        text = f.read().decode("cp932", errors="replace")
    ext_map = {}
    in_extension = False
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith(";"):
            continue
        if line.startswith("["):
            in_extension = line.lower().startswith("[extension]")
            continue
        if not in_extension or "=" not in line:
            continue
        ext, label = line.split("=", 1)
        ext = ext.strip().lower()
        if not ext.startswith("."):
            continue
        kind = _KIND_BY_LABEL.get(label.strip(), "other")
        ext_map.setdefault(ext, set()).add(kind)
    return ext_map


def set_extensions(ext_map) -> int:
    """exedit.ini の拡張子一覧を検出対象に加える。追加した拡張子数を返す。"""
    global ALL_EXTS
    added = 0
    for ext, kinds in ext_map.items():
        if ext not in ALL_EXTS:
            added += 1
        ALL_EXTS.add(ext)
        if "image" in kinds:
            IMAGE_EXTS.add(ext)
        if "video" in kinds:
            VIDEO_EXTS.add(ext)
        if "audio" in kinds:
            AUDIO_EXTS.add(ext)
        # 種類の優先順位: 画像 > 動画 > 音声（サムネイル生成の都合）
        for kind in ("image", "video", "audio"):
            if kind in kinds:
                EXT_KIND[ext] = kind
                break
    _build_patterns()
    return added



# --------------------------------------------------------------------------
# .aup の走査と書き換え（GUI から独立した中核ロジック）
# --------------------------------------------------------------------------

@dataclass
class Occurrence:
    """バイナリ内で見つかったパス文字列1箇所分。"""
    start: int          # パス文字列の開始オフセット
    end: int            # パス文字列の終了オフセット（排他）
    escaped: bool       # \\ 形式（スクリプトパラメータ内）かどうか
    str_start: int      # パスを含む NUL 終端文字列全体の開始
    str_end: int        # 同・終了（NUL の手前）
    capacity: int       # str_start から使えるバイト数（終端 NUL 1つ分を含む）
    section: int = -1   # フィルタセクション番号（-1 は生データ内）
    context: bytes = b""  # パスを含む文字列全体（書き換え用）
    encoding: str = "cp932"  # .aup2 の場合は utf-8


@dataclass
class Asset:
    """参照されている素材ファイル1件（同一パスはまとめる）。"""
    path: str                       # 表示・実ファイル用のパス（\\ 形式に正規化）
    occurrences: list = field(default_factory=list)
    candidates: list = field(default_factory=list)  # 同名ファイルの候補
    ref_path: str = ""      # .aup 内に書かれている参照パスそのもの

    @property
    def folder(self) -> str:
        return ntpath.dirname(self.path) or "(フォルダなし)"

    @property
    def name(self) -> str:
        return ntpath.basename(self.path)

    @property
    def ext(self) -> str:
        return ntpath.splitext(self.path)[1].lower()

    @property
    def kind(self) -> str:
        if self.ext in EXT_KIND:
            return EXT_KIND[self.ext]
        if self.ext in IMAGE_EXTS:
            return "image"
        if self.ext in VIDEO_EXTS:
            return "video"
        if self.ext in AUDIO_EXTS:
            return "audio"
        return "other"

    def exists(self, base_dir: str) -> bool:
        return os.path.isfile(self.resolved(base_dir))

    def resolved(self, base_dir: str) -> str:
        """相対パスなら .aup のあるフォルダ基準で絶対化する。"""
        if ntpath.isabs(self.path):
            return self.path.replace("\\", os.sep)
        return ntpath.normpath(
            ntpath.join(base_dir, self.path)).replace("\\", os.sep)

    @property
    def risky(self) -> bool:
        parts = [p.lower() for p in re.split(r"[\\/]", self.folder)]
        return any(p in RISKY_FOLDER_NAMES for p in parts)


def _is_printable_byte(b: int) -> bool:
    return 0x20 <= b <= 0x7E or b >= 0x80


def _enclosing_string(data: bytes, start: int, end: int):
    """パスを含む NUL 終端文字列の範囲と、書き換えに使える容量を求める。"""
    s = start
    while s > 0 and start - s < 320 and _is_printable_byte(data[s - 1]):
        s -= 1
    e = end
    while e < len(data) and e - end < 320 and _is_printable_byte(data[e]):
        e += 1
    # 文字列の後ろの NUL 詰めがフィールドの余り。ただしフィールド長を超えて
    # 次のフィールド（数値等）を侵食しないよう上限を設ける。
    nul_run = 0
    while e + nul_run < len(data) and data[e + nul_run] == 0:
        nul_run += 1
    capacity = min((e - s) + nul_run, FIELD_CAP)
    # 文字列自体が上限より長い場合（想定外）は現状維持を最低限保証する
    capacity = max(capacity, (e - s) + 1)
    return s, e, capacity


AUP_HEADER = b"AviUtl ProjectFile version 0.18\x00"
FILTER_HEADER = b"FilterProject 0.1\x00"


@dataclass
class FilterSection:
    """圧縮されたフィルタプラグインのデータ（拡張編集など）1件分。"""
    name: str
    payload_start: int   # 圧縮データの開始オフセット
    payload_end: int     # 圧縮データの終了オフセット（排他）
    data: bytes          # 展開済みデータ


def _decompress(data: bytes, offset: int, out_size: int):
    """AviUtl の RLE 圧縮を展開する。戻り値: (展開データ, 次のオフセット)"""
    out = bytearray()
    i = offset
    while len(out) < out_size:
        if i >= len(data):
            raise ValueError("compressed data truncated")
        token = data[i]
        i += 1
        if token & 0x80:
            count = token & 0x7F
            if count == 0:
                count = int.from_bytes(data[i:i + 3], "little")
                i += 3
            if i >= len(data):
                raise ValueError("compressed data truncated")
            out.extend([data[i]] * count)
            i += 1
        else:
            count = token
            if count == 0:
                count = int.from_bytes(data[i:i + 3], "little")
                i += 3
            out.extend(data[i:i + count])
            i += count
    if len(out) != out_size:
        raise ValueError("decompressed size mismatch")
    return bytes(out), i


def _compress(data: bytes) -> bytes:
    """AviUtl の RLE 圧縮で圧縮する。"""
    out = bytearray()
    i = 0
    n = len(data)
    while i < n:
        # 同じバイトの連続を探す
        run = 1
        while i + run < n and data[i + run] == data[i] and run < 0x7FFFFF:
            run += 1
        if run >= 4:
            if run < 0x80:
                out.append(run | 0x80)
            else:
                out.extend(((run << 8) | 0x80).to_bytes(4, "little"))
            out.append(data[i])
            i += run
        else:
            start = i
            while i < n and i - start < 0x7FFFFF:
                # 4バイト以上の連続が始まったらリテラルを切る
                if i + 3 < n and data[i] == data[i + 1] == data[i + 2] \
                        == data[i + 3] and i > start:
                    break
                i += 1
            count = i - start
            if count < 0x80:
                out.append(count)
            else:
                out.extend((count << 8).to_bytes(4, "little"))
            out.extend(data[start:i])
    return bytes(out)


def parse_filter_sections(data: bytes):
    """
    .aup 内のフィルタセクション（拡張編集など）を展開して列挙する。
    素材パスはこの圧縮データの中にあるため、展開しないと一覧できない。
    """
    sections = []
    # フッター（2回目のヘッダ）の後ろから順に読む
    first = data.find(AUP_HEADER)
    pos = data.find(AUP_HEADER, first + 1) if first >= 0 else -1
    pos = pos + len(AUP_HEADER) if pos >= 0 else 0
    while True:
        idx = data.find(FILTER_HEADER, pos)
        if idx < 0:
            break
        try:
            p = idx + len(FILTER_HEADER)
            name_len = int.from_bytes(data[p:p + 4], "little", signed=True)
            p += 4
            if not (0 < name_len <= 256):
                raise ValueError("bad name length")
            name = data[p:p + name_len].split(b"\x00")[0].decode(
                "cp932", errors="replace")
            p += name_len
            data_size = int.from_bytes(data[p:p + 4], "little", signed=True)
            p += 4
            if not (0 <= data_size <= 512 * 1024 * 1024):
                raise ValueError("bad data size")
            decompressed, end = _decompress(data, p, data_size)
        except (ValueError, IndexError):
            pos = idx + len(FILTER_HEADER)
            continue
        sections.append(FilterSection(name=name, payload_start=p,
                                      payload_end=end, data=decompressed))
        pos = end
    return sections


def _sjis_field(buf: bytes) -> str:
    return buf.split(b"\x00")[0].decode("cp932", errors="replace").strip()


# 効果名 -> (ファイル名フィールドのオフセット, 長さ)
_FILENAME_FIELDS = {
    "動画ファイル": (0, 260),
    "音声ファイル": (0, 260),
    "音声波形表示": (0, 260),
    "動画ファイル合成": (0, 260),
    "画像ファイル": (4, 256),
    "シャドー": (4, 256),
    "縁取り": (4, 256),
    "画像ファイル合成": (4, 256),
    "図形": (8, 256),
    "マスク": (4, 256),
    "ディスプレイスメントマップ": (4, 256),
    "部分フィルタ": (4, 256),
}
_SCRIPT_EFFECTS = {"アニメーション効果", "カスタムオブジェクト",
                   "カメラ効果", "シーンチェンジ"}


def _iter_exedit_effects(section: bytes):
    """
    拡張編集データのオブジェクト／効果を順に辿る。
    (効果名, 拡張データ, 拡張データのセクション内オフセット,
     トラックバー遷移値リスト) を yield する。
    """
    def u32(offset):
        return int.from_bytes(section[offset:offset + 4], "little")

    effect_type_num = u32(4)
    object_num = u32(8)
    scene_num = u32(0x68)
    layer_num = u32(0x6C)
    trackbar_script_num = u32(0x7C)
    cursor = 0x100 + layer_num * 76 + scene_num * 220
    trackbar_scripts = []
    for _ in range(trackbar_script_num):
        trackbar_scripts.append(_sjis_field(section[cursor:cursor + 128]))
        cursor += 128
    effect_types = []
    for _ in range(effect_type_num):
        chunk = section[cursor:cursor + 112]
        effect_types.append({
            "trackbar_num": int.from_bytes(chunk[4:8], "little"),
            "ext_size": int.from_bytes(chunk[12:16], "little"),
            "name": _sjis_field(chunk[16:112]),
        })
        cursor += 112
    last_chain_group = 0xFFFFFFFF
    for _ in range(object_num):
        obj_start = cursor
        obj = section[cursor:]
        if len(obj) < 0x5C8:
            break
        chain_group = int.from_bytes(obj[0x50:0x54], "little")
        ext_total = int.from_bytes(obj[0xF4:0xF8], "little")
        chain = (chain_group != 0xFFFFFFFF
                 and chain_group == last_chain_group and ext_total == 0)
        last_chain_group = chain_group
        cursor += 0x5C8 + ext_total
        if chain:
            continue
        trackbar_count = 0
        for i in range(12):
            type_index = int.from_bytes(
                obj[0x54 + i * 12:0x58 + i * 12], "little", signed=True)
            if type_index == -1 or not (0 <= type_index < len(effect_types)):
                break
            etype = effect_types[type_index]
            ext_offset = int.from_bytes(
                obj[0x54 + i * 12 + 8:0x54 + i * 12 + 12],
                "little", signed=True)
            ext_start = obj_start + 0x5C8 + ext_offset
            ext = section[ext_start:ext_start + etype["ext_size"]]
            transitions = []
            for j in range(etype["trackbar_num"]):
                index = trackbar_count + j
                transitions.append(int.from_bytes(
                    obj[0x2F8 + index * 4:0x2FC + index * 4], "little"))
            trackbar_count += etype["trackbar_num"]
            yield etype["name"], ext, ext_start, transitions, trackbar_scripts


def _looks_like_path(text: str) -> bool:
    if "\\" in text or "/" in text:
        return True
    return ntpath.splitext(text)[1].lower() in ALL_EXTS


def parse_exedit_assets(section: bytes):
    """
    拡張編集セクションから素材参照を構造的に列挙する。
    戻り値: [(パス文字列, 出現箇所の情報dict), ...]
    """
    results = []
    for name, ext, ext_start, _transitions, _scripts in \
            _iter_exedit_effects(section):
        if name in _FILENAME_FIELDS:
            offset, length = _FILENAME_FIELDS[name]
            field = ext[offset:offset + length]
            raw = field.split(b"\x00")[0]
            if not raw:
                continue
            try:
                text = raw.decode("cp932")
            except UnicodeDecodeError:
                continue
            if name in ("図形", "マスク", "ディスプレイスメントマップ",
                        "部分フィルタ") and not _looks_like_path(text):
                continue
            results.append((text, {
                "start": ext_start + offset,
                "raw_len": len(raw),
                "escaped": False,
                "str_start": ext_start + offset,
                "context": raw,
                "capacity": length,
            }))
        elif name in _SCRIPT_EFFECTS and len(ext) >= 0x104 + 256:
            params_raw = ext[0x104:0x104 + 256].split(b"\x00")[0]
            match = re.search(rb'file="((?:[^"\\]|\\.)*)"', params_raw)
            if not match:
                continue
            raw = match.group(1)
            try:
                text = raw.decode("cp932").replace("\\\\", "\\")
            except UnicodeDecodeError:
                continue
            results.append((text, {
                "start": ext_start + 0x104 + match.start(1),
                "raw_len": len(raw),
                "escaped": True,
                "str_start": ext_start + 0x104,
                "context": params_raw,
                "capacity": 256,
            }))
    return results



# --------------------------------------------------------------------------
# AviUtl2 (.aup2) 形式
# --------------------------------------------------------------------------

def is_aup2_data(data: bytes) -> bool:
    """UTF-8・INI風テキストの .aup2 形式かどうか。"""
    head = data[:4096].decode("utf-8-sig", errors="ignore")
    return head.startswith("[project]") and "version=" in head


def _aup2_lines(data: bytes):
    """(セクション, キー, 値, 値の開始バイト位置, 値の終了バイト位置) を列挙。"""
    section = ""
    offset = 0
    for raw_line in data.splitlines(True):
        line_start = offset
        offset += len(raw_line)
        try:
            line = raw_line.decode("utf-8-sig" if line_start == 0 else "utf-8")
        except UnicodeDecodeError:
            continue
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            section = stripped[1:-1]
            continue
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value_stripped = value.strip()
        if not key:
            continue
        value_char_start = line.index("=") + 1 + (len(value) - len(value.lstrip()))
        # BOM分は decode('utf-8-sig') で消えるため補正する
        bom_len = 3 if line_start == 0 and data.startswith(b"\xef\xbb\xbf") else 0
        value_start = line_start + bom_len + len(
            line[:value_char_start].encode("utf-8"))
        value_end = value_start + len(value_stripped.encode("utf-8"))
        yield section, key, value_stripped, value_start, value_end


def _aup2_is_asset_value(section: str, key: str, value: str) -> bool:
    if section == "project" and key == "file":
        return False
    if key in ("output.file", "display.camera"):
        return False
    if not value:
        return False
    ext = ntpath.splitext(value)[1].lower()
    file_key = (key in ("ファイル", "動画ファイル", "画像ファイル",
                        "音声ファイル", "音声波形表示")
                or key.endswith("ファイル")
                or key.lower() in ("file", "path", "filepath"))
    if ext in ALL_EXTS and (file_key or ntpath.isabs(value)
                            or "\\" in value or "/" in value):
        return True
    return bool(file_key and ext)


def scan_aup2(data: bytes):
    """ .aup2 から素材パスを検出し、Asset のリストを返す。"""
    found = {}

    def register(text, start, end, escaped=False):
        text = text.replace("/", "\\")
        key = text.lower()
        occ = Occurrence(
            start=start, end=end, escaped=escaped,
            str_start=start, str_end=end, capacity=0, section=-2,
            context=data[start:end], encoding="utf-8")
        if key in found:
            if not any(o.start == start for o in found[key].occurrences):
                found[key].occurrences.append(occ)
        else:
            found[key] = Asset(path=text, occurrences=[occ], ref_path=text)

    escaped_re = re.compile(r'file\s*=\s*"([^"]+)"')
    for section, key, value, start, end in _aup2_lines(data):
        if section == "project" and key == "file":
            continue
        if key == "output.file":
            continue
        # スクリプトパラメータ内の file="C:\\..." 形式
        escaped_matches = list(escaped_re.finditer(value))
        if escaped_matches:
            for match in escaped_matches:
                raw = match.group(1)
                text = raw.replace("\\\\", "\\")
                if _aup2_is_asset_value(section, "ファイル", text):
                    value_bytes = value.encode("utf-8")
                    raw_bytes = raw.encode("utf-8")
                    rel = value_bytes.find(raw_bytes)
                    if rel >= 0:
                        register(text, start + rel,
                                 start + rel + len(raw_bytes), escaped=True)
            continue
        candidate = value
        cand_start, cand_end = start, end
        if len(candidate) >= 2 and candidate[0] == candidate[-1] == '"':
            candidate = candidate[1:-1]
            cand_start += 1
            cand_end -= 1
        if _aup2_is_asset_value(section, key, candidate):
            bs = chr(92)
            if bs * 2 in candidate:
                register(candidate.replace(bs * 2, bs),
                         cand_start, cand_end, escaped=True)
            else:
                register(candidate, cand_start, cand_end)
    return sorted(found.values(),
                  key=lambda a: (a.folder.lower(), a.name.lower()))


_AUP2_BUILTIN_EFFECTS = {
    "図形", "標準描画", "標準再生", "テキスト", "動画ファイル",
    "画像ファイル", "音声ファイル", "音声波形表示", "動画ファイル合成",
    "画像ファイル合成", "グループ制御", "カメラ制御", "シャドー",
    "縁取り", "ぼかし", "拡散光", "グロー", "色調補正", "クリッピング",
    "マスク", "ディスプレイスメントマップ", "部分フィルタ",
    "アニメーション効果", "カスタムオブジェクト", "カメラ効果",
    "シーンチェンジ", "反転", "回転", "モザイク", "ラスター",
    "レンズブラー", "放射ブラー", "方向ブラー", "境界ぼかし",
    "クロマキー", "カラーキー", "ルミナンスキー", "色ずれ", "単色化",
    "グラデーション", "ノイズ", "シャープ", "エッジ抽出",
    "ポスタリゼーション", "二値化", "ミラー", "極座標変換",
    "凸レンズ", "凹レンズ", "波紋", "水面", "さざ波", "渦巻き",
}


def parse_aup2_dependencies(data: bytes):
    fonts = set()
    scripts = set()
    font_tag = re.compile(r"<s\d*,([^,>]+)(,[BI]*)?>")
    for section, key, value, _start, _end in _aup2_lines(data):
        if key in ("フォント", "font", "Font") and value:
            fonts.add(value)
        for match in font_tag.finditer(value):
            fonts.add(match.group(1))
        if key == "plugin.name" and value:
            scripts.add(value)
        elif key == "effect.name" and value and \
                value not in _AUP2_BUILTIN_EFFECTS:
            scripts.add(value)
    return {"fonts": sorted(fonts), "scripts": sorted(scripts)}


def rewrite_aup2_project_file(data: bytes, new_path: str) -> bytes:
    """ .aup2 の [project] file= を新しい場所へ書き換える。"""
    for section, key, _value, start, end in _aup2_lines(data):
        if section == "project" and key == "file":
            return data[:start] + new_path.encode("utf-8") + data[end:]
    return data

def scan_aup(data: bytes):
    """
    .aup から素材パスを検出し、Asset のリストを返す。
    拡張編集などの圧縮セクションを展開して中を走査するのが本筋で、
    生データの走査はセクションが読めない場合の予備。
    .aup2（UTF-8テキスト）の場合は専用パーサーで読む。
    """
    if is_aup2_data(data):
        return scan_aup2(data)
    found = {}  # 正規化キー -> Asset

    def register(buf, raw, start, escaped, section):
        try:
            text = raw.decode("cp932")
        except UnicodeDecodeError:
            return
        if escaped:
            text = text.replace("\\\\", "\\")
        text = text.replace("/", "\\")
        key = text.lower()
        occ = Occurrence(start=start, end=start + len(raw), escaped=escaped,
                         str_start=0, str_end=0, capacity=0, section=section)
        occ.str_start, occ.str_end, occ.capacity = _enclosing_string(
            buf, occ.start, occ.end)
        occ.context = buf[occ.str_start:occ.str_end]
        if key in found:
            if any(o.section == section and o.start == occ.start
                   for o in found[key].occurrences):
                return
            found[key].occurrences.append(occ)
        else:
            found[key] = Asset(path=text, occurrences=[occ], ref_path=text)

    def scan_bytes(buf, section, include_relative=True):
        for m in _RE_ESCAPED.finditer(buf):
            register(buf, m.group(), m.start(), True, section)
        for m in _RE_PLAIN.finditer(buf):
            if m.start() > 0 and buf[m.start() - 1:m.start()] == b"\\":
                continue
            register(buf, m.group(), m.start(), False, section)
        if not include_relative:
            return
        for pattern in (_RE_RELATIVE, _RE_REL_PATH, _RE_BARE):
            for m in pattern.finditer(buf):
                register(buf, m.group(), m.start(), False, section)

    sections = parse_filter_sections(data)
    if sections:
        for i, section in enumerate(sections):
            structural = []
            if section.name == "拡張編集" and section.data[:4] == b"80EE":
                try:
                    structural = parse_exedit_assets(section.data)
                except (IndexError, ValueError):
                    structural = []
            if structural:
                for text, info in structural:
                    text = text.replace("/", "\\")
                    key = text.lower()
                    occ = Occurrence(
                        start=info["start"],
                        end=info["start"] + info["raw_len"],
                        escaped=info["escaped"],
                        str_start=info["str_start"],
                        str_end=info["str_start"] + len(info["context"]),
                        capacity=info["capacity"], section=i,
                        context=info["context"])
                    if key in found:
                        if not any(o.section == i and o.start == occ.start
                                   for o in found[key].occurrences):
                            found[key].occurrences.append(occ)
                    else:
                        found[key] = Asset(path=text, occurrences=[occ],
                                           ref_path=text)
            else:
                scan_bytes(section.data, i)
        # 生データ側は絶対パスだけ拾う（圧縮断片のファイル名だけの
        # 重複を避けるため）。既に見つけたものは register 側で合流する。
        scan_bytes(data, -1, include_relative=False)
        # セクション内で見つけた素材と同名の、生データ側だけの
        # ファイル名のみの項目は重複なので落とす
        section_names = {a.name.lower() for a in found.values()
                         if any(o.section >= 0 for o in a.occurrences)}
        for key in list(found):
            asset = found[key]
            if all(o.section < 0 for o in asset.occurrences) and \
                    asset.name.lower() in section_names and \
                    not ntpath.isabs(asset.path):
                del found[key]
    else:
        scan_bytes(data, -1)

    absolute_names = {a.name.lower() for a in found.values()
                      if ntpath.isabs(a.path)}
    for key in list(found):
        asset = found[key]
        if not ntpath.isabs(asset.path) and \
                asset.name.lower() in absolute_names:
            del found[key]
    return sorted(found.values(),
                  key=lambda a: (a.folder.lower(), a.name.lower()))


def _replacement_string(data: bytes, occ: Occurrence, new_path: str) -> bytes:
    """出現箇所の文字列全体を、新パスに差し替えた Shift_JIS バイト列にする。"""
    old_str = occ.context or data[occ.str_start:occ.str_end]
    rel_start = occ.start - occ.str_start
    rel_end = occ.end - occ.str_start
    if occ.escaped:
        new_raw = new_path.replace("\\", "\\\\").encode(occ.encoding)
    else:
        new_raw = new_path.encode(occ.encoding)
    return old_str[:rel_start] + new_raw + old_str[rel_end:]


def check_rewrite_fits(data: bytes, asset: Asset, new_path: str):
    """全出現箇所で新パスがフィールドに収まるか確認。収まらなければ理由を返す。"""
    for occ in asset.occurrences:
        try:
            new_path.encode(occ.encoding)
        except UnicodeEncodeError:
            return "新しいパスに Shift_JIS で表せない文字が含まれている"
        if occ.capacity <= 0:
            continue  # .aup2 のテキスト行は可変長
        replaced = _replacement_string(data, occ, new_path)
        if len(replaced) >= occ.capacity:
            return (f"新しいパスが長すぎて .aup のフィールド"
                    f"（{occ.capacity}バイト）に収まらない")
    return None


def rewrite_aup(data: bytes, mapping) -> bytes:
    """
    mapping: [(Asset, 新パス), ...] に従って参照パスを書き換えたバイト列を返す。
    展開後のサイズは変わらない（圧縮後のサイズは変わりうる）。
    収まらない場合は ValueError。
    """
    jobs = []
    for asset, new_path in mapping:
        reason = check_rewrite_fits(data, asset, new_path)
        if reason:
            raise ValueError(f"{asset.name}: {reason}")
        for occ in asset.occurrences:
            jobs.append((occ, _replacement_string(data, occ, new_path)))

    sections = parse_filter_sections(data)
    section_bufs = {}
    buf = bytearray(data)
    for occ, replaced in sorted(jobs, key=lambda j: j[0].str_start,
                                reverse=True):
        if occ.capacity <= 0:
            # .aup2 のテキスト行は長さが変わってもよい
            buf[occ.str_start:occ.str_end] = replaced
            continue
        segment = replaced + b"\x00" * (occ.capacity - len(replaced))
        if occ.section >= 0 and occ.section < len(sections):
            if occ.section not in section_bufs:
                section_bufs[occ.section] = bytearray(
                    sections[occ.section].data)
            target = section_bufs[occ.section]
        else:
            target = buf
        target[occ.str_start:occ.str_start + occ.capacity] = segment

    # 書き換えたセクションを再圧縮して差し替える（後ろから）
    for index in sorted(section_bufs, reverse=True):
        section = sections[index]
        compressed = _compress(bytes(section_bufs[index]))
        buf[section.payload_start:section.payload_end] = compressed
    return bytes(buf)


# --------------------------------------------------------------------------
# 移動処理
# --------------------------------------------------------------------------

@dataclass
class MovePlan:
    asset: Asset
    src: str
    dst: str


def plan_moves(assets, base_dir: str, dest_dir: str):
    """移動先パスを決める。同名ファイルがある場合は連番を付ける。"""
    plans = []
    used = set()
    for asset in assets:
        src = asset.resolved(base_dir)
        name = asset.name
        stem, ext = os.path.splitext(name)
        dst = os.path.join(dest_dir, name)
        n = 1
        while (os.path.exists(dst)
               and os.path.abspath(dst) != os.path.abspath(src)) \
                or dst.lower() in used:
            dst = os.path.join(dest_dir, f"{stem} ({n}){ext}")
            n += 1
        used.add(dst.lower())
        plans.append(MovePlan(asset=asset, src=src, dst=dst))
    return plans


def _normalize_path(p: str) -> str:
    return ntpath.normpath(p.replace("/", "\\")).lower()


def rewrite_other_aups(src_dst_pairs, search_roots, exclude_paths=()):
    """
    移動したファイルを参照している他の .aup を探して参照パスを書き換える。
    戻り値: (書き換えた .aup の数, エラーメッセージのリスト)
    """
    if not src_dst_pairs or not search_roots:
        return 0, []
    targets = {_normalize_path(src): dst for src, dst in src_dst_pairs}
    excluded = {os.path.abspath(p).lower() for p in exclude_paths if p}
    aup_files = []
    seen = set()
    for root in search_roots:
        if not root or not os.path.isdir(root):
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            for name in filenames:
                if not name.lower().endswith((".aup", ".aup2")):
                    continue
                path = os.path.join(dirpath, name)
                key = os.path.abspath(path).lower()
                if key in seen or key in excluded:
                    continue
                seen.add(key)
                aup_files.append(path)
    rewritten = 0
    errors = []
    stamp = time.strftime("%Y%m%d-%H%M%S")
    for aup_path in aup_files:
        try:
            with open(aup_path, "rb") as f:
                data = f.read()
        except OSError:
            continue
        base = os.path.dirname(os.path.abspath(aup_path))
        mapping = []
        for asset in scan_aup(data):
            dst = targets.get(_normalize_path(asset.resolved(base)))
            if dst:
                mapping.append((asset, dst))
        if not mapping:
            continue
        try:
            new_data = rewrite_aup(data, mapping)
        except ValueError as exc:
            errors.append(f"{os.path.basename(aup_path)}: {exc}")
            continue
        try:
            shutil.copy2(aup_path, f"{aup_path}.bak-{stamp}")
            tmp_fd, tmp_path = tempfile.mkstemp(
                dir=base, suffix=".tmp")
            try:
                with os.fdopen(tmp_fd, "wb") as f:
                    f.write(new_data)
                os.replace(tmp_path, aup_path)
            except BaseException:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
                raise
            rewritten += 1
        except OSError as exc:
            errors.append(f"{os.path.basename(aup_path)}: {exc}")
    return rewritten, errors


def execute_moves(aup_path: str, plans, copy_only: bool = False,
                  search_roots=None):
    """
    素材を移動（またはコピー）し、.aup の参照パスを書き換える。
    戻り値: (成功した計画リスト, エラーメッセージのリスト,
             参照を書き換えた他の .aup の数)
    途中で失敗した場合は、移動済みファイルを元に戻そうとする。
    """
    errors = []
    with open(aup_path, "rb") as f:
        data = f.read()

    runnable = []
    for plan in plans:
        if not os.path.isfile(plan.src):
            errors.append(f"{plan.asset.name}: 元ファイルが見つからない")
            continue
        if os.path.abspath(plan.src) == os.path.abspath(plan.dst):
            errors.append(f"{plan.asset.name}: 移動先が同じフォルダ")
            continue
        reason = check_rewrite_fits(data, plan.asset, plan.dst)
        if reason:
            errors.append(f"{plan.asset.name}: {reason}")
            continue
        runnable.append(plan)
    if not runnable:
        return [], errors, 0

    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup = f"{aup_path}.bak-{stamp}"
    shutil.copy2(aup_path, backup)

    moved = []
    try:
        for plan in runnable:
            os.makedirs(os.path.dirname(plan.dst), exist_ok=True)
            if copy_only:
                shutil.copy2(plan.src, plan.dst)
            else:
                shutil.move(plan.src, plan.dst)
            moved.append(plan)

        new_data = rewrite_aup(data, [(p.asset, p.dst) for p in moved])
        tmp_fd, tmp_path = tempfile.mkstemp(
            dir=os.path.dirname(os.path.abspath(aup_path)), suffix=".tmp")
        try:
            with os.fdopen(tmp_fd, "wb") as f:
                f.write(new_data)
            os.replace(tmp_path, aup_path)
        except BaseException:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
            raise
    except BaseException as exc:
        for plan in reversed(moved):
            try:
                if copy_only:
                    if os.path.exists(plan.dst):
                        os.remove(plan.dst)
                elif os.path.exists(plan.dst) and not os.path.exists(plan.src):
                    shutil.move(plan.dst, plan.src)
            except OSError:
                pass
        errors.append(f"処理に失敗したため元に戻した: {exc}")
        return [], errors, 0

    other_rewritten = 0
    if not copy_only and search_roots:
        other_rewritten, other_errors = rewrite_other_aups(
            [(p.src, p.dst) for p in moved], search_roots,
            exclude_paths=[aup_path])
        errors.extend(other_errors)
    return moved, errors, other_rewritten


# --------------------------------------------------------------------------
# プロジェクト専用フォルダへの一括移動
# --------------------------------------------------------------------------

BAT_FILENAME = "参照パス書き換え.bat"

# 専用フォルダに置く bat が実行する PowerShell スクリプト。
# .aup 内の「<旧ルート>\ダウンロード\...」等の参照から旧ルートを検出し、
# bat のある場所（＝専用フォルダの現在の場所）に書き換える。
# 日本語パスと引用符の問題を避けるため、bat には base64 で埋め込む。
REWRITE_PS_SCRIPT = r'''
$ErrorActionPreference = 'Stop'
$dir = $env:AUP_RESCUE_DIR.TrimEnd('\')
$latin1 = [Text.Encoding]::GetEncoding(28591)
$sjis = [Text.Encoding]::GetEncoding(932)
$newRoot = $latin1.GetString($sjis.GetBytes($dir))

function Get-Enclosing($text, $start, $end) {
    $s = $start
    while ($s -gt 0 -and ($start - $s) -lt 320) {
        $c = [int]$text[$s - 1]
        if (-not (($c -ge 0x20 -and $c -le 0x7E) -or $c -ge 0x80)) { break }
        $s--
    }
    $e = $end
    while ($e -lt $text.Length -and ($e - $end) -lt 320) {
        $c = [int]$text[$e]
        if (-not (($c -ge 0x20 -and $c -le 0x7E) -or $c -ge 0x80)) { break }
        $e++
    }
    $nul = 0
    while (($e + $nul) -lt $text.Length -and [int]$text[$e + $nul] -eq 0) { $nul++ }
    $cap = [Math]::Min(($e - $s) + $nul, 256)
    $cap = [Math]::Max($cap, ($e - $s) + 1)
    $cap = [Math]::Min($cap, $text.Length - $s)
    return @($s, $e, $cap)
}

$aups = @(Get-ChildItem -LiteralPath $dir -File | Where-Object { $_.Extension -in '.aup', '.aup2' })
if ($aups.Count -eq 0) {
    Write-Host 'このフォルダに .aup / .aup2 が見つからない。'
    exit 1
}
foreach ($aup in $aups) {
    if ($aup.Extension -ieq '.aup2') {
        $utf8 = New-Object Text.UTF8Encoding($false)
        $text2 = [IO.File]::ReadAllText($aup.FullName, [Text.Encoding]::UTF8)
        $topFolders2 = @(__TOP_FOLDERS__)
        $roots2 = @{}
        foreach ($top in $topFolders2) {
            $pattern = '([A-Za-z]:\\[^"\r\n;=]*?)\\' + [regex]::Escape($top) + '\\'
            foreach ($m in [regex]::Matches($text2, $pattern)) {
                $roots2[$m.Groups[1].Value] = $true
            }
            $patternEsc = '([A-Za-z]:\\\\[^"\r\n;=]*?)\\\\' + [regex]::Escape($top) + '\\\\'
            foreach ($m in [regex]::Matches($text2, $patternEsc)) {
                $roots2[$m.Groups[1].Value.Replace('\\', '\')] = $true
            }
        }
        $targets2 = @($roots2.Keys | Where-Object {
            -not $_.Equals($dir, [StringComparison]::OrdinalIgnoreCase) })
        if ($targets2.Count -eq 0) {
            Write-Host "$($aup.Name): 参照パスは現在の場所と一致している。書き換え不要。"
            continue
        }
        foreach ($old in $targets2) {
            $text2 = $text2.Replace($old, $dir)
            $text2 = $text2.Replace($old.Replace('\', '\\'), $dir.Replace('\', '\\'))
        }
        $stamp2 = Get-Date -Format 'yyyyMMdd-HHmmss'
        Copy-Item -LiteralPath $aup.FullName -Destination "$($aup.FullName).bak-$stamp2"
        [IO.File]::WriteAllText($aup.FullName, $text2, $utf8)
        foreach ($old in $targets2) {
            Write-Host "$($aup.Name): $old -> $dir"
        }
        continue
    }
    $bytes = [IO.File]::ReadAllBytes($aup.FullName)
    $text = $latin1.GetString($bytes)

    # 旧ルート候補を集める（\<トップフォルダ>\ の直前にあるドライブパス）
    $topFolders = @(__TOP_FOLDERS__)
    $topLatin = @($topFolders | ForEach-Object {
        $latin1.GetString($sjis.GetBytes($_)) })
    $roots = @{}
    foreach ($top in $topLatin) {
        foreach ($escaped in @($false, $true)) {
            if ($escaped) {
                $marker = '\\' + $top + '\\'
                $drivePattern = '[A-Za-z]:\\\\'
            } else {
                $marker = '\' + $top + '\'
                $drivePattern = '[A-Za-z]:\\'
            }
            $idx = 0
            while (($idx = $text.IndexOf($marker, $idx,
                    [StringComparison]::OrdinalIgnoreCase)) -ge 0) {
                $headStart = [Math]::Max(0, $idx - 260)
                $head = $text.Substring($headStart, $idx - $headStart)
                $matches = [regex]::Matches($head, $drivePattern)
                if ($matches.Count -gt 0) {
                    $last = $matches[$matches.Count - 1]
                    $root = $head.Substring($last.Index)
                    if ($root -notmatch '[";=\x00]') {
                        $plain = $root.Replace('\\', '\')
                        $roots[$plain] = $true
                    }
                }
                $idx += $marker.Length
            }
        }
    }
    # 元のパス自体にトップフォルダ名が含まれていた場合の長い候補を除く
    $rootList = @($roots.Keys | Sort-Object Length)
    $kept = @()
    foreach ($r in $rootList) {
        $shadowed = $false
        foreach ($k in $kept) {
            foreach ($top in $topLatin) {
                if ($r.StartsWith($k + '\' + $top + '\',
                        [StringComparison]::OrdinalIgnoreCase)) {
                    $shadowed = $true
                }
            }
        }
        if (-not $shadowed) { $kept += $r }
    }
    $targets = @($kept | Where-Object {
        -not $_.Equals($newRoot, [StringComparison]::OrdinalIgnoreCase) })
    if ($targets.Count -eq 0) {
        Write-Host "$($aup.Name): 参照パスは現在の場所と一致している。書き換え不要。"
        continue
    }

    # 書き換えジョブを作る（通常形式と \\ 形式の両方）
    $jobs = @{}
    foreach ($old in $targets) {
        foreach ($escaped in @($false, $true)) {
            if ($escaped) {
                $oldForm = $old.Replace('\', '\\')
                $newForm = $newRoot.Replace('\', '\\')
            } else {
                $oldForm = $old
                $newForm = $newRoot
            }
            $idx = 0
            while (($idx = $text.IndexOf($oldForm, $idx,
                    [StringComparison]::OrdinalIgnoreCase)) -ge 0) {
                $enc = Get-Enclosing $text $idx ($idx + $oldForm.Length)
                $s = $enc[0]; $e = $enc[1]; $cap = $enc[2]
                if (-not $jobs.ContainsKey($s)) {
                    $oldStr = $text.Substring($s, $e - $s)
                    $newStr = $oldStr.Replace($oldForm, $newForm)
                    if ($newStr.Length -ge $cap) {
                        Write-Host "$($aup.Name): 新しいパスが長すぎて書き換えられない。"
                        Write-Host '専用フォルダを、もっと短いパスの場所へ移してほしい。'
                        exit 1
                    }
                    $jobs[$s] = @{ Cap = $cap; New = $newStr }
                }
                $idx += $oldForm.Length
            }
        }
    }
    if ($jobs.Count -eq 0) {
        Write-Host "$($aup.Name): 書き換え対象が見つからなかった。"
        continue
    }
    foreach ($s in @($jobs.Keys | Sort-Object -Descending)) {
        $job = $jobs[$s]
        $segment = $job.New + ("`0" * ($job.Cap - $job.New.Length))
        $text = $text.Substring(0, $s) + $segment +
                $text.Substring($s + $job.Cap)
    }
    $stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
    Copy-Item -LiteralPath $aup.FullName -Destination "$($aup.FullName).bak-$stamp"
    [IO.File]::WriteAllBytes($aup.FullName, $latin1.GetBytes($text))
    foreach ($old in $targets) {
        $oldDisp = $sjis.GetString($latin1.GetBytes($old))
        Write-Host "$($aup.Name): $oldDisp -> $dir"
    }
    Write-Host "$($jobs.Count) 箇所の参照パスを書き換えた。"
}
'''


def make_rewrite_bat(top_folders=()) -> bytes:
    """専用フォルダに置く、参照パスのルート書き換え用 bat の中身を作る。"""
    import base64
    labels = ", ".join("'" + t.replace("'", "''") + "'" for t in top_folders)
    script = REWRITE_PS_SCRIPT.replace("__TOP_FOLDERS__", labels)
    encoded = base64.b64encode(script.encode("utf-8")).decode("ascii")
    lines = [
        "@echo off",
        "rem AviUtl project asset path rewriter.",
        "rem Run this after moving the project folder;",
        "rem it rewrites asset reference paths in *.aup/*.aup2 to this folder.",
        'set "AUP_RESCUE_DIR=%~dp0"',
        "powershell -NoProfile -ExecutionPolicy Bypass -Command "
        f"\"$b='{encoded}'; Invoke-Expression "
        "([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($b)))\"",
        "pause",
        "",
    ]
    return "\r\n".join(lines).encode("ascii")



# ユーザーフォルダ直下の特殊フォルダ名 -> 専用フォルダ内での名前
SPECIAL_FOLDERS = {
    "downloads": "ダウンロード", "ダウンロード": "ダウンロード",
    "pictures": "ピクチャ", "ピクチャ": "ピクチャ",
    "desktop": "デスクトップ", "デスクトップ": "デスクトップ",
    "documents": "ドキュメント", "ドキュメント": "ドキュメント",
    "videos": "ビデオ", "ビデオ": "ビデオ",
    "music": "ミュージック", "ミュージック": "ミュージック",
}


@dataclass
class LayoutEntry:
    """素材1件の、専用フォルダ内での置き場所。"""
    asset: Asset
    top_label: str      # 専用フォルダ直下のフォルダ名（例: ダウンロード）
    top_root: str       # 元のトップフォルダの絶対パス（中身全部コピーの対象）
    rest: list          # トップフォルダ以下の相対パーツ
    copy_all: bool = True   # top_root の中身全部をコピーしてよいか

    @property
    def relpath(self) -> str:
        return ntpath.join(self.top_label, *self.rest)


def _layout_one(asset: Asset, base_dir: str) -> LayoutEntry:
    """
    素材の置き場所を決める。C:\\Users\\<ユーザー> より下から構成を写す。
    例: C:\\Users\\x\\Downloads\\A\\b.png -> ダウンロード\\A\\b.png
        C:\\Users\\x\\素材\\a.png        -> 素材\\a.png
        D:\\素材\\a.png                  -> 素材\\a.png
    """
    resolved = asset.resolved(base_dir)
    drive, rest = ntpath.splitdrive(resolved)
    parts = [p for p in re.split(r"[\\/]", rest) if p not in ("", ".")]

    # ユーザープロファイル配下: Users\<ユーザー> を落とす
    if drive.endswith(":") and len(parts) >= 3 and parts[0].lower() == "users":
        folder, tail = parts[2], parts[3:]
        if not tail:  # ユーザーフォルダ直下のファイル
            return LayoutEntry(asset, "ユーザーフォルダ",
                               ntpath.join(drive + "\\", parts[0], parts[1]),
                               [folder], copy_all=False)
        label = SPECIAL_FOLDERS.get(folder.lower(), folder)
        root = ntpath.join(drive + "\\", parts[0], parts[1], folder)
        return LayoutEntry(asset, label, root, tail)

    # 特殊フォルダが途中に現れる場合（D:\\Downloads\\... 等）
    for i, part in enumerate(parts[:-1]):
        if part.lower() in SPECIAL_FOLDERS:
            label = SPECIAL_FOLDERS[part.lower()]
            root = ntpath.join(drive + "\\", *parts[:i + 1]) if drive \
                else os.path.join(os.sep, *parts[:i + 1])
            return LayoutEntry(asset, label, root, parts[i + 1:])

    if drive.endswith(":"):
        if len(parts) >= 2:
            return LayoutEntry(asset, parts[0],
                               ntpath.join(drive + "\\", parts[0]), parts[1:],
                               copy_all=parts[0].lower() != "windows")
        return LayoutEntry(asset, f"{drive[0].upper()}ドライブ",
                           drive + "\\", parts, copy_all=False)
    if drive:  # UNC: \\server\share\...
        server_share = [p for p in re.split(r"[\\/]", drive) if p]
        label = "_".join(server_share) if server_share else "_unc"
        return LayoutEntry(asset, label, drive + "\\", parts)
    if resolved.startswith(os.sep):  # POSIX（検証用）
        return LayoutEntry(asset, parts[0],
                           os.path.join(os.sep, parts[0]), parts[1:])
    return LayoutEntry(asset, "_relative", base_dir, parts)


def project_layout(assets, base_dir: str):
    """全素材の置き場所を決める。同名トップフォルダが衝突したら連番を付ける。"""
    entries = [_layout_one(a, base_dir) for a in assets]
    label_by_root = {}
    used_labels = {}
    for entry in entries:
        key = entry.top_root.lower()
        if key in label_by_root:
            entry.top_label = label_by_root[key]
            continue
        label = entry.top_label
        if label.lower() in used_labels:
            n = 2
            while f"{label} ({n})".lower() in used_labels:
                n += 1
            label = f"{label} ({n})"
            entry.top_label = label
        used_labels[label.lower()] = key
        label_by_root[key] = label
    return entries


def mirror_relpath(asset: Asset, base_dir: str) -> str:
    """素材1件分の、専用フォルダ内の相対パス。"""
    return _layout_one(asset, base_dir).relpath


def scan_extra_contents(entries, dedicated_dir: str, referenced_srcs):
    """
    トップフォルダ（ダウンロード等）の中身のうち、参照されていない
    ファイルと空フォルダを列挙する。戻り値: ([(元, 先)], 合計サイズ)
    """
    extras = []
    total = 0
    seen_roots = {}
    for entry in entries:
        if entry.copy_all:
            seen_roots[entry.top_root.lower()] = entry
    dedicated_abs = os.path.abspath(dedicated_dir)
    for entry in seen_roots.values():
        if not os.path.isdir(entry.top_root):
            continue
        for dirpath, dirnames, filenames in os.walk(entry.top_root):
            # 専用フォルダがトップフォルダの中にある場合は潜らない
            dirnames[:] = [
                d for d in dirnames
                if os.path.abspath(os.path.join(dirpath, d)) != dedicated_abs
                and not os.path.islink(os.path.join(dirpath, d))]
            rel_dir = os.path.relpath(dirpath, entry.top_root)
            dst_dir = os.path.join(dedicated_dir, entry.top_label) \
                if rel_dir == "." else os.path.join(
                    dedicated_dir, entry.top_label, rel_dir)
            if not filenames and not dirnames:
                extras.append((dirpath, dst_dir))  # 空フォルダ
            for name in filenames:
                src = os.path.join(dirpath, name)
                if os.path.abspath(src) in referenced_srcs:
                    continue
                if os.path.islink(src):
                    continue
                extras.append((src, os.path.join(dst_dir, name)))
                try:
                    total += os.path.getsize(src)
                except OSError:
                    pass
    return extras, total


@dataclass
class ProjectMoveResult:
    dedicated_dir: str = ""
    new_aup_path: str = ""
    moved: list = field(default_factory=list)          # MovePlan
    missing: list = field(default_factory=list)        # Asset（参照だけ書き換え）
    errors: list = field(default_factory=list)
    extra_copied: int = 0
    other_rewritten: int = 0  # 参照を書き換えた他の .aup の数


def execute_project_move(aup_path: str, assets, dedicated_dir: str,
                         copy_only: bool = False,
                         copy_all_contents: bool = False,
                         search_roots=None) -> ProjectMoveResult:
    """
    全素材を元のフォルダ構成のまま専用フォルダへ移し、.aup 自体も移して
    参照パスを書き換え、ルート書き換え用 bat を配置する。
    見つからない素材は参照だけを移し先の場所へ書き換える
    （後でファイルをその場所に置けば復活する）。
    """
    result = ProjectMoveResult(dedicated_dir=dedicated_dir)
    base_dir = os.path.dirname(os.path.abspath(aup_path))
    with open(aup_path, "rb") as f:
        data = f.read()

    entries = project_layout(assets, base_dir)
    mapping = []   # (Asset, 新パス) 全素材分
    plans = []     # 実在する素材の移動計画
    for entry in entries:
        asset = entry.asset
        dst = ntpath.join(dedicated_dir, entry.relpath)
        mapping.append((asset, dst))
        src = asset.resolved(base_dir)
        if not os.path.isfile(src):
            result.missing.append(asset)
        elif os.path.abspath(src) != os.path.abspath(dst):
            plans.append(MovePlan(asset=asset, src=src, dst=dst))

    new_aup_path = os.path.join(dedicated_dir, os.path.basename(aup_path))
    result.new_aup_path = new_aup_path

    # トップフォルダ（ダウンロード等）の中身全部コピー分を先に列挙する
    extras = []
    if copy_all_contents:
        referenced = {os.path.abspath(a.resolved(base_dir)) for a in assets}
        extras, _total = scan_extra_contents(entries, dedicated_dir, referenced)

    # 事前チェック（1つでも駄目なら何もしない）
    for asset, dst in mapping:
        reason = check_rewrite_fits(data, asset, dst)
        if reason:
            result.errors.append(f"{asset.name}: {reason}")
    for plan in plans:
        if os.path.exists(plan.dst):
            result.errors.append(
                f"{plan.asset.name}: 移動先に同名ファイルが既にある ({plan.dst})")
    if os.path.exists(new_aup_path) and \
            os.path.abspath(new_aup_path) != os.path.abspath(aup_path):
        result.errors.append(f"専用フォルダに同名の編集ファイルが既にある ({new_aup_path})")
    if result.errors:
        return result

    stamp = time.strftime("%Y%m%d-%H%M%S")
    shutil.copy2(aup_path, f"{aup_path}.bak-{stamp}")

    moved = []
    copied_extras = []
    aup_written = False
    bat_path = os.path.join(dedicated_dir, BAT_FILENAME)
    bat_written = False
    try:
        os.makedirs(dedicated_dir, exist_ok=True)
        # 見つからない素材の置き場所も含め、フォルダ構成を作る
        for _asset, dst in mapping:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
        for plan in plans:
            if copy_only:
                shutil.copy2(plan.src, plan.dst)
            else:
                shutil.move(plan.src, plan.dst)
            moved.append(plan)

        # 未使用ファイル・空フォルダも含め、トップフォルダの中身を全部コピー
        # （こちらは移動ではなくコピー。元の場所にも残す）
        for src, dst in extras:
            if os.path.isdir(src):
                os.makedirs(dst, exist_ok=True)
            elif not os.path.exists(dst):
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.copy2(src, dst)
                copied_extras.append(dst)

        new_data = rewrite_aup(data, mapping)
        if is_aup2_data(new_data):
            new_data = rewrite_aup2_project_file(new_data, new_aup_path)
        tmp_fd, tmp_path = tempfile.mkstemp(dir=dedicated_dir, suffix=".tmp")
        try:
            with os.fdopen(tmp_fd, "wb") as f:
                f.write(new_data)
            os.replace(tmp_path, new_aup_path)
            aup_written = True
        except BaseException:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
            raise

        with open(bat_path, "wb") as f:
            labels = list(dict.fromkeys(e.top_label for e in entries))
            f.write(make_rewrite_bat(labels))
        bat_written = True

        if not copy_only and \
                os.path.abspath(new_aup_path) != os.path.abspath(aup_path):
            os.remove(aup_path)
    except BaseException as exc:
        for plan in reversed(moved):
            try:
                if copy_only:
                    if os.path.exists(plan.dst):
                        os.remove(plan.dst)
                elif os.path.exists(plan.dst) and not os.path.exists(plan.src):
                    os.makedirs(os.path.dirname(plan.src), exist_ok=True)
                    shutil.move(plan.dst, plan.src)
            except OSError:
                pass
        if aup_written and \
                os.path.abspath(new_aup_path) != os.path.abspath(aup_path):
            try:
                os.remove(new_aup_path)
            except OSError:
                pass
        if bat_written:
            try:
                os.remove(bat_path)
            except OSError:
                pass
        result.errors.append(f"処理に失敗したため元に戻した: {exc}")
        return result

    result.moved = moved
    result.extra_copied = len(copied_extras)
    if not copy_only and search_roots:
        result.other_rewritten, other_errors = rewrite_other_aups(
            [(p.src, p.dst) for p in moved], search_roots,
            exclude_paths=[aup_path, new_aup_path])
        result.errors.extend(other_errors)
    return result


def _sjis_field(buf: bytes) -> str:
    return buf.split(b"\x00")[0].decode("cp932", errors="replace").strip()


KOSEKI_SECTION_NAME = "Aviutl戸籍謄本"


def parse_koseki_metadata(data: bytes):
    """measure が記録した編集時間メタデータを読む。無ければ None。"""
    if is_aup2_data(data):
        values = {}
        for _section, key, value, _start, _end in _aup2_lines(data):
            if key.startswith("koseki_"):
                values[key] = value
        if "koseki_edit_seconds" not in values:
            return None
        def num(name, default=0):
            try:
                return int(values.get(name, default))
            except ValueError:
                return default
        return {
            "version": num("koseki_version", 1),
            "preexisting": bool(num("koseki_preexisting")),
            "edit_seconds": num("koseki_edit_seconds"),
            "first_recorded": num("koseki_first_recorded"),
            "last_save": num("koseki_last_update"),
            "sessions": num("koseki_sessions"),
        }
    # 初代 AviUtl はフィルタの拡張データをプロジェクト本体データ側に
    # 無圧縮で保存するため、まず生データから記録を探す
    idx = 0
    while True:
        idx = data.find(b"KOSEKI1\x00", idx)
        if idx < 0 or idx + 48 > len(data):
            break
        version = int.from_bytes(data[idx + 8:idx + 12], "little")
        sessions = int.from_bytes(data[idx + 40:idx + 44], "little")
        if version == 1 and sessions < 1000000:
            return {
                "version": version,
                "preexisting": bool(
                    int.from_bytes(data[idx + 12:idx + 16], "little")),
                "edit_seconds": int.from_bytes(
                    data[idx + 16:idx + 24], "little"),
                "first_recorded": int.from_bytes(
                    data[idx + 24:idx + 32], "little"),
                "last_save": int.from_bytes(
                    data[idx + 32:idx + 40], "little"),
                "sessions": sessions,
            }
        idx += 1
    for section in parse_filter_sections(data):
        if section.name == KOSEKI_SECTION_NAME:
            payload = section.data
            if payload[:7] == b"KOSEKI1" and len(payload) >= 48:
                # measure.auf のバイナリ記録
                return {
                    "version": int.from_bytes(payload[8:12], "little"),
                    "preexisting": bool(
                        int.from_bytes(payload[12:16], "little")),
                    "edit_seconds": int.from_bytes(payload[16:24], "little"),
                    "first_recorded": int.from_bytes(payload[24:32],
                                                     "little"),
                    "last_save": int.from_bytes(payload[32:40], "little"),
                    "sessions": int.from_bytes(payload[40:44], "little"),
                }
            try:
                return json.loads(payload.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                return None
    return None


def format_edit_time(metadata) -> str:
    if not metadata:
        return "編集時間: 記録なし（measure 未導入か、導入前に保存されたファイル）"
    seconds = int(metadata.get("edit_seconds", 0))
    hours, rest = divmod(seconds, 3600)
    minutes = rest // 60
    text = f"編集時間: {hours}時間{minutes}分"
    if metadata.get("save_count"):
        text += f"（保存{metadata['save_count']}回）"
    elif metadata.get("sessions"):
        text += f"（{metadata['sessions']}セッション）"
    if metadata.get("preexisting"):
        text += " ※measure導入以前からあるファイル（導入後の分のみ）"
    return text


def parse_exedit_dependencies(data: bytes):
    """
    拡張編集セクションを構造として読み、パスではない依存
    （フォント名・スクリプト名）を列挙する。
    戻り値: {"fonts": [...], "scripts": [...]}
    """
    if is_aup2_data(data):
        return parse_aup2_dependencies(data)
    fonts = set()
    scripts = set()
    section = None
    for candidate in parse_filter_sections(data):
        if candidate.name == "拡張編集" and candidate.data[:4] == b"80EE":
            section = candidate.data
            break
    if section is None:
        return {"fonts": [], "scripts": []}

    def u32(offset):
        return int.from_bytes(section[offset:offset + 4], "little")

    try:
        effect_type_num = u32(4)
        object_num = u32(8)
        scene_num = u32(0x68)
        layer_num = u32(0x6C)
        trackbar_script_num = u32(0x7C)
        cursor = 0x100 + layer_num * 76 + scene_num * 220
        trackbar_scripts = []
        for _ in range(trackbar_script_num):
            trackbar_scripts.append(
                _sjis_field(section[cursor:cursor + 128]))
            cursor += 128
        effect_types = []
        for _ in range(effect_type_num):
            chunk = section[cursor:cursor + 112]
            effect_types.append({
                "trackbar_num": int.from_bytes(chunk[4:8], "little"),
                "ext_size": int.from_bytes(chunk[12:16], "little"),
                "name": _sjis_field(chunk[16:112]),
            })
            cursor += 112

        font_tag = re.compile(r"<s\d*,([^,>]+)(,[BI]*)?>")
        script_effects = {"アニメーション効果", "カスタムオブジェクト",
                          "カメラ効果"}
        last_chain_group = 0xFFFFFFFF
        for _ in range(object_num):
            obj = section[cursor:]
            if len(obj) < 0x5C8:
                break
            chain_group = int.from_bytes(obj[0x50:0x54], "little")
            ext_total = int.from_bytes(obj[0xF4:0xF8], "little")
            chain = (chain_group != 0xFFFFFFFF
                     and chain_group == last_chain_group and ext_total == 0)
            last_chain_group = chain_group
            cursor += 0x5C8 + ext_total
            if chain:
                continue
            trackbar_count = 0
            for i in range(12):
                type_index = int.from_bytes(
                    obj[0x54 + i * 12:0x58 + i * 12], "little", signed=True)
                if type_index == -1 or not (0 <= type_index < len(effect_types)):
                    break
                etype = effect_types[type_index]
                ext_offset = int.from_bytes(
                    obj[0x54 + i * 12 + 8:0x54 + i * 12 + 12],
                    "little", signed=True)
                ext = obj[0x5C8 + ext_offset:
                          0x5C8 + ext_offset + etype["ext_size"]]
                # トラックバー変化方法スクリプト
                for j in range(etype["trackbar_num"]):
                    index = trackbar_count + j
                    transition = int.from_bytes(
                        obj[0x2F8 + index * 4:0x2FC + index * 4], "little")
                    if transition & 0xF == 0xF:
                        script_index = transition >> 16
                        if 0 <= script_index < len(trackbar_scripts):
                            name = trackbar_scripts[script_index]
                            if name and name not in ("補間移動", "回転"):
                                scripts.add(name)
                trackbar_count += etype["trackbar_num"]

                if etype["name"] == "テキスト" and len(ext) >= 0x30:
                    font = _sjis_field(ext[0x10:0x30])
                    if font:
                        fonts.add(font)
                    text = ext[0x30:0x30 + 2048].split(b"\x00\x00")[0] \
                        .decode("utf-16-le", errors="replace")
                    for match in font_tag.finditer(text):
                        fonts.add(match.group(1))
                elif etype["name"] in script_effects and len(ext) >= 4 + 256:
                    name = _sjis_field(ext[4:4 + 256])
                    if name:
                        scripts.add(name)
                elif etype["name"] == "シーンチェンジ" and len(ext) >= 0x104:
                    script_id = int.from_bytes(ext[0:2], "little",
                                               signed=True)
                    params = _sjis_field(ext[0x104:0x104 + 256])
                    if script_id == 2 and not params.startswith("*"):
                        name = _sjis_field(ext[4:4 + 256])
                        if name:
                            scripts.add(name)
    except (IndexError, ValueError):
        pass
    return {"fonts": sorted(fonts), "scripts": sorted(scripts)}


def resolve_missing_assets(assets, base_dir: str, max_files: int = 30000):
    """
    見つからない素材について、プロジェクトフォルダ以下と
    ダウンロード／ピクチャ／デスクトップから同名ファイルを探す。
    候補が1つだけなら、その場所にあるものとして扱う。
    （ファイル名のみで保存されている素材対策）
    """
    missing = [a for a in assets if not a.exists(base_dir)]
    if not missing:
        return assets
    home = os.path.expanduser("~")
    asset_folders = []
    for asset in assets:
        if ntpath.isabs(asset.path):
            folder = ntpath.dirname(asset.path)
            if folder and folder not in asset_folders:
                asset_folders.append(folder)
    roots = asset_folders + [os.path.join(home, "Downloads"),
             os.path.join(home, "Pictures"),
             os.path.join(home, "Desktop"),
             base_dir]
    index = {}
    seen_roots = set()
    for root in roots:
        count = 0
        root_abs = os.path.abspath(root)
        if root_abs.lower() in seen_roots or not os.path.isdir(root_abs):
            continue
        seen_roots.add(root_abs.lower())
        for dirpath, dirnames, filenames in os.walk(root_abs):
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            for name in filenames:
                count += 1
                if count > max_files:
                    break
                index.setdefault(name.lower(), []).append(
                    os.path.join(dirpath, name))
            if count > max_files:
                break
    for asset in missing:
        candidates = []
        seen = set()
        for candidate in index.get(asset.name.lower(), []):
            key = os.path.abspath(candidate).lower()
            if key not in seen:
                seen.add(key)
                candidates.append(candidate)
        asset.candidates = candidates
        if len(candidates) == 1:
            asset.path = candidates[0]
    return assets


def find_projects_referencing(search_root: str, target_folder: str,
                              progress=None):
    """
    search_root 以下（再帰）の .aup を走査し、target_folder 内のファイルを
    参照しているプロジェクトを列挙する。
    戻り値: ([(aupパス, [参照ファイルパス, ...]), ...], 走査したaup数)
    progress(done, total) があれば進捗を通知する。
    """
    def normalize(p):
        return ntpath.normpath(p.replace("/", "\\")).lower()

    target = normalize(os.path.abspath(target_folder)
                       if not ntpath.isabs(target_folder)
                       else target_folder)
    aup_files = []
    for dirpath, _dirnames, filenames in os.walk(search_root):
        for name in filenames:
            if name.lower().endswith((".aup", ".aup2")):
                aup_files.append(os.path.join(dirpath, name))
    results = []
    for i, aup_path in enumerate(sorted(aup_files)):
        if progress:
            progress(i, len(aup_files))
        try:
            with open(aup_path, "rb") as f:
                data = f.read()
        except OSError:
            continue
        base_dir = os.path.dirname(os.path.abspath(aup_path))
        hits = []
        for asset in scan_aup(data):
            resolved = asset.resolved(base_dir)
            normalized = normalize(resolved)
            if normalized == target or \
                    normalized.startswith(target + "\\"):
                hits.append(resolved)
        if hits:
            results.append((aup_path, sorted(set(hits))))
    if progress:
        progress(len(aup_files), len(aup_files))
    return results, len(aup_files)


# --------------------------------------------------------------------------
# サムネイル生成
# --------------------------------------------------------------------------

THUMB_W, THUMB_H = 168, 104
_thumb_cache_dir = os.path.join(tempfile.gettempdir(), "aviutl_hikkoshi_thumbs")


def _video_frame(path: str):
    """ffmpeg で動画の1フレームを抜き出して画像パスを返す。失敗したら None。"""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return None
    os.makedirs(_thumb_cache_dir, exist_ok=True)
    key = hashlib.md5(
        f"{path}|{os.path.getmtime(path)}".encode("utf-8", "replace")).hexdigest()
    out = os.path.join(_thumb_cache_dir, key + ".png")
    if os.path.exists(out):
        return out
    try:
        subprocess.run(
            [ffmpeg, "-y", "-v", "error", "-ss", "0.5", "-i", path,
             "-frames:v", "1", "-vf", f"scale={THUMB_W * 2}:-2", out],
            timeout=20, check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (subprocess.SubprocessError, OSError):
        return None
    return out if os.path.exists(out) else None


def make_thumbnail(asset: Asset, base_dir: str, size=(THUMB_W, THUMB_H)):
    """
    サムネイル画像（Pillow の Image か、画像ファイルパス）を返す。
    生成できない場合は None。ワーカースレッドから呼ばれる。
    """
    src = asset.resolved(base_dir)
    if not os.path.isfile(src):
        return None
    img_path = None
    if asset.kind == "image":
        img_path = src
    elif asset.kind == "video":
        img_path = _video_frame(src)
    if not img_path:
        return None
    try:
        from PIL import Image
        with Image.open(img_path) as im:
            im = im.convert("RGBA")
            im.thumbnail(size)
            return im.copy()
    except Exception:
        if os.path.splitext(img_path)[1].lower() in (".png", ".gif"):
            return img_path
        return None


def human_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024



# --------------------------------------------------------------------------
# 設定ファイル
# --------------------------------------------------------------------------

def resolve_config_path() -> str:
    """設定ファイルの場所を決める。

    セットアップで配置された koseki.exe は aviutl.exe と同じ
    フォルダにあり、設定ファイル koseki.json も同じフォルダに
    置かれる。ランチャーはそのパスを環境変数で渡す。
    """
    env_path = os.environ.get("AVIUTL_KOSEKI_CONFIG", "").strip()
    if env_path:
        return env_path
    if getattr(sys, "frozen", False):
        app_dir = os.path.dirname(os.path.abspath(sys.executable))
    else:
        app_dir = os.path.dirname(os.path.abspath(__file__))
    beside_app = os.path.join(app_dir, "koseki.json")
    legacy = os.path.join(os.path.expanduser("~"),
                          ".aviutl_hikkoshi.json")
    if os.path.isfile(beside_app):
        return beside_app
    exe_name = os.path.basename(sys.executable).lower()
    if getattr(sys, "frozen", False) or exe_name == "koseki.exe":
        return beside_app
    return legacy


def load_config_file(config_path: str) -> dict:
    try:
        with open(config_path, "rb") as f:
            raw = f.read()
        if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
            text = raw.decode("utf-16")
        elif b"\x00" in raw[:128]:
            text = raw.decode("utf-16le")
        else:
            text = raw.decode("utf-8-sig")
        config = json.loads(text)
        return config if isinstance(config, dict) else {}
    except (OSError, ValueError, UnicodeDecodeError):
        return {}


def save_config_file(config_path: str, **kwargs) -> dict:
    config = load_config_file(config_path)
    config.update(kwargs)
    tmp_path = config_path + ".tmp"
    try:
        parent = os.path.dirname(os.path.abspath(config_path))
        os.makedirs(parent, exist_ok=True)
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(config, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp_path, config_path)
    except OSError:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
    return config


def find_exedit_ini(config: dict, config_path: str) -> str:
    ini_path = config.get("exedit_ini_path", "")
    if ini_path:
        return ini_path
    aviutl_path = config.get("aviutl_path", "")
    aviutl_dir = (os.path.dirname(os.path.abspath(aviutl_path))
                  if aviutl_path else
                  os.path.dirname(os.path.abspath(config_path)))
    for candidate in (os.path.join(aviutl_dir, "exedit.ini"),
                      os.path.join(aviutl_dir, "plugins", "exedit.ini")):
        if os.path.isfile(candidate):
            return candidate
    return ""


def apply_saved_exedit(config: dict, config_path: str) -> str:
    ini_path = find_exedit_ini(config, config_path)
    if ini_path and os.path.isfile(ini_path):
        try:
            set_extensions(load_exedit_ini(ini_path))
            return ini_path
        except OSError:
            return ""
    return ""

# --------------------------------------------------------------------------
# GUI
# --------------------------------------------------------------------------

def run_gui(initial_aup: str = ""):
    import tkinter as tk
    from tkinter import filedialog, messagebox, simpledialog, ttk

    # デザイントークン（色は役割ごとに1つ、余白は 4/8/12/16 の倍数）
    LIGHT = {
        "C_BG": "#f7f8fa", "C_SURFACE": "#ffffff", "C_BORDER": "#d9dee6",
        "C_TEXT": "#1f2430", "C_MUTED": "#667085", "C_ACCENT": "#2563eb",
        "C_ACCENT_SOFT": "#e3ecfd", "C_THUMB_BG": "#eef1f6",
        "C_DANGER": "#c0392b", "C_HOVER_BORDER": "#9db8e8",
        "C_ACCENT_ACTIVE": "#1d4ed8",
    }
    DARK = {
        "C_BG": "#16181d", "C_SURFACE": "#1f222a", "C_BORDER": "#343a46",
        "C_TEXT": "#e6e9f0", "C_MUTED": "#9aa3b2", "C_ACCENT": "#3b82f6",
        "C_ACCENT_SOFT": "#1e3358", "C_THUMB_BG": "#262b35",
        "C_DANGER": "#f08080", "C_HOVER_BORDER": "#5b7fb8",
        "C_ACCENT_ACTIVE": "#2563eb",
    }
    C_BG = C_SURFACE = C_BORDER = C_TEXT = C_MUTED = C_ACCENT = ""
    C_ACCENT_SOFT = C_THUMB_BG = C_DANGER = C_HOVER_BORDER = ""
    FONT = ("Yu Gothic UI", 10)
    FONT_BOLD = ("Yu Gothic UI", 10, "bold")
    FONT_HEADING = ("Yu Gothic UI", 11, "bold")
    FONT_SMALL = ("Yu Gothic UI", 9)
    config_path = resolve_config_path()

    root = tk.Tk()
    root.title("Aviutl戸籍謄本")
    logo_candidates = [
        os.path.join(os.path.dirname(os.path.abspath(__file__)),
                     "koseki_logo.png"),
        os.path.join(os.path.dirname(os.path.abspath(__file__)),
                     "installer", "assets", "koseki_logo.png"),
    ]
    root._koseki_logo = None
    for logo_path in logo_candidates:
        if os.path.isfile(logo_path):
            try:
                root._koseki_logo = tk.PhotoImage(file=logo_path)
                root.iconphoto(True, root._koseki_logo)
            except tk.TclError:
                root._koseki_logo = None
            break
    root.geometry("1120x760")
    root.minsize(760, 520)
    style = ttk.Style(root)
    if "clam" in style.theme_names():
        style.theme_use("clam")

    def apply_theme(dark, refresh=False):
        nonlocal C_BG, C_SURFACE, C_BORDER, C_TEXT, C_MUTED, C_ACCENT
        nonlocal C_ACCENT_SOFT, C_THUMB_BG, C_DANGER, C_HOVER_BORDER
        tokens = DARK if dark else LIGHT
        C_BG = tokens["C_BG"]; C_SURFACE = tokens["C_SURFACE"]
        C_BORDER = tokens["C_BORDER"]; C_TEXT = tokens["C_TEXT"]
        C_MUTED = tokens["C_MUTED"]; C_ACCENT = tokens["C_ACCENT"]
        C_ACCENT_SOFT = tokens["C_ACCENT_SOFT"]
        C_THUMB_BG = tokens["C_THUMB_BG"]; C_DANGER = tokens["C_DANGER"]
        C_HOVER_BORDER = tokens["C_HOVER_BORDER"]
        root.configure(bg=C_BG)
        style.configure(".", font=FONT, background=C_BG, foreground=C_TEXT)
        style.configure("TFrame", background=C_BG)
        style.configure("TLabel", background=C_BG, foreground=C_TEXT)
        style.configure("Muted.TLabel", foreground=C_MUTED, font=FONT_SMALL)
        style.configure("TButton", padding=(10, 5), background=C_SURFACE,
                        foreground=C_TEXT, bordercolor=C_BORDER,
                        relief="solid")
        style.map("TButton",
                  background=[("active", C_THUMB_BG),
                              ("pressed", C_ACCENT_SOFT)],
                  bordercolor=[("focus", C_ACCENT)])
        style.configure("Tab.TButton", background=C_SURFACE,
                        foreground=C_MUTED, font=FONT, padding=(12, 6))
        style.map("Tab.TButton",
                  background=[("active", C_THUMB_BG)])
        style.configure("TabSelected.TButton", background=C_ACCENT_SOFT,
                        foreground=C_TEXT, font=FONT_BOLD, padding=(12, 6))
        style.map("TabSelected.TButton",
                  background=[("active", C_ACCENT_SOFT)])
        style.configure("Accent.TButton", padding=(12, 6),
                        background=C_ACCENT, foreground="#ffffff",
                        bordercolor=C_ACCENT, font=FONT_BOLD)
        style.map("Accent.TButton",
                  background=[("active", tokens["C_ACCENT_ACTIVE"]),
                              ("pressed", tokens["C_ACCENT_ACTIVE"])])
        style.configure("TEntry", padding=(6, 4), fieldbackground=C_SURFACE,
                        foreground=C_TEXT, insertcolor=C_TEXT,
                        bordercolor=C_BORDER)
        style.configure("TCheckbutton", background=C_BG, foreground=C_TEXT)
        style.map("TCheckbutton", background=[("active", C_BG)])
        style.configure("TNotebook", background=C_BG, bordercolor=C_BORDER)
        style.configure("TNotebook.Tab", padding=(14, 6), font=FONT,
                        background=C_THUMB_BG, foreground=C_MUTED)
        style.map("TNotebook.Tab",
                  background=[("selected", C_SURFACE)],
                  foreground=[("selected", C_TEXT)])
        style.configure("Treeview", font=FONT, rowheight=26,
                        background=C_SURFACE, fieldbackground=C_SURFACE,
                        foreground=C_TEXT, bordercolor=C_BORDER)
        style.configure("Treeview.Heading", font=FONT_BOLD,
                        background=C_THUMB_BG, foreground=C_TEXT,
                        padding=(8, 5))
        style.map("Treeview", background=[("selected", C_ACCENT_SOFT)],
                  foreground=[("selected", C_TEXT)])
        try:
            canvas.configure(bg=C_BG)
        except (NameError, tk.TclError):
            pass
        save_config(dark=bool(dark))
        if refresh:
            rebuild()

    def load_config():
        return load_config_file(config_path)

    def save_config(**kwargs):
        return save_config_file(config_path, **kwargs)

    config = load_config()
    dark_initial = bool(config.get("dark"))
    ini_path_initial = apply_saved_exedit(config, config_path)
    ini_ext_count = 0
    apply_theme(dark_initial)
    style.configure("Treeview", font=FONT, rowheight=26,
                    background=C_SURFACE, fieldbackground=C_SURFACE,
                    foreground=C_TEXT, bordercolor=C_BORDER)
    style.configure("Treeview.Heading", font=FONT_BOLD,
                    background=C_THUMB_BG, foreground=C_TEXT,
                    padding=(8, 5))
    style.map("Treeview", background=[("selected", C_ACCENT_SOFT)],
              foreground=[("selected", C_TEXT)])

    state = {
        "aup_path": "",
        "assets": [],
        "cards": [],        # [(asset, var, frame, thumb_label)]
        "photos": [],       # PhotoImage の参照保持
        "columns": 0,
    }
    thumb_queue = queue.Queue()
    thumb_jobs = queue.Queue()

    # ---- 上部バー ----
    top = ttk.Frame(root, padding=(16, 12, 16, 4))
    top.pack(fill="x")
    ttk.Button(top, text=".aup/.aup2 を開く", command=lambda: open_aup()).pack(side="left")
    aup_label = ttk.Label(top, text="プロジェクト未選択", style="Muted.TLabel")
    aup_label.pack(side="left", padx=12)
    ttk.Button(top, text="設定",
               command=lambda: open_settings()).pack(side="right")
    theme_var = tk.BooleanVar(value=dark_initial)

    bar3 = ttk.Frame(root, padding=(16, 6, 16, 10))
    bar3.pack(fill="x")
    ttk.Button(bar3, text="全選択", command=lambda: set_all(True)).pack(side="left")
    ttk.Button(bar3, text="全解除", command=lambda: set_all(False)).pack(side="left", padx=4)
    ttk.Button(bar3, text="ダウンロード等の素材を選択",
               command=lambda: select_risky()).pack(side="left", padx=4)
    status_label = ttk.Label(bar3, text="", style="Muted.TLabel")
    status_label.pack(side="right")
    edit_time_label = ttk.Label(bar3, text="", style="Muted.TLabel")
    edit_time_label.pack(side="right", padx=(0, 16))

    # ---- タブ ----
    # 依存（ファイル）／依存（その他）／引っ越し は左揃え、
    # 依存関係チェッカーだけ右揃え
    tab_bar = ttk.Frame(root, padding=(16, 4, 16, 6))
    tab_bar.pack(fill="x")
    tab_container = ttk.Frame(root)
    tab_container.pack(fill="both", expand=True)
    tab_container.rowconfigure(0, weight=1)
    tab_container.columnconfigure(0, weight=1)
    tab_files = ttk.Frame(tab_container)
    tab_deps = ttk.Frame(tab_container)
    tab_move = ttk.Frame(tab_container)
    tab_scan = ttk.Frame(tab_container)
    tab_frames = {"files": tab_files, "deps": tab_deps,
                  "move": tab_move, "scan": tab_scan}
    for frame in tab_frames.values():
        frame.grid(row=0, column=0, sticky="nsew")
    tab_buttons = {}

    def select_tab(name):
        tab_frames[name].tkraise()
        for key, button in tab_buttons.items():
            button.configure(
                style="TabSelected.TButton" if key == name else "Tab.TButton")

    for key, label in (("files", "依存（ファイル）"),
                       ("deps", "依存（その他）"),
                       ("move", "引っ越し")):
        button = ttk.Button(tab_bar, text=label, style="Tab.TButton",
                            command=lambda k=key: select_tab(k))
        button.pack(side="left", padx=(0, 4))
        tab_buttons[key] = button
    scan_button = ttk.Button(tab_bar, text="依存関係チェッカー",
                             style="Tab.TButton",
                             command=lambda: select_tab("scan"))
    scan_button.pack(side="right")
    tab_buttons["scan"] = scan_button
    select_tab("files")

    deps_frame = ttk.Frame(tab_deps, padding=(16, 12, 16, 16))
    deps_frame.pack(fill="both", expand=True)
    deps_frame.columnconfigure(0, weight=1)
    deps_frame.columnconfigure(1, weight=1)
    deps_frame.rowconfigure(1, weight=1)
    fonts_label = ttk.Label(deps_frame, text="フォント", font=FONT_BOLD)
    fonts_label.grid(row=0, column=0, sticky="w", pady=(0, 6))
    scripts_label = ttk.Label(deps_frame, text="スクリプト", font=FONT_BOLD)
    scripts_label.grid(row=0, column=1, sticky="w", padx=(16, 0), pady=(0, 6))
    fonts_list = tk.Listbox(deps_frame, font=FONT, relief="flat",
                            borderwidth=1, highlightthickness=0)
    fonts_list.grid(row=1, column=0, sticky="nsew")
    scripts_list = tk.Listbox(deps_frame, font=FONT, relief="flat",
                              borderwidth=1, highlightthickness=0)
    scripts_list.grid(row=1, column=1, sticky="nsew", padx=(16, 0))

    # 特定フォルダ検知タブの中身
    scan_bar = ttk.Frame(tab_scan, padding=(16, 12, 16, 2))
    scan_bar.pack(fill="x")
    ttk.Label(scan_bar, text="対象フォルダ", font=FONT_BOLD).pack(side="left")
    target_var = tk.StringVar(
        value=config.get("scan_target")
        or os.path.join(os.path.expanduser("~"), "Downloads"))
    target_var.trace_add(
        "write", lambda *a: save_config(scan_target=target_var.get()))
    ttk.Entry(scan_bar, textvariable=target_var).pack(
        side="left", fill="x", expand=True, padx=6)
    ttk.Button(scan_bar, text="選ぶ",
               command=lambda: pick_folder(target_var)).pack(side="left")
    scan_bar2 = ttk.Frame(tab_scan, padding=(16, 2, 16, 2))
    scan_bar2.pack(fill="x")
    ttk.Label(scan_bar2, text="プロジェクト検索フォルダ",
              font=FONT_BOLD).pack(side="left")
    search_var = tk.StringVar(
        value=config.get("edit_folder") or config.get("scan_search")
        or os.path.join(os.path.expanduser("~"), "Documents"))
    search_var.trace_add(
        "write", lambda *a: save_config(scan_search=search_var.get()))
    ttk.Entry(scan_bar2, textvariable=search_var).pack(
        side="left", fill="x", expand=True, padx=6)
    ttk.Button(scan_bar2, text="選ぶ",
               command=lambda: pick_folder(search_var)).pack(side="left")
    scan_btn = ttk.Button(scan_bar2, text="チェック開始", style="Accent.TButton",
                          command=lambda: start_scan())
    scan_btn.pack(side="left", padx=6)
    scan_bar3 = ttk.Frame(tab_scan, padding=(16, 2, 16, 6))
    scan_bar3.pack(fill="x")
    ttk.Label(scan_bar3, style="Muted.TLabel",
              text="検索フォルダ以下（サブフォルダ含む）の .aup を走査して、"
                   "対象フォルダ内のファイルを参照しているプロジェクトを出す。"
              ).pack(side="left")
    scan_status = ttk.Label(scan_bar3, text="", style="Muted.TLabel")
    scan_status.pack(side="right")
    scan_tree_frame = ttk.Frame(tab_scan, padding=(16, 4, 16, 16))
    scan_tree_frame.pack(fill="both", expand=True)
    scan_tree = ttk.Treeview(scan_tree_frame, columns=("count",),
                             show="tree headings")
    scan_tree.heading("#0", text="プロジェクト / 参照ファイル")
    scan_tree.heading("count", text="参照数")
    scan_tree.column("#0", width=760)
    scan_tree.column("count", width=90, anchor="center")
    scan_scroll = ttk.Scrollbar(scan_tree_frame, orient="vertical",
                                command=scan_tree.yview)
    scan_tree.configure(yscrollcommand=scan_scroll.set)
    scan_scroll.pack(side="right", fill="y")
    scan_tree.pack(side="left", fill="both", expand=True)
    scan_tree.bind("<Double-Button-1>", lambda e: open_scanned_project())
    scan_projects = {}   # ツリー項目ID -> aupパス
    scan_queue = queue.Queue()

    bar2 = ttk.Frame(tab_move, padding=(16, 12, 16, 2))
    bar2.pack(fill="x")
    ttk.Label(bar2, text="移動先", font=FONT_BOLD).pack(side="left")
    dest_var = tk.StringVar()
    ttk.Entry(bar2, textvariable=dest_var).pack(side="left", fill="x", expand=True, padx=6)
    ttk.Button(bar2, text="選ぶ", command=lambda: pick_dest()).pack(side="left")
    copy_var = tk.BooleanVar(value=False)
    ttk.Checkbutton(bar2, text="コピーにする（元を残す）", variable=copy_var) \
        .pack(side="left", padx=10)
    ttk.Button(bar2, text="選択した素材を移動",
               command=lambda: do_move()).pack(side="left")

    bar25 = ttk.Frame(tab_move, padding=(16, 2, 16, 2))
    bar25.pack(fill="x")
    ttk.Label(bar25, text="専用フォルダ", font=FONT_BOLD).pack(side="left")
    dedicated_var = tk.StringVar()
    ttk.Entry(bar25, textvariable=dedicated_var).pack(
        side="left", fill="x", expand=True, padx=6)
    ttk.Button(bar25, text="選ぶ", command=lambda: pick_dedicated()).pack(side="left")
    ttk.Button(bar25, text="全素材＋編集ファイルを専用フォルダへ移動",
               style="Accent.TButton",
               command=lambda: do_project_move()).pack(side="left", padx=6)

    ttk.Label(tab_move, padding=(16, 8, 16, 4), style="Muted.TLabel",
              text="専用フォルダへ移した後の構成。ユーザーフォルダより下の"
                   "構成のまま入る（例: ダウンロード/Aフォルダ/B）。").pack(anchor="w")
    tree_frame = ttk.Frame(tab_move, padding=(16, 4, 16, 16))
    tree_frame.pack(fill="both", expand=True)
    structure_tree = ttk.Treeview(tree_frame, columns=("src", "state"),
                                  show="tree headings")
    structure_tree.heading("#0", text="引っ越し後の場所")
    structure_tree.heading("src", text="元の場所")
    structure_tree.heading("state", text="状態")
    structure_tree.column("#0", width=420)
    structure_tree.column("src", width=460)
    structure_tree.column("state", width=140)
    tree_scroll = ttk.Scrollbar(tree_frame, orient="vertical",
                                command=structure_tree.yview)
    structure_tree.configure(yscrollcommand=tree_scroll.set)
    tree_scroll.pack(side="right", fill="y")
    structure_tree.pack(side="left", fill="both", expand=True)

    # ---- スクロール領域 ----
    container = ttk.Frame(tab_files)
    container.pack(fill="both", expand=True)
    canvas = tk.Canvas(container, highlightthickness=0, bg=C_BG)
    scrollbar = ttk.Scrollbar(container, orient="vertical", command=canvas.yview)
    canvas.configure(yscrollcommand=scrollbar.set)
    scrollbar.pack(side="right", fill="y")
    canvas.pack(side="left", fill="both", expand=True)
    inner = ttk.Frame(canvas)
    inner_id = canvas.create_window((0, 0), window=inner, anchor="nw")
    inner.bind("<Configure>",
               lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
    canvas.bind("<Configure>", lambda e: on_canvas_resize(e.width))
    root.bind_all("<MouseWheel>",
                  lambda e: canvas.yview_scroll(-int(e.delta / 120), "units"))

    def base_dir():
        return os.path.dirname(os.path.abspath(state["aup_path"])) \
            if state["aup_path"] else ""

    # ---- サムネイル用ワーカースレッド ----
    def thumb_worker():
        while True:
            asset, bdir = thumb_jobs.get()
            try:
                thumb_queue.put((asset, make_thumbnail(asset, bdir)))
            except Exception:
                thumb_queue.put((asset, None))

    threading.Thread(target=thumb_worker, daemon=True).start()

    def poll_thumbs():
        try:
            while True:
                asset, img = thumb_queue.get_nowait()
                apply_thumbnail(asset, img)
        except queue.Empty:
            pass
        root.after(120, poll_thumbs)

    def apply_thumbnail(asset, img):
        if img is None:
            return
        for a, _var, _frame, label in state["cards"]:
            if a is not asset:
                continue
            try:
                if isinstance(img, str):
                    photo = tk.PhotoImage(file=img)
                    while photo.width() > THUMB_W * 2 or photo.height() > THUMB_H * 2:
                        photo = photo.subsample(2, 2)
                else:
                    from PIL import ImageTk
                    photo = ImageTk.PhotoImage(img)
            except Exception:
                return
            state["photos"].append(photo)
            label.configure(image=photo, text="")
            return

    def update_structure():
        structure_tree.delete(*structure_tree.get_children())
        if not state["aup_path"]:
            structure_tree.insert("", "end", text="プロジェクト未選択")
            return
        dedicated = dedicated_var.get().strip() or "(専用フォルダ未指定)"
        root_node = structure_tree.insert(
            "", "end", text=dedicated, open=True, values=("", "専用フォルダ"))
        structure_tree.insert(
            root_node, "end", text=os.path.basename(state["aup_path"]),
            values=(state["aup_path"], "編集ファイル"))
        structure_tree.insert(
            root_node, "end", text=BAT_FILENAME,
            values=("", "フォルダ移動後に実行"))
        nodes = {(): root_node}
        layout = {id(e.asset): e
                  for e in project_layout(state["assets"], base_dir())}
        for asset in state["assets"]:
            parts = layout[id(asset)].relpath.split("\\")
            parent = root_node
            key = ()
            for part in parts[:-1]:
                key = key + (part,)
                if key not in nodes:
                    nodes[key] = structure_tree.insert(
                        parent, "end", text=part, open=True, values=("", ""))
                parent = nodes[key]
            if asset.exists(base_dir()):
                state_text = human_size(os.path.getsize(asset.resolved(base_dir())))
                if asset.risky:
                    state_text += " / 消えやすい場所"
            else:
                state_text = "見つからない"
            structure_tree.insert(parent, "end", text=parts[-1],
                                  values=(asset.path, state_text))

    dedicated_var.trace_add("write", lambda *_: update_structure())

    # ---- 一覧の構築 ----
    def rebuild():
        canvas.yview_moveto(0)
        for child in inner.winfo_children():
            child.destroy()
        state["cards"] = []
        state["photos"] = []
        state["columns"] = 0
        update_structure()
        assets = state["assets"]
        if not assets:
            ttk.Label(inner, text="素材が見つからなかった。", padding=24, style="Muted.TLabel").pack(anchor="w")
            update_status()
            return

        groups = {}
        for asset in assets:
            groups.setdefault(asset.folder, []).append(asset)

        for folder, items in groups.items():
            risky = any(a.risky for a in items)
            missing = sum(1 for a in items if not a.exists(base_dir()))
            header = ttk.Frame(inner, padding=(16, 20, 16, 4))
            header.pack(fill="x")
            title = folder + ("   ⚠ 消えやすい場所" if risky else "")
            ttk.Label(header, text=title, font=FONT_HEADING,
                      foreground=C_DANGER if risky else C_TEXT).pack(side="left")
            info = f"{len(items)}件"
            if missing:
                info += f"（うち {missing}件 見つからない）"
            ttk.Label(header, text=info, style="Muted.TLabel").pack(side="left", padx=8)
            ttk.Button(header, text="このフォルダを全選択",
                       command=lambda it=items: select_items(it)).pack(side="right")

            grid = ttk.Frame(inner, padding=(12, 2))
            grid.pack(fill="x")
            grid._items = items
            for asset in items:
                make_card(grid, asset)
        relayout(force=True)
        update_status()
        for asset in assets:
            thumb_jobs.put((asset, base_dir()))

    def make_card(parent, asset):
        var = tk.BooleanVar(value=False)
        card = tk.Frame(parent, bd=0, relief="flat", padx=8, pady=8,
                        bg=C_SURFACE, highlightbackground=C_BORDER,
                        highlightthickness=2)
        icon = {"image": "🖼", "video": "🎬", "audio": "🎵"}.get(asset.kind, "📄")
        thumb_box = tk.Frame(card, width=THUMB_W, height=THUMB_H,
                             bg=C_THUMB_BG)
        thumb_box.pack()
        thumb_box.pack_propagate(False)
        thumb = tk.Label(thumb_box, text=icon, font=("", 28), bg=C_THUMB_BG,
                         fg=C_MUTED)
        thumb.place(relx=0.5, rely=0.5, anchor="center")
        card._thumb = thumb_box
        name_label = tk.Label(card, text=asset.name, bg=C_SURFACE, fg=C_TEXT,
                              font=FONT_BOLD, wraplength=THUMB_W,
                              justify="left", anchor="w")
        name_label.pack(fill="x")
        if asset.exists(base_dir()):
            size = os.path.getsize(asset.resolved(base_dir()))
            sub = human_size(size)
            if len(asset.occurrences) > 1:
                sub += f" / {len(asset.occurrences)}箇所で使用"
            sub_color = C_MUTED
        elif len(asset.candidates) > 1:
            sub = f"見つからない（同名ファイルが{len(asset.candidates)}件）"
            sub_color = C_DANGER
        else:
            sub = "見つからない"
            sub_color = C_DANGER
        sub_label = tk.Label(card, text=sub, bg=C_SURFACE, font=FONT_SMALL,
                             foreground=sub_color, anchor="w")
        sub_label.pack(fill="x")
        check = tk.Checkbutton(card, text="選択", variable=var, bg=C_SURFACE,
                               fg=C_TEXT, font=FONT, activebackground=C_SURFACE,
                               command=update_status)
        check.pack(anchor="w")

        def on_click(event=None):
            if event is not None and event.state & 0x0001:
                # Shift+クリック: 複数選択の付け外し
                var.set(not var.get())
                refresh_card_style(card, var.get())
            else:
                # 通常クリック: このカードだけ選択
                for _asset, other_var, other_card, _thumb in state["cards"]:
                    other_var.set(other_card is card)
                    refresh_card_style(other_card, other_var.get())
            update_status()
            return "break"

        def on_hover(_event=None):
            if not var.get():
                card.configure(highlightbackground=C_HOVER_BORDER)

        def on_leave(_event=None):
            if not var.get():
                card.configure(highlightbackground=C_BORDER)

        card.bind("<Enter>", on_hover)
        card.bind("<Leave>", on_leave)
        check.bind("<Button-1>", on_click)
        for widget in (card, thumb_box, thumb, name_label, sub_label):
            widget.bind("<Button-1>", on_click)
            widget.bind("<Double-Button-1>",
                        lambda _e, a=asset: show_preview(a))
            widget.bind("<Button-3>",
                        lambda e, a=asset: show_context_menu(e, a))
            widget.bind("<Button-2>",
                        lambda e, a=asset: show_context_menu(e, a))
        state["cards"].append((asset, var, card, thumb))
        return card

    def show_preview(asset):
        previous = state.get("preview_win")
        if previous is not None:
            try:
                previous.destroy()
            except tk.TclError:
                pass
        win = tk.Toplevel(root)
        state["preview_win"] = win
        win.title(asset.name)
        win.configure(bg=C_BG)
        img = make_thumbnail(asset, base_dir(), size=(720, 480))
        if img is not None and not isinstance(img, str):
            from PIL import ImageTk
            photo = ImageTk.PhotoImage(img)
            state["photos"].append(photo)
            tk.Label(win, image=photo, bg=C_BG).pack(padx=10, pady=10)
        exists = asset.exists(base_dir())
        ttk.Label(win, text="参照パス", font=FONT_BOLD,
                  padding=(12, 8, 12, 0)).pack(anchor="w")
        ref_entry = ttk.Entry(win, width=84)
        ref_entry.insert(0, asset.ref_path or asset.path)
        ref_entry.configure(state="readonly")
        ref_entry.pack(fill="x", padx=12, pady=(2, 6))
        resolved = asset.resolved(base_dir())
        if resolved != (asset.ref_path or asset.path):
            ttk.Label(win, text="探した場所", font=FONT_BOLD,
                      padding=(12, 2, 12, 0)).pack(anchor="w")
            res_entry = ttk.Entry(win, width=84)
            res_entry.insert(0, resolved)
            res_entry.configure(state="readonly")
            res_entry.pack(fill="x", padx=12, pady=(2, 6))
        if exists:
            state_text = human_size(os.path.getsize(resolved))
        elif len(asset.candidates) > 1:
            state_text = "見つからない（同名ファイルの候補:\n" + \
                "\n".join(asset.candidates) + "）"
        else:
            state_text = "見つからない"
        ttk.Label(win, text=state_text, padding=(12, 2, 12, 8),
                  foreground=C_TEXT if exists else C_DANGER).pack(anchor="w")
        if exists:
            def open_file():
                path = asset.resolved(base_dir())
                if hasattr(os, "startfile"):
                    os.startfile(path)
                else:
                    subprocess.Popen(["xdg-open", path])
            ttk.Button(win, text="ファイルを開く",
                       command=open_file).pack(pady=(0, 10))

    def refresh_card_style(card, selected):
        bg = C_ACCENT_SOFT if selected else C_SURFACE
        card.configure(bg=bg, relief="flat", bd=0,
                       highlightbackground=C_ACCENT if selected else C_BORDER,
                       highlightthickness=2)
        for child in card.winfo_children():
            if child is getattr(card, "_thumb", None):
                continue  # サムネイル地はそのまま
            try:
                child.configure(bg=bg)
                if isinstance(child, tk.Checkbutton):
                    child.configure(activebackground=bg)
            except tk.TclError:
                pass

    def relayout(force=False):
        width = canvas.winfo_width()
        if width <= 1:
            width = 1080
        columns = max(1, (width - 24) // (THUMB_W + 34))
        if columns == state["columns"] and not force:
            return
        state["columns"] = columns
        for child in inner.winfo_children():
            if getattr(child, "_items", None) is None:
                continue
            for i, card in enumerate(child.winfo_children()):
                card.grid(row=i // columns, column=i % columns,
                          padx=6, pady=6, sticky="n")

    def on_canvas_resize(width):
        canvas.itemconfigure(inner_id, width=width)
        relayout()

    # ---- 選択まわり ----
    def update_status():
        selected = [a for a, var, _c, _t in state["cards"] if var.get()]
        missing = sum(1 for a in state["assets"] if not a.exists(base_dir()))
        text = f"素材 {len(state['assets'])}件 / 選択中 {len(selected)}件"
        if missing:
            text += f" / 見つからない {missing}件"
        status_label.configure(text=text)

    def set_all(value):
        for _a, var, card, _t in state["cards"]:
            var.set(value)
            refresh_card_style(card, value)
        update_status()

    def select_items(items):
        targets = {id(a) for a in items}
        for asset, var, card, _t in state["cards"]:
            if id(asset) in targets and asset.exists(base_dir()):
                var.set(True)
                refresh_card_style(card, True)
        update_status()

    def select_risky():
        for asset, var, card, _t in state["cards"]:
            if asset.risky and asset.exists(base_dir()):
                var.set(True)
                refresh_card_style(card, True)
        update_status()

    # ---- 操作 ----
    busy = {"canvas": None, "angle": 0, "text": ""}

    def show_busy(text):
        if busy["canvas"] is None:
            canvas_busy = tk.Canvas(root, highlightthickness=0, bd=0)
            busy["canvas"] = canvas_busy
        canvas_busy = busy["canvas"]
        busy["text"] = text
        canvas_busy.place(x=0, y=0, relwidth=1, relheight=1)
        tk.Misc.lift(canvas_busy)
        _draw_busy()

    def _draw_busy():
        canvas_busy = busy["canvas"]
        if canvas_busy is None or not canvas_busy.winfo_ismapped():
            return
        width = root.winfo_width()
        height = root.winfo_height()
        canvas_busy.delete("all")
        canvas_busy.create_rectangle(
            0, 0, width, height, fill="#000000", stipple="gray50",
            outline="")
        cx, cy, r = width // 2, height // 2 - 16, 22
        busy["angle"] = (busy["angle"] + 30) % 360
        canvas_busy.create_arc(
            cx - r, cy - r, cx + r, cy + r, start=busy["angle"],
            extent=270, style="arc", width=5, outline="#ffffff")
        canvas_busy.create_text(
            cx, cy + r + 24, text=busy["text"], fill="#ffffff", font=FONT)
        root.after(80, _draw_busy)

    def hide_busy():
        if busy["canvas"] is not None:
            busy["canvas"].place_forget()

    def run_async(label, work, done):
        """重い処理を別スレッドで実行し、間は暗くしてぐるぐる出す。"""
        show_busy(label)
        result_queue = queue.Queue()

        def worker():
            try:
                result_queue.put(("ok", work()))
            except BaseException as exc:
                result_queue.put(("error", exc))

        def poll():
            try:
                kind, payload = result_queue.get_nowait()
            except queue.Empty:
                root.after(80, poll)
                return
            hide_busy()
            if kind == "error":
                messagebox.showerror("失敗", str(payload))
                return
            done(payload)

        threading.Thread(target=worker, daemon=True).start()
        root.after(80, poll)

    def open_aup(path=""):
        if not path:
            path = filedialog.askopenfilename(
                title=".aup / .aup2 ファイルを選ぶ",
                initialdir=(os.path.dirname(state["aup_path"])
                            if state["aup_path"]
                            else load_config().get("edit_folder") or None),
                filetypes=[("AviUtl プロジェクト", "*.aup *.aup2"), ("すべて", "*.*")])
        if not path:
            return
        def work():
            with open(path, "rb") as f:
                data = f.read()
            assets = resolve_missing_assets(
                scan_aup(data), os.path.dirname(os.path.abspath(path)))
            return data, assets, parse_exedit_dependencies(data)

        def done(result):
            data, assets, deps = result
            state["aup_path"] = path
            state["assets"] = assets
            edit_time_label.configure(
                text=format_edit_time(parse_koseki_metadata(data)))
            apply_opened(path, deps)

        run_async("読み込み中…", work, done)
        return

    def apply_opened(path, deps):
        fonts_list.delete(0, "end")
        scripts_list.delete(0, "end")
        for font in deps["fonts"]:
            fonts_list.insert("end", font)
        for script in deps["scripts"]:
            scripts_list.insert("end", script)
        fonts_label.configure(text=f"フォント（{len(deps['fonts'])}件）")
        scripts_label.configure(
            text=f"スクリプト（{len(deps['scripts'])}件）")
        for listbox in (fonts_list, scripts_list):
            listbox.configure(bg=C_SURFACE, fg=C_TEXT,
                              selectbackground=C_ACCENT_SOFT,
                              selectforeground=C_TEXT)
        aup_label.configure(text=path)
        if not dest_var.get():
            dest_var.set(os.path.join(os.path.dirname(os.path.abspath(path)), "素材"))
        if not dedicated_var.get():
            stem = os.path.splitext(os.path.basename(path))[0]
            dedicated_var.set(os.path.join(
                os.path.dirname(os.path.abspath(path)), stem))
        rebuild()

    def pick_dest():
        folder = filedialog.askdirectory(title="移動先フォルダを選ぶ")
        if folder:
            dest_var.set(folder)

    def do_move():
        if not state["aup_path"]:
            messagebox.showwarning("未選択", "先に .aup を開いてほしい。")
            return
        selected = [a for a, var, _c, _t in state["cards"] if var.get()]
        if not selected:
            messagebox.showwarning("未選択", "移動する素材が選ばれていない。")
            return
        dest = dest_var.get().strip()
        if not dest:
            messagebox.showwarning("未入力", "移動先フォルダを指定してほしい。")
            return
        verb = "コピー" if copy_var.get() else "移動"
        if not messagebox.askyesno(
                "確認",
                f"{len(selected)}件を次のフォルダへ{verb}し、\n"
                f".aup の参照パスを書き換える。\n\n{dest}\n\n"
                f"（.aup のバックアップも作る）"):
            return
        plans = plan_moves(selected, base_dir(), dest)
        execute_and_report(plans, verb, dest)

    def execute_and_report(plans, verb, dest=""):
        aup_path = state["aup_path"]
        copy_only = copy_var.get()
        search_roots = [load_config().get("edit_folder") or base_dir()]
        run_async(
            "移動中…",
            lambda: execute_moves(aup_path, plans, copy_only=copy_only,
                                  search_roots=search_roots),
            lambda result: report_moves(result, verb, dest))
        return

    def report_moves(result, verb, dest=""):
        moved, errors, other_rewritten = result
        lines = []
        if moved:
            lines.append(f"{len(moved)}件を{verb}して参照パスを書き換えた。")
            if other_rewritten:
                lines.append(
                    f"同じファイルを参照していた他の編集ファイル"
                    f" {other_rewritten}件の参照パスも書き換えた。")
            for p in moved:
                if dest and p.dst != os.path.join(dest, p.asset.name):
                    lines.append(
                        f"同名のため改名: {p.asset.name} → {os.path.basename(p.dst)}")
        if errors:
            lines.append("")
            lines.append("できなかったもの:")
            lines.extend(f"・{e}" for e in errors)
        messagebox.showinfo("結果", "\n".join(lines) or "何も起きなかった。")
        open_aup(state["aup_path"])

    def show_context_menu(event, asset):
        selected = [a for a, var, _c, _t in state["cards"] if var.get()]
        if asset not in selected:
            for a, var, card, _t in state["cards"]:
                var.set(a is asset)
                refresh_card_style(card, a is asset)
            selected = [asset]
            update_status()
        menu = tk.Menu(root, tearoff=0, bg=C_SURFACE, fg=C_TEXT,
                       activebackground=C_ACCENT_SOFT,
                       activeforeground=C_TEXT,
                       disabledforeground=C_MUTED, font=FONT)
        can_rename = len(selected) == 1 and selected[0].exists(base_dir())
        if can_rename:
            menu.add_command(
                label="名前を変える",
                command=lambda: do_rename(selected[0]))
        can_move = any(a.exists(base_dir()) for a in selected)
        menu.add_command(
            label="移動する",
            state="normal" if can_move else "disabled",
            command=lambda: do_context_move(selected))
        menu.tk_popup(event.x_root, event.y_root)

    def do_rename(asset):
        new_name = simpledialog.askstring(
            "名前を変える", "新しいファイル名",
            initialvalue=asset.name, parent=root)
        if new_name is None:
            return
        new_name = new_name.strip()
        if not new_name or new_name in (".", "..") or \
                any(c in new_name for c in '\\/:*?"<>|'):
            messagebox.showwarning("使えない名前",
                                   "ファイル名に使えない文字が含まれている。")
            return
        if new_name == asset.name:
            return
        src = asset.resolved(base_dir())
        dst = os.path.join(os.path.dirname(src), new_name)
        if os.path.exists(dst):
            messagebox.showwarning("同名ファイル",
                                   f"同じ名前のファイルが既にある。\n{dst}")
            return
        execute_and_report([MovePlan(asset=asset, src=src, dst=dst)], "改名")

    def do_context_move(selected):
        dest = filedialog.askdirectory(
            title="移動先フォルダを選ぶ",
            initialdir=dest_var.get().strip() or base_dir())
        if not dest:
            return
        verb = "コピー" if copy_var.get() else "移動"
        plans = plan_moves(selected, base_dir(), dest)
        execute_and_report(plans, verb, dest)

    def open_settings():
        config_now = load_config()
        win = tk.Toplevel(root)
        win.title("設定")
        win.configure(bg=C_BG)
        win.transient(root)
        win.grab_set()
        frame = ttk.Frame(win, padding=(16, 14, 16, 14))
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(1, weight=1)

        ttk.Label(frame, text="標準の編集フォルダ",
                  font=FONT_BOLD).grid(row=0, column=0, sticky="w",
                                       pady=(0, 8))
        edit_folder_var = tk.StringVar(
            value=config_now.get("edit_folder", ""))
        ttk.Entry(frame, textvariable=edit_folder_var, width=52).grid(
            row=0, column=1, sticky="ew", padx=8, pady=(0, 8))
        ttk.Button(frame, text="選ぶ",
                   command=lambda: pick_folder(edit_folder_var)).grid(
            row=0, column=2, pady=(0, 8))

        ttk.Label(frame, text="exedit.ini",
                  font=FONT_BOLD).grid(row=1, column=0, sticky="w",
                                       pady=(0, 8))
        ini_var = tk.StringVar(
            value=config_now.get("exedit_ini_path", ""))
        ttk.Entry(frame, textvariable=ini_var, width=52).grid(
            row=1, column=1, sticky="ew", padx=8, pady=(0, 8))

        def pick_ini():
            path = filedialog.askopenfilename(
                title="exedit.ini を選ぶ", parent=win,
                filetypes=[("exedit.ini", "*.ini"), ("すべて", "*.*")])
            if path:
                ini_var.set(path)

        ttk.Button(frame, text="選ぶ", command=pick_ini).grid(
            row=1, column=2, pady=(0, 8))

        ttk.Label(frame, text="テーマ",
                  font=FONT_BOLD).grid(row=2, column=0, sticky="w",
                                       pady=(0, 8))
        theme_choice = tk.BooleanVar(value=theme_var.get())
        theme_frame = ttk.Frame(frame)
        theme_frame.grid(row=2, column=1, sticky="w", padx=8, pady=(0, 8))
        ttk.Radiobutton(theme_frame, text="ライト", value=False,
                        variable=theme_choice).pack(side="left")
        ttk.Radiobutton(theme_frame, text="ダーク", value=True,
                        variable=theme_choice).pack(side="left", padx=(12, 0))

        def save_settings():
            edit_folder = edit_folder_var.get().strip()
            save_config(edit_folder=edit_folder)
            if edit_folder:
                search_var.set(edit_folder)
            ini_path = ini_var.get().strip()
            if ini_path and ini_path != config_now.get("exedit_ini_path"):
                try:
                    ext_map = load_exedit_ini(ini_path)
                except OSError as exc:
                    messagebox.showerror("読めない", str(exc), parent=win)
                    return
                if not ext_map:
                    messagebox.showwarning(
                        "拡張子が見つからない",
                        "[extension] セクションが見つからなかった。",
                        parent=win)
                    return
                set_extensions(ext_map)
                save_config(exedit_ini_path=ini_path)
                if state["aup_path"]:
                    open_aup(state["aup_path"])
            theme_var.set(theme_choice.get())
            apply_theme(theme_choice.get(), refresh=True)
            win.destroy()

        button_frame = ttk.Frame(frame)
        button_frame.grid(row=3, column=0, columnspan=3, sticky="e",
                          pady=(8, 0))
        ttk.Button(button_frame, text="キャンセル",
                   command=win.destroy).pack(side="left", padx=(0, 6))
        ttk.Button(button_frame, text="保存", style="Accent.TButton",
                   command=save_settings).pack(side="left")

    def load_ini_dialog():
        path = filedialog.askopenfilename(
            title="exedit.ini を選ぶ",
            filetypes=[("exedit.ini", "*.ini"), ("すべて", "*.*")])
        if not path:
            return
        try:
            ext_map = load_exedit_ini(path)
        except OSError as exc:
            messagebox.showerror("読めない", str(exc))
            return
        if not ext_map:
            messagebox.showwarning(
                "拡張子が見つからない",
                "[extension] セクションが見つからなかった。")
            return
        set_extensions(ext_map)
        save_config(exedit_ini_path=path)
        messagebox.showinfo(
            "読み込んだ",
            f"{len(ext_map)}種類の拡張子を検出対象に加えた。\n"
            f"次回起動時もこの exedit.ini を参照する。\n{path}")
        if state["aup_path"]:
            open_aup(state["aup_path"])  # 新しい拡張子で検知し直す

    def pick_folder(var):
        folder = filedialog.askdirectory(title="フォルダを選ぶ",
                                         initialdir=var.get() or None)
        if folder:
            var.set(folder)

    def start_scan():
        target = target_var.get().strip()
        search_root = search_var.get().strip()
        if not target or not search_root:
            messagebox.showwarning("未入力",
                                   "対象フォルダと検索フォルダを指定してほしい。")
            return
        if not os.path.isdir(search_root):
            messagebox.showwarning("見つからない",
                                   f"検索フォルダが存在しない。\n{search_root}")
            return
        scan_btn.configure(state="disabled")
        scan_status.configure(text="走査中…")
        scan_tree.delete(*scan_tree.get_children())
        scan_projects.clear()

        def worker():
            try:
                results, total = find_projects_referencing(
                    search_root, target,
                    progress=lambda done, n: scan_queue.put(
                        ("progress", done, n)))
                scan_queue.put(("done", results, total))
            except Exception as exc:
                scan_queue.put(("error", str(exc), 0))

        threading.Thread(target=worker, daemon=True).start()
        root.after(120, poll_scan)

    def poll_scan():
        try:
            while True:
                kind, payload, total = scan_queue.get_nowait()
                if kind == "progress":
                    scan_status.configure(
                        text=f"走査中… {payload}/{total}")
                elif kind == "done":
                    scan_btn.configure(state="normal")
                    results = payload
                    for aup_path, hits in results:
                        node = scan_tree.insert(
                            "", "end", text=aup_path, open=False,
                            values=(len(hits),))
                        scan_projects[node] = aup_path
                        for hit in hits:
                            scan_tree.insert(node, "end", text=hit,
                                             values=("",))
                    scan_status.configure(
                        text=f"{total}件走査 / 該当プロジェクト {len(results)}件")
                    if not results:
                        scan_tree.insert(
                            "", "end",
                            text="対象フォルダを参照しているプロジェクトはなかった。")
                    return
                elif kind == "error":
                    scan_btn.configure(state="normal")
                    scan_status.configure(text="エラー")
                    messagebox.showerror("走査に失敗", payload)
                    return
        except queue.Empty:
            pass
        root.after(120, poll_scan)

    def open_scanned_project():
        selection = scan_tree.selection()
        if not selection:
            return
        aup_path = scan_projects.get(selection[0])
        if aup_path:
            open_aup(aup_path)
            select_tab("files")

    def pick_dedicated():
        folder = filedialog.askdirectory(title="プロジェクト専用フォルダを選ぶ")
        if folder:
            dedicated_var.set(folder)

    def do_project_move():
        if not state["aup_path"]:
            messagebox.showwarning("未選択", "先に .aup を開いてほしい。")
            return
        dedicated = dedicated_var.get().strip()
        if not dedicated:
            messagebox.showwarning("未入力", "専用フォルダを指定してほしい。")
            return
        missing = [a for a in state["assets"] if not a.exists(base_dir())]
        entries = project_layout(state["assets"], base_dir())
        top_labels = list(dict.fromkeys(e.top_label for e in entries))
        verb = "コピー" if copy_var.get() else "移動"
        text = (f"全素材 {len(state['assets'])}件を元のフォルダ構成のまま\n"
                f"次の専用フォルダへ{verb}し、編集ファイル（.aup）も移して\n"
                f"参照パスを書き換える。\n\n{dedicated}\n\n"
                f"専用フォルダを後で別の場所へ移したときは、中の\n"
                f"「{BAT_FILENAME}」を実行すると参照パスが直る。\n\n"
                f"トップフォルダ: {'、'.join(top_labels) or 'なし'}")
        if missing:
            text += (f"\n\n※見つからない素材 {len(missing)}件は、参照だけを"
                     f"移し先の場所へ書き換える。")
        if not messagebox.askyesno("確認", text):
            return
        aup_path = state["aup_path"]
        assets = state["assets"]
        copy_only = copy_var.get()
        search_roots = [load_config().get("edit_folder") or base_dir()]
        run_async(
            "移動中…",
            lambda: execute_project_move(
                aup_path, assets, dedicated, copy_only=copy_only,
                copy_all_contents=False, search_roots=search_roots),
            lambda result: report_project_move(result, dedicated, verb))
        return

    def report_project_move(result, dedicated, verb):
        lines = []
        if result.moved or (not result.errors and result.new_aup_path):
            lines.append(f"素材 {len(result.moved)}件を{verb}した。")
            lines.append(f"編集ファイル: {result.new_aup_path}")
            lines.append(f"{BAT_FILENAME} を配置した。")
            if result.other_rewritten:
                lines.append(
                    f"同じファイルを参照していた他の編集ファイル"
                    f" {result.other_rewritten}件の参照パスも書き換えた。")
            if result.missing:
                lines.append(f"見つからない素材 {len(result.missing)}件は参照のみ書き換え。")
        if result.errors:
            lines.append("")
            lines.append("できなかったもの:")
            lines.extend(f"・{e}" for e in result.errors)
        messagebox.showinfo("結果", "\n".join(lines) or "何も起きなかった。")
        if not result.errors and os.path.isfile(result.new_aup_path):
            dedicated_var.set(dedicated)
            dest_var.set(dedicated)
            open_aup(result.new_aup_path)

    poll_thumbs()
    if initial_aup:
        root.after(100, lambda: open_aup(initial_aup))
    root.mainloop()


def main(argv):
    initial_aup = argv[1] if len(argv) > 1 else ""
    try:
        from koseki_web import run_web_gui
        return run_web_gui(initial_aup)
    except Exception:
        # HTML描画を起動できない環境では従来画面へ退避する。
        run_gui(initial_aup)
        return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
