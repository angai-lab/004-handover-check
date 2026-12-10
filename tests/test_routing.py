"""届け先(§8.2〜§8.4)。門を1件ずつ、主任に倒す条件を1件ずつ確かめる。データはすべて架空。"""

from dataclasses import replace
from datetime import date

import pytest

from handover_check import routing
from handover_check.bizdays import Calendar
from handover_check.model import (
    AUTHOR_RULES,
    DEST_AUTHOR,
    DEST_HOLD,
    DEST_SUPERVISOR,
    OUTCOME_GAP,
    OUTCOME_LEDGER,
    OUTCOME_REASONED,
    OUTCOME_UNREADABLE,
    Block,
    FieldEntry,
    Finding,
    GateDecision,
    GroupMeasure,
    Measurement,
    Report,
    ReviewResult,
    RuleMeasure,
)

MON, TUE = date(2027, 4, 12), date(2027, 4, 13)
CAL = Calendar()


# ---- 補助の関数(test_state.py・test_send.py も使う) ----


def mk_cfg(cfg, **delivery):
    """見本の設定の [delivery] だけを差し替えたもの(既定は、M02〜M07 を全部本人あてに)。"""
    delivery.setdefault("to_author", AUTHOR_RULES)
    return replace(cfg, delivery=replace(cfg.delivery, **delivery))


def mk_block(number, fields, customer="C-001"):
    """fields は (欄の名前, 値) の並び。値は前処理が要らない形で書く。"""
    entries = tuple(FieldEntry(n, v, v, (f"{n}:{v}",)) for n, v in fields)
    text = "\n".join([f"■{number} 得意先:{customer}"] + [f"{n}:{v}" for n, v in fields])
    return Block(number, number, customer, customer, entries, text)


PLAIN = [("種別", "定例"), ("状態", "返事待ち"), ("内容", "棚の配置を相談した"), ("約束", "なし"),
         ("引き継ぎ", "先方の返事を待つ")]


def mk_report(post_id="p1", day=MON, author="T-01", blocks=None):
    return Report(post_id, day, author, f"{day.isoformat()}T18:00:00", tuple(blocks or [mk_block(1, PLAIN)]))


def mk_finding(post_id="p1", block=1, rule="M06", field="引き継ぎ", outcome=OUTCOME_GAP, day=MON, lines=None):
    if lines is None:
        lines = ("引き継ぎ:先方の返事を待つ",)
    return Finding(post_id, block, rule, field, "C-001", day, outcome, "次回予定が無い", tuple(lines))


def a0(report, number, choice="なし"):
    b = report.block(number)
    rid = f"{report.post_id}#{number}#{b.text_hash8}#A0"
    return ReviewResult(rid, "A0", report.post_id, number, choice=choice, quote="" if choice != "あり" else "相談した")


def open_gate():
    return {r: GateDecision(r, True) for r in AUTHOR_RULES}


def good_measurement(cfg, **over):
    rules = {r: RuleMeasure(returned=20, wrong_no_gap=1) for r in AUTHOR_RULES}
    base = dict(config_hash=cfg.config_hash, source="own", with_review=True, rules=rules)
    base.update(over)
    return Measurement(**base)


def route(cfg, findings, reports, reviews="auto", gate=None, as_of=TUE, partial=False, calendar=CAL, **kw):
    if reviews == "auto":
        reviews = [a0(r, b.number) for r in reports for b in r.blocks]
    if gate is None:
        gate = open_gate()
    return routing.decide(findings, reports, reviews, gate, cfg, as_of, partial, calendar=calendar, **kw)


# ---- 門(§8.2) ----


def test_gate_opens_when_every_condition_holds(cfg):
    c = mk_cfg(cfg, mode="send")
    g = routing.gate(c, good_measurement(c), {}, dry_run=False)
    assert set(g) == set(AUTHOR_RULES)
    assert all(d.open and d.reasons == () for d in g.values())


def test_gate_1_rule_not_in_to_author(cfg):
    c = mk_cfg(cfg, to_author=("M06",))
    g = routing.gate(c, good_measurement(c), {}, dry_run=False)
    assert g["M06"].open
    assert not g["M03"].open and any("to_author" in r for r in g["M03"].reasons)


