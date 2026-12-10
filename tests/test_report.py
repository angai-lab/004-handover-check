"""朝の一覧・未決の一覧・実行の記録(§11)。材料(RunResult)は手で組む。ほかの部品は呼ばない。データはすべて架空。"""

import csv
import json
from dataclasses import replace
from datetime import date

import pytest

from handover_check import report
from handover_check.model import (
    DEST_AUTHOR,
    DEST_HOLD,
    DEST_SUPERVISOR,
    NOTE_DONE_UNMATCHED,
    NOTE_EDITED,
    NOTE_OFF_PLAN,
    NOTE_REPLY_REJECTED,
    NOTE_UNREADABLE_BLOCK,
    NOTE_UNREADABLE_REPORT,
    OUTCOME_GAP,
    OUTCOME_LEDGER,
    OUTCOME_REASONED,
    OUTCOME_UNREADABLE,
    ST_PENDING,
    ST_SENT,
    ST_SUPERVISOR,
    Block,
    DroppedReview,
    FetchResult,
    FieldEntry,
    Finding,
    FindingRecord,
    GateDecision,
    HFinding,
    Measurement,
    Note,
    OpenItem,
    ParseResult,
    Report,
    ReviewRequest,
    ReviewRequestSet,
    ReviewResult,
    RouteDecision,
    RuleMeasure,
)

AS_OF = date(2027, 4, 13)
D12, D09 = date(2027, 4, 12), date(2027, 4, 9)
AUTHOR, POSTED_AT = "T-07", "2027-04-12T18:03:41"
SECRET_BODY = "店長と値引きの相談をした"  # 内容の欄の文。実行の記録に出てはいけない


def block(number, customer, text, fields=()):
    return Block(number=number, ordinal=number, customer=customer, customer_raw=customer, fields=tuple(fields), block_text=text)


def finding(post_id, blk, rule, field, customer, day, outcome, detail="", lines=()):
    return Finding(post_id=post_id, block=blk, rule=rule, field=field, customer=customer, report_date=day,
                   outcome=outcome, detail=detail, lines=tuple(lines))


