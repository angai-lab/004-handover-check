"""得意先ごとの履歴の点検 H01〜H04(§6.8〜§6.15)。境界の日・主任の処理・取得が途中の印。

入力は Report を直接組み立てる。データはすべて架空。2027-04-12 は月曜。
"""

from datetime import date

from handover_check import model as m
from handover_check.history import check_history
from handover_check.ledgers import OpeningItem, SupervisorAction

from test_rules import make_block, make_ledgers, make_report


def D(text):
    return date.fromisoformat(text)


def visit(cfg, post_id, day, customer="C-001", *, status="返事待ち", handover="次回未定(理由:先方の会議の結果を待つ)",
          kind="定例", promises=("なし",), number=1, author="T-01", posted_at=None, **kw):
    """1ブロックの日報。handover は引き継ぎの欄の値。"""
    lines = [f"種別:{kind}", f"状態:{status}", "内容:打ち合わせをした。", *[f"約束:{p}" for p in promises], f"引き継ぎ:{handover}"]
    return make_report(post_id, D(day), author, make_block(cfg, number, customer, lines, **kw), posted_at=posted_at)


def check(cfg, reports, as_of, **kw):
    partial = kw.pop("fetch_partial", False)
    return check_history(reports, make_ledgers(**kw), cfg, D(as_of), fetch_partial=partial)


def rules_of(result):
    return [(f.rule, f.customer) for f in result.findings]


def one(result, rule):
    hits = [f for f in result.findings if f.rule == rule]
    assert len(hits) == 1, result.findings
    return hits[0]


def item(result, kind, customer="C-001"):
    hits = [i for i in result.open_items if i.kind == kind and i.customer == customer]
    assert len(hits) == 1, result.open_items
    return hits[0]


# ---- H01 宙に浮いた持ち越し(§6.9。見本の猶予は 1 営業日) --------------------


def test_h01_boundary_days(cfg):
    reports = [visit(cfg, "p1", "2027-04-09", handover="次回予定 2027-04-12")]
    assert rules_of(check(cfg, reports, "2027-04-12")) == []
    assert rules_of(check(cfg, reports, "2027-04-13")) == []  # ちょうど猶予の日(1営業日め)
    f = one(check(cfg, reports, "2027-04-14"), "H01")  # 1日過ぎ
    assert (f.customer, f.first_date, f.is_new, f.day_count) == ("C-001", D("2027-04-14"), True, 1)
    assert (f.started, f.due, f.uncertain) == (D("2027-04-09"), D("2027-04-12"), False)
    f = one(check(cfg, reports, "2027-04-15"), "H01")
    assert (f.first_date, f.is_new, f.day_count) == (D("2027-04-14"), False, 2)


def test_h01_skips_weekend_and_holiday(cfg):
    reports = [visit(cfg, "p1", "2027-04-12", handover="次回予定 2027-04-16")]  # 金曜
    assert rules_of(check(cfg, reports, "2027-04-19")) == []  # 月曜が1営業日め
    f = one(check(cfg, reports, "2027-04-20"), "H01")
    assert (f.first_date, f.is_new) == (D("2027-04-20"), True)
    # 月曜が休業日なら、火曜が1営業日め、水曜に出る
    assert rules_of(check(cfg, reports, "2027-04-20", holidays=[D("2027-04-19")])) == []
    f = one(check(cfg, reports, "2027-04-21", holidays=[D("2027-04-19")]), "H01")
    assert (f.first_date, f.is_new, f.day_count) == (D("2027-04-21"), True, 1)


def test_h01_new_on_monday_when_first_date_was_on_weekend_side(cfg):
    """最初の日が、基準日の前の営業日より後なら新しい(§6.14)。金曜に出たものは、月曜には続き。"""
    reports = [visit(cfg, "p1", "2027-04-12", handover="次回予定 2027-04-14")]  # 水曜。金曜に出る
    assert one(check(cfg, reports, "2027-04-16"), "H01").is_new
    f = one(check(cfg, reports, "2027-04-19"), "H01")
    assert (f.is_new, f.day_count) == (False, 4)


