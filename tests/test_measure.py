"""測定(§12)。まだ無い部品(parse・rules・routing・review・history)は入口だけ信じて、差し替える。データはすべて架空。"""

import json
from dataclasses import replace
from datetime import date
from types import SimpleNamespace

import pytest

from handover_check import measure as M
from handover_check.bizdays import Calendar
from handover_check.model import (
    AUTHOR_RULES,
    DEST_AUTHOR,
    DEST_SUPERVISOR,
    OUTCOME_GAP,
    OUTCOME_LEDGER,
    OUTCOME_REASONED,
    OUTCOME_UNREADABLE,
    Block,
    DroppedReview,
    Finding,
    GroupMeasure,
    HFinding,
    HistoryResult,
    InputError,
    Measurement,
    ParseResult,
    Post,
    Report,
    ReviewRequestSet,
    ReviewResult,
    RouteDecision,
    RuleMeasure,
    RulesResult,
)

AS_OF = date(2027, 4, 13)
D12 = date(2027, 4, 12)
H = M.TRUTH_HEADER


def write_truth(tmp_path, rows, header=H, name="truth.csv", encoding="utf-8-sig"):
    path = tmp_path / name
    lines = [",".join(header)] + [",".join(r) for r in rows]
    path.write_text("\n".join(lines) + "\n", encoding=encoding)
    return path


# ---- 正解の表 ----------------------------------------------------------------


def test_truth_header_has_no_author_columns():
    assert H == ["post_id", "block", "rule", "field", "outcome", "circumstance", "style", "reason_kind", "customer", "as_of"]
    assert not any(w in name for name in H for w in ("author", "担当", "posted", "投稿者"))


def test_read_truth_reads_m_h_and_m01_rows(tmp_path):
    path = write_truth(tmp_path, [
        ["p1", "2", "M04", "金額", "gap", "1", "丁寧", "先方の不在", "C-001", ""],
        ["p1", "3", "M05", "品目", "ledger", "", "丁寧", "", "C-002", ""],
        ["", "", "H04", "", "", "", "", "", "C-002", "2027-04-13"],
        ["", "", "M01", "2027-04-12", "", "", "", "", "C-003", ""],
    ])
    rows = M.read_truth(path)
    assert rows[0] == M.TruthRow("p1", 2, "M04", "金額", "gap", True, "丁寧", "先方の不在", "C-001", None)
    assert rows[1].circumstance is False and rows[1].outcome == "ledger"
    assert rows[2] == M.TruthRow("", None, "H04", "", "", False, "", "", "C-002", AS_OF)
    assert rows[3].rule == "M01" and rows[3].field == "2027-04-12" and rows[3].block is None


def test_read_truth_accepts_shift_jis_and_empty_table(tmp_path):
    path = write_truth(tmp_path, [["p1", "1", "M03", "状態", "gap", "0", "箇条書き", "", "C-001", ""]], encoding="cp932")
    assert M.read_truth(path)[0].style == "箇条書き"
    assert M.read_truth(write_truth(tmp_path, [], name="empty.csv")) == ()


@pytest.mark.parametrize("header,rows,word", [
    (H + ["author"], [], "知らない列: author"),  # 担当の列を足した表は受け取らない
    (H[:-1], [], "足りない列: as_of"),
    (H, [["p1", "1", "M99", "金額", "gap", "0", "", "", "", ""]], "知らない規則"),
    (H, [["p1", "1", "M04", "金額", "bad", "0", "", "", "", ""]], "outcome「bad」"),
    (H, [["p1", "x", "M04", "金額", "gap", "0", "", "", "", ""]], "block「x」"),
    (H, [["p1", "1", "M04", "金額", "gap", "yes", "", "", "", ""]], "circumstance「yes」"),
    (H, [["", "1", "M04", "金額", "gap", "0", "", "", "", ""]], "post_id と field"),
    (H, [["", "", "H01", "", "", "", "", "", "C-001", ""]], "as_of"),
    (H, [["", "", "H01", "", "", "", "", "", "", "2027-04-13"]], "customer"),
    (H, [["p1", "", "H01", "", "", "", "", "", "C-001", "2027-04-13"]], "post_id と block を空に"),
    (H, [["", "", "M01", "4/12", "", "", "", "", "C-001", ""]], "日付として読めません"),
    (H, [["", "", "H02", "", "", "", "", "", "C-001", "2027/4/13"]], "YYYY-MM-DD"),
    (H, [["p1", "1", "M04", "金額", "gap", "0", "", "", "", ""], ["p1", "1", "M04", "金額", "gap", "1", "", "", "", ""]], "同じ鍵"),
    (H, [["p1", "1", "M04", "金額", "gap", "0", "", "", "", "", "T-01"]], "見出しの無い値"),
])
def test_read_truth_rejects_bad_tables_with_place_and_fix(tmp_path, header, rows, word):
    path = write_truth(tmp_path, rows, header=header)
    with pytest.raises(InputError) as e:
        M.read_truth(path)
    assert word in str(e.value) and "truth.csv" in str(e.value)
    if rows:
        assert "行目" in str(e.value)