def test_gate_default_sample_config_closes_everything(cfg):
    # 見本の設定は to_author が空。既定はすべて主任(§8)
    g = routing.gate(cfg, good_measurement(cfg), {}, dry_run=True)
    assert not any(d.open for d in g.values())


def test_gate_2_no_measurement(cfg):
    c = mk_cfg(cfg)
    g = routing.gate(c, None, {}, dry_run=True)
    assert all(not d.open and d.reasons == ("測定の結果が無い",) for d in g.values())


def test_gate_2_config_hash_differs(cfg):
    c = mk_cfg(cfg)
    g = routing.gate(c, good_measurement(c, config_hash="0" * 64), {}, dry_run=False)
    assert all(not d.open for d in g.values())
    assert all(len(d.reasons) == 1 and "設定が変わった" in d.reasons[0] for d in g.values())


@pytest.mark.parametrize("returned,opened", [(19, False), (20, True)])
def test_gate_3_min_returned(cfg, returned, opened):
    c = mk_cfg(cfg)
    m = good_measurement(c)
    m = replace(m, rules={**m.rules, "M06": RuleMeasure(returned=returned)})
    g = routing.gate(c, m, {}, dry_run=False)
    assert g["M06"].open is opened
    assert g["M03"].open
    if not opened:
        assert any("件数が足りない" in r for r in g["M06"].reasons)


def test_gate_3_rule_missing_from_measurement(cfg):
    c = mk_cfg(cfg)
    m = good_measurement(c)
    m = replace(m, rules={k: v for k, v in m.rules.items() if k != "M07"})
    assert not routing.gate(c, m, {}, dry_run=False)["M07"].open


@pytest.mark.parametrize("no_gap,circ,opened", [(1, 0, True), (0, 1, True), (1, 1, False), (2, 0, False)])
def test_gate_4_wrong_rate(cfg, no_gap, circ, opened):
    # 上限 0.05。20 件中 1 件(0.05)は通り、2 件は閉じる。内訳の2種類を足して数える
    c = mk_cfg(cfg)
    m = good_measurement(c)
    m = replace(m, rules={**m.rules, "M04": RuleMeasure(returned=20, wrong_no_gap=no_gap, wrong_circumstance=circ)})
    d = routing.gate(c, m, {}, dry_run=False)["M04"]
    assert d.open is opened
    if not opened:
        assert any("割合が上限を超えた" in r for r in d.reasons)


@pytest.mark.parametrize("groups,opened", [
    ([GroupMeasure("M06", "style", "箇条書き", 10, 1)], True),        # 0.10 ちょうどは通る
    ([GroupMeasure("M06", "style", "箇条書き", 5, 1)], False),        # 0.20
    ([GroupMeasure("M06", "reason_kind", "先方の不在", 6, 2)], False),  # 事情の種類の組でも同じ
    ([GroupMeasure("M06", "style", "箇条書き", 4, 4)], True),         # 件数が組の下限に届かない組は見ない
    ([GroupMeasure("M03", "style", "箇条書き", 5, 5)], True),         # ほかの規則の組は見ない
    ([GroupMeasure("M06", "style", "長文", 10, 0), GroupMeasure("M06", "style", "箇条書き", 5, 1)], False),  # 最悪の値
])
def test_gate_5_worst_group(cfg, groups, opened):
    c = mk_cfg(cfg)
    d = routing.gate(c, good_measurement(c, groups=tuple(groups)), {}, dry_run=False)["M06"]
    assert d.open is opened
    if not opened:
        assert any("組ごと" in r for r in d.reasons)


def test_gate_6_sample_measurement_is_valid_only_for_dry_run(cfg):
    c = mk_cfg(cfg)
    m = good_measurement(c, source="sample")
    assert all(d.open for d in routing.gate(c, m, {}, dry_run=True).values())
    closed = routing.gate(c, m, {}, dry_run=False)
    assert all(not d.open and any("sample" in r for r in d.reasons) for d in closed.values())
    assert all(d.open for d in routing.gate(c, good_measurement(c, source="own"), {}, dry_run=False).values())


def test_gate_6_unknown_source_closes(cfg):
    c = mk_cfg(cfg)
    assert not any(d.open for d in routing.gate(c, good_measurement(c, source="other"), {}, dry_run=True).values())