def test_h01_uses_newest_block_and_closes_when_done(cfg):
    old = visit(cfg, "p1", "2027-04-05", handover="次回予定 2027-04-06")
    newer = visit(cfg, "p2", "2027-04-12", handover="次回予定 2027-04-30")
    result = check(cfg, [newer, old], "2027-04-14")
    assert rules_of(result) == []
    assert item(result, m.ITEM_CARRYOVER) == m.OpenItem("C-001", "持ち越し", D("2027-04-05"), D("2027-04-30"), 10)
    done = visit(cfg, "p3", "2027-04-13", status="完了", handover="なし")
    result = check(cfg, [old, newer, done], "2027-04-30")
    assert rules_of(result) == [] and result.open_items == ()


def test_newest_block_on_same_day_is_decided_by_posted_time(cfg):
    a = visit(cfg, "p1", "2027-04-12", status="完了", handover="なし", posted_at="2027-04-12T19:00:00", author="T-02")
    b = visit(cfg, "p2", "2027-04-12", handover="次回予定 2027-04-13", posted_at="2027-04-12T17:00:00")
    assert check(cfg, [a, b], "2027-04-20").open_items == ()  # 後に出た方が完了
    b2 = visit(cfg, "p2", "2027-04-12", handover="次回予定 2027-04-13", posted_at="2027-04-12T20:00:00")
    assert rules_of(check(cfg, [a, b2], "2027-04-20")) == [("H01", "C-001")]


def test_no_h01_without_next_date(cfg):
    reports = [visit(cfg, "p1", "2027-04-12")]  # 次回未定(理由つき)
    result = check(cfg, reports, "2027-04-20")
    assert rules_of(result) == []
    assert item(result, m.ITEM_CARRYOVER).next_or_due is None


# ---- H02 未決の滞留(§6.10。見本は 21 暦日) ----------------------------------


def test_h02_boundary_days(cfg):
    reports = [
        visit(cfg, "p0", "2027-04-05", status="完了", handover="なし"),
        visit(cfg, "p1", "2027-04-12"),
        visit(cfg, "p2", "2027-04-19"),  # 完了以外が続いている。始まった日は 04-12 のまま
    ]
    assert rules_of(check(cfg, reports, "2027-05-03")) == []  # ちょうど 21 日
    f = one(check(cfg, reports, "2027-05-04"), "H02")
    assert (f.started, f.first_date, f.is_new, f.day_count, f.due) == (D("2027-04-12"), D("2027-05-04"), True, 1, None)
    f = one(check(cfg, reports, "2027-05-06"), "H02")
    assert (f.is_new, f.day_count) == (False, 3)


def test_h01_and_h02_can_both_fire(cfg):
    reports = [visit(cfg, "p1", "2027-04-12", handover="次回予定 2027-04-13")]
    assert rules_of(check(cfg, reports, "2027-05-10")) == [("H01", "C-001"), ("H02", "C-001")]


def test_opening_state_open_item(cfg):
    opening = [OpeningItem("C-001", "未決", D("2027-03-20"), D("2027-04-05"), "")]
    result = check(cfg, [], "2027-04-12", opening=opening)
    assert rules_of(result) == [("H01", "C-001"), ("H02", "C-001")]
    assert one(result, "H02").first_date == D("2027-04-11")  # 03-20 + 21 + 1
    assert one(result, "H01").first_date == D("2027-04-07")
    # その後に完了以外が続けば、始まった日は開始時点のもの。次回予定はいちばん新しいブロックのもの
    later = [visit(cfg, "p1", "2027-04-08", handover="次回予定 2027-04-30")]
    result = check(cfg, later, "2027-04-12", opening=opening)
    assert rules_of(result) == [("H02", "C-001")]
    assert item(result, m.ITEM_CARRYOVER).started == D("2027-03-20")
    # 完了が入れば閉じる
    done = [visit(cfg, "p1", "2027-04-08", status="完了", handover="なし")]
    assert check(cfg, done, "2027-04-12", opening=opening).findings == ()


# ---- H03 繰り返す苦情(§6.11。見本は 60 暦日に 3 回) -------------------------


def complaints(cfg, *days, customer="C-001"):
    return [visit(cfg, f"c{i}", day, customer, kind="苦情", status="完了", handover="なし") for i, day in enumerate(days)]