def test_read_truth_missing_file_or_wrong_kind(tmp_path):
    with pytest.raises(InputError, match="開けません"):
        M.read_truth(tmp_path / "none.csv")
    (tmp_path / "truth.txt").write_text("x", encoding="utf-8")
    with pytest.raises(InputError, match="CSV"):
        M.read_truth(tmp_path / "truth.txt")


def test_read_truth_does_not_modify_input(tmp_path):
    path = write_truth(tmp_path, [["p1", "1", "M03", "状態", "gap", "0", "", "", "", ""]])
    before = path.read_bytes()
    M.read_truth(path)
    assert path.read_bytes() == before and [p.name for p in tmp_path.iterdir()] == ["truth.csv"]


# ---- 数え方(部品は差し替え) ------------------------------------------------


def F(post_id, block, rule, field, outcome=OUTCOME_GAP, customer="C-001"):
    return Finding(post_id, block, rule, field, customer, D12, outcome, "")


def T(post_id, block, rule, field, outcome="gap", circ=False, style="丁寧", kind="", customer="", as_of=None):
    return M.TruthRow(post_id, block, rule, field, outcome, circ, style, kind, customer, as_of)


class Fakes:
    """差し替えた部品。呼ばれ方も覚えておく。"""

    def __init__(self, monkeypatch, findings, author_without, author_with=None, reviews=(), dropped=(),
                 hfindings_by_day=None, m01_by_day=None):
        self.findings = tuple(findings)
        self.author_without = set(author_without)
        self.author_with = set(author_with if author_with is not None else author_without)
        self.reviews, self.dropped = tuple(reviews), tuple(dropped)
        self.h_by_day = hfindings_by_day or {}
        self.m01_by_day = m01_by_day or {}
        self.decide_calls, self.parse_calls, self.history_days, self.validate_texts = [], [], [], []
        self.reports = (Report("p1", D12, "T-01", "2027-04-12T18:00:00", (Block(1, 1, "C-001", "C-001", (), "■1 得意先:C-001"),)),)
        monkeypatch.setattr(M.parse, "build_reports", self.build_reports)
        monkeypatch.setattr(M.rules, "check_reports", self.check_reports)
        monkeypatch.setattr(M.routing, "decide", self.decide)
        monkeypatch.setattr(M.review, "build_requests", self.build_requests)
        monkeypatch.setattr(M.review, "validate_results", self.validate_results)
        monkeypatch.setattr(M.history, "check_history", self.check_history)

    def build_reports(self, posts, cfg, **kw):
        self.parse_calls.append([p.id for p in posts])
        return ParseResult(self.reports, (), 0, 0, ())

    def check_reports(self, reports, ledgers, cfg, as_of):
        return RulesResult(self.findings + tuple(self.m01_by_day.get(as_of, ())), ())

    def build_requests(self, reports, findings, cfg, as_of):
        return ReviewRequestSet(as_of, "0" * 64, ())

    def validate_results(self, request, text):
        self.validate_texts.append(text)
        return self.reviews, self.dropped

    def decide(self, findings, reports, reviews, gate, cfg, as_of, fetch_partial, *, calendar, dropped=()):
        self.decide_calls.append(SimpleNamespace(reviews=reviews, gate=gate, cfg=cfg, as_of=as_of, partial=fetch_partial, calendar=calendar))
        author = self.author_without if reviews is None else self.author_with
        return {
            f.ident: RouteDecision(f.ident, DEST_AUTHOR if f.ident in author else DEST_SUPERVISOR)
            for f in findings
        }

    def check_history(self, reports, ledgers, cfg, as_of, **kw):
        self.history_days.append(as_of)
        return HistoryResult(tuple(self.h_by_day.get(as_of, ())), (), ())


