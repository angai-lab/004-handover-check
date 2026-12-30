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
    """(見出し, [(行番号, 値のリスト), ...]) を返す。行番号は見出しを1行目とした番号。

    CSV の行が見出しより長いときは長いまま返す。値の中のカンマで列がずれた印になるため(too_many_columns)。
    """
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
    if suffix == ".xlsx":
        # Excel のセルは列の位置を持つので、値の中のカンマで列はずれない。見出しより右の欄外のメモで正しい行を止めない
        body = [(n, r[: len(header)]) for n, r in body]
    return header, body


def too_many_columns(width: int, actual: int) -> str:
    """見出しより列の多い行の、理由と直し方。どの値がどの見出しのものか決められないので、はみ出した分が空でも止める。"""
    return (
        f"列の数が見出しより多く、見出しの無い値があります(見出し {width}列、この行 {actual}列)。"
        "値の中にカンマがあって、引用符で囲まれていない可能性があります。値を引用符で囲むか、値の中のカンマ(行の終わりの余分なカンマも)を外してください。"
    )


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
    width, line = 0, 1
    try:
        # strict にしないと、閉じていない引用符の後ろが、ファイルの終わりまで1つの値になっても誤りにならない
        reader = csv.reader(io.StringIO(text, newline=""), strict=True)
        for row in reader:
            if _swallowed(row, width):
                raise FileRejected(_broken_quotes(line))
            if not width and not all(_empty(v) for v in row):
                width = len(row)  # 最初の空でない行が見出し
            line = reader.line_num + 1
            rows.append(row)
            if len(rows) > cfg.max_rows + 1:
                raise FileRejected(f"行数が上限({cfg.max_rows}行)を超えています。")
            cells += len(row)
            if cells > cfg.max_cells:
                raise FileRejected(_too_many_cells(cfg))
    except csv.Error:
        raise FileRejected(_broken_quotes(line)) from None
    return rows


def _swallowed(row: list, width: int) -> bool:
    """閉じていない引用符が、続く行を1つの値に飲み込んだ形か。width は見出しの列の数(見出しの行を調べるときは 0)。

    閉じ忘れが2つだと、対になってしまい csv は誤りにしない。飲み込んだ行には、値の中に改行と1行分のカンマが残る。
    カンマは行の全部の値で数える。閉じ忘れが4つあると、改行の無い値にも分かれて入るため。
    どの行も見出しと同じ列の数なら、このどちらかに必ず当たる。備考の中の改行だけの値は当たらない。
    """
    if not any("\n" in v or "\r" in v for v in row):
        return False
    return 0 < width < len(row) or sum(v.count(",") for v in row) >= max(1, width - 1)


def _broken_quotes(line: int) -> str:
    # 値は書かない(この文は記録にも残る)
    return (
        f'引用符(")の対応が崩れています。メモ帳などで開いたときの {line}行目から始まる行を確かめてください。'
        "閉じていない引用符があると、続く行が1つの値に飲み込まれて消えます。どこで行が切れるか決められないため、このファイルは読み込みません。"
        "余分な引用符を消すか、値の終わりを引用符で閉じてください。引用符が正しいのに止まるときは、その行の値の中の改行を外してください(改行とカンマの多い行は、崩れた形と見分けられません)。"
    )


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