def test_h03_count_boundary(cfg):
    assert rules_of(check(cfg, complaints(cfg, "2027-04-01", "2027-04-20"), "2027-05-10")) == []
    reports = complaints(cfg, "2027-04-01", "2027-04-20", "2027-05-10")
    assert rules_of(check(cfg, reports, "2027-05-09")) == []  # 3回目の前の日
    f = one(check(cfg, reports, "2027-05-10"), "H03")
    assert (f.first_date, f.is_new, f.day_count, f.started) == (D("2027-05-10"), True, 1, D("2027-04-01"))


def test_h03_window_boundary(cfg):
    reports = complaints(cfg, "2027-04-01", "2027-04-20", "2027-05-10")
    f = one(check(cfg, reports, "2027-05-31"), "H03")  # 最初の苦情からちょうど 60 日
    assert (f.first_date, f.is_new, f.day_count) == (D("2027-05-10"), False, 22)
    assert rules_of(check(cfg, reports, "2027-06-01")) == []  # 61 日。期間から外れる


def test_h03_same_day_counts_once_and_opening_counts(cfg):
    same_day = complaints(cfg, "2027-04-20", "2027-04-20", "2027-05-10")
    assert rules_of(check(cfg, same_day, "2027-05-10")) == []
    opening = [OpeningItem("C-001", "過去の苦情", D("2027-04-01"), None, "納品の遅れ")]
    assert rules_of(check(cfg, same_day, "2027-05-10", opening=opening)) == [("H03", "C-001")]


def test_h03_first_date_is_when_the_count_was_reached(cfg):
    """4回目が来ても、最初に出るはずの日は、回数が届いた3回目の日のまま。"""
    reports = complaints(cfg, "2027-04-01", "2027-04-20", "2027-05-10", "2027-05-20")
    assert one(check(cfg, reports, "2027-05-21"), "H03").first_date == D("2027-05-10")


# ---- H04 期日を過ぎた約束(§6.12。見本の猶予は 0 営業日) ---------------------


def promise(cfg, post_id, day, *promises, **kw):
    return visit(cfg, post_id, day, status="完了", handover="なし", promises=promises, **kw)


def test_h04_boundary_days(cfg):
    reports = [promise(cfg, "p1", "2027-04-12", "見積書を送る(期日 2027-04-15)")]
    assert rules_of(check(cfg, reports, "2027-04-15")) == []  # 期日の当日
    f = one(check(cfg, reports, "2027-04-16"), "H04")
    assert (f.first_date, f.is_new, f.day_count, f.due, f.subject) == (D("2027-04-16"), True, 1, D("2027-04-15"), "見積書を送る")
    f = one(check(cfg, reports, "2027-04-19"), "H04")  # 月曜。金曜に出たので続き
    assert (f.is_new, f.day_count) == (False, 4)


def test_h04_due_on_friday_fires_on_monday(cfg):
    reports = [promise(cfg, "p1", "2027-04-12", "見積書を送る(期日 2027-04-16)")]
    assert rules_of(check(cfg, reports, "2027-04-18")) == []  # 日曜。営業日はまだ 0
    assert one(check(cfg, reports, "2027-04-19"), "H04").is_new


def test_h04_done_in_same_or_later_report_closes(cfg):
    p = promise(cfg, "p1", "2027-04-12", "見積書を送る(期日 2027-04-15)")
    later = promise(cfg, "p2", "2027-04-14", "済　見積書を送る", author="T-02")  # 全角の空白は前処理でそろう
    result = check(cfg, [p, later], "2027-04-20")
    assert result.findings == () and result.notes == () and result.open_items == ()
    same = promise(cfg, "p1", "2027-04-12", "見積書を送る(期日 2027-04-15)", "済 見積書を送る")
    assert check(cfg, [same], "2027-04-20").findings == ()


def test_h04_done_with_other_content_or_earlier_report_does_not_close(cfg):
    p = promise(cfg, "p2", "2027-04-12", "見積書を送る(期日 2027-04-15)")
    other = promise(cfg, "p3", "2027-04-14", "済 見積書を送った")
    result = check(cfg, [p, other], "2027-04-20")
    assert rules_of(result) == [("H04", "C-001")]
    assert result.notes == (m.Note(m.NOTE_DONE_UNMATCHED, "p3", 1, "C-001", D("2027-04-14"), "済の相手が見つからない"),)
    earlier = promise(cfg, "p1", "2027-04-09", "済 見積書を送る")
    result = check(cfg, [p, earlier], "2027-04-20")
    assert rules_of(result) == [("H04", "C-001")] and len(result.notes) == 1
    elsewhere = promise(cfg, "p3", "2027-04-14", "済 見積書を送る", customer="C-002")  # 別の得意先
    assert rules_of(check(cfg, [p, elsewhere], "2027-04-20")) == [("H04", "C-001")]


