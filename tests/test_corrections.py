"""parse: 出し直し(§4)。返信で訂正・追加・取消・誤りを伝える。データはすべて架空。"""

import pytest

from handover_check.model import NOTE_EDITED, NOTE_REPLY_REJECTED, Dispute, Post
from handover_check.parse import build_reports

REPORT = """訪問日報 2027-04-12 担当:T-07
■1 得意先:C-014
種別:商談
状態:見積もり待ち
内容:洗剤の切り替えの相談。
金額:見積 123,000円
■2 得意先:C-027
種別:定例
状態:完了
"""


def post(pid, text, author="T-07", at="2027-04-12T18:00:00", reply_to=None):
    return Post(id=pid, author=author, posted_at=at, text=text, reply_to=reply_to)


def reply(pid, text, at="2027-04-12T19:00:00", author="T-07", to="p1"):
    return post(pid, text, author=author, at=at, reply_to=to)


def run(cfg, *replies, **kw):
    result = build_reports([post("p1", REPORT), *replies], cfg, **kw)
    (report,) = result.reports
    return report, result


def rejected(result):
    return [(n.block, n.reason) for n in result.notes if n.kind == NOTE_REPLY_REJECTED]


# ---- 訂正 -----------------------------------------------------------------------


def test_edit_replaces_whole_block(cfg):
    report, result = run(cfg, reply("r1", "訂正　■１\n種別:商談\n状態:返事待ち\n金額：受注　５０，０００円\n"))
    b = report.block(1)
    assert [f.name for f in b.fields] == ["種別", "状態", "金額"]  # 内容は書かれなかったので無くなる
    assert b.get("金額").value == "受注 50,000円"
    assert b.customer == "C-014" and b.ordinal == 1
    # 本文は「元の見出しの行+訂正の2行目以降」。前処理はかけない
    assert b.block_text == "■1 得意先:C-014\n種別:商談\n状態:返事待ち\n金額：受注　５０，０００円"
    assert report.block(2).get("状態").raw == "完了"
    assert result.notes == () and result.skipped_replies == 0


def test_edit_can_change_customer(cfg):
    report, _ = run(cfg, reply("r1", "訂正 ■2\n得意先:Ｃ-００１\n種別:定例\n"))
    b = report.block(2)
    assert (b.customer, b.customer_raw) == ("C-001", "Ｃ-００１")
    assert [f.name for f in b.fields] == ["種別"]


def test_edit_with_only_customer_line(cfg):
    report, result = run(cfg, reply("r1", "訂正 ■2\n得意先:C-001\n"))
    assert report.block(2).customer == "C-001" and report.block(2).fields == ()
    assert result.notes == ()


def test_edits_apply_in_posted_order_not_input_order(cfg):
    late = reply("r2", "訂正 ■2\n状態:返事待ち\n", at="2027-04-12T20:00:00")
    early = reply("r9", "訂正 ■2\n状態:社内確認中\n", at="2027-04-12T19:00:00")
    report, _ = run(cfg, late, early)
    assert report.block(2).get("状態").raw == "返事待ち"
    same_time = [reply("rb", "訂正 ■2\n状態:返事待ち\n"), reply("ra", "訂正 ■2\n状態:社内確認中\n")]
    report, _ = run(cfg, *same_time)
    assert report.block(2).get("状態").raw == "返事待ち"  # 時刻が同じなら id の昇順


def test_original_post_is_not_rewritten(cfg):
    original = post("p1", REPORT)
    build_reports([original, reply("r1", "訂正 ■1\n種別:定例\n")], cfg)
    assert original.text == REPORT


def test_case25_edit_of_missing_block(cfg, d):
    report, result = run(cfg, reply("r1", "訂正 ■9\n種別:定例\n"))
    assert [b.number for b in report.blocks] == [1, 2]
    (n,) = result.notes
    assert (n.kind, n.post_id, n.block, n.reason, n.report_date) == (
        NOTE_REPLY_REJECTED, "p1", 9, "番号のブロックが無い", d("2027-04-12"))
    assert result.skipped_replies == 0


def test_edit_with_empty_body(cfg):
    for text in ("訂正 ■1", "訂正 ■1\n\n  \n", "訂正 ■1\nすみません、あとで直します\n"):
        report, result = run(cfg, reply("r1", text))
        assert rejected(result) == [(1, "訂正の2行目以降が空")], text
        assert report.block(1).get("金額") is not None, text


def test_edit_with_heading_in_body(cfg):
    report, result = run(cfg, reply("r1", "訂正 ■1\n種別:定例\n■2 得意先:C-001\n種別:苦情\n"))
    assert rejected(result) == [(1, "2行目以降に見出し(■)がある")]
    assert report.block(1).get("種別").raw == "商談" and report.block(2).customer == "C-027"


def test_edit_with_two_customer_lines(cfg):
    _, result = run(cfg, reply("r1", "訂正 ■1\n得意先:C-001\n得意先:C-002\n種別:定例\n"))
    assert rejected(result) == [(1, "得意先の行が2つある")]


# ---- 追加 -----------------------------------------------------------------------