def make_run(**over):
    """指摘・履歴・Note をひととおり含む材料。"""
    reports = (
        Report("p0900", D09, AUTHOR, "2027-04-09T17:40:00", (
            block(1, "C-002", "■1 得意先:C-002\n種別:定例\n状態:返事待ち\n内容:在庫を確認\n約束:なし\n引き継ぎ:先方の返事を待つ"),
        )),
        Report("p1200", D12, AUTHOR, POSTED_AT, (
            block(1, "C-014", f"■1 得意先:C-014\n種別:商談\n状態:見積もり待ち\n内容:{SECRET_BODY}\n金額:これから相談",
                  [FieldEntry("内容", SECRET_BODY, SECRET_BODY, (f"内容:{SECRET_BODY}",))]),
            block(2, "C-001", "■2 得意先:C-001\n種別:商談\n金額:不明(理由:先方の予算がまだ出ていない)\n内容:担当が不在だった"),
            block(3, "C-999", "■3 得意先:C-999\n種別:定例"),
        )),
    )
    f_gap_sup = finding("p1200", 1, "M04", "金額", "C-014", D12, OUTCOME_GAP, "数値が無い", ["金額:これから相談"])
    f_gap_author = finding("p1200", 1, "M07", "約束", "C-014", D12, OUTCOME_GAP, "期日が無い", ["約束:見積書を送る"])
    f_gap_old = finding("p0900", 1, "M06", "引き継ぎ", "C-002", D09, OUTCOME_GAP, "次回予定が無い", ["引き継ぎ:先方の返事を待つ"])
    f_reasoned = finding("p1200", 2, "M04", "金額", "C-001", D12, OUTCOME_REASONED, "不明", ["金額:不明(理由:先方の予算がまだ出ていない)"])
    f_gap_b2 = finding("p1200", 2, "M03", "状態", "C-001", D12, OUTCOME_GAP, "行が無い")
    f_ledger = finding("p1200", 3, "M02", "得意先", "C-999", D12, OUTCOME_LEDGER, "台帳に無い", ["■3 得意先:C-999"])
    f_unread = finding("p1200", 1, "M05", "品目", "C-014", D12, OUTCOME_UNREADABLE, "書き方が合わない", ["品目:洗剤20本"])
    f_m01 = finding("", 0, "M01", "2027-04-12", "C-002", None, OUTCOME_GAP, "得意先 C-002 の記録が無い")
    findings = (f_gap_sup, f_gap_author, f_gap_old, f_reasoned, f_gap_b2, f_ledger, f_unread, f_m01)
    decisions = {
        f_gap_sup.ident: RouteDecision(f_gap_sup.ident, DEST_SUPERVISOR, ("門が閉じている(測定の結果が無い)",)),
        f_gap_author.ident: RouteDecision(f_gap_author.ident, DEST_AUTHOR),
        f_gap_old.ident: RouteDecision(f_gap_old.ident, DEST_AUTHOR),
        f_gap_b2.ident: RouteDecision(f_gap_b2.ident, DEST_SUPERVISOR, ("理由つきの欄がある", "事情を表す語がある")),
        f_reasoned.ident: RouteDecision(f_reasoned.ident, DEST_SUPERVISOR, ("理由つき",)),
        f_ledger.ident: RouteDecision(f_ledger.ident, DEST_SUPERVISOR, ("台帳の確認",)),
        f_unread.ident: RouteDecision(f_unread.ident, DEST_SUPERVISOR, ("読めなかった",)),
        f_m01.ident: RouteDecision(f_m01.ident, DEST_SUPERVISOR, ("主任のみ",)),
    }
    hfindings = (
        HFinding("H04", "C-002", date(2027, 4, 12), 2, True, "期日を過ぎています", due=D09, subject="カタログを届ける"),
        HFinding("H01", "C-001", date(2027, 4, 13), 1, True, "次回予定を過ぎています", started=date(2027, 3, 20), due=D09),
        HFinding("H02", "C-003", date(2027, 4, 13), 1, True, "未決が長い", started=date(2027, 3, 22)),
        HFinding("H01", "C-005", date(2027, 4, 2), 12, False, "次回予定を過ぎています", started=date(2027, 3, 1), due=date(2027, 3, 31)),
        HFinding("H03", "C-004", date(2027, 4, 1), 13, False, "60日で3回", started=date(2027, 2, 20)),
    )
    notes = (
        Note(NOTE_OFF_PLAN, "p1200", 3, "C-999", D12, "訪問予定表に無い訪問"),
        Note(NOTE_REPLY_REJECTED, "p1200", 9, "", D12, "番号のブロックが無い"),
        Note(NOTE_UNREADABLE_REPORT, "p1100", None, "", None, "担当の不一致"),
        Note(NOTE_UNREADABLE_BLOCK, "p1200", 0, "", D12, "見出しが読めない"),
        Note(NOTE_DONE_UNMATCHED, "p0900", 1, "C-002", D09, "済の相手が見つからない約束がある"),
        Note(NOTE_EDITED, "p0900", None, "", D09, ""),
    )
    requests = (
        ReviewRequest("p1200#1#aaaaaaaa#A0", "A0", "p1200", 1, reports[1].blocks[0].block_text),
        ReviewRequest("p1200#1#aaaaaaaa#A1", "A1", "p1200", 1, reports[1].blocks[0].block_text),
        ReviewRequest("p1200#2#bbbbbbbb#A3", "A3", "p1200", 2, reports[1].blocks[1].block_text),
    )
    base = dict(
        as_of=AS_OF,
        fetch=FetchResult(fetched=5, new_ids=("p1200",), edited_ids=("p0900",)),
        parse=ParseResult(reports=reports, notes=(), skipped_posts=2, skipped_replies=1, disputes=()),
        findings=findings, hfindings=hfindings,
        open_items=(
            OpenItem("C-005", "持ち越し", date(2027, 3, 1), date(2027, 3, 31), 12),
            OpenItem("C-001", "持ち越し", date(2027, 3, 20), D09, None, "保留", "先方の改装が終わるまで待つ"),
            OpenItem("C-002", "約束", None, D09, 2, "解決", "=電話で済ませた(T-02 が対応)"),
        ),
        notes=notes,
        request_set=ReviewRequestSet(AS_OF, "f" * 64, requests),
        reviews=None, dropped_reviews=(),
        gate={"M04": GateDecision("M04", False, ("測定の結果が無い",)), "M07": GateDecision("M07", True)},
        decisions=decisions,
        records=(
            FindingRecord(f_gap_author.ident, "C-014", D12, ST_PENDING, AS_OF),
            FindingRecord(f_gap_old.ident, "C-002", D09, ST_SENT, date(2027, 4, 10), sent_on=date(2027, 4, 10)),
        ),
        unanswered=(f_gap_old.ident,),
        measurement=None,
    )
    base.update(over)
    from handover_check.model import RunResult

    return RunResult(**base)