def test_promise_repeated_in_next_report_is_one_promise(cfg):
    """同じ(得意先, 内容, 期日)は1件(§6.8)。"""
    a = promise(cfg, "p1", "2027-04-12", "見積書を送る(期日 2027-04-15)")
    b = promise(cfg, "p2", "2027-04-13", "見積書を送る(期日 2027-04-15)")
    result = check(cfg, [a, b], "2027-04-20")
    assert rules_of(result) == [("H04", "C-001")]
    assert len([i for i in result.open_items if i.kind == m.ITEM_PROMISE]) == 1
    done = promise(cfg, "p3", "2027-04-14", "済 見積書を送る")
    assert check(cfg, [a, b, done], "2027-04-20").findings == ()


def test_promise_without_readable_due_is_not_material(cfg):
    reports = [promise(cfg, "p1", "2027-04-01", "サンプルを届ける", "在庫を調べる(期日 今週中)")]
    result = check(cfg, reports, "2027-04-30")
    assert result.findings == () and result.open_items == ()


def test_opening_promise_and_open_item_before_due(cfg):
    opening = [OpeningItem("C-002", "約束", None, D("2027-04-09"), "カタログを届ける")]
    result = check(cfg, [], "2027-04-09", opening=opening)
    assert result.findings == ()
    assert item(result, m.ITEM_PROMISE, "C-002") == m.OpenItem("C-002", "約束", None, D("2027-04-09"), None)
    assert one(check(cfg, [], "2027-04-12", opening=opening), "H04").subject == "カタログを届ける"
    done = [promise(cfg, "p1", "2027-04-10", "済 カタログを届ける", customer="C-002")]
    assert check(cfg, done, "2027-04-12", opening=opening).findings == ()


# ---- 材料から除くもの(§6.8) -------------------------------------------------


def test_excluded_blocks_are_not_material(cfg):
    overdue = dict(handover="次回予定 2027-04-06", promises=("見積書を送る(期日 2027-04-06)",))
    reports = [
        visit(cfg, "p1", "2027-04-05", **overdue, voided=True),
        visit(cfg, "p2", "2027-04-05", **overdue, unreadable="番号の重複", author="T-02"),
        visit(cfg, "p3", "2027-04-05", **overdue, reference=m.Reference("T-02", 1), author="T-03"),
        visit(cfg, "p4", "2027-04-05", "C-999", **overdue, author="T-04"),  # 台帳に無い
        visit(cfg, "p5", "2027-04-05", "C-003", **overdue, author="T-05"),  # 台帳で休止
        visit(cfg, "p6", "2027-04-05", None, **overdue, author="T-06"),  # 得意先が無い
        visit(cfg, "p7", "2027-04-05", "台帳外(理由:今月からの新規)", **overdue, author="T-07"),
        visit(cfg, "p8", "2027-04-05", kind="中止(理由:先方の臨時休業)", **overdue, author="T-08"),
    ]
    result = check(cfg, reports, "2027-04-30")
    assert result == m.HistoryResult((), (), ())


def test_reports_after_as_of_are_not_material(cfg):
    reports = [
        visit(cfg, "p1", "2027-04-12", handover="次回予定 2027-04-13"),
        visit(cfg, "p2", "2027-04-16", status="完了", handover="なし"),
    ]
    assert rules_of(check(cfg, reports, "2027-04-15")) == [("H01", "C-001")]
    assert rules_of(check(cfg, reports, "2027-04-16")) == []


def test_unreadable_status_counts_as_open(cfg):
    """状態を読めないブロックは、完了と確かめられないので未決の側(主任に見せる側)。"""
    reports = [visit(cfg, "p1", "2027-04-12", status="保留中", handover="次回予定 2027-04-13")]
    assert rules_of(check(cfg, reports, "2027-04-15")) == [("H01", "C-001")]


# ---- 主任の処理(§6.13) ------------------------------------------------------