LEDGERS = SimpleNamespace(calendar=Calendar())
POSTS = [
    Post("p1", "T-01", "2027-04-12T18:00:00", "訪問日報 2027-04-12 担当:T-01"),
    Post("p2", "T-02", "2027-04-12T18:10:00", "訪問日報 2027-04-12 担当:T-02"),
]


def scenario():
    """ツールの指摘と正解。規則 M03 に、数え方の全部の場合を1件ずつ置く。"""
    f_ok = F("p1", 1, "M03", "状態")            # 正解も書き漏れ・事情なし → 正しく返した
    f_nogap = F("p1", 2, "M03", "内容")         # 正解に行が無い → 書き漏れが無いのに返した
    f_circ = F("p2", 1, "M03", "約束")          # 正解は書き漏れだが事情あり → 事情があるのに返した
    f_notgap = F("p2", 2, "M03", "種別")        # 正解は unreadable(gap の行が無い)→ 書き漏れが無いのに返した
    f_sup = F("p2", 3, "M03", "引き継ぎ")       # 主任あて → 返した件数に入らない
    f_unread = F("p1", 3, "M04", "金額", OUTCOME_UNREADABLE)  # 正解は書き漏れ → 読めなかった
    f_reason = F("p1", 4, "M04", "金額", OUTCOME_REASONED)    # 正解は書き漏れ → 拾えなかった でも 読めなかった でもない
    f_m06 = F("p1", 1, "M06", "引き継ぎ")
    findings = [f_ok, f_nogap, f_circ, f_notgap, f_sup, f_unread, f_reason, f_m06]
    truth = [
        T("p1", 1, "M03", "状態"),
        T("p2", 1, "M03", "約束", circ=True, style="箇条書き", kind="先方の不在"),
        T("p2", 2, "M03", "種別", outcome="unreadable", style="箇条書き"),
        T("p2", 3, "M03", "引き継ぎ", style="箇条書き"),
        T("p1", 3, "M04", "金額"),
        T("p1", 4, "M04", "金額"),
        T("p1", 5, "M04", "金額"),               # ツールに同じ鍵が無い → 拾えなかった
        T("p1", 6, "M05", "品目", outcome="ledger"),  # 書き漏れの行ではない → 拾えなかった に数えない
        T("p1", 1, "M06", "引き継ぎ"),
    ]
    author = [f.ident for f in (f_ok, f_nogap, f_circ, f_notgap, f_m06)]
    return findings, truth, author


def test_measure_counts_returned_wrong_missed_unreadable(cfg, monkeypatch):
    findings, truth, author = scenario()
    Fakes(monkeypatch, findings, author)
    rep = M.measure(POSTS, LEDGERS, cfg, truth, AS_OF)
    m = rep.without_review
    assert rep.with_review is None
    assert set(m.rules) == set(AUTHOR_RULES)  # 件数が 0 の規則も載せる(門が「件数が足りない」と言えるように)
    assert m.rules["M03"] == RuleMeasure(returned=4, wrong_no_gap=2, wrong_circumstance=1, missed=0, unreadable=0)
    assert m.rules["M03"].wrong == 3
    assert m.rules["M04"] == RuleMeasure(returned=0, missed=1, unreadable=1)
    assert m.rules["M06"] == RuleMeasure(returned=1)
    assert m.rules["M05"] == RuleMeasure() and m.rules["M02"] == RuleMeasure()
    assert (m.config_hash, m.source, m.with_review) == (cfg.config_hash, "sample", False)
    assert (m.review_checked, m.review_wrong, m.review_dropped, m.review_abstained) == (0, 0, 0, 0)


def test_measure_group_breakdown_by_style_and_reason_kind(cfg, monkeypatch):
    findings, truth, author = scenario()
    Fakes(monkeypatch, findings, author)
    groups = M.measure(POSTS, LEDGERS, cfg, truth, AS_OF).without_review.groups
    assert groups == (
        GroupMeasure("M03", "reason_kind", "先方の不在", 1, 1),
        GroupMeasure("M03", "style", "丁寧", 2, 1),
        GroupMeasure("M03", "style", "箇条書き", 2, 2),
        GroupMeasure("M06", "style", "丁寧", 1, 0),
    )