@pytest.fixture
def lcfg(cfg):
    """本人あてを M04・M07 にした設定(同梱の見本は空)。"""
    return replace(cfg, delivery=replace(cfg.delivery, to_author=("M04", "M07")))


def csv_rows(run, cfg):
    return [dict(zip(report.MORNING_HEADER, r)) for r in report.morning_rows(run, cfg)]


def section(rows, name):
    return [r for r in rows if r["節"] == name]


# ---- 節の順と並び -----------------------------------------------------------


def test_morning_md_has_all_sections_in_order(lcfg):
    md = report.render_morning(make_run(), lcfg)
    heads = [line[3:] for line in md.splitlines() if line.startswith("## ")]
    assert heads == list(report.SECTIONS)
    assert md.startswith("# 朝の一覧(基準日 2027-04-13)\n")
    assert md.endswith("\n") and not md.endswith("\n\n")


def test_csv_sections_follow_the_same_order(lcfg):
    rows = csv_rows(make_run(), lcfg)
    order = [report.SECTIONS.index(r["節"]) for r in rows]
    assert order == sorted(order)
    assert set(r["節"] for r in rows) <= set(report.SECTIONS)


def test_first_look_new_and_continuing(lcfg):
    rows = csv_rows(make_run(), lcfg)
    first = section(rows, "先に見るもの")
    assert [(r["得意先"], r["規則"]) for r in first] == [("C-001", "H01"), ("C-002", "H04")]
    assert all(r["何日目"] == "" for r in first)  # 新しく出たものには「何日目」を付けない(§6.14)
    assert [(r["得意先"], r["規則"]) for r in section(rows, "新しく出たもの")] == [("C-003", "H02")]
    cont = section(rows, "続いているもの")
    assert [(r["得意先"], r["規則"], r["何日目"]) for r in cont] == [("C-004", "H03", 13), ("C-005", "H01", 12)]
    md = report.render_morning(make_run(), lcfg)
    assert "(12日目)" in md and "約束「カタログを届ける」" in md and "期日 2027-04-09" in md


def test_rows_sorted_by_customer_date_block_rule_field(lcfg):
    fs = (
        finding("p2", 2, "M04", "金額", "C-002", D12, OUTCOME_REASONED),
        finding("p2", 1, "M07", "約束", "C-002", D12, OUTCOME_REASONED),
        finding("p2", 1, "M04", "金額", "C-002", D12, OUTCOME_REASONED),
        finding("p1", 5, "M03", "状態", "C-002", D09, OUTCOME_REASONED),
        finding("p3", 1, "M03", "状態", "C-001", D12, OUTCOME_REASONED),
        finding("p3", 1, "M03", "種別", "C-001", D12, OUTCOME_REASONED),
    )
    rows = section(csv_rows(make_run(findings=fs, decisions={}, unanswered=(), records=()), lcfg), "理由つき")
    got = [(r["得意先"], r["日報の日付"], r["ブロック"], r["規則"], r["欄"]) for r in rows]
    assert got == [
        ("C-001", "2027-04-12", 1, "M03", "状態"), ("C-001", "2027-04-12", 1, "M03", "種別"),
        ("C-002", "2027-04-09", 5, "M03", "状態"),
        ("C-002", "2027-04-12", 1, "M04", "金額"), ("C-002", "2027-04-12", 1, "M07", "約束"),
        ("C-002", "2027-04-12", 2, "M04", "金額"),
    ]