@pytest.mark.parametrize("count,opened", [(4, True), (5, False), (6, False)])
def test_gate_7_dispute_limit(cfg, count, opened):
    c = mk_cfg(cfg)
    g = routing.gate(c, good_measurement(c), {"M06": count}, dry_run=False)
    assert g["M06"].open is opened
    assert g["M03"].open  # 規則ごとに数える
    if not opened:
        assert any("誤り" in r for r in g["M06"].reasons)


def test_gate_lists_every_reason(cfg):
    c = mk_cfg(cfg, to_author=())
    m = good_measurement(c, source="sample", groups=(GroupMeasure("M06", "style", "箇条書き", 5, 3),))
    m = replace(m, rules={**m.rules, "M06": RuleMeasure(returned=10, wrong_no_gap=5)})
    d = routing.gate(c, m, {"M06": 9}, dry_run=False)["M06"]
    assert not d.open and len(d.reasons) == 6


def test_gate_measurement_with_review_does_not_cover_review_off(cfg):
    # 仕様に無い安全側の判断(報告の deviations)
    c = mk_cfg(cfg, require_review=False)
    assert not routing.gate(c, good_measurement(c, with_review=True), {}, dry_run=False)["M06"].open
    assert routing.gate(c, good_measurement(c, with_review=False), {}, dry_run=False)["M06"].open


# ---- 届け先(§8、§8.3、§8.4) ----


def test_gap_goes_to_author_when_nothing_objects(cfg):
    c = mk_cfg(cfg)
    f = mk_finding()
    d = route(c, [f], [mk_report()])
    assert d[f.ident].dest == DEST_AUTHOR and d[f.ident].reasons == ()


@pytest.mark.parametrize("outcome,word", [
    (OUTCOME_UNREADABLE, "読めなかった"), (OUTCOME_LEDGER, "台帳の確認"), (OUTCOME_REASONED, "理由つき"),
])
def test_non_gap_outcomes_always_go_to_supervisor(cfg, outcome, word):
    c = mk_cfg(cfg)
    f = mk_finding(outcome=outcome)
    d = route(c, [f], [mk_report()])
    assert d[f.ident].dest == DEST_SUPERVISOR and d[f.ident].reasons == (word,)


def test_m01_always_goes_to_supervisor(cfg):
    c = mk_cfg(cfg)
    f = Finding("", 0, "M01", "2027-04-12", "C-001", None, OUTCOME_GAP, "予定の訪問に記録が無い")
    assert route(c, [f], [mk_report()])[f.ident].dest == DEST_SUPERVISOR


def test_closed_gate_goes_to_supervisor_with_gate_reason(cfg):
    c = mk_cfg(cfg)
    g = open_gate() | {"M06": GateDecision("M06", False, ("測定の結果が無い",))}
    f6, f3 = mk_finding(), mk_finding(rule="M03", field="約束")
    d = route(c, [f6, f3], [mk_report()], gate=g)
    assert d[f6.ident].dest == DEST_SUPERVISOR and d[f6.ident].reasons == ("門: 測定の結果が無い",)
    assert d[f3.ident].dest == DEST_AUTHOR


def test_missing_gate_decision_goes_to_supervisor(cfg):
    f = mk_finding()
    assert route(mk_cfg(cfg), [f], [mk_report()], gate={})[f.ident].dest == DEST_SUPERVISOR


def test_8_3a_reasoned_field_sends_whole_block_to_supervisor(cfg):
    c = mk_cfg(cfg)
    reasoned = [("種別", "商談"), ("状態", "返事待ち"), ("内容", "見積の相談"),
                ("金額", "不明(理由:先方の予算がまだ出ていない)"), ("約束", "なし"), ("引き継ぎ", "返事を待つ")]
    report = mk_report(blocks=[mk_block(1, reasoned), mk_block(2, PLAIN, "C-002")])
    f1, f1b, f2 = mk_finding(block=1), mk_finding(block=1, rule="M03", field="品目"), mk_finding(block=2)
    d = route(c, [f1, f1b, f2], [report])
    assert d[f1.ident].dest == d[f1b.ident].dest == DEST_SUPERVISOR
    assert routing.REASON_BLOCK_REASONED in d[f1.ident].reasons
    assert d[f2.ident].dest == DEST_AUTHOR  # ほかのブロックには及ばない


