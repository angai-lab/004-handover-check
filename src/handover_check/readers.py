"""CSV / XLSX を「見出し行 + データ行」の形で読む。原本は読み取り専用で開く。

先に公開した別のツールの readers.py を写したもの(上限の持ち方だけを ReadLimits に変えた)。
"""

from __future__ import annotations

import csv
import io
import zipfile
from pathlib import Path

from .config import ReadLimits


class FileRejected(Exception):
    """そのファイルだけ取り込めない。他のファイルの処理は続ける。"""


def read_table(path: Path, data: bytes, cfg: ReadLimits) -> tuple[list, list[tuple[int, list]]]:
    """(見出し, [(行番号, 値のリスト), ...]) を返す。行番号は見出しを1行目とした番号。"""
    suffix = path.suffix.lower()
    if suffix == ".csv":
        rows = _read_csv(data, cfg)
    elif suffix == ".xlsx":
        rows = _read_xlsx(data, cfg)
    else:  # 呼び出し側で絞っているので通常は来ない
        raise FileRejected("対応していない形式です(.csv と .xlsx のみ)。")
    numbered = [(i, list(r)) for i, r in enumerate(rows, start=1)]
    while numbered and all(_empty(v) for v in numbered[0][1]):
        numbered.pop(0)
    if not numbered:
        raise FileRejected("中身が空です。見出し行もありません。")
    header = numbered[0][1]
    body = [(n, r) for n, r in numbered[1:] if not all(_empty(v) for v in r)]
    return header, body


def _empty(value) -> bool:
    return value is None or (isinstance(value, str) and value.strip() == "")


def _read_csv(data: bytes, cfg: ReadLimits) -> list[list]:
    if b"\x00" in data:
        raise FileRejected("CSVとして読めません(Excelブックの拡張子を .csv に変えたものではありませんか)。")
    text = None
    for enc in cfg.encodings:
        try:
            text = data.decode(enc)
            break
        except (UnicodeDecodeError, LookupError):
            continue
    if text is None:
        raise FileRejected(
            "文字コードを判別できません(" + " / ".join(cfg.encodings) + " で読めませんでした)。"
            "UTF-8 か Shift_JIS で保存し直してください。"
        )
    rows: list[list] = []
    cells = 0
    try:
        for row in csv.reader(io.StringIO(text, newline="")):
            rows.append(row)
            if len(rows) > cfg.max_rows + 1:
                raise FileRejected(f"行数が上限({cfg.max_rows}行)を超えています。")
            cells += len(row)
            if cells > cfg.max_cells:
                raise FileRejected(_too_many_cells(cfg))
    except csv.Error as e:
        raise FileRejected(f"CSVの形式が壊れています: {e}") from None
    return rows


def _too_many_cells(cfg: ReadLimits) -> str:
    return f"セルの数が上限({cfg.max_cells}個)を超えています。使っていない列と行を消すか、シートを分けてください。"


def _read_xlsx(data: bytes, cfg: ReadLimits) -> list[list]:
    # 遅延 import: CSV だけを扱うテストや利用で openpyxl の読み込みを待たせない
    from openpyxl import load_workbook

    if not data.startswith(b"PK"):
        raise FileRejected("Excelブック(.xlsx)として読めません。拡張子と中身が合っていません。")
    try:
        # xlsx は zip。小さなファイルが展開後に巨大になる細工(zip爆弾)を、開く前に弾く
        expanded = sum(i.file_size for i in zipfile.ZipFile(io.BytesIO(data)).infolist())
    except zipfile.BadZipFile:
        raise FileRejected("Excelブックを開けません(壊れているか、パスワード付きの可能性)。") from None
    if expanded > cfg.max_file_bytes * 10:
        raise FileRejected("展開後のサイズが大きすぎます。シートを分けるか、CSVで保存してください。")
    try:
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except (zipfile.BadZipFile, KeyError, ValueError, OSError) as e:
        raise FileRejected(f"Excelブックを開けません(壊れているか、パスワード付きの可能性): {type(e).__name__}") from None
    try:
        if cfg.sheet:
            if cfg.sheet not in wb.sheetnames:
                raise FileRejected(f"シート「{cfg.sheet}」がありません。")
            ws = wb[cfg.sheet]
        else:
            ws = wb.worksheets[0] if wb.worksheets else None
            if ws is None:
                raise FileRejected("ワークシートがありません。")
        rows: list[list] = []
        cells = 0
        # max_col を渡さないと、openpyxl は表の範囲(右の端に1文字あれば XFD 列まで)の幅で、全部の行を空のセルで埋める
        for row in ws.iter_rows(max_col=cfg.max_cols, values_only=True):
            # 行の右の端の空のセルは持たない(空の行は空のリストになる)。行の番号は並びの順で決まるので、行そのものは残す
            width = len(row)
            while width and row[width - 1] is None:
                width -= 1
            rows.append(list(row[:width]))
            if len(rows) > cfg.max_rows + 1:
                raise FileRejected(f"行数が上限({cfg.max_rows}行)を超えています。")
            cells += width
            if cells > cfg.max_cells:
                raise FileRejected(_too_many_cells(cfg))
        return rows
    finally:
        wb.close()