# ---- 書き漏れ・未対応・理由つき・そのほか ------------------------------------


def test_gap_section_holds_only_supervisor_bound_gaps_with_reasons(lcfg):
    rows = section(csv_rows(make_run(), lcfg), "書き漏れ")
    assert [(r["得意先"], r["ブロック"], r["規則"]) for r in rows] == [("C-001", 2, "M03"), ("C-014", 1, "M04")]
    assert "主任あての理由: 理由つきの欄がある/事情を表す語がある" in rows[0]["内容"]
    assert "門が閉じている" in rows[1]["内容"] and "金額:これから相談" in rows[1]["内容"]
    md = report.render_morning(make_run(), lcfg)
    assert "M04: 主任あてに落としました(理由: 測定の結果が無い)" in md
    assert "M07: 本人あてが有効" in md
    assert "  > 金額:これから相談" in md


def test_gap_without_decision_or_on_hold_or_moved_by_state_is_shown(lcfg):
    run = make_run()
    author_gap = next(f for f in run.findings if f.rule == "M07")
    # 届け先が無い → 主任に見せる
    d = dict(run.decisions)
    del d[author_gap.ident]
    rows = section(csv_rows(replace(run, decisions=d), lcfg), "書き漏れ")
    assert any(r["規則"] == "M07" and "届け先が決まっていない" in r["内容"] for r in rows)
    # 保留(取得が途中 §8.4d)→ 落とさず、保留と分かる形で見せる
    d[author_gap.ident] = RouteDecision(author_gap.ident, DEST_HOLD, ("取得が途中",))
    rows = section(csv_rows(replace(run, decisions=d), lcfg), "書き漏れ")
    assert any(r["規則"] == "M07" and "保留" in r["内容"] and "取得が途中" in r["内容"] for r in rows)
    # 届け先は本人でも、状態で主任あてに移っていれば載る(§8.5 の上限、§8.6)
    recs = (FindingRecord(author_gap.ident, "C-014", D12, ST_SUPERVISOR, AS_OF),)
    rows = section(csv_rows(replace(run, records=recs, unanswered=()), lcfg), "書き漏れ")
    assert any(r["規則"] == "M07" for r in rows)


def test_default_config_says_everything_goes_to_supervisor(cfg):
    md = report.render_morning(make_run(gate={}), cfg)
    assert "本人あてにする規則は設定されていません" in md


def test_unanswered_section(lcfg):
    rows = section(csv_rows(make_run(), lcfg), "本人に確認中で未対応")
    assert [(r["得意先"], r["日報の日付"], r["規則"], r["欄"]) for r in rows] == [("C-002", "2027-04-09", "M06", "引き継ぎ")]
    assert "2027-04-10 に送信" in rows[0]["内容"] and "再送はしません" in rows[0]["内容"]
    # いまの点検に無い鍵でも、履歴から載せる(落とさない)
    ghost = ("p0800", 2, "M03", "状態", OUTCOME_GAP)
    run = make_run(unanswered=(ghost,), records=(FindingRecord(ghost, "C-006", date(2027, 4, 8), ST_SENT, D09, sent_on=D09),))
    rows = section(csv_rows(run, lcfg), "本人に確認中で未対応")
    assert [(r["得意先"], r["ブロック"], r["規則"]) for r in rows] == [("C-006", 2, "M03")]