def test_8_3a_reasoned_finding_in_block_counts_too(cfg):
    # 欄の読み方に頼らず、点検が「理由つき」と判定した指摘があれば同じに扱う
    c = mk_cfg(cfg)
    f, fr = mk_finding(), mk_finding(rule="M04", field="金額", outcome=OUTCOME_REASONED)
    d = route(c, [f, fr], [mk_report()])
    assert d[f.ident].dest == DEST_SUPERVISOR and routing.REASON_BLOCK_REASONED in d[f.ident].reasons


def test_8_3a_symbol_only_reason_is_not_reasoned(cfg):
    # 理由が記号だけなら理由つきと認めない(§3.5、§14 の 6)。判定は書き漏れのまま。
    # ただし、理由つきを書こうとした跡があるブロックは、本人に返さず主任に見せる(仕様に無い安全側の網。報告の deviations)
    c = mk_cfg(cfg)
    fields = [(n, v) for n, v in PLAIN] + [("金額", "不明(理由:…)")]
    f = mk_finding()
    d = route(c, [f], [mk_report(blocks=[mk_block(1, fields)])])[f.ident]
    assert d.dest == DEST_SUPERVISOR
    assert d.reasons == (routing.REASON_BLOCK_LOOKS_REASONED,)


@pytest.mark.parametrize("content", ["店長が不在だった", "店長が入院と聞いた", "条件が未定のまま"])
def test_8_3b_circumstance_word_sends_block_to_supervisor(cfg, content):
    c = mk_cfg(cfg)
    fields = [(n, content if n == "内容" else v) for n, v in PLAIN]
    f = mk_finding()
    d = route(c, [f], [mk_report(blocks=[mk_block(1, fields)])])
    assert d[f.ident].dest == DEST_SUPERVISOR
    assert any(r.startswith(routing.REASON_BLOCK_WORD) for r in d[f.ident].reasons)


def test_8_3b_matches_after_normalizing_width(cfg):
    # 前処理(NFKC)をかけてから探す。半角カナで書いた語にも当たる
    c = replace(mk_cfg(cfg), circumstance_words=("キャンセル",))
    fields = [(n, "ｷｬﾝｾﾙの連絡があった" if n == "内容" else v) for n, v in PLAIN]
    f = mk_finding()
    assert route(c, [f], [mk_report(blocks=[mk_block(1, fields)])])[f.ident].dest == DEST_SUPERVISOR


def test_8_3_records_every_reason_that_hit(cfg):
    c = mk_cfg(cfg)
    fields = [("種別", "定例"), ("状態", "返事待ち"), ("内容", "店長が不在で、後任の方に会った"), ("約束", "なし"),
              ("引き継ぎ", "次回未定(理由:店長が出張から戻るまで日程が出ない)")]
    report = mk_report(blocks=[mk_block(1, fields)])
    f = mk_finding(rule="M03", field="品目")
    reasons = route(c, [f], [report], reviews=[a0(report, 1, "あり")])[f.ident].reasons
    assert routing.REASON_BLOCK_REASONED in reasons
    assert any("不在" in r and "後任" in r for r in reasons)
    assert routing.REASON_REVIEW_YES in reasons


@pytest.mark.parametrize("choice,dest,reason", [
    ("なし", DEST_AUTHOR, None),
    ("あり", DEST_SUPERVISOR, routing.REASON_REVIEW_YES),
    ("判断できない", DEST_SUPERVISOR, routing.REASON_REVIEW_ABSTAIN),
])
def test_8_3c_review_a0(cfg, choice, dest, reason):
    c = mk_cfg(cfg)
    report, f = mk_report(), mk_finding()
    d = route(c, [f], [report], reviews=[a0(report, 1, choice)])[f.ident]
    assert d.dest == dest
    assert d.reasons == ((reason,) if reason else ())


def test_8_3c_no_import_means_supervisor(cfg):
    f = mk_finding()
    d = route(mk_cfg(cfg), [f], [mk_report()], reviews=None)[f.ident]
    assert d.dest == DEST_SUPERVISOR and d.reasons == (routing.REASON_NO_REVIEW,)


