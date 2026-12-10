"""状態(§9)。遷移の表(§9.2)を1行ずつ、宛先を閉じたら消すこと、鍵、保持を確かめる。データはすべて架空。"""

import sqlite3
from dataclasses import replace
from datetime import date

import pytest

from handover_check.bizdays import Calendar
from handover_check.model import (
    DEST_AUTHOR,
    DEST_HOLD,
    DEST_SUPERVISOR,
    OUTCOME_UNREADABLE,
    ST_PENDING,
    ST_RESOLVED,
    ST_SENT,
    ST_SUPERVISOR,
    ST_VOID,
    Dispute,
    InputError,
    Message,
    Post,
    RouteDecision,
)
from handover_check.state import Cursor, State, StateError
from test_routing import MON, PLAIN, TUE, mk_block, mk_finding, mk_report

WED, THU, FRI = date(2027, 4, 14), date(2027, 4, 15), date(2027, 4, 16)
CAL = Calendar()


@pytest.fixture
def st(tmp_path):
    with State(tmp_path / "state" / "handover.sqlite3") as s:
        yield s


def decisions(findings, dest):
    return {f.ident: RouteDecision(f.ident, dest) for f in findings}


def sync(st, findings, dest=DEST_AUTHOR, reports=None, as_of=TUE):
    reports = [mk_report()] if reports is None else reports
    return st.sync_findings(findings, decisions(findings, dest), reports, as_of)


def status_of(st, f):
    return {r.ident: r.status for r in st.records()}.get(f.ident)


def message(findings, post_id="p1", author="T-01"):
    return Message(post_id, author, MON, "文面", tuple(f.ident for f in findings))


def sent_finding(st, f=None, sent_on=TUE):
    f = f or mk_finding()
    sync(st, [f])
    st.record_sent(message([f]), sent_on)
    return f


# ---- 鍵(§9.3)と作り直し ----


def test_new_state_is_created_and_locked(tmp_path):
    path = tmp_path / "s" / "h.sqlite3"
    with State(path) as s:
        assert s.created and s.is_locked()
        s.unlock()
        assert not s.is_locked()
    with State(path) as s:
        assert not s.created and not s.is_locked()  # 外した鍵は、開き直しても外れたまま


def test_rebuilt_state_is_locked_again(tmp_path):
    path = tmp_path / "h.sqlite3"
    with State(path) as s:
        s.unlock()
    path.unlink()  # 消えた後の組み立て直し
    with State(path) as s:
        assert s.created and s.is_locked()


def test_empty_file_counts_as_new(tmp_path):
    path = tmp_path / "h.sqlite3"
    path.write_bytes(b"")
    with State(path) as s:
        assert s.created and s.is_locked()


def test_lock_stays_until_unlock_across_reopen(tmp_path):
    path = tmp_path / "h.sqlite3"
    State(path).close()
    with State(path) as s:
        assert not s.created and s.is_locked()


@pytest.mark.parametrize("content", ["broken", "other_db"])
def test_wrong_file_is_an_input_error_in_japanese(tmp_path, content):
    path = tmp_path / "h.sqlite3"
    if content == "broken":
        path.write_bytes(b"this is not a database at all" * 50)
    else:
        db = sqlite3.connect(path)
        db.execute("CREATE TABLE something (x)")
        db.commit()
        db.close()
    with pytest.raises(StateError) as e:
        State(path)
    assert isinstance(e.value, InputError)
    assert "状態のファイル" in str(e.value) and "[paths] state" in str(e.value)


# ---- 投稿の写しと取得の印 ----


def test_upsert_posts_reports_new_and_edited(st):
    a = Post("p1", "T-01", "2027-04-12T18:00:00", "訪問日報 2027-04-12", 1, None)
    b = Post("p2", "T-01", "2027-04-12T18:05:00", "訂正 ■1", 0, "p1")
    assert st.upsert_posts([a, b]) == (("p1", "p2"), ())
    assert st.upsert_posts([a, b]) == ((), ())  # 同じ本文なら何も変わらない
    edited = replace(a, text="訪問日報 2027-04-12\n■1 得意先:C-001")
    assert st.upsert_posts([edited]) == ((), ("p1",))
    assert st.all_posts() == [edited, b]