def act(target, action, entered, until=None, reason="先方と電話で話した", customer="C-001"):
    return SupervisorAction(customer, target, action, D(until) if until else None, reason, D(entered))


def test_carryover_resolved_until_a_later_block(cfg):
    reports = [visit(cfg, "p1", "2027-04-09", handover="次回予定 2027-04-12")]
    actions = [act("持ち越し", "解決", "2027-04-14")]
    assert rules_of(check(cfg, reports, "2027-04-14")) == [("H01", "C-001")]  # 処理を入れない朝
    result = check(cfg, reports, "2027-05-20", actions=actions)  # 翌朝以降、H01 も H02 も出ない
    assert result.findings == ()
    it = item(result, m.ITEM_CARRYOVER)
    assert (it.handling, it.reason, it.started) == ("解決", "先方と電話で話した", D("2027-04-09"))
    # 記入日と同じ日のブロックでは戻らない。後の日付のブロックから数え直す
    same_day = reports + [visit(cfg, "p2", "2027-04-14", handover="次回予定 2027-04-15")]
    assert check(cfg, same_day, "2027-04-30", actions=actions).findings == ()
    later = reports + [visit(cfg, "p3", "2027-04-15", handover="次回予定 2027-04-16")]
    result = check(cfg, later, "2027-04-20", actions=actions)
    f = one(result, "H01")
    assert (f.started, f.due) == (D("2027-04-15"), D("2027-04-16"))
    assert item(result, m.ITEM_CARRYOVER).handling == ""
    result = check(cfg, later, "2027-05-07", actions=actions)  # H02 は 04-15 から数え直す(22 日)
    assert one(result, "H02").first_date == D("2027-05-07")
    assert [r for r, _ in rules_of(check(cfg, later, "2027-05-06", actions=actions))] == ["H01"]


def test_carryover_hold_until_date_inclusive_then_returns(cfg):
    reports = [visit(cfg, "p1", "2027-04-09", handover="次回予定 2027-04-12")]
    actions = [act("持ち越し", "保留", "2027-04-14", until="2027-04-20", reason="先方の改装が終わるまで待つ")]
    result = check(cfg, reports, "2027-04-20", actions=actions)  # 期限の日は出ない
    assert result.findings == ()
    it = item(result, m.ITEM_CARRYOVER)
    assert (it.handling, it.reason, it.next_or_due) == ("保留", "先方の改装が終わるまで待つ", D("2027-04-12"))
    result = check(cfg, reports, "2027-04-21", actions=actions)  # 期限を過ぎたら戻る
    f = one(result, "H01")
    assert (f.first_date, f.is_new) == (D("2027-04-14"), False)  # 最初の日は計算で決まり、保留で動かない
    assert item(result, m.ITEM_CARRYOVER).handling == ""


def test_action_entered_after_as_of_is_ignored(cfg):
    reports = [visit(cfg, "p1", "2027-04-09", handover="次回予定 2027-04-12")]
    actions = [act("持ち越し", "解決", "2027-04-16")]
    assert rules_of(check(cfg, reports, "2027-04-15", actions=actions)) == [("H01", "C-001")]


def test_action_for_other_target_or_customer_does_not_apply(cfg):
    reports = [visit(cfg, "p1", "2027-04-09", handover="次回予定 2027-04-12")]
    actions = [act("苦情", "解決", "2027-04-14"), act("約束", "保留", "2027-04-14", until="2027-04-30"),
               act("持ち越し", "解決", "2027-04-14", customer="C-002")]
    assert rules_of(check(cfg, reports, "2027-04-15", actions=actions)) == [("H01", "C-001")]


def test_complaint_resolved_excludes_earlier_complaints(cfg):
    reports = complaints(cfg, "2027-04-01", "2027-04-20", "2027-05-10")
    actions = [act("苦情", "解決", "2027-05-10")]
    result = check(cfg, reports, "2027-05-11", actions=actions)
    assert result.findings == ()
    it = item(result, m.ITEM_COMPLAINT)
    assert (it.handling, it.reason, it.started) == ("解決", "先方と電話で話した", D("2027-04-01"))
    # 記入日より後の苦情だけを数える。3回そろうまで出ない
    more = reports + complaints(cfg, "2027-05-12", "2027-05-13")
    assert check(cfg, more, "2027-05-14", actions=actions).findings == ()
    more = more + [visit(cfg, "c9", "2027-05-14", kind="苦情", status="完了", handover="なし")]
    assert one(check(cfg, more, "2027-05-14", actions=actions), "H03").first_date == D("2027-05-14")