def test_misc_section_has_unreadable_ledger_plan_replies(lcfg):
    run = make_run()
    rows = section(csv_rows(run, lcfg), report.SECTIONS[7])
    text = "\n".join(r["内容"] for r in rows)
    for word in ("[読めなかった] 読めなかった日報: 担当の不一致", "[読めなかった] 読めなかったブロック: 見出しが読めない",
                 "[読めなかった] 読めなかった: 書き方が合わない", "[台帳の確認] 台帳の確認: 台帳に無い",
                 "[予定表との差] 予定表外", "[予定表との差] 得意先 C-002 の記録が無い",
                 "[反映できなかった返信] 反映できなかった返信: 番号のブロックが無い",
                 "[そのほか] 済の相手が見つからない", "[そのほか] 元の投稿が編集された"):
        assert word in text, word
    assert len(rows) == 3 + len(run.notes)
    md = report.render_morning(run, lcfg)
    subs = [line[4:] for line in md.splitlines() if line.startswith("### ")]
    assert subs == ["読めなかった", "台帳の確認", "予定表との差", "反映できなかった返信", "そのほか"]


def test_empty_run_prints_placeholders(cfg):
    run = make_run(findings=(), hfindings=(), notes=(), open_items=(), decisions={}, records=(), unanswered=(), gate={},
                   parse=ParseResult((), (), 0, 0, ()), request_set=ReviewRequestSet(AS_OF, "0" * 64, ()))
    md = report.render_morning(run, cfg)
    assert md.count("(ありません)") == 7  # 取得の状況と AI の節のほかは空
    assert [h[3:] for h in md.splitlines() if h.startswith("## ")] == list(report.SECTIONS)
    assert report.open_item_rows(run, cfg) == []


# ---- 取得が途中 --------------------------------------------------------------


def test_partial_fetch_is_announced_first_and_marks_uncertain(lcfg):
    hf = tuple(replace(h, uncertain=True) for h in make_run().hfindings)
    run = make_run(fetch=FetchResult(fetched=3, partial=True, reason="タイムアウトが続いた"), hfindings=hf)
    rows = csv_rows(run, lcfg)
    assert rows[0]["節"] == "取得の状況" and rows[0]["内容"].startswith("取得が途中です(理由: タイムアウトが続いた)")
    for name in ("先に見るもの", "新しく出たもの", "続いているもの"):
        assert all(r["内容"].startswith("未確定(取得が途中)") for r in section(rows, name))
    m01 = [r for r in rows if r["規則"] == "M01"]
    assert m01 and all("未確定(取得が途中)" in r["内容"] for r in m01)
    md = report.render_morning(run, lcfg)
    body = md.split("## 取得の状況")[1]
    assert body.lstrip().startswith("- 取得が途中です")
    assert md.count("**未確定(取得が途中)**") == 4  # 先に見るもの・新しく出たもの・続いているもの・予定表との差
    assert "未確定" not in report.render_morning(make_run(), lcfg)


# ---- AI の節 -----------------------------------------------------------------

REVIEWS = (
    ReviewResult("p1200#1#aaaaaaaa#A0", "A0", "p1200", 1, choice="あり", quote="これから相談"),
    ReviewResult("p1200#1#aaaaaaaa#A1", "A1", "p1200", 1, choice="足りない", quote="値引きの相談"),
    ReviewResult("p1200#1#aaaaaaaa#A2", "A2", "p1200", 1, choice="漏れなし"),
    ReviewResult("p1200#2#bbbbbbbb#A3", "A3", "p1200", 2, kind="先方の不在", next_step="再訪の日程", quote="先方の予算がまだ出ていない"),
    ReviewResult("p0900#1#cccccccc#A1", "A1", "p0900", 1, choice="判断できない"),
)
MEASURED = Measurement("h", "own", True, {"M04": RuleMeasure(returned=30)}, (), review_checked=40, review_wrong=3)


def test_ai_head_without_review(lcfg):
    run = make_run(reviews=None, measurement=MEASURED)
    md = report.render_morning(run, lcfg)
    tail = md.split("## AI の下読み")[1].strip()
    assert tail == "**下読み無し**"  # 測定があっても、取り込んでいなければ「下読み無し」だけ
    ai = section(csv_rows(run, lcfg), "AI の下読み")
    assert [(r["内容"], r["出どころ"]) for r in ai] == [("下読み無し", "AI")]