def test_all_posts_order_is_posted_at_then_id(st):
    posts = [Post("b", "T-01", "2027-04-12T18:00:00", "x"), Post("a", "T-02", "2027-04-12T18:00:00", "y"),
             Post("c", "T-01", "2027-04-11T09:00:00", "z")]
    st.upsert_posts(posts)
    assert [p.id for p in st.all_posts()] == ["c", "a", "b"]


def test_cursor_round_trip(st):
    assert st.get_cursor() is None
    st.set_cursor(Cursor("opaque-1", "2027-04-12T18:00:00", "p9"))
    assert st.get_cursor() == Cursor("opaque-1", "2027-04-12T18:00:00", "p9")
    st.set_cursor(Cursor(None, "2027-04-13T08:00:00", "p10"))
    assert st.get_cursor() == Cursor(None, "2027-04-13T08:00:00", "p10")


def test_imported_request_set_round_trip(st):
    assert st.imported_request_set() is None
    st.set_imported_request_set("abc")
    assert st.imported_request_set() == "abc"


# ---- 遷移の表(§9.2)を1行ずつ ----


def test_row1_new_finding_for_author_becomes_pending(st):
    f = mk_finding()
    (rec,) = sync(st, [f])
    assert rec.ident == f.ident and rec.status == ST_PENDING
    assert rec.first_seen == TUE and rec.sent_on is None and rec.closed_on is None
    assert rec.customer == "C-001" and rec.report_date == MON
    assert st.recipient(f.ident) == "T-01"


def test_row2_new_finding_for_supervisor(st):
    f = mk_finding()
    (rec,) = sync(st, [f], DEST_SUPERVISOR)
    assert rec.status == ST_SUPERVISOR and rec.closed_on == TUE
    assert st.recipient(f.ident) is None


def test_row2_and_row8_pending_moves_to_supervisor_when_destination_changes(st):
    f = mk_finding()
    sync(st, [f])
    (rec,) = sync(st, [f], DEST_SUPERVISOR, as_of=WED)
    assert rec.status == ST_SUPERVISOR and rec.closed_on == WED and rec.first_seen == TUE
    assert st.recipient(f.ident) is None  # 閉じたら宛先を消す


def test_row3_send_moves_pending_to_sent(st):
    f = sent_finding(st, sent_on=TUE)
    (rec,) = st.records()
    assert rec.status == ST_SENT and rec.sent_on == TUE
    assert st.recipient(f.ident) == "T-01"  # 本人に確認中のあいだは持つ
    assert st.sent_count("p1") == 1


@pytest.mark.parametrize("before", [ST_PENDING, ST_SENT, ST_SUPERVISOR])
def test_row4_gone_from_check_becomes_resolved(st, before):
    f = mk_finding()
    if before == ST_SENT:
        sent_finding(st, f)
    else:
        sync(st, [f], DEST_AUTHOR if before == ST_PENDING else DEST_SUPERVISOR)
    assert status_of(st, f) == before
    (rec,) = sync(st, [], as_of=WED)
    assert rec.status == ST_RESOLVED and rec.closed_on == WED
    assert st.recipient(f.ident) is None


@pytest.mark.parametrize("before", [ST_PENDING, ST_SENT, ST_SUPERVISOR, ST_RESOLVED])
@pytest.mark.parametrize("how", ["voided", "report_gone", "block_gone"])
def test_row5_voided_block_or_missing_report_becomes_void(st, before, how):
    f = mk_finding()
    if before == ST_SENT:
        sent_finding(st, f)
    else:
        sync(st, [f], DEST_AUTHOR if before == ST_PENDING else DEST_SUPERVISOR)
    if before == ST_RESOLVED:
        sync(st, [])
    assert status_of(st, f) == before
    reports = {
        "voided": [mk_report(blocks=[replace(mk_block(1, PLAIN), voided=True, void_reason="訪問していない")])],
        "report_gone": [],
        "block_gone": [mk_report(blocks=[mk_block(2, PLAIN)])],
    }[how]
    (rec,) = sync(st, [], reports=reports, as_of=WED)
    assert rec.status == ST_VOID and rec.closed_on == WED
    assert st.recipient(f.ident) is None


def test_void_stays_void(st):
    f = mk_finding()
    sync(st, [f])
    sync(st, [], reports=[])
    (rec,) = sync(st, [], as_of=THU)
    assert rec.status == ST_VOID and rec.closed_on == TUE