def test_add_next_number(cfg):
    report, result = run(cfg, reply("r1", "追加 ■3\n得意先:C-001\n種別:苦情\n内容:納品の箱がつぶれていた。\n"))
    b = report.block(3)
    assert (b.number, b.ordinal, b.customer) == (3, 3, "C-001")
    assert [f.name for f in b.fields] == ["種別", "内容"]
    assert b.block_text == "■3 得意先:C-001\n得意先:C-001\n種別:苦情\n内容:納品の箱がつぶれていた。"
    assert b.checkable and result.notes == ()


def test_add_without_customer_line_leaves_customer_missing(cfg):
    report, _ = run(cfg, reply("r1", "追加 ■3\n種別:定例\n"))
    assert report.block(3).customer is None and report.block(3).block_text == "■3\n種別:定例"


def test_case27_add_with_wrong_number(cfg):
    report, result = run(cfg, reply("r1", "追加 ■5\n得意先:C-001\n種別:定例\n"))
    assert [b.number for b in report.blocks] == [1, 2]
    assert rejected(result) == [(5, "番号が合わない追加")]


def test_add_existing_number_and_empty_body(cfg):
    _, result = run(
        cfg,
        reply("r1", "追加 ■2\n得意先:C-001\n", at="2027-04-12T19:00:00"),
        reply("r2", "追加 ■3\n", at="2027-04-12T19:01:00"),
    )
    assert rejected(result) == [(2, "番号が合わない追加"), (3, "追加の2行目以降が空")]


def test_add_counts_voided_blocks_for_the_next_number(cfg):
    report, result = run(
        cfg,
        reply("r1", "取消 ■2(理由:訪問していない)", at="2027-04-12T19:00:00"),
        reply("r2", "追加 ■2\n得意先:C-001\n種別:定例\n", at="2027-04-12T19:01:00"),
        reply("r3", "追加 ■3\n得意先:C-001\n種別:定例\n", at="2027-04-12T19:02:00"),
    )
    assert rejected(result) == [(2, "番号が合わない追加")]
    assert [(b.number, b.voided) for b in report.blocks] == [(1, False), (2, True), (3, False)]


# ---- 取消 -----------------------------------------------------------------------


def test_void_with_reason(cfg):
    report, result = run(cfg, reply("r1", "取消　■２（理由：入力の誤り。訪問していない）"))
    b = report.block(2)
    assert b.voided and b.void_reason == "入力の誤り。訪問していない" and not b.checkable
    assert not report.block(1).voided and result.notes == ()


@pytest.mark.parametrize("text", ["取消 ■2", "取消 ■2(理由:…)", "取消 ■2(理由:)", "取消 ■2 まちがえました"])
def test_void_without_reason(cfg, text):
    report, result = run(cfg, reply("r1", text))
    assert not report.block(2).voided
    assert rejected(result) == [(2, "取消に理由が無い")]


def test_void_missing_block_and_void_twice(cfg):
    report, result = run(
        cfg,
        reply("r1", "取消 ■7(理由:まちがい)", at="2027-04-12T19:00:00"),
        reply("r2", "取消 ■2(理由:まちがい)", at="2027-04-12T19:01:00"),
        reply("r3", "取消 ■2(理由:もう一度)", at="2027-04-12T19:02:00"),
    )
    assert rejected(result) == [(7, "番号のブロックが無い"), (2, "取消済みのブロックへの取消")]
    assert report.block(2).void_reason == "まちがい"


def test_edit_and_dispute_of_voided_block(cfg):
    report, result = run(
        cfg,
        reply("r1", "取消 ■2(理由:まちがい)", at="2027-04-12T19:00:00"),
        reply("r2", "訂正 ■2\n種別:定例\n", at="2027-04-12T19:01:00"),
        reply("r3", "誤り ■2 状態", at="2027-04-12T19:02:00"),
    )
    assert rejected(result) == [(2, "取消済みのブロックへの訂正"), (2, "取消済みのブロックへの誤り")]
    assert result.disputes == () and report.block(2).voided
    assert all(n.customer == "C-027" for n in result.notes)


def test_voided_unreadable_reference_makes_no_block_note(cfg):
    text = REPORT + "■3 得意先:C-001\n参照:T-05 ■1\n"
    result = build_reports([post("p1", text), reply("r1", "取消 ■3(理由:同行していない)")], cfg)
    # 取消の前は「参照先が無い」になるはずのブロック。取消されたら主任の一覧に出さない
    assert result.reports[0].block(3).voided and result.notes == ()


# ---- 誤り -----------------------------------------------------------------------


def test_dispute_is_returned(cfg, d):
    _, result = run(
        cfg,
        reply("r1", "誤り ■1 金額", at="2027-04-12T19:00:00"),
        reply("r2", "誤り■2　引継ぎ", at="2027-04-12T19:01:00"),
        reply("r3", "誤り ■2 得意先", at="2027-04-12T19:02:00"),
    )
    assert result.disputes == (
        Dispute("p1", 1, "金額", "r1", d("2027-04-12")),
        Dispute("p1", 2, "引き継ぎ", "r2", d("2027-04-12")),
        Dispute("p1", 2, "得意先", "r3", d("2027-04-12")),
    )
    assert result.notes == ()