def test_ai_head_not_measured_and_measured(lcfg):
    md = report.render_morning(make_run(reviews=REVIEWS), lcfg)
    assert "**下読みの当たり外れは、まだ数えていません**" in md
    md = report.render_morning(make_run(reviews=REVIEWS, measurement=MEASURED), lcfg)
    assert "**読み違いがあります。検証では 40 件中 3 件が正解と違いました**" in md
    # 測定はあるが、下読みを正解と比べていない(0 件)なら「まだ数えていません」
    md = report.render_morning(make_run(reviews=REVIEWS, measurement=replace(MEASURED, review_checked=0, review_wrong=0)), lcfg)
    assert "**下読みの当たり外れは、まだ数えていません**" in md
    # 取り込んだが結果が空でも、頭の文は出る
    assert "まだ数えていません" in report.render_morning(make_run(reviews=()), lcfg)


def test_ai_items_listed_only_in_ai_section(lcfg):
    run = make_run(reviews=REVIEWS, dropped_reviews=(DroppedReview("p1200#3#dddddddd#A2", "引用が原文に無い"),))
    rows = csv_rows(run, lcfg)
    ai = section(rows, "AI の下読み")
    assert ai[0]["内容"].startswith("下読みの当たり外れ")
    assert [(r["得意先"], r["ブロック"], r["規則"]) for r in ai[1:]] == [("C-001", 2, "A3"), ("C-014", 1, "A0"), ("C-014", 1, "A1")]
    assert all(r["出どころ"] == "AI" for r in ai)
    assert all(r["出どころ"] == "機械" for r in rows if r["節"] != "AI の下読み")
    assert "事情の種類「先方の不在」、次に要る手配「再訪の日程」" in ai[1]["内容"]
    md = report.render_morning(run, lcfg)
    assert "依頼 3 件、検査を通った結果 5 件(うち「判断できない」1 件)、捨てた結果 1 件" in md
    assert "漏れなし" not in md  # 問題なしの答えは件数だけ


def test_machine_facts_do_not_depend_on_review(lcfg):
    """§7.4、受入条件 C11: 下読みが無くても・空でも、機械が決めた事実は1行も減らない。"""
    def machine(run):
        return [r for r in report.morning_rows(run, lcfg) if r[0] != "AI の下読み"]

    base = machine(make_run(reviews=None))
    assert machine(make_run(reviews=())) == base
    assert machine(make_run(reviews=REVIEWS, measurement=MEASURED)) == base
    names = {r[0] for r in base}
    assert {"先に見るもの", "理由つき", "書き漏れ"} <= names
    reasoned = [r for r in base if r[0] == "理由つき"]
    assert len(reasoned) == 1 and "先方の予算がまだ出ていない" in reasoned[0][6]
    assert [r for r in base if r[4] == "H04"]


# ---- 担当コード・投稿者・投稿の時刻を出さない --------------------------------


def test_headers_have_no_author_columns():
    assert report.MORNING_HEADER == ["節", "得意先", "日報の日付", "ブロック", "規則", "欄", "内容", "何日目", "出どころ"]
    assert report.OPEN_ITEMS_HEADER == ["得意先", "種類", "始まった日", "次回予定・期日", "何日目", "主任の扱い", "理由"]
    for name in report.MORNING_HEADER + report.OPEN_ITEMS_HEADER:
        assert not any(w in name for w in ("担当", "投稿", "時刻", "author", "posted"))


