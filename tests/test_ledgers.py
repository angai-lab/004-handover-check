"""台帳などの読み込み。データはすべて架空。"""

import hashlib
from datetime import datetime

import pytest

from conftest import ACTION_HEADER, CUSTOMER_HEADER, HOLIDAY_HEADER, ITEM_HEADER, OPENING_HEADER, VISIT_HEADER
from handover_check.ledgers import LedgerError, load_ledgers
from handover_check.model import InputError


def test_load_all(ws, d):
    ws.basic_ledgers()
    lg = load_ledgers(ws.load())
    assert set(lg.customers) == {"C-001", "C-002", "C-003"}
    assert lg.customers["C-001"].active and not lg.customers["C-003"].active
    assert lg.customer_ok("C-001") and not lg.customer_ok("C-003") and not lg.customer_ok("C-999")
    assert lg.items == {"P-1001": "洗剤(架空)", "P-2040": "手袋(架空)"}
    assert [(v.date, v.author, v.customer) for v in lg.visits][0] == (d("2027-04-12"), "T-01", "C-001")
    assert lg.planned_authors(d("2027-04-12")) == {"T-01", "T-02"}
    assert lg.planned_authors(d("2027-04-14")) == frozenset()

    kinds = [(o.customer, o.kind, o.started, o.next_or_due, o.memo) for o in lg.opening]
    assert kinds == [
        ("C-001", "未決", d("2027-03-20"), d("2027-04-05"), ""),
        ("C-002", "過去の苦情", d("2027-03-01"), None, "納品の遅れ"),
        ("C-002", "約束", None, d("2027-04-09"), "カタログを届ける"),
    ]
    a = lg.actions[0]
    assert (a.customer, a.target, a.action, a.until, a.entered) == ("C-001", "持ち越し", "保留", d("2027-04-20"), d("2027-04-12"))
    assert a.reason == "先方の改装が終わるまで待つ"
    assert lg.actions[1].until is None
    # 休業日: 設定の date_formats の形(2027/5/3)でも読める
    assert not lg.calendar.is_bizday(d("2027-04-29")) and not lg.calendar.is_bizday(d("2027-05-03"))
    assert lg.calendar.is_bizday(d("2027-04-28"))


def test_inputs_are_not_modified(ws):
    ws.basic_ledgers()
    files = sorted((ws.data / "ledgers").iterdir())
    before = [hashlib.sha256(p.read_bytes()).hexdigest() for p in files]
    load_ledgers(ws.load())
    assert [hashlib.sha256(p.read_bytes()).hexdigest() for p in files] == before
    assert sorted((ws.data / "ledgers").iterdir()) == files


def test_optional_ledgers_default_to_empty(ws, d):
    ws.basic_ledgers()
    for key in ("opening_state", "supervisor_actions", "holidays"):
        text = ws.config.read_text(encoding="utf-8")
        start = text.index(f"{key} = ")
        ws.config.write_text(text[:start] + text[text.index("\n", start) + 1:], encoding="utf-8")
    lg = load_ledgers(ws.load())
    assert lg.opening == () and lg.actions == ()
    assert lg.calendar.is_bizday(d("2027-04-29"))  # 休業日の表が無ければ土日だけ


def test_visit_plan_as_xlsx_with_date_cells_and_fullwidth_codes(ws, d):
    ws.basic_ledgers()
    ws.xlsx("visit-plan.xlsx", VISIT_HEADER, [
        [datetime(2027, 4, 12), "Ｔ－０１", "C-001"],
        ["2027/4/13", "T-02", " C-002 "],
    ])
    ws.edit_config('visit_plan = "ledgers/visit-plan.csv"', 'visit_plan = "ledgers/visit-plan.xlsx"')
    lg = load_ledgers(ws.load())
    assert [(v.date, v.author, v.customer) for v in lg.visits] == [
        (d("2027-04-12"), "T-01", "C-001"), (d("2027-04-13"), "T-02", "C-002"),
    ]


def test_csv_in_shift_jis_is_read(ws):
    ws.basic_ledgers()
    ws.csv("visit-plan.csv", VISIT_HEADER, [["2027-04-12", "T-01", "C-001"]], encoding="cp932")
    assert len(load_ledgers(ws.load()).visits) == 1


def test_visit_plan_does_not_need_customers_in_ledger(ws):
    # 古い台帳・古い予定表でも落とさない(受入条件 C15)。突き合わせは rules がする
    ws.basic_ledgers()
    ws.csv("visit-plan.csv", VISIT_HEADER, [["2027-04-12", "T-09", "C-777"]])
    assert load_ledgers(ws.load()).visits[0].customer == "C-777"