def test_row6_sent_and_still_there_stays_sent_and_shows_as_unanswered(st):
    f = sent_finding(st, sent_on=TUE)
    sync(st, [f], as_of=THU)
    assert status_of(st, f) == ST_SENT
    # 見本は 2 営業日。木曜はちょうど 2(まだ)、金曜で過ぎる
    assert st.unanswered(THU, CAL, 2) == ()
    sync(st, [f], as_of=FRI)
    assert st.unanswered(FRI, CAL, 2) == (f.ident,)
    assert status_of(st, f) == ST_SENT and st.sent_count("p1") == 1  # 再送しない


def test_row6_unanswered_counts_business_days(st):
    f = sent_finding(st, sent_on=FRI)
    assert st.unanswered(date(2027, 4, 20), CAL, 2) == ()  # 土日を数えない: 月・火で 2
    assert st.unanswered(date(2027, 4, 21), CAL, 2) == (f.ident,)
    holiday = Calendar(frozenset({date(2027, 4, 20)}))
    assert st.unanswered(date(2027, 4, 21), holiday, 2) == ()


def test_unanswered_ignores_resolved(st):
    f = sent_finding(st, sent_on=TUE)
    sync(st, [], as_of=FRI)
    assert st.unanswered(FRI, CAL, 2) == ()


def test_row7_dispute_moves_sent_to_supervisor_and_counts_by_rule(st):
    f = sent_finding(st)
    dp = Dispute("p1", 1, "引き継ぎ", "r1", MON)
    assert st.apply_disputes([dp], WED) == ()
    (rec,) = st.records()
    assert rec.status == ST_SUPERVISOR and rec.closed_on == WED and rec.sent_on == TUE
    assert st.recipient(f.ident) is None
    assert st.dispute_counts() == {"M06": 1}
    # 同じ返信は、次の実行でまた渡されても1回だけ数え、反映できなかった返信にもしない
    assert st.apply_disputes([dp], THU) == ()
    assert st.dispute_counts() == {"M06": 1}


def test_row7_disputed_finding_never_returns_to_author(st):
    f = sent_finding(st)
    st.apply_disputes([Dispute("p1", 1, "引き継ぎ", "r1", MON)], WED)
    sync(st, [f], DEST_AUTHOR, as_of=THU)
    assert status_of(st, f) == ST_SUPERVISOR
    sync(st, [], as_of=THU)
    sync(st, [f], DEST_AUTHOR, as_of=FRI)  # いちど消えて、また出ても
    assert status_of(st, f) == ST_SUPERVISOR and st.recipient(f.ident) is None


@pytest.mark.parametrize("before", ["none", ST_PENDING, ST_SUPERVISOR, "other_field", "other_block"])
def test_dispute_without_a_sent_finding_is_returned(st, before):
    f = mk_finding()
    if before == ST_PENDING:
        sync(st, [f])
    elif before == ST_SUPERVISOR:
        sync(st, [f], DEST_SUPERVISOR)
    elif before in ("other_field", "other_block"):
        sent_finding(st, f)
    dp = Dispute("p1", 2 if before == "other_block" else 1, "約束" if before == "other_field" else "引き継ぎ", "r1", MON)
    assert st.apply_disputes([dp], WED) == (dp,)
    assert st.dispute_counts() == {}
    # 送った指摘が無い申し出は、実行のたびに返す(主任の一覧に載せ続けるため)
    assert st.apply_disputes([dp], THU) == (dp,)


def test_dispute_counts_are_per_rule_not_per_author(st):
    f1 = mk_finding()
    f2 = mk_finding(post_id="p2")
    f3 = mk_finding(post_id="p2", rule="M03", field="約束")
    reports = [mk_report(), mk_report("p2", author="T-02")]
    sync(st, [f1, f2, f3], reports=reports)
    st.record_sent(message([f1]), TUE)
    st.record_sent(message([f2, f3], "p2", "T-02"), TUE)
    st.apply_disputes([Dispute("p1", 1, "引き継ぎ", "r1"), Dispute("p2", 1, "引き継ぎ", "r2"),
                       Dispute("p2", 1, "約束", "r3")], WED)
    assert st.dispute_counts() == {"M03": 1, "M06": 2}
    cols = [r[1] for r in sqlite3.connect(st.path).execute("PRAGMA table_info(dispute_counts)")]
    assert cols == ["reply_id", "rule"]