def test_outputs_never_carry_author_or_post_time(lcfg, tmp_path):
    run = make_run(reviews=REVIEWS)
    # 日報の行に、ほかの担当のコード(全角を含む)が書かれている場合
    extra = finding("p1200", 1, "M03", "内容", "C-014", D12, OUTCOME_REASONED, "不明",
                    ["内容:不明(理由:T-03 と T-04 に確認中。LOT-1234 は品番)"])
    wide = finding("p1200", 2, "M03", "内容", "C-001", D12, OUTCOME_REASONED, "不明", ["内容:不明(理由:T-05 が同行)"])
    run = replace(run, findings=run.findings + (extra, wide))
    out = report.write_outputs(run, replace(lcfg, paths=replace(lcfg.paths, output=tmp_path)))
    for name in ("morning.csv", "open-items.csv", "run-log.json", "review-request.json"):
        text = (out / name).read_text(encoding="utf-8-sig")
        assert AUTHOR not in text and POSTED_AT not in text and "18:03" not in text, name
    for name in ("morning.csv", "open-items.csv", "run-log.json"):
        text = (out / name).read_text(encoding="utf-8-sig")
        assert "T-0" not in text and "T-0" not in text and "T-0" not in text, name
    md = (out / "morning.md").read_text(encoding="utf-8")
    assert AUTHOR not in md and POSTED_AT not in md
    csv_text = (out / "morning.csv").read_text(encoding="utf-8-sig")
    assert "(担当) と (担当) に確認中" in csv_text
    assert "LOT-1234" in csv_text  # 担当コードの形に似ているだけの語は伏せない
    assert "(担当) が対応" in (out / "open-items.csv").read_text(encoding="utf-8-sig")


def test_post_id_only_for_latest_day_reports_and_only_in_md(lcfg):
    run = make_run()
    md = report.render_morning(run, lcfg)
    assert "〔投稿 p1200〕" in md
    assert "p0900" not in md and "p1100" not in md  # 古い日報・日付の読めない日報には添えない
    csv_text = "\n".join(str(v) for row in report.morning_rows(run, lcfg) for v in row)
    assert "p1200" not in csv_text and "p0900" not in csv_text


# ---- CSV の書き出し ----------------------------------------------------------


def read_csv(path):
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.reader(f))


def test_csv_files_have_bom_and_neutralize_formulas(lcfg, tmp_path):
    run = make_run()
    evil = finding("p1200", 4, "M02", "得意先", "=HYPERLINK(\"http://example.invalid\")", D12, OUTCOME_UNREADABLE, "形が違う")
    plus = finding("p1200", 5, "M03", "@欄", "+81", D12, OUTCOME_REASONED, "不明")
    run = replace(run, findings=run.findings + (evil, plus))
    out = report.write_outputs(run, replace(lcfg, paths=replace(lcfg.paths, output=tmp_path)))
    assert out == tmp_path / "2027-04-13"
    for name in ("morning.csv", "open-items.csv"):
        assert (out / name).read_bytes().startswith(b"\xef\xbb\xbf"), name
    rows = read_csv(out / "morning.csv")
    assert rows[0] == report.MORNING_HEADER
    cells = [c for r in rows[1:] for c in r]
    assert "'=HYPERLINK(\"http://example.invalid\")" in cells and "'+81" in cells and "'@欄" in cells
    assert not any(c.startswith(("=", "+", "-", "@")) for c in cells)
    items = read_csv(out / "open-items.csv")
    assert items[0] == report.OPEN_ITEMS_HEADER
    assert items[1:] == [
        ["C-001", "持ち越し", "2027-03-20", "2027-04-09", "", "保留", "先方の改装が終わるまで待つ"],
        ["C-002", "約束", "", "2027-04-09", "2", "解決", "'=電話で済ませた((担当) が対応)"],
        ["C-005", "持ち越し", "2027-03-01", "2027-03-31", "12", "", ""],
    ]


def test_write_outputs_is_reproducible_and_leaves_no_temp_files(lcfg, tmp_path):
    cfg2 = replace(lcfg, paths=replace(lcfg.paths, output=tmp_path / "out"))
    run = make_run(reviews=REVIEWS, measurement=MEASURED)
    out = report.write_outputs(run, cfg2)
    names = sorted(p.name for p in out.iterdir())
    assert names == ["morning.csv", "morning.md", "open-items.csv", "review-request.json", "run-log.json"]
    first = {n: (out / n).read_bytes() for n in names}
    report.write_outputs(make_run(reviews=REVIEWS, measurement=MEASURED), cfg2)
    assert {n: (out / n).read_bytes() for n in names} == first
    assert sorted(p.name for p in out.iterdir()) == names
    assert json.loads(first["review-request.json"]) == run.request_set.to_dict()
    assert first["morning.md"].decode("utf-8") == report.render_morning(run, cfg2)


