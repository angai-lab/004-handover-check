"""査読(仕様の目)の指摘を直した所の試験。条文は docs/spec.md。データはすべて架空。"""

from datetime import date

import pytest

from handover_check import model as m
from handover_check.ledgers import Visit
from handover_check.model import NOTE_REPLY_REJECTED, NOTE_UNREADABLE_BLOCK, NOTE_UNREADABLE_REPORT, Post
from handover_check.parse import build_reports
from handover_check.rules import check_reports
from test_rules import AS_OF, DAY, lines_with, make_block, make_ledgers, make_report

HEAD = "訪問日報 2027-04-12 担当:T-01\n"
BODY = "種別:定例\n状態:完了\n内容:在庫を確認した。\n約束:なし\n引き継ぎ:なし\n"


def post(pid, text, author="T-01", at="2027-04-12T18:00:00", reply_to=None):
    return Post(id=pid, author=author, posted_at=at, text=text, reply_to=reply_to)


def notes_of(result, kind):
    return [n for n in result.notes if n.kind == kind]


def m_findings(result, cfg, visits=()):
    return check_reports(result.reports, make_ledgers(visits=visits), cfg, AS_OF).findings


# ---- 見出しの番号と「得意先:」のあいだの余分な字(§3.3、§5、§6.2) ----------------


@pytest.mark.parametrize("heading", [
    "■1. 得意先:C-001", "■1) 得意先:C-001", "■1:得意先:C-001", "■1 (午前) 得意先:C-001",
    "■1、得意先:C-001", "■1.5 得意先:C-001",
])
def test_heading_with_stray_text_is_unreadable_not_gap(cfg, heading):
    # 得意先コードは書いてある。§6.2 の書き漏れ(得意先: が無い・値が空)ではなく、§5 の「読めなかった → 主任」
    result = build_reports([post("p1", HEAD + heading + "\n" + BODY)], cfg)
    block = result.reports[0].blocks[0]
    assert block.unreadable and not block.checkable
    assert [n.block for n in notes_of(result, NOTE_UNREADABLE_BLOCK)] == [1]
    found = m_findings(result, cfg, visits=[Visit(DAY, "T-01", "C-001")])
    assert not [f for f in found if f.rule == "M02"]
    assert not any(f.author_candidate for f in found)


def test_heading_without_customer_label_stays_gap(cfg):
    # §3.3「得意先: が見出しに無い → M02 の書き漏れ」、§14-23 はそのまま
    for heading in ("■1", "■1 "):
        result = build_reports([post("p1", HEAD + heading + "\n" + BODY)], cfg)
        found = m_findings(result, cfg)
        assert [(f.rule, f.outcome) for f in found] == [("M02", "gap")], heading


# ---- 参照が理由で読めなかったブロックへの訂正・取消(§4、§4.3) --------------------

MIXED = HEAD + "■1 得意先:C-001\n参照:T-03 ■1\n内容:同行した\n"
OTHER = "訪問日報 2027-04-12 担当:T-03\n■1 得意先:C-001\n" + BODY


def test_edit_reaches_block_unreadable_by_mixed_reference(cfg):
    posts = [
        post("p1", MIXED), post("p3", OTHER, author="T-03"),
        post("c1", "訂正 ■1\n参照:T-03 ■1\n", at="2027-04-12T19:00:00", reply_to="p1"),
    ]
    result = build_reports(posts, cfg)
    assert notes_of(result, NOTE_REPLY_REJECTED) == []
    block = next(r for r in result.reports if r.post_id == "p1").blocks[0]
    assert block.unreadable == "" and block.reference == m.Reference("T-03", 1)


def test_void_reaches_block_unreadable_by_mixed_reference(cfg):
    posts = [post("p1", MIXED), post("c1", "取消 ■1(理由:書き直す)\n", at="2027-04-12T19:00:00", reply_to="p1")]
    result = build_reports(posts, cfg)
    assert notes_of(result, NOTE_REPLY_REJECTED) == []
    assert result.reports[0].blocks[0].voided
    assert notes_of(result, NOTE_UNREADABLE_BLOCK) == []


def test_edit_reaches_block_with_malformed_reference_line(cfg):
    posts = [
        post("p1", HEAD + "■1 得意先:C-001\n参照:T-03の■1\n"), post("p3", OTHER, author="T-03"),
        post("c1", "訂正 ■1\n" + BODY, at="2027-04-12T19:00:00", reply_to="p1"),
    ]
    result = build_reports(posts, cfg)
    assert notes_of(result, NOTE_REPLY_REJECTED) == []
    assert next(r for r in result.reports if r.post_id == "p1").blocks[0].checkable


def test_edit_still_skips_duplicate_numbered_block(cfg):
    # 番号の重複は、先のブロックに当たる(後のものは読めなかったまま)
    text = HEAD + "■1 得意先:C-001\n" + BODY + "■1 得意先:C-002\n" + BODY
    posts = [post("p1", text), post("c1", "訂正 ■1\n種別:定例\n", at="2027-04-12T19:00:00", reply_to="p1")]
    result = build_reports(posts, cfg)
    first, second = result.reports[0].blocks
    assert [f.name for f in first.fields] == ["種別"] and second.unreadable