def test_sent_stays_sent_when_destination_changes_to_supervisor(st):
    f = sent_finding(st)
    sync(st, [f], DEST_SUPERVISOR, as_of=WED)
    (rec,) = st.records()
    assert rec.status == ST_SENT and rec.sent_on == TUE


@pytest.mark.parametrize("dest", [DEST_AUTHOR, DEST_SUPERVISOR])
def test_row9_sent_key_that_reappears_is_never_pending_again(st, dest):
    # §9.2 の表は「届け先に従う」だが、§8.5「同じ鍵の指摘は二度と送らない」と食い違う。送らない側に倒す(報告の deviations)
    f = sent_finding(st)
    sync(st, [], as_of=WED)
    assert status_of(st, f) == ST_RESOLVED
    (rec,) = sync(st, [f], dest, as_of=THU)
    assert (rec.status, rec.pin) == (ST_SUPERVISOR, "reappeared") and rec.first_seen == TUE
    assert st.sent_count("p1") == 1  # 送った回数は引き継ぐ
    assert st.recipient(f.ident) is None
    # もう一度消えて、また出ても同じ
    sync(st, [], as_of=THU)
    (rec,) = sync(st, [f], DEST_AUTHOR, as_of=THU)
    assert rec.status == ST_SUPERVISOR


def test_row9_unsent_key_that_reappears_follows_destination(st):
    # 送っていない鍵は、また出たら届け先に従う(§9.2)
    f = mk_finding()
    sync(st, [f], DEST_AUTHOR)
    sync(st, [], as_of=WED)
    assert status_of(st, f) == ST_RESOLVED
    (rec,) = sync(st, [f], DEST_AUTHOR, as_of=THU)
    assert rec.status == ST_PENDING and st.recipient(f.ident) == "T-01"


def test_supervisor_by_routing_returns_to_pending_after_review_import(st):
    # 下読みを取り込む前の実行で主任に落ちた指摘は、取り込みの後に届け先が本人なら pending になる(報告の deviations)
    f = mk_finding()
    sync(st, [f], DEST_SUPERVISOR)
    (rec,) = sync(st, [f], DEST_AUTHOR)
    assert rec.status == ST_PENDING and rec.closed_on is None and st.recipient(f.ident) == "T-01"


def test_hold_keeps_current_status_and_creates_no_row(st):
    f, g = mk_finding(), mk_finding(rule="M03", field="約束")
    assert sync(st, [f], DEST_HOLD) == ()
    sync(st, [g])
    sync(st, [f, g], DEST_HOLD, as_of=WED)
    assert status_of(st, f) is None and status_of(st, g) == ST_PENDING
    assert st.recipient(g.ident) == "T-01"


def test_missing_decision_or_missing_report_falls_to_supervisor(st):
    f, g = mk_finding(), mk_finding(post_id="p9")
    recs = st.sync_findings([f, g], {g.ident: RouteDecision(g.ident, DEST_AUTHOR)}, [mk_report()], TUE)
    assert {r.status for r in recs} == {ST_SUPERVISOR}
    assert st.recipient(g.ident) is None


def test_only_m02_to_m07_are_kept_and_outcome_separates_rows(st):
    from handover_check.model import Finding, OUTCOME_GAP

    m01 = Finding("", 0, "M01", "2027-04-12", "C-001", None, OUTCOME_GAP, "記録が無い")
    gap = mk_finding(rule="M05", field="品目")
    unreadable = mk_finding(rule="M05", field="品目", outcome=OUTCOME_UNREADABLE)
    d = {gap.ident: RouteDecision(gap.ident, DEST_AUTHOR),
         unreadable.ident: RouteDecision(unreadable.ident, DEST_SUPERVISOR),
         m01.ident: RouteDecision(m01.ident, DEST_SUPERVISOR)}
    recs = st.sync_findings([m01, gap, unreadable], d, [mk_report()], TUE)
    assert {r.ident: r.status for r in recs} == {gap.ident: ST_PENDING, unreadable.ident: ST_SUPERVISOR}


def test_records_filter_by_status(st):
    f, g = mk_finding(), mk_finding(rule="M03", field="約束")
    st.sync_findings([f, g], {f.ident: RouteDecision(f.ident, DEST_AUTHOR),
                              g.ident: RouteDecision(g.ident, DEST_SUPERVISOR)}, [mk_report()], TUE)
    assert [r.ident for r in st.records(ST_PENDING)] == [f.ident]
    assert [r.ident for r in st.records(ST_SUPERVISOR)] == [g.ident]
    assert len(st.records()) == 2