def test_8_3c_dropped_or_missing_result_means_supervisor(cfg):
    report, f = mk_report(), mk_finding()
    other = ReviewResult("p1#1#" + report.block(1).text_hash8 + "#A1", "A1", "p1", 1, choice="続けられる")
    d = route(mk_cfg(cfg), [f], [report], reviews=[other])[f.ident]
    assert d.dest == DEST_SUPERVISOR and d.reasons == (routing.REASON_REVIEW_MISSING,)


def test_8_3c_result_for_old_block_text_is_not_used(cfg):
    report, f = mk_report(), mk_finding()
    stale = ReviewResult("p1#1#00000000#A0", "A0", "p1", 1, choice="なし")
    assert route(mk_cfg(cfg), [f], [report], reviews=[stale])[f.ident].dest == DEST_SUPERVISOR


def test_8_3c_off_when_require_review_is_false(cfg):
    f = mk_finding()
    assert route(mk_cfg(cfg, require_review=False), [f], [mk_report()], reviews=None)[f.ident].dest == DEST_AUTHOR


def test_review_never_moves_anything_toward_author(cfg):
    # AI の結果の使い道は「主任に倒す」だけ(§7.4)。なし でも、主任あての指摘は主任あてのまま
    c = mk_cfg(cfg)
    report = mk_report()
    fu = mk_finding(outcome=OUTCOME_UNREADABLE)
    fg = mk_finding(rule="M03", field="約束")
    g = open_gate() | {"M03": GateDecision("M03", False, ("測定の結果が無い",))}
    with_none = route(c, [fu, fg], [report], reviews=None, gate=g)
    with_nashi = route(c, [fu, fg], [report], reviews=[a0(report, 1, "なし")], gate=g)
    assert {d.dest for d in with_none.values()} == {DEST_SUPERVISOR}
    assert {d.dest for d in with_nashi.values()} == {DEST_SUPERVISOR}


@pytest.mark.parametrize("count,dest", [(3, DEST_AUTHOR), (4, DEST_SUPERVISOR), (5, DEST_SUPERVISOR)])
def test_8_4a_many_findings_in_one_report(cfg, count, dest):
    c = mk_cfg(cfg)
    names = ["種別", "状態", "内容", "約束", "引き継ぎ"][:count]
    fs = [mk_finding(rule="M03", field=n) for n in names]
    other = mk_finding(post_id="p2")
    d = route(c, fs + [other], [mk_report(), mk_report("p2", author="T-02")])
    assert {d[f.ident].dest for f in fs} == {dest}
    if dest == DEST_SUPERVISOR:
        assert all(routing.REASON_TOO_MANY in d[f.ident].reasons for f in fs)
    assert d[other.ident].dest == DEST_AUTHOR  # ほかの日報には及ばない


def test_8_4a_counts_only_author_candidates(cfg):
    c = mk_cfg(cfg)
    fs = [mk_finding(rule="M03", field=n) for n in ("種別", "状態", "内容")]
    fu = mk_finding(rule="M06", outcome=OUTCOME_UNREADABLE)
    d = route(c, fs + [fu], [mk_report()])
    assert {d[f.ident].dest for f in fs} == {DEST_AUTHOR}


@pytest.mark.parametrize("as_of,dest", [(date(2027, 4, 15), DEST_AUTHOR), (date(2027, 4, 16), DEST_SUPERVISOR)])
def test_8_4b_report_age_in_bizdays(cfg, as_of, dest):
    # 日報は月曜。木曜で 3 営業日(通る)、金曜で 4 営業日(超える)
    f = mk_finding()
    d = route(mk_cfg(cfg), [f], [mk_report()], as_of=as_of)[f.ident]
    assert d.dest == dest
    if dest == DEST_SUPERVISOR:
        assert d.reasons == (routing.REASON_TOO_OLD,)


def test_8_4b_weekend_and_holiday_are_not_counted(cfg):
    f = mk_finding(day=date(2027, 4, 9))
    report = mk_report(day=date(2027, 4, 9))  # 金曜
    c = mk_cfg(cfg)
    assert route(c, [f], [report], as_of=date(2027, 4, 14))[f.ident].dest == DEST_AUTHOR  # 月火水で 3
    assert route(c, [f], [report], as_of=date(2027, 4, 15))[f.ident].dest == DEST_SUPERVISOR
    cal = Calendar(frozenset({date(2027, 4, 13)}))
    assert route(c, [f], [report], as_of=date(2027, 4, 15), calendar=cal)[f.ident].dest == DEST_AUTHOR