def test_dispute_that_cannot_be_used(cfg):
    _, result = run(
        cfg,
        reply("r1", "誤り ■9 金額", at="2027-04-12T19:00:00"),
        reply("r2", "誤り ■1", at="2027-04-12T19:01:00"),
        reply("r3", "誤り ■1 値段", at="2027-04-12T19:02:00"),
    )
    assert result.disputes == ()
    assert rejected(result) == [(9, "番号のブロックが無い"), (1, "欄の名前が読めない"), (1, "欄の名前が読めない")]


# ---- 読み飛ばし(§4.2、§4.6) -------------------------------------------------------


def test_case26_reply_from_someone_else_is_skipped(cfg):
    report, result = run(cfg, reply("r1", "訂正 ■1\n種別:定例\n", author="T-03"))
    assert report.block(1).get("種別").raw == "商談"
    assert result.skipped_replies == 1 and result.notes == ()


def test_replies_that_are_not_operations_are_counted(cfg):
    chat = post("c1", "来週の予定です", author="T-07", at="2027-04-12T17:00:00")
    report, result = run(
        cfg,
        chat,
        reply("r1", "了解です。ありがとうございます"),
        reply("r2", "訂正します\n種別:定例\n"),
        reply("r3", "訂正 ■1\n種別:定例\n", to="c1"),  # 雑談への返信
        reply("r4", "訂正 ■1\n種別:定例\n", to="r1"),  # 返信への返信(親が日報でない)
        reply("r5", "訂正 ■1\n種別:定例\n", to="nowhere"),
        reply("r6", "訪問日報 2027-04-12 担当:T-07\n■1 得意先:C-001\n"),  # 返信は日報にならない
    )
    assert result.skipped_replies == 6 and result.skipped_posts == 1
    assert report.block(1).get("種別").raw == "商談" and result.notes == ()


def test_opening_with_unreadable_number_goes_to_supervisor(cfg):
    _, result = run(
        cfg,
        reply("r1", "訂正 ■一\n種別:定例\n", at="2027-04-12T19:00:00"),
        reply("r2", "訂正 ■1 ■2\n種別:定例\n", at="2027-04-12T19:01:00"),
        reply("r3", "追加 ■0\n種別:定例\n", at="2027-04-12T19:02:00"),
    )
    assert [r for _, r in rejected(result)] == ["ブロックの番号が読めない"] * 3


def test_reply_to_unreadable_report(cfg):
    bad = post("p9", "訪問日報 来週 担当:T-07\n■1 得意先:C-001\n")
    result = build_reports([
        bad,
        reply("r1", "訂正 ■1\n種別:定例\n", to="p9"),
        reply("r2", "訂正 ■1\n種別:定例\n", to="p9", author="T-03"),
    ], cfg)
    assert result.reports == () and result.skipped_replies == 1
    assert [(n.post_id, n.reason) for n in result.notes if n.kind == NOTE_REPLY_REJECTED] == [
        ("p9", "返信先の日報が読めなかった")]


def test_notes_and_disputes_carry_no_author_code_or_text(cfg):
    _, result = run(
        cfg,
        reply("r1", "訂正 ■9\n内容:店長の話では来月から。\n", at="2027-04-12T19:00:00"),
        reply("r2", "取消 ■1", at="2027-04-12T19:01:00"),
    )
    assert len(result.notes) == 2
    for n in result.notes:
        assert "T-07" not in n.reason and "店長" not in n.reason


# ---- 編集された返信(§4.5) ---------------------------------------------------------


def test_edited_reply_is_applied_and_noted(cfg, d):
    report, result = run(cfg, reply("r1", "訂正 ■2\n状態:返事待ち\n"), edited_ids=["r1"])
    assert report.block(2).get("状態").raw == "返事待ち"
    (n,) = result.notes
    assert (n.kind, n.post_id, n.reason, n.report_date) == (NOTE_EDITED, "p1", "返信が編集された", d("2027-04-12"))


def test_reference_is_checked_after_corrections(cfg):
    other = post("p3", "訪問日報 2027-04-12 担当:T-03\n■1 得意先:C-001\n種別:定例\n", author="T-03")
    posts = [post("p1", REPORT + "■3 得意先:C-014\n参照:T-03 ■1\n"), other]
    assert build_reports(posts, cfg).reports[0].blocks[2].unreadable == "参照先が無い"
    fixed = build_reports([*posts, reply("r1", "訂正 ■3\n得意先:C-001\n参照:T-03 ■1\n")], cfg)
    b = fixed.reports[0].block(3)
    assert b.reference is not None and b.unreadable == "" and fixed.notes == ()
    # 相手が取消されたら、参照は有効でなくなる
    gone = build_reports([*posts, reply("r1", "訂正 ■3\n得意先:C-001\n参照:T-03 ■1\n"),
                          reply("r2", "取消 ■1(理由:訪問していない)", author="T-03", to="p3")], cfg)
    assert gone.reports[0].blocks[2].unreadable == "参照先が無い"