def test_complaint_hold_and_expiry(cfg):
    reports = complaints(cfg, "2027-04-01", "2027-04-20", "2027-05-10")
    actions = [act("苦情", "保留", "2027-05-10", until="2027-05-14", reason="来週の定例で話す")]
    result = check(cfg, reports, "2027-05-14", actions=actions)
    assert result.findings == () and item(result, m.ITEM_COMPLAINT).handling == "保留"
    assert rules_of(check(cfg, reports, "2027-05-15", actions=actions)) == [("H03", "C-001")]


def test_promise_resolved_when_due_is_on_or_before_entry(cfg):
    reports = [promise(cfg, "p1", "2027-04-12", "見積書を送る(期日 2027-04-15)", "サンプルを届ける(期日 2027-04-22)")]
    actions = [act("約束", "解決", "2027-04-15", reason="電話で済ませた")]  # 期日が記入日以前のものだけ
    result = check(cfg, reports, "2027-04-23", actions=actions)
    assert [(f.rule, f.subject) for f in result.findings] == [("H04", "サンプルを届ける")]
    closed = [i for i in result.open_items if i.handling == "解決"]
    assert closed == [m.OpenItem("C-001", "約束", D("2027-04-12"), D("2027-04-15"), 12, "解決", "電話で済ませた")]


def test_promise_hold_and_expiry(cfg):
    reports = [promise(cfg, "p1", "2027-04-12", "見積書を送る(期日 2027-04-15)")]
    actions = [act("約束", "保留", "2027-04-16", until="2027-04-21", reason="先方の都合で来週に")]
    result = check(cfg, reports, "2027-04-21", actions=actions)
    assert result.findings == ()
    assert (item(result, m.ITEM_PROMISE).handling, item(result, m.ITEM_PROMISE).reason) == ("保留", "先方の都合で来週に")
    f = one(check(cfg, reports, "2027-04-22", actions=actions), "H04")
    assert (f.first_date, f.is_new) == (D("2027-04-16"), False)


# ---- 取得が途中・並び・出力に出さないもの ------------------------------------


def test_fetch_partial_marks_findings_uncertain(cfg):
    reports = [visit(cfg, "p1", "2027-04-09", handover="次回予定 2027-04-12", promises=("見積書を送る(期日 2027-04-12)",))]
    result = check(cfg, reports, "2027-04-20", fetch_partial=True)
    assert rules_of(result) == [("H01", "C-001"), ("H04", "C-001")]  # 指摘は出す
    assert all(f.uncertain for f in result.findings)
    assert not any(f.uncertain for f in check(cfg, reports, "2027-04-20").findings)


def test_sorted_and_no_author_code(cfg):
    reports = [
        visit(cfg, "p1", "2027-04-09", "C-002", handover="次回予定 2027-04-12",
              promises=("見積書を送る(期日 2027-04-12)", "カタログを届ける(期日 2027-04-12)")),
        visit(cfg, "p2", "2027-04-09", "C-001", handover="次回予定 2027-04-12", author="T-02"),
    ]
    result = check(cfg, reports, "2027-05-20")
    keys = [(f.customer, f.rule, f.first_date, f.subject) for f in result.findings]
    assert keys == sorted(keys) and len(keys) == 6
    assert [i.customer for i in result.open_items] == ["C-001", "C-002", "C-002", "C-002"]
    assert "T-0" not in repr(result)  # 担当コードを出さない


def test_result_does_not_depend_on_report_order(cfg):
    reports = [
        visit(cfg, "p1", "2027-04-05", handover="次回予定 2027-04-06"),
        visit(cfg, "p2", "2027-04-12", kind="苦情", promises=("見積書を送る(期日 2027-04-13)",)),
        visit(cfg, "p3", "2027-04-13", "C-002", handover="次回予定 2027-04-14", author="T-02"),
    ]
    assert check(cfg, reports, "2027-04-30") == check(cfg, list(reversed(reports)), "2027-04-30")
