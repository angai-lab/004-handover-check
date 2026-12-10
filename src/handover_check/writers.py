"""安全な書き出し。一時ファイルに書いてから名前を変える(§11)。数式の注入の対策は、先に公開した別のツールの writers.py と同じ。

report・send・measure・cli が、出力はすべてここを通して書く。入力のファイルには使わない。
"""

from __future__ import annotations

import csv
import io
import json
import os
from pathlib import Path
from typing import Iterable

_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")
# ツールが作るファイルとフォルダの権限。持ち主だけが読める。状態には全部の投稿の本文と投稿者が、出力には日報の行が入る。
# 何人かで使う機械で、umask まかせ(0644・0755)だと、ほかの利用者から読める。Windows では効かない
PRIVATE_FILE, PRIVATE_DIR = 0o600, 0o700


def make_private_dirs(folder: Path) -> None:
    """無いフォルダを、持ち主だけが入れる権限で作る。もとからあるフォルダの権限は変えない(人が決めたものなので)。"""
    missing: list[Path] = []
    here = Path(folder)
    while not here.exists() and here != here.parent:
        missing.append(here)
        here = here.parent
    for path in reversed(missing):
        try:
            os.mkdir(path, PRIVATE_DIR)
        except FileExistsError:
            if not path.is_dir():  # 同じ名前のファイルがある。呼ぶ側が、場所と直し方つきの文にする
                raise


def safe_text(value) -> str:
    """表計算ソフトが数式として実行しないよう、危ない先頭文字の前に ' を置く。None は空にする。"""
    if value is None:
        return ""
    text = str(value)
    if text.startswith(_FORMULA_START):
        return "'" + text
    return text


def write_bytes_atomic(path: Path, data: bytes) -> None:
    """同じフォルダの一時ファイルに書いてから置き換える。途中で落ちても、読みかけのファイルを残さない。"""
    path = Path(path)
    make_private_dirs(path.parent)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    try:
        # 作るときから持ち主だけの権限にする(書いた後で変えると、そのあいだは読める)。置き換えた後のファイルも、この権限になる
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), PRIVATE_FILE)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def write_text_atomic(path: Path, text: str) -> None:
    """UTF-8(BOM なし)、改行は LF のまま書く。"""
    write_bytes_atomic(path, text.encode("utf-8"))


def write_csv_atomic(path: Path, header: list[str], rows: Iterable[Iterable]) -> None:
    """UTF-8(BOM つき)の CSV。値はすべて safe_text を通す(§11)。"""
    buf = io.StringIO(newline="")
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(header)
    for row in rows:
        w.writerow([safe_text(v) for v in row])
    # utf-8-sig: BOM が無いと Excel が Shift_JIS と誤認して文字化けする
    write_bytes_atomic(path, buf.getvalue().encode("utf-8-sig"))


def write_json_atomic(path: Path, obj) -> None:
    """キーの順を固定した JSON。2回実行してもバイト単位で同じになるように(受入条件の再現性)。"""
    text = json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    write_text_atomic(path, text)