# ---- 実行の記録 --------------------------------------------------------------


def test_run_log_has_counts_gate_and_dropped_reviews(lcfg):
    run = make_run(reviews=REVIEWS, dropped_reviews=(
        DroppedReview("p1200#3#dddddddd#A2", "引用が原文に無い"), DroppedReview("", "ファイルが読めない"),
    ))
    log = report.build_run_log(run, lcfg)
    assert log["as_of"] == "2027-04-13" and log["config_hash"] == lcfg.config_hash
    assert log["fetch"] == {"fetched": 5, "partial": False, "reason": "", "new": 1, "edited": 1}
    c = log["counts"]
    assert (c["reports"], c["blocks"], c["skipped_posts"], c["skipped_replies"]) == (2, 4, 2, 1)
    assert log["skipped_replies"] == 1
    assert c["findings"]["M04"] == {"gap": 1, "reasoned": 1} and c["findings"]["M01"] == {"gap": 1}
    assert c["history_findings"]["H01"] == {"new": 1, "continuing": 1, "uncertain": 0}
    assert c["notes"]["reply_rejected"] == 1 and c["open_items"] == 3
    assert c["records"] == {"pending": 1, "sent": 1} and c["unanswered"] == 1
    assert log["gate"] == {"M04": {"open": False, "reasons": ["測定の結果が無い"]}, "M07": {"open": True, "reasons": []}}
    r = log["review"]
    assert (r["imported"], r["requests"], r["passed"], r["abstained"], r["dropped"]) == (True, 3, 5, 1, 2)
    assert r["dropped_items"] == [
        {"request_id": "", "reason": "ファイルが読めない"}, {"request_id": "p1200#3#dddddddd#A2", "reason": "引用が原文に無い"},
    ]
    assert r["dropped_by_reason"] == {"ファイルが読めない": 1, "引用が原文に無い": 1}
    assert r["requests_by_aspect"] == {"A0": 1, "A1": 1, "A3": 1}
    assert log["routing"]["by_rule"]["M07"] == {"author": 1}
    assert log["routing"]["supervisor_reasons"]["理由つきの欄がある"] == 1
    assert log["unanswered"] == ["p0900#1#M06#引き継ぎ#gap"]
    assert log["measurement"] is None
    assert report.build_run_log(make_run(), lcfg)["review"]["imported"] is False


def test_run_log_circumstance_rates_by_rule_and_field(lcfg):
    log = report.build_run_log(make_run(), lcfg)
    by_rule, by_field = log["circumstance"]["by_rule"], log["circumstance"]["by_field"]
    # ■2(C-001)は理由つきの欄があり、本文に「不在」がある。候補は M03 状態 の1件
    assert by_rule["M03"] == {
        "candidates": 1, "reasoned": 1, "circumstance_word": 1, "reasoned_rate": 1.0, "circumstance_word_rate": 1.0,
    }
    assert by_rule["M04"]["candidates"] == 1 and by_rule["M04"]["reasoned"] == 0 and by_rule["M04"]["circumstance_word_rate"] == 0.0
    assert set(by_rule) == {"M03", "M04", "M06", "M07"}  # 書き漏れでない判定と M01 は候補に入らない
    assert by_field["状態"]["reasoned_rate"] == 1.0 and by_field["金額"]["candidates"] == 1


def test_run_log_carries_no_body_text_quotes_or_author(lcfg):
    run = make_run(reviews=REVIEWS, measurement=MEASURED)
    text = json.dumps(report.build_run_log(run, lcfg), ensure_ascii=False)
    for secret in (SECRET_BODY, "これから相談", "値引きの相談", "先方の予算", AUTHOR, POSTED_AT, "見積書を送る"):
        assert secret not in text, secret
    m = report.build_run_log(run, lcfg)["measurement"]
    assert m == {"config_hash": "h", "source": "own", "with_review": True, "matches_config": False,
                 "review_checked": 40, "review_wrong": 3}