def test_duplicate_visit_rows_are_merged(ws):
    ws.basic_ledgers()
    ws.csv("visit-plan.csv", VISIT_HEADER, [["2027-04-12", "T-01", "C-001"]] * 2)
    assert len(load_ledgers(ws.load()).visits) == 1


def test_extra_columns_are_ignored(ws):
    ws.basic_ledgers()
    ws.xlsx("items.xlsx", ITEM_HEADER + ["単位"], [["P-1001", "洗剤(架空)", "本"]])
    assert load_ledgers(ws.load()).items == {"P-1001": "洗剤(架空)"}


@pytest.mark.parametrize("name,header,rows,words", [
    ("customers.xlsx", ["コード", "名称", "状態"], [["C-001", "x", "取引中"]], ["得意先の台帳", "得意先コード"]),
    ("customers.xlsx", CUSTOMER_HEADER, [["C-001", "x", "取引中"], ["C-001", "y", "休止"]], ["3 行目", "重なって"]),
    ("customers.xlsx", CUSTOMER_HEADER, [["C-001", "x", "停止"]], ["2 行目", "取引中/休止"]),
    ("customers.xlsx", CUSTOMER_HEADER, [["サンプル食堂", "x", "取引中"]], ["2 行目", "コードの形"]),
    ("items.xlsx", ITEM_HEADER, [["1001", "x"]], ["品目表", "2 行目"]),
    ("visit-plan.csv", VISIT_HEADER, [["4月12日", "T-01", "C-001"]], ["訪問予定表", "2 行目", "YYYY-MM-DD"]),
    ("visit-plan.csv", VISIT_HEADER, [["2027-04-12", "", "C-001"]], ["2 行目", "担当コード"]),
    ("opening-state.csv", OPENING_HEADER, [["C-001", "未決", "", "", ""]], ["開始時点の状態", "始まった日"]),
    ("opening-state.csv", OPENING_HEADER, [["C-001", "約束", "", "", "届ける"]], ["次回予定・期日"]),
    ("opening-state.csv", OPENING_HEADER, [["C-001", "約束", "", "2027-04-09", ""]], ["メモ"]),
    ("opening-state.csv", OPENING_HEADER, [["C-001", "宿題", "2027-04-01", "", ""]], ["種類"]),
    ("supervisor-actions.csv", ACTION_HEADER, [["C-001", "持ち越し", "保留", "", "待つ", "2027-04-12"]], ["主任の処理", "期限"]),
    ("supervisor-actions.csv", ACTION_HEADER, [["C-001", "持ち越し", "完了", "", "", "2027-04-12"]], ["扱い", "解決/保留"]),
    ("supervisor-actions.csv", ACTION_HEADER, [["C-001", "訪問", "解決", "", "", "2027-04-12"]], ["対象"]),
    ("supervisor-actions.csv", ACTION_HEADER, [["C-001", "苦情", "解決", "", "", ""]], ["記入日"]),
    ("holidays.csv", HOLIDAY_HEADER, [["来週の月曜", ""]], ["休業日", "2 行目"]),
])
def test_bad_rows_stop_with_place_and_fix(ws, name, header, rows, words):
    ws.basic_ledgers()
    (ws.xlsx if name.endswith(".xlsx") else ws.csv)(name, header, rows)
    with pytest.raises(LedgerError) as e:
        load_ledgers(ws.load())
    for word in words:
        assert word in str(e.value)
    assert name in str(e.value)


def test_missing_file_is_input_error(ws):
    ws.basic_ledgers()
    (ws.data / "ledgers" / "items.xlsx").unlink()
    with pytest.raises(InputError, match="品目表"):
        load_ledgers(ws.load())


def test_broken_workbook_is_input_error(ws):
    ws.basic_ledgers()
    (ws.data / "ledgers" / "customers.xlsx").write_bytes(b"not a workbook")
    with pytest.raises(LedgerError, match="得意先の台帳"):
        load_ledgers(ws.load())


def test_empty_optional_table_is_error_only_when_no_header(ws):
    ws.basic_ledgers()
    ws.csv("supervisor-actions.csv", ACTION_HEADER, [])  # 見出しだけ = まだ処理が無い
    assert load_ledgers(ws.load()).actions == ()
    (ws.data / "ledgers" / "supervisor-actions.csv").write_text("", encoding="utf-8")
    with pytest.raises(LedgerError, match="主任の処理"):
        load_ledgers(ws.load())