# ---- M01 は担当ごとの件数を保つ(§6.1)。担当コードは出さない ----------------------


def test_m01_no_report_is_one_finding_per_author_and_day(cfg):
    led = make_ledgers(visits=[Visit(DAY, "T-01", "C-001"), Visit(DAY, "T-02", "C-002")])
    found = [f for f in check_reports([], led, cfg, AS_OF).findings if f.rule == "M01"]
    assert len(found) == 2
    assert all(f.customer == "" and f.field == DAY.isoformat() for f in found)
    assert sorted(("C-001" in f.detail, "C-002" in f.detail) for f in found) == [(False, True), (True, False)]
    assert all("2人のうち" in f.detail and "T-0" not in f.detail for f in found)


def test_m01_no_report_single_author_has_no_count(cfg):
    led = make_ledgers(visits=[Visit(DAY, "T-01", "C-001"), Visit(DAY, "T-01", "C-002")])
    found = [f for f in check_reports([], led, cfg, AS_OF).findings if f.rule == "M01"]
    assert len(found) == 1 and "人のうち" not in found[0].detail


def test_m01_no_record_keeps_one_finding_per_author(cfg):
    led = make_ledgers(visits=[Visit(DAY, "T-01", "C-001"), Visit(DAY, "T-02", "C-001")])
    reports = [
        make_report(f"p{i}", DAY, author, make_block(cfg, 1, "C-002", lines_with(種別="種別:定例", 品目=None, 金額=None)))
        for i, author in enumerate(("T-01", "T-02"), start=1)
    ]
    found = [f for f in check_reports(reports, led, cfg, AS_OF).findings if f.rule == "M01"]
    assert [(f.customer, f.field) for f in found] == [("C-001", DAY.isoformat())] * 2
    assert all("記録が無い" in f.detail and "2人のうち" in f.detail and "T-0" not in f.detail for f in found)
    assert found[0].detail != found[1].detail


# ---- 漢数字だけの金額(§6.4、§14-3) ---------------------------------------------


@pytest.mark.parametrize("amount", ["金額:見積 十二万円", "金額:見積 十万円", "金額:受注 三千"])
def test_amount_in_kanji_numerals_is_unreadable(cfg, amount):
    block = make_block(cfg, 1, "C-001", lines_with(金額=amount))
    found = check_reports([make_report("p1", DAY, "T-01", block)], make_ledgers(), cfg, AS_OF).findings
    assert [(f.rule, f.outcome) for f in found if f.field == "金額"] == [("M04", "unreadable")]


def test_amount_without_any_number_stays_gap(cfg):
    block = make_block(cfg, 1, "C-001", lines_with(金額="金額:これから相談"))  # §14-4
    found = check_reports([make_report("p1", DAY, "T-01", block)], make_ledgers(), cfg, AS_OF).findings
    assert [(f.rule, f.outcome, f.detail) for f in found if f.field == "金額"] == [("M04", "gap", "数値が無い")]


# ---- ブロックが1つも無い日報(§3.2、§3.3) ----------------------------------------


def test_report_without_any_block_is_listed_for_supervisor(cfg):
    text = HEAD + "□1 得意先:C-001\n" + BODY
    result = build_reports([post("p1", text)], cfg)
    assert len(result.reports) == 1 and result.reports[0].blocks == ()
    notes = notes_of(result, NOTE_UNREADABLE_REPORT)
    assert [(n.post_id, n.report_date) for n in notes] == [("p1", date(2027, 4, 12))]
    assert "ブロック" in notes[0].reason and "T-01" not in notes[0].reason


def test_report_whose_block_was_added_by_reply_is_not_listed(cfg):
    posts = [post("p1", HEAD), post("c1", "追加 ■1\n得意先:C-001\n" + BODY, at="2027-04-12T19:00:00", reply_to="p1")]
    result = build_reports(posts, cfg)
    assert notes_of(result, NOTE_UNREADABLE_REPORT) == []


# ---- 訂正で得意先を変えたブロックの引用(§4、§8.5) --------------------------------


def test_edit_with_customer_line_rebuilds_heading(cfg):
    posts = [
        post("p1", HEAD + "■1 得意先:C-001\n" + BODY),
        post("c1", "訂正 ■1\n得意先:\n" + BODY, at="2027-04-12T19:00:00", reply_to="p1"),
    ]
    result = build_reports(posts, cfg)
    block = result.reports[0].blocks[0]
    assert "C-001" not in block.block_text
    found = [f for f in m_findings(result, cfg) if f.rule == "M02"]
    assert [(f.outcome, f.detail) for f in found] == [("gap", "得意先コードが無い")]
    assert all("C-001" not in line for line in found[0].lines)


def test_edit_without_customer_line_keeps_original_heading(cfg):
    posts = [
        post("p1", HEAD + "■1 得意先:C-001\n" + BODY),
        post("c1", "訂正 ■1\n" + BODY, at="2027-04-12T19:00:00", reply_to="p1"),
    ]
    block = build_reports(posts, cfg).reports[0].blocks[0]
    assert block.block_text.split("\n")[0] == "■1 得意先:C-001" and block.customer == "C-001"