def test_returned_from_report_missing_in_truth_goes_to_unknown_style(cfg, monkeypatch):
    f = F("p9", 1, "M07", "約束")
    Fakes(monkeypatch, [f], [f.ident])
    m = M.measure(POSTS, LEDGERS, cfg, [], AS_OF).without_review
    assert m.rules["M07"] == RuleMeasure(returned=1, wrong_no_gap=1)
    assert m.groups == (GroupMeasure("M07", "style", M.GROUP_UNKNOWN, 1, 1),)


def test_trial_routing_opens_everything_but_keeps_8_3_and_8_4a(cfg, monkeypatch):
    findings, truth, author = scenario()
    fakes = Fakes(monkeypatch, findings, author)
    M.measure(POSTS, LEDGERS, cfg, truth, AS_OF)
    (call,) = fakes.decide_calls
    assert call.reviews is None and call.partial is False and call.as_of == AS_OF and call.calendar is LEDGERS.calendar
    assert set(call.gate) == set(AUTHOR_RULES) and all(g.open for g in call.gate.values())  # 門を外す
    d = call.cfg.delivery
    assert d.to_author == AUTHOR_RULES                   # M02〜M07 を全部本人あて
    assert d.require_review is False                     # 下読み無し: §8.3c を効かせない
    assert d.max_findings_per_report == cfg.delivery.max_findings_per_report  # §8.4a は効かせる
    assert d.max_report_age_bizdays >= 10**6             # §8.4b は外す
    assert all(d.enabled_since[r] == date.min for r in AUTHOR_RULES)  # §8.4c は外す
    assert call.cfg.circumstance_words == cfg.circumstance_words      # §8.3b は設定のまま
    assert call.cfg.config_hash == cfg.config_hash
    assert cfg.delivery.to_author == ()  # 元の設定は書き換えない
    assert fakes.validate_texts == []


def test_measure_with_review_gives_both_variants(cfg, monkeypatch):
    findings, truth, author = scenario()
    with_author = author[:1] + author[4:]  # 下読みありでは、f_ok と f_m06 だけが本人あてに残る
    reviews = (
        ReviewResult("p1#1#x#A0", "A0", "p1", 1, choice="なし"),            # 正解は事情なし → 合っている
        ReviewResult("p2#1#x#A0", "A0", "p2", 1, choice="なし"),            # 正解は事情あり → 違う
        ReviewResult("p2#3#x#A0", "A0", "p2", 3, choice="あり", quote="x"),  # 正解は事情なし → 違う
        ReviewResult("p1#3#x#A0", "A0", "p1", 3, choice="判断できない"),      # 棄権 → 比べない
        ReviewResult("p1#2#x#A0", "A0", "p1", 2, choice="なし"),            # 正解に書き漏れの行が無い → 比べない
        ReviewResult("p1#1#x#A1", "A1", "p1", 1, choice="足りない", quote="x"),  # A0 以外は比べない
    )
    dropped = (DroppedReview("p1#9#x#A1", "依頼に無い・古い"), DroppedReview("p1#1#x#A2", "引用が原文に無い"))
    fakes = Fakes(monkeypatch, findings, author, with_author, reviews, dropped)
    rep = M.measure(POSTS, LEDGERS, cfg, truth, AS_OF, review_json_text='{"results": []}', source="own")
    assert fakes.validate_texts == ['{"results": []}']
    assert rep.without_review.rules["M03"].returned == 4 and rep.without_review.with_review is False
    w = rep.with_review
    assert w.with_review is True and w.source == "own"
    assert w.rules["M03"] == RuleMeasure(returned=1)
    assert w.rules["M04"] == RuleMeasure(returned=0, missed=1, unreadable=1)  # 拾えなかった・読めなかった は同じ
    assert (w.review_checked, w.review_wrong, w.review_dropped, w.review_abstained) == (3, 2, 2, 1)
    first, second = fakes.decide_calls
    assert first.reviews is None and first.cfg.delivery.require_review is False
    assert second.reviews == reviews and second.cfg.delivery.require_review is True


def test_measure_rejects_unknown_source(cfg, monkeypatch):
    Fakes(monkeypatch, [], [])
    with pytest.raises(InputError, match="sample か own"):
        M.measure(POSTS, LEDGERS, cfg, [], AS_OF, source="other")


