"""台帳と正解の表の、形の崩れ(囲まれていないカンマ、閉じていない引用符)。データはすべて架空。

conftest の書き出しは値を自動で囲むので、ここでは CSV の文字をそのまま書く。
"""

import pytest

from conftest import ACTION_HEADER, CUSTOMER_HEADER, OPENING_HEADER, VISIT_HEADER
from handover_check.ledgers import LedgerError, load_ledgers
from handover_check.measure import TRUTH_HEADER, read_truth
from handover_check.model import InputError


def raw(folder, name, header, *lines):
    path = folder / name
    path.write_text("\n".join([",".join(header), *lines]) + "\n", encoding="utf-8")
    return path


@pytest.mark.parametrize("name, header, line", [
    # どれも、これまでは「, 」の後ろが切れたまま読めていた
    ("opening-state.csv", OPENING_HEADER, "C-002,約束,,2027-04-09,カタログ, 見本を届ける"),
    ("visit-plan.csv", VISIT_HEADER, "2027-04-12,T-01,C-001,C-002"),
    ("visit-plan.csv", VISIT_HEADER, "2027-04-12,T-01,C-001,"),  # はみ出した分が空
])
def test_ledger_line_wider_than_the_header_stops(ws, name, header, line):
    ws.basic_ledgers()
    raw(ws.data / "ledgers", name, header, line)
    with pytest.raises(LedgerError) as e:
        load_ledgers(ws.load())
    for word in (name, "2 行目", "列の数が見出しより多く", f"見出し {len(header)}列、この行 {len(header) + 1}列"):
        assert word in str(e.value)


def test_comma_in_the_reason_is_named_as_the_cause(ws):
    """理由のカンマで記入日の列がずれる。日付の誤りと言わず、カンマのことを言う。"""
    ws.basic_ledgers()
    raw(ws.data / "ledgers", "supervisor-actions.csv", ACTION_HEADER,
        "C-001,持ち越し,保留,2027-04-20,改装中, 再開待ち,2027-04-12")
    with pytest.raises(LedgerError, match="列の数が見出しより多く"):
        load_ledgers(ws.load())


def test_quoted_comma_and_short_lines_are_read(ws):
    ws.basic_ledgers()
    raw(ws.data / "ledgers", "opening-state.csv", OPENING_HEADER,
        'C-002,約束,,2027-04-09,"カタログ, 見本を届ける"', "C-001,未決,2027-03-20,2027-04-05")
    assert [o.memo for o in load_ledgers(ws.load()).opening] == ["カタログ, 見本を届ける", ""]


def test_xlsx_notes_outside_the_header_are_ignored(ws):
    ws.basic_ledgers()
    ws.xlsx("customers.xlsx", CUSTOMER_HEADER, [["C-001", "サンプル食堂(架空)", "取引中", None, "欄外のメモ"]])
    assert set(load_ledgers(ws.load()).customers) == {"C-001"}


@pytest.mark.parametrize("lines", [
    # 閉じ忘れが1つ: 続く行がファイルの終わりまで1つの値になる
    ['C-002,約束,,2027-04-09,"カタログを届ける', "C-001,未決,2027-03-20,2027-04-05,"],
    # ちょうど2つ: 対になるので、csv の誤りにはならない
    ['C-002,約束,,2027-04-09,"カタログを届ける', 'C-001,約束,,2027-04-05,"', "C-001,未決,2027-03-20,2027-04-05,"],
    # 閉じ忘れが多い: 飲み込んだカンマが、改行の無い値にも分かれて入る
    ['"C-002,約束,","2027-04-09,カタログを届ける', 'C-001","約束,",2027-04-05,'],
    # 最後の行の閉じ忘れ: 飲み込む行は無いが、値が途中で切れたのかどうか分からない
    ['C-002,約束,,2027-04-09,"カタログを届ける'],
])
def test_unclosed_quotes_in_a_ledger_stop(ws, lines):
    ws.basic_ledgers()
    raw(ws.data / "ledgers", "opening-state.csv", OPENING_HEADER, *lines)
    with pytest.raises(LedgerError) as e:
        load_ledgers(ws.load())
    for word in ("開始時点の状態", "引用符", "2行目から始まる行"):
        assert word in str(e.value)
    assert "カタログ" not in str(e.value)


def test_line_break_in_a_memo_is_read(ws):
    ws.basic_ledgers()
    ws.csv("opening-state.csv", OPENING_HEADER, [["C-002", "約束", "", "2027-04-09", "カタログを届ける\n午前中"]])
    assert load_ledgers(ws.load()).opening[0].memo.startswith("カタログを届ける")


TRUTH_LINE = "p1,1,M04,金額,gap,0,,,,"


def test_truth_line_with_a_blank_extra_column_stops(tmp_path):
    path = raw(tmp_path, "truth.csv", TRUTH_HEADER, TRUTH_LINE + ",")
    with pytest.raises(InputError, match="2 行目は、列の数が見出しより多く"):
        read_truth(path)


@pytest.mark.parametrize("lines", [
    ['p1,1,M04,金額,gap,0,,"先方の不在,,', "p2,1,M04,金額,gap,0,,,,"],
    ['p1,1,M04,金額,gap,0,,"先方の不在,,', 'p2,1,M04,金額,gap,0,,",,', "p3,1,M04,金額,gap,0,,,,"],
])
def test_unclosed_quotes_in_the_truth_table_stop(tmp_path, lines):
    """正解の行が消えると、数えた件数が黙って少なくなる。"""
    with pytest.raises(InputError, match="引用符"):
        read_truth(raw(tmp_path, "truth.csv", TRUTH_HEADER, *lines))