# ---- 宛先(§9.1) ----


def test_findings_table_has_no_author_column_and_recipients_only_while_open(st):
    f, g = mk_finding(), mk_finding(rule="M03", field="約束")
    sync(st, [f, g])
    db = sqlite3.connect(st.path)
    cols = {r[1] for r in db.execute("PRAGMA table_info(findings)")}
    assert not cols & {"author", "posted_at", "recipient"}
    assert db.execute("SELECT COUNT(*) FROM recipients").fetchone()[0] == 2
    st.record_sent(message([f]), TUE)
    sync(st, [f], as_of=WED)  # g は出なくなった
    assert db.execute("SELECT rule, author FROM recipients").fetchall() == [("M06", "T-01")]
    sync(st, [], as_of=THU)
    assert db.execute("SELECT COUNT(*) FROM recipients").fetchone()[0] == 0
    # 履歴の行のどこにも担当コードが残らない
    assert "T-01" not in repr(db.execute("SELECT * FROM findings").fetchall())
    db.close()


def test_to_supervisor_moves_only_pending_and_is_sticky(st):
    f = mk_finding()
    g = sent_finding(st, mk_finding(rule="M03", field="約束"))
    sync(st, [f, g])
    st.to_supervisor([f.ident, g.ident], WED)
    assert status_of(st, f) == ST_SUPERVISOR and status_of(st, g) == ST_SENT
    assert st.recipient(f.ident) is None
    sync(st, [f, g], DEST_AUTHOR, as_of=THU)
    assert status_of(st, f) == ST_SUPERVISOR  # 上限で主任に回したものは、本人あてに戻さない


def test_record_sent_numbers_messages_per_report_and_skips_non_pending(st):
    f, g = mk_finding(), mk_finding(rule="M03", field="約束")
    sync(st, [f])
    assert st.sent_count("p1") == 0
    assert st.record_sent(message([f]), TUE) == 1
    sync(st, [f, g], as_of=WED)
    assert st.record_sent(message([g]), WED) == 2
    assert st.sent_count("p1") == 2 and st.sent_count("p2") == 0
    recs = {r.ident: r for r in st.records()}
    assert recs[f.ident].sent_on == TUE and recs[g.ident].sent_on == WED


# ---- 保持(§9.4) ----


def test_purge_removes_only_older_than_retention(st):
    as_of = date(2027, 8, 10)  # 120 日前は 2027-04-12
    st.upsert_posts([
        Post("old", "T-01", "2027-04-11T18:00:00", "古い"),
        Post("edge", "T-01", "2027-04-12T00:00:00", "ちょうど"),
        Post("new", "T-01", "2027-08-09T18:00:00", "新しい"),
    ])
    old = mk_finding(post_id="old", day=date(2027, 4, 11))
    edge = mk_finding(post_id="edge", day=MON)
    reports = [mk_report("old", date(2027, 4, 11)), mk_report("edge", MON)]
    sync(st, [old, edge], reports=reports, as_of=MON)
    st.record_sent(message([old], "old"), MON)
    assert st.purge(as_of, 120)[:2] == (1, 1)
    assert [p.id for p in st.all_posts()] == ["edge", "new"]
    assert [r.ident for r in st.records()] == [edge.ident]
    assert st.recipient(old.ident) is None and st.recipient(edge.ident) == "T-01"
    assert st.sent_count("old") == 0
    assert st.purge(as_of, 120)[:2] == (0, 0)


def test_purge_keeps_dispute_counts(st):
    sent_finding(st)
    st.apply_disputes([Dispute("p1", 1, "引き継ぎ", "r1", MON)], WED)
    st.purge(date(2028, 4, 1), 120)
    assert st.records() == () and st.dispute_counts() == {"M06": 1}


def test_state_survives_reopen(tmp_path):
    path = tmp_path / "h.sqlite3"
    f = mk_finding()
    with State(path) as s:
        sync(s, [f])
        s.record_sent(message([f]), TUE)
    with State(path) as s:
        assert status_of(s, f) == ST_SENT and s.sent_count("p1") == 1 and s.recipient(f.ident) == "T-01"