def test_history_and_m01_compared_per_as_of(cfg, monkeypatch):
    d14 = date(2027, 4, 14)
    h = lambda rule, customer: HFinding(rule, customer, AS_OF, 1, True, "")  # noqa: E731
    m01 = Finding("", 0, "M01", "2027-04-12", "C-003", None, OUTCOME_GAP, "")
    m01_none = Finding("", 0, "M01", "2027-04-12", "", None, OUTCOME_GAP, "")
    fakes = Fakes(
        monkeypatch, [], [],
        hfindings_by_day={AS_OF: [h("H04", "C-002"), h("H04", "C-002"), h("H02", "C-009")], d14: [h("H01", "C-001")]},
        m01_by_day={AS_OF: [m01, m01_none]},
    )
    truth = [
        T("", None, "H04", "", "", customer="C-002", as_of=AS_OF),       # 合う(同じ得意先の2件めは数えない)
        T("", None, "H01", "", "", customer="C-001", as_of=AS_OF),       # 13日には出ない
        T("", None, "H01", "", "", customer="C-001", as_of=d14),         # 14日には出る
        T("", None, "M01", "2027-04-12", "", customer="C-003"),          # 合う(基準日は引数のもの)
        T("", None, "M01", "2027-04-09", "", customer="C-004"),          # ツールが出さなかった
    ]
    posts = POSTS + [Post("p3", "T-01", "2027-04-14T09:00:00", "訪問日報 2027-04-14 担当:T-01")]
    rep = M.measure(posts, LEDGERS, cfg, truth, AS_OF)
    assert rep.history_matched == 3
    assert rep.history_mismatches == (
        "正解にあるが、ツールが出さなかった: H01 C-001 基準日 2027-04-13",
        "正解にあるが、ツールが出さなかった: M01 C-004 予定の日 2027-04-09 基準日 2027-04-13",
        "ツールが出したが、正解に無い: H02 C-009 基準日 2027-04-13",
        "ツールが出したが、正解に無い: M01 (日報が無い) 予定の日 2027-04-12 基準日 2027-04-13",
    )
    assert fakes.history_days == [AS_OF, d14]
    # 13日の比べには、14日に投稿されたものを見せない(その朝にツールが見られた投稿だけ)
    assert fakes.parse_calls == [["p1", "p2", "p3"], ["p1", "p2"]]


def test_measure_report_has_no_author_or_post_time(cfg, monkeypatch, tmp_path):
    findings, truth, author = scenario()
    Fakes(monkeypatch, findings, author)
    rep = M.measure(POSTS, LEDGERS, cfg, truth, AS_OF)
    path = M.write_measurement(rep, tmp_path)
    for name in ("measurement.json", "measurement.md"):
        text = (tmp_path / name).read_text(encoding="utf-8")
        for secret in ("T-01", "T-02", "18:00", "author", "担当コード", "投稿者", "posted_at"):
            assert secret not in text, (name, secret)
    assert path == tmp_path / "measurement.json"


# ---- 結果のファイル ----------------------------------------------------------


def sample_report(with_review=True):
    without = Measurement("abc", "own", False, {r: RuleMeasure() for r in AUTHOR_RULES} | {
        "M03": RuleMeasure(returned=40, wrong_no_gap=1, wrong_circumstance=2, missed=3, unreadable=4),
    }, (GroupMeasure("M03", "style", "丁寧|長文", 25, 2), GroupMeasure("M03", "reason_kind", "先方の不在", 6, 1)))
    w = None
    if with_review:
        w = replace(without, with_review=True, rules=dict(without.rules) | {"M03": RuleMeasure(returned=30, wrong_no_gap=1)},
                    groups=(GroupMeasure("M03", "style", "丁寧|長文", 20, 1),),
                    review_checked=12, review_wrong=2, review_dropped=3, review_abstained=4)
    return M.MeasureReport(without, w, 5, ("ツールが出したが、正解に無い: H02 C-009 基準日 2027-04-13",))