def test_8_4c_report_before_enabled_since(cfg):
    c = mk_cfg(cfg, enabled_since={**cfg.delivery.enabled_since, "M06": TUE})
    f6, f3 = mk_finding(), mk_finding(rule="M03", field="約束")
    d = route(c, [f6, f3], [mk_report()])
    assert d[f6.ident].dest == DEST_SUPERVISOR and d[f6.ident].reasons == (routing.REASON_BEFORE_START,)
    assert d[f3.ident].dest == DEST_AUTHOR  # 規則ごとの日付
    same_day = mk_cfg(cfg, enabled_since={**cfg.delivery.enabled_since, "M06": MON})
    assert route(same_day, [f6], [mk_report()])[f6.ident].dest == DEST_AUTHOR


def test_8_4c_rule_without_enabled_since_goes_to_supervisor(cfg):
    c = mk_cfg(cfg, enabled_since={})
    f = mk_finding()
    assert route(c, [f], [mk_report()])[f.ident].dest == DEST_SUPERVISOR


def test_8_4d_partial_fetch_holds_author_findings(cfg):
    c = mk_cfg(cfg)
    f = mk_finding()
    fu = mk_finding(rule="M04", field="金額", outcome=OUTCOME_UNREADABLE)
    g = open_gate() | {"M03": GateDecision("M03", False, ("測定の結果が無い",))}
    fg = mk_finding(rule="M03", field="約束")
    d = route(c, [f, fu, fg], [mk_report()], partial=True, gate=g)
    assert d[f.ident].dest == DEST_HOLD and d[f.ident].reasons == (routing.REASON_HOLD_PARTIAL,)
    # もともと主任あての指摘は、主任あてのまま(主任の一覧から消さない)
    assert d[fu.ident].dest == DEST_SUPERVISOR and d[fg.ident].dest == DEST_SUPERVISOR
    assert DEST_AUTHOR not in {x.dest for x in d.values()}


@pytest.mark.parametrize("change", ["voided", "unreadable", "missing_block", "missing_report"])
def test_finding_without_a_live_block_goes_to_supervisor(cfg, change):
    block = mk_block(1, PLAIN)
    if change == "voided":
        block = replace(block, voided=True)
    elif change == "unreadable":
        block = replace(block, unreadable="番号の重複")
    reports = [] if change == "missing_report" else [mk_report(blocks=[mk_block(2, PLAIN)] if change == "missing_block" else [block])]
    f = mk_finding()
    d = routing.decide([f], reports, [], open_gate(), mk_cfg(cfg, require_review=False), TUE, False, calendar=CAL)
    assert d[f.ident].dest == DEST_SUPERVISOR and routing.REASON_NO_REPORT in d[f.ident].reasons


def test_decide_returns_every_finding_and_no_author_code_in_reasons(cfg):
    c = mk_cfg(cfg)
    fields = [(n, "店長が不在" if n == "内容" else v) for n, v in PLAIN]
    reports = [mk_report(blocks=[mk_block(1, fields)]), mk_report("p2", author="T-02")]
    fs = [mk_finding(), mk_finding(post_id="p2"), mk_finding(post_id="p2", outcome=OUTCOME_LEDGER, rule="M02", field="得意先")]
    d = route(c, fs, reports, reviews=None)
    assert set(d) == {f.ident for f in fs}
    text = " ".join(r for x in d.values() for r in x.reasons)
    assert "T-01" not in text and "T-02" not in text and "棚の配置" not in text


def test_provisional_ignores_age_start_date_and_partial(cfg):
    # 測定のための仮の届け先(§12.2): §8.3 と §8.4a だけを効かせる
    c = mk_cfg(cfg, enabled_since={})
    f = mk_finding()
    d = route(c, [f], [mk_report()], as_of=date(2027, 6, 1), partial=True, provisional=True)
    assert d[f.ident].dest == DEST_AUTHOR
    fs = [mk_finding(rule="M03", field=n) for n in ("種別", "状態", "内容", "約束")]
    d = route(c, fs, [mk_report()], provisional=True)
    assert {x.dest for x in d.values()} == {DEST_SUPERVISOR}