def test_write_and_load_measurement_roundtrip_prefers_with_review(tmp_path):
    rep = sample_report()
    path = M.write_measurement(rep, tmp_path / "out")
    assert sorted(p.name for p in path.parent.iterdir()) == ["measurement.json", "measurement.md"]
    assert M.load_measurement(path) == rep.with_review
    obj = json.loads(path.read_text(encoding="utf-8"))
    assert (obj["config_hash"], obj["source"], obj["with_review"]) == ("abc", "own", True)
    assert obj["rules"]["M03"] == {"returned": 30, "wrong_no_gap": 1, "wrong_circumstance": 0, "missed": 0, "unreadable": 0}
    assert (obj["review_dropped"], obj["review_abstained"]) == (3, 4)
    assert obj["variants"]["without_review"]["rules"]["M03"]["returned"] == 40
    assert obj["variants"]["with_review"]["groups"] == [{"rule": "M03", "group": "style", "name": "丁寧|長文", "returned": 20, "wrong": 1}]
    assert obj["history"] == {"matched": 5, "mismatches": ["ツールが出したが、正解に無い: H02 C-009 基準日 2027-04-13"]}


def test_write_measurement_without_review_and_reproducible(tmp_path):
    rep = sample_report(with_review=False)
    path = M.write_measurement(rep, tmp_path)
    first = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    M.write_measurement(sample_report(with_review=False), tmp_path)
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == first
    loaded = M.load_measurement(path)
    assert loaded == rep.without_review and loaded.with_review is False
    assert json.loads(path.read_text(encoding="utf-8"))["variants"]["with_review"] is None


def test_measurement_md_is_readable_table():
    md = M.render_measurement_md(sample_report())
    assert md.startswith("# 測定の結果\n")
    assert "- 記録の出どころ(source): own" in md and "- 門が読む数字: 下読みあり" in md
    assert "| M03 | 40 | 3 | 1 | 2 | 7.5% | 3 | 4 |" in md       # 下読み無し
    assert "| M03 | 30 | 1 | 1 | 0 | 3.3% | 0 | 0 |" in md       # 下読みあり
    assert "| M02 | 0 | 0 | 0 | 0 | — | 0 | 0 |" in md           # 0 件の割合は出さない
    assert "| M03 | 丁寧/長文 | 25 | 2 | 8.0% |" in md             # 組の名前の縦棒で表が崩れない
    assert "- 検査で捨てた結果: 3 件" in md and "- 棄権(判断できない): 4 件" in md
    assert "- 正解と合った数: 5" in md and "- ツールが出したが、正解に無い: H02 C-009 基準日 2027-04-13" in md
    assert "担当ごとには数えていません" in md
    md2 = M.render_measurement_md(sample_report(with_review=False))
    assert "下読みの結果を渡していないので、数えていません。" in md2 and "- 門が読む数字: 下読み無し" in md2


def test_load_measurement_returns_none_when_missing_or_broken(tmp_path):
    assert M.load_measurement(tmp_path / "none.json") is None
    path = M.write_measurement(sample_report(), tmp_path)
    good = json.loads(path.read_text(encoding="utf-8"))

    def broken(change):
        obj = json.loads(json.dumps(good))
        change(obj)
        p = tmp_path / "broken.json"
        p.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
        return M.load_measurement(p)

    assert broken(lambda o: None) is not None
    assert broken(lambda o: o.pop("config_hash")) is None
    assert broken(lambda o: o.update(config_hash="")) is None
    assert broken(lambda o: o.update(source="other")) is None
    assert broken(lambda o: o.update(with_review="yes")) is None
    assert broken(lambda o: o.update(rules=[])) is None
    assert broken(lambda o: o["rules"].update(H01={"returned": 1})) is None
    assert broken(lambda o: o["rules"]["M03"].update(returned="30")) is None
    assert broken(lambda o: o["rules"]["M03"].update(returned=True)) is None
    assert broken(lambda o: o["rules"]["M03"].update(returned=-1)) is None
    assert broken(lambda o: o["rules"]["M03"].pop("missed")) is None
    assert broken(lambda o: o["rules"]["M03"].update(returned=0, wrong_no_gap=5)) is None  # 誤りが返した件数より多い
    assert broken(lambda o: o.update(groups={})) is None
    assert broken(lambda o: o["groups"][0].update(group="author")) is None
    assert broken(lambda o: o["groups"][0].update(wrong=999)) is None
    assert broken(lambda o: o.update(review_checked="12")) is None
    (tmp_path / "text.json").write_text("{ こわれた", encoding="utf-8")
    assert M.load_measurement(tmp_path / "text.json") is None
    (tmp_path / "list.json").write_text("[]", encoding="utf-8")
    assert M.load_measurement(tmp_path / "list.json") is None
    (tmp_path / "bin.json").write_bytes(b"\xff\xfe\x00")
    assert M.load_measurement(tmp_path / "bin.json") is None
