"""測定(§12)。ツールがどれだけ間違えるかを、正解の表と比べて数える。担当ごとには切らない。

決まり:
- 入力(truth.csv)にも出力(measurement.json / measurement.md)にも、担当コード・投稿者・投稿の時刻を置かない。
  正解の表に知らない列があれば止める(担当の列を足して担当ごとに切る使い方をさせない)。
- 状態(SQLite)は使わない。日数は引数の基準日と、正解の表の as_of だけから決まる。
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path
from typing import Mapping, Sequence

# 部品は名前で引く(まだ無い部品を、試験が差し替えられるように。from で写すと差し替えが効かない)
from . import history, parse, review, routing, rules, writers
from .config import Config, ReadLimits
from .ledgers import Ledgers
from .model import (
    AUTHOR_RULES,
    DEST_AUTHOR,
    OUTCOME_GAP,
    OUTCOME_UNREADABLE,
    OUTCOMES,
    RULES_H,
    Finding,
    GateDecision,
    GroupMeasure,
    InputError,
    Measurement,
    Post,
    ReviewResult,
    RuleMeasure,
)
from .normalize import MAX_YEAR, MIN_YEAR, fold_dashes, structural
from .parse import MAX_NUMBER_DIGITS as _MAX_BLOCK_DIGITS
from .readers import FileRejected, read_table, too_many_columns

TRUTH_HEADER = ["post_id", "block", "rule", "field", "outcome", "circumstance", "style", "reason_kind", "customer", "as_of"]

SOURCES = ("sample", "own")
GROUP_STYLE, GROUP_REASON = "style", "reason_kind"
GROUP_UNKNOWN = "(正解の表に無い)"  # 正解の行が1つも無い日報から返した指摘の、文体の組の名前
JSON_NAME, MD_NAME = "measurement.json", "measurement.md"
_TRUTH_RULES = AUTHOR_RULES + ("M01",) + RULES_H
# §8.4b(日報の古さ)を効かせないための大きな数。測定は古い記録にもかけるので、古さでは主任に倒さない
_NO_AGE_LIMIT = 10**6


@dataclass(frozen=True)
class TruthRow:
    """正解の表の1行(§12.1)。担当コードの列は無い。"""

    post_id: str
    block: int | None
    rule: str
    field: str
    outcome: str
    circumstance: bool
    style: str
    reason_kind: str
    customer: str
    as_of: date | None


@dataclass(frozen=True)
class MeasureReport:
    """測定の結果。下読みを渡したとき・渡さないときの2通り(§12.2)。"""

    without_review: Measurement
    with_review: Measurement | None  # 下読みの結果を渡さなければ None
    history_matched: int  # H と M01 の、正解と合った数
    history_mismatches: tuple[str, ...]  # 不一致の一覧(規則・得意先・基準日。担当を書かない)


# ---- 正解の表 ----------------------------------------------------------------


def _cell(value) -> str:
    return "" if value is None else str(value).strip()


def read_truth(path: Path) -> tuple[TruthRow, ...]:
    """truth.csv を読む。列が違う・値が決まった語でなければ InputError(場所と直し方つき)。"""
    path = Path(path)
    name = path.name
    try:
        data = path.read_bytes()
    except OSError:
        raise InputError(f"正解の表 {name} を開けません。--truth のパスを確かめてください。") from None
    if path.suffix.lower() != ".csv":
        raise InputError(f"正解の表 {name} は CSV(.csv)で渡してください。")
    try:
        header, body = read_table(path, data, ReadLimits())
    except FileRejected as e:
        raise InputError(f"正解の表 {name} を読めません。{e}") from None
    header = [_cell(h) for h in header]
    missing = [h for h in TRUTH_HEADER if h not in header]
    extra = [h for h in header if h not in TRUTH_HEADER]
    if missing or extra or len(header) != len(TRUTH_HEADER):
        parts = []
        if missing:
            parts.append("足りない列: " + "、".join(missing))
        if extra:
            # 担当の列などを足した表は受け取らない(§12.2「担当ごとには切らない」)
            parts.append("知らない列: " + "、".join(h or "(空)" for h in extra))
        if not parts:
            parts.append("同じ列が2回あります")
        raise InputError(
            f"正解の表 {name} の見出しが決まりと違います({'/'.join(parts)})。"
            f"見出しは {','.join(TRUTH_HEADER)} の10列だけにしてください。"
        )
    index = {h: header.index(h) for h in TRUTH_HEADER}
    rows: list[TruthRow] = []
    seen: dict[tuple, int] = {}
    for number, values in body:
        if len(values) > len(header):
            raise InputError(f"正解の表 {name} の {number} 行目は、{too_many_columns(len(header), len(values))}")
        get = lambda col: _cell(values[index[col]]) if index[col] < len(values) else ""  # noqa: E731
        row = _truth_row(name, number, get)
        key = (row.post_id, row.block, row.rule, row.field, row.outcome, row.customer, row.as_of)
        if key in seen:
            raise InputError(
                f"正解の表 {name} の {number} 行目は、{seen[key]} 行目と同じ鍵です。どちらかを消してください。"
            )
        seen[key] = number
        rows.append(row)
    return tuple(rows)


def _truth_row(name: str, number: int, get) -> TruthRow:
    where = f"正解の表 {name} の {number} 行目"
    rule = get("rule")
    if rule not in _TRUTH_RULES:
        raise InputError(f"{where}: rule「{rule}」は知らない規則です。{'・'.join(_TRUTH_RULES)} のどれかにしてください。")
    as_of = _truth_date(get("as_of"), where, "as_of")
    circ = get("circumstance")
    if circ not in ("", "0", "1"):
        raise InputError(f"{where}: circumstance「{circ}」を読めません。事情が書いてあれば 1、無ければ 0 にしてください。")
    post_id, block_text, field, outcome, customer = get("post_id"), get("block"), get("field"), get("outcome"), get("customer")
    if rule in AUTHOR_RULES:
        if not post_id or not field:
            raise InputError(f"{where}: {rule} の行には post_id と field(欄の名前)が要ります。")
        if not block_text.isascii() or not block_text.isdigit():
            raise InputError(f"{where}: block「{block_text[:20]}」を読めません。ブロックの番号を半角の数字で書いてください。")
        if len(block_text) > _MAX_BLOCK_DIGITS:
            raise InputError(f"{where}: block の番号が長すぎます。{_MAX_BLOCK_DIGITS} 桁までの数字で書いてください。")
        if outcome not in OUTCOMES:
            raise InputError(f"{where}: outcome「{outcome}」は決まった語ではありません。{'/'.join(OUTCOMES)} のどれかにしてください。")
        block: int | None = int(block_text)
    else:
        # H と M01 は日報の鍵を持たない(§12.1)。書いてあれば、行の種類の取り違えとして止める
        if post_id or block_text:
            raise InputError(f"{where}: {rule} の行では post_id と block を空にしてください(得意先と基準日で比べます)。")
        if outcome not in ("",) + OUTCOMES:
            raise InputError(f"{where}: outcome「{outcome}」は決まった語ではありません。空にするか {'/'.join(OUTCOMES)} のどれかにしてください。")
        block = None
        if rule == "M01":
            day = _truth_date(field, where, "field")
            if day is None:
                raise InputError(f"{where}: M01 の行では field に予定の日付(YYYY-MM-DD)を書いてください。")
            field = day.isoformat()
        else:
            if not customer:
                raise InputError(f"{where}: {rule} の行には customer(得意先コード)が要ります。")
            if as_of is None:
                raise InputError(f"{where}: {rule} の行には as_of(その指摘が出るべき基準日。YYYY-MM-DD)が要ります。")
    return TruthRow(
        post_id=post_id, block=block, rule=rule, field=field, outcome=outcome, circumstance=circ == "1",
        style=get("style"), reason_kind=get("reason_kind"), customer=customer, as_of=as_of,
    )


def _truth_date(text: str, where: str, column: str) -> date | None:
    if not text:
        return None
    try:
        day = date.fromisoformat(text)
    except ValueError:
        raise InputError(f"{where}: {column}「{text}」を日付として読めません。YYYY-MM-DD で書いてください。") from None
    if not MIN_YEAR <= day.year <= MAX_YEAR:
        # 範囲の外の日付は、日数の計算の途中で date の上限・下限を越えて落ちる
        raise InputError(
            f"{where}: {column}「{text}」は扱える範囲の外です。{MIN_YEAR} 年から {MAX_YEAR} 年の日付にしてください。"
        )
    return day


# ---- 数え方(§12.2) ---------------------------------------------------------


def _trial_config(cfg: Config, require_review: bool) -> Config:
    """仮の届け先の設定。M02〜M07 を全部本人あてにし、§8.3 と §8.4a だけを効かせる。

    §8.4b(日報の古さ)と §8.4c(始めた日)は、ツールの読みの誤りとは関係が無いので外す。
    """
    delivery = replace(
        cfg.delivery,
        to_author=tuple(AUTHOR_RULES),
        enabled_since={rule: date.min for rule in AUTHOR_RULES},
        max_report_age_bizdays=_NO_AGE_LIMIT,
        require_review=require_review,
    )
    return replace(cfg, delivery=delivery)


class _Truth:
    """正解の表の引き方。"""

    def __init__(self, truth: Sequence[TruthRow]):
        self.m_rows = [t for t in truth if t.rule in AUTHOR_RULES]
        self.by_key: dict[tuple, list[TruthRow]] = {}
        self.by_block: dict[tuple, list[TruthRow]] = {}
        self.style_by_post: dict[str, str] = {}
        for t in self.m_rows:
            self.by_key.setdefault((t.post_id, t.block, t.rule, t.field), []).append(t)
            self.by_block.setdefault((t.post_id, t.block), []).append(t)
        # 文体の組は日報ごと(§12.1)。H の行は日報を持たないので、M の行だけから引く
        for t in truth:
            if t.post_id and t.style:
                self.style_by_post.setdefault(t.post_id, t.style)

    def gap_rows(self, key: tuple) -> list[TruthRow]:
        return [t for t in self.by_key.get(key, ()) if t.outcome == OUTCOME_GAP]

    def style(self, post_id: str) -> str:
        return self.style_by_post.get(post_id, GROUP_UNKNOWN)

    def reason_kind(self, f: Finding) -> str:
        for t in self.gap_rows(f.key):
            if t.reason_kind:
                return t.reason_kind
        for t in self.by_block.get((f.post_id, f.block), ()):
            if t.reason_kind:
                return t.reason_kind
        return ""


def _count(
    findings: Sequence[Finding], decisions: Mapping, truth: _Truth
) -> tuple[dict[str, RuleMeasure], tuple[GroupMeasure, ...]]:
    counts = {rule: Counter() for rule in AUTHOR_RULES}
    groups: dict[tuple[str, str, str], Counter] = {}
    for f in findings:
        if f.rule not in AUTHOR_RULES:
            continue
        d = decisions.get(f.ident)
        if d is None or d.dest != DEST_AUTHOR:
            continue
        c = counts[f.rule]
        c["returned"] += 1
        gaps = truth.gap_rows(f.key)
        wrong = True
        if f.outcome != OUTCOME_GAP or not gaps:
            # 書き漏れが無いのに返した。書き漏れでない判定が本人あてになった場合(届け先の誤り)もここに数える
            c["wrong_no_gap"] += 1
        elif any(t.circumstance for t in gaps):
            c["wrong_circumstance"] += 1
        else:
            wrong = False
        names = [(GROUP_STYLE, truth.style(f.post_id))]
        kind = truth.reason_kind(f)
        if kind:
            names.append((GROUP_REASON, kind))
        for group, name in names:
            g = groups.setdefault((f.rule, group, name), Counter())
            g["returned"] += 1
            g["wrong"] += wrong
    # 拾えなかった・読めなかった は、届け先に関係なく、点検の結果だけで決まる
    tool_outcomes: dict[tuple, set[str]] = {}
    for f in findings:
        tool_outcomes.setdefault(f.key, set()).add(f.outcome)
    for key in truth.by_key:
        if not truth.gap_rows(key):
            continue
        rule = key[2]
        got = tool_outcomes.get(key)
        if not got:
            counts[rule]["missed"] += 1
        elif OUTCOME_GAP not in got and OUTCOME_UNREADABLE in got:
            counts[rule]["unreadable"] += 1
    rule_measures = {
        rule: RuleMeasure(
            returned=c["returned"], wrong_no_gap=c["wrong_no_gap"], wrong_circumstance=c["wrong_circumstance"],
            missed=c["missed"], unreadable=c["unreadable"],
        )
        for rule, c in counts.items()
    }
    group_measures = tuple(
        GroupMeasure(rule=rule, group=group, name=name, returned=c["returned"], wrong=c["wrong"])
        for (rule, group, name), c in sorted(groups.items())
    )
    return rule_measures, group_measures


def _review_accuracy(reviews: Sequence[ReviewResult], truth: _Truth) -> tuple[int, int]:
    """下読みの当たり外れ(n 件中 m 件)。比べられるのは A0 だけ(正解の表にあるのは「事情が書いてあるか」だけ)。

    棄権は数えない。正解に書き漏れの行が無いブロックの結果も数えない(正解の側に事情の有無が無い)。
    """
    checked = wrong = 0
    for r in reviews:
        if r.aspect != "A0" or r.abstained:
            continue
        gaps = [t for t in truth.by_block.get((r.post_id, r.block), ()) if t.outcome == OUTCOME_GAP]
        if not gaps:
            continue
        checked += 1
        wrong += (r.choice == "あり") != any(t.circumstance for t in gaps)
    return checked, wrong


def _history_compare(
    posts: Sequence[Post], ledgers: Ledgers, cfg: Config, truth: Sequence[TruthRow], as_of: date,
    main_reports, main_findings: Sequence[Finding],
) -> tuple[int, tuple[str, ...]]:
    """H と M01 を、正解の基準日ごとに比べる(§12.2 の最後)。一致の数と、不一致の一覧だけを返す。"""
    expected: dict[date, set[tuple[str, str, str]]] = {as_of: set()}
    for t in truth:
        if t.rule in RULES_H:
            expected.setdefault(t.as_of or as_of, set()).add((t.rule, t.customer, ""))
        elif t.rule == "M01":
            expected.setdefault(t.as_of or as_of, set()).add((t.rule, t.customer, t.field))
    matched = 0
    mismatches: list[str] = []
    for day in sorted(expected):
        limit = day.isoformat()
        # その基準日の朝にツールが見られた投稿だけで組み直す(後から来た訂正で、過去の基準日の結果が変わらないように)
        visible = [p for p in posts if p.posted_at[:10] <= limit]
        everything = len(visible) == len(posts)
        reports = main_reports if everything else parse.build_reports(visible, cfg).reports
        if everything and day == as_of:
            m_findings = main_findings
        else:
            m_findings = rules.check_reports(reports, ledgers, cfg, day).findings
        got = {(f.rule, f.customer, f.field) for f in m_findings if f.rule == "M01"}
        got |= {(h.rule, h.customer, "") for h in history.check_history(reports, ledgers, cfg, day).findings}
        want = expected[day]
        matched += len(want & got)
        for rule, customer, field in sorted(want - got):
            mismatches.append(_mismatch("正解にあるが、ツールが出さなかった", rule, customer, field, day))
        for rule, customer, field in sorted(got - want):
            mismatches.append(_mismatch("ツールが出したが、正解に無い", rule, customer, field, day))
    return matched, tuple(mismatches)


def _mismatch(what: str, rule: str, customer: str, field: str, day: date) -> str:
    target = customer or "(日報が無い)"
    extra = f" 予定の日 {field}" if field else ""
    return f"{what}: {rule} {target}{extra} 基準日 {day.isoformat()}"


def _check_group_names(truth: Sequence[TruthRow], posts: Sequence[Post], cfg: Config) -> None:
    """組の名前(style・reason_kind)が人を見分ける値なら、数える前に止める(§12.2「担当ごとには切らない」)。

    見出しに担当の列が無くても、組の名前に担当コードを書けば、組ごとの内訳がそのまま担当ごとの集計になる。
    見るのは、担当コードの形(設定の [format] author_code。ハイフンに似た字と全角もそろえて探す)と、
    渡された投稿の投稿者の値そのもの。別名(「A組」など)に置き換えたものは、ここでは見分けられない。
    誤りの文には、値を出さない(列の名前と行の数だけ)。
    """
    authors = {fold_dashes(structural(p.author)) for p in posts} - {""}
    bad: dict[str, int] = {}
    for row in truth:
        for column, value in ((GROUP_STYLE, row.style), (GROUP_REASON, row.reason_kind)):
            name = fold_dashes(structural(value))
            if name and (name in authors or cfg.format.author_code.search(name)):
                bad[column] = bad.get(column, 0) + 1
    if bad:
        found = "、".join(f"{column} に {count} 行" for column, count in sorted(bad.items()))
        raise InputError(
            f"正解の表の、組の名前の列に、担当コード(または投稿者の値)に見える値があります({found})。"
            "組ごとの内訳が担当ごとの集計になるので、測定を止めました。style(文体の組)と reason_kind(事情の種類)は、"
            "人を見分けない名前(例: 標準、丁寧)に書き直してください。"
        )


def measure(
    posts: Sequence[Post],
    ledgers: Ledgers,
    cfg: Config,
    truth: Sequence[TruthRow],
    as_of: date,
    review_json_text: str | None = None,
    source: str = "sample",
) -> MeasureReport:
    """§12.2 の数え方で測る。M02〜M07 を全部本人あてにし、門を外し、§8.3 と §8.4a を効かせた仮の届け先で数える。

    H の行は、正解の as_of ごとに check_history をかけて比べる。状態(SQLite)は使わない。
    """
    if source not in SOURCES:
        raise InputError(f"測定の出どころ「{source}」は使えません。--source は sample か own にしてください。")
    posts = list(posts)
    _check_group_names(truth, posts, cfg)
    reports = parse.build_reports(posts, cfg).reports
    findings = tuple(rules.check_reports(reports, ledgers, cfg, as_of).findings)
    table = _Truth(truth)
    open_gate = {rule: GateDecision(rule=rule, open=True) for rule in AUTHOR_RULES}

    def trial(reviews, require_review: bool, dropped=()) -> tuple[dict[str, RuleMeasure], tuple[GroupMeasure, ...]]:
        decisions = routing.decide(
            findings, reports, reviews, open_gate, _trial_config(cfg, require_review), as_of, False,
            calendar=ledgers.calendar, dropped=dropped,
        )
        return _count(findings, decisions, table)

    # 下読み無し: §8.3c を効かせない(§12.2)。require_review を外し、下読みの結果も渡さない
    rule_measures, group_measures = trial(None, False)
    without = Measurement(
        config_hash=cfg.config_hash, source=source, with_review=False, rules=rule_measures, groups=group_measures,
    )
    with_review = None
    if review_json_text is not None:
        requests = review.build_requests(reports, findings, cfg, as_of)
        passed, dropped = review.validate_results(requests, review_json_text)
        rule_measures, group_measures = trial(tuple(passed), True, tuple(dropped))
        checked, wrong = _review_accuracy(passed, table)
        with_review = Measurement(
            config_hash=cfg.config_hash, source=source, with_review=True, rules=rule_measures, groups=group_measures,
            review_checked=checked, review_wrong=wrong, review_dropped=len(dropped),
            review_abstained=sum(1 for r in passed if r.abstained),
        )
    matched, mismatches = _history_compare(posts, ledgers, cfg, truth, as_of, reports, findings)
    return MeasureReport(
        without_review=without, with_review=with_review, history_matched=matched, history_mismatches=mismatches,
    )


# ---- 結果のファイル(§12.3) -------------------------------------------------


def _rules_dict(m: Measurement) -> dict:
    return {
        rule: {
            "returned": r.returned, "wrong_no_gap": r.wrong_no_gap, "wrong_circumstance": r.wrong_circumstance,
            "missed": r.missed, "unreadable": r.unreadable,
        }
        for rule, r in sorted(m.rules.items())
    }


def _groups_list(m: Measurement) -> list[dict]:
    return [
        {"rule": g.rule, "group": g.group, "name": g.name, "returned": g.returned, "wrong": g.wrong} for g in m.groups
    ]


def _measurement_dict(m: Measurement) -> dict:
    return {
        "config_hash": m.config_hash, "source": m.source, "with_review": m.with_review,
        "rules": _rules_dict(m), "groups": _groups_list(m),
        "review_checked": m.review_checked, "review_wrong": m.review_wrong,
        "review_dropped": m.review_dropped, "review_abstained": m.review_abstained,
    }


def _pct(part: int, whole: int) -> str:
    return f"{part / whole * 100:.1f}%" if whole else "—"


def _md_cell(text: str) -> str:
    # 組の名前は正解の表から来る。表の区切りとして働かないようにする
    return str(text).replace("|", "/").replace("\n", " ")


def _md_variant(title: str, m: Measurement) -> list[str]:
    out = [f"## {title}", ""]
    out.append("| 規則 | 本人あてに返した | 誤って返した | うち書き漏れ無し | うち事情あり | 誤りの割合 | 拾えなかった | 読めなかった |")
    out.append("|---|---:|---:|---:|---:|---:|---:|---:|")
    for rule, r in sorted(m.rules.items()):
        out.append(
            f"| {rule} | {r.returned} | {r.wrong} | {r.wrong_no_gap} | {r.wrong_circumstance} | "
            f"{_pct(r.wrong, r.returned)} | {r.missed} | {r.unreadable} |"
        )
    out.append("")
    for group, label in ((GROUP_STYLE, "文体の組ごと"), (GROUP_REASON, "事情の種類ごと")):
        part = [g for g in m.groups if g.group == group]
        out.extend([f"### {label}", ""])
        if not part:
            out.extend(["(ありません)", ""])
            continue
        out.append("| 規則 | 組 | 本人あてに返した | 誤って返した | 誤りの割合 |")
        out.append("|---|---|---:|---:|---:|")
        for g in part:
            out.append(f"| {g.rule} | {_md_cell(g.name)} | {g.returned} | {g.wrong} | {_pct(g.wrong, g.returned)} |")
        out.append("")
    if m.with_review:
        out.extend([
            "### 下読みの結果", "",
            f"- 検査で捨てた結果: {m.review_dropped} 件",
            f"- 棄権(判断できない): {m.review_abstained} 件",
            f"- 「事情が書かれているか」(A0)を正解と比べた件数: {m.review_checked} 件、うち正解と違った件数: {m.review_wrong} 件",
            "",
        ])
    return out


def render_measurement_md(report: MeasureReport) -> str:
    """人が読む表。実行時刻を埋めない。担当ごとの切り口を持たない。"""
    main = report.with_review or report.without_review
    out = [
        "# 測定の結果", "",
        f"- 点検のハッシュ(config_hash): {main.config_hash}",
        f"- 記録の出どころ(source): {main.source}",
        f"- 門が読む数字: {'下読みあり' if main.with_review else '下読み無し'}",
        "- 割合の分母は、本人あてに返した件数です。担当ごとには数えていません。",
        "",
    ]
    out.extend(_md_variant("下読み無し(§8.3c を効かせない)", report.without_review))
    if report.with_review is not None:
        out.extend(_md_variant("下読みあり", report.with_review))
    else:
        out.extend(["## 下読みあり", "", "下読みの結果を渡していないので、数えていません。", ""])
    out.extend(["## H と M01(正解との一致)", "", f"- 正解と合った数: {report.history_matched}",
                f"- 合わなかった数: {len(report.history_mismatches)}", ""])
    out.extend(f"- {_md_cell(line)}" for line in report.history_mismatches)
    return "\n".join(out).rstrip("\n") + "\n"


def write_measurement(report: MeasureReport, out_dir: Path, json_name: str = JSON_NAME) -> Path:
    """measurement.json(§12.3)と measurement.md を書き、JSON のパスを返す。

    門が読むのは、下読みありの結果があればそれ、無ければ下読み無しの結果(with_review の値で見分ける)。
    """
    out_dir = Path(out_dir)
    main = report.with_review or report.without_review
    obj = _measurement_dict(main)
    # 2通りとも残す(§12.2)。門が読むのは上の階の数字だけ
    obj["variants"] = {
        "without_review": _measurement_dict(report.without_review),
        "with_review": _measurement_dict(report.with_review) if report.with_review is not None else None,
    }
    obj["history"] = {"matched": report.history_matched, "mismatches": list(report.history_mismatches)}
    # 名前は呼ぶ側が決められる(設定の [paths] measurement と同じ名前にして、門が読む場所とずれないように)
    path = out_dir / json_name
    writers.write_json_atomic(path, obj)
    writers.write_text_atomic(out_dir / MD_NAME, render_measurement_md(report))
    return path


def _count_value(value) -> int:
    # bool は int の仲間だが、件数として受け取らない(true を 1 件と読まない)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("件数ではない")
    return value


def load_measurement(path: Path) -> Measurement | None:
    """measurement.json を読む。無い・読めない・形が違えば None(門は「測定の結果が無い」として閉じる)。"""
    try:
        obj = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(obj, dict):
            return None
        config_hash, source, with_review = obj["config_hash"], obj["source"], obj["with_review"]
        if not isinstance(config_hash, str) or not config_hash or source not in SOURCES or not isinstance(with_review, bool):
            return None
        raw_rules = obj["rules"]
        if not isinstance(raw_rules, dict):
            return None
        measured: dict[str, RuleMeasure] = {}
        for rule, r in raw_rules.items():
            if rule not in AUTHOR_RULES or not isinstance(r, dict):
                return None
            m = RuleMeasure(
                returned=_count_value(r["returned"]), wrong_no_gap=_count_value(r["wrong_no_gap"]),
                wrong_circumstance=_count_value(r["wrong_circumstance"]),
                missed=_count_value(r["missed"]), unreadable=_count_value(r["unreadable"]),
            )
            if m.wrong > m.returned:
                return None  # 誤りが返した件数より多い表は、手で直したか壊れている。信用しない
            measured[rule] = m
        raw_groups = obj["groups"]
        if not isinstance(raw_groups, list):
            return None
        groups: list[GroupMeasure] = []
        for g in raw_groups:
            if not isinstance(g, dict) or g["rule"] not in AUTHOR_RULES or g["group"] not in (GROUP_STYLE, GROUP_REASON):
                return None
            if not isinstance(g["name"], str):
                return None
            gm = GroupMeasure(
                rule=g["rule"], group=g["group"], name=g["name"],
                returned=_count_value(g["returned"]), wrong=_count_value(g["wrong"]),
            )
            if gm.wrong > gm.returned:
                return None
            groups.append(gm)
        return Measurement(
            config_hash=config_hash, source=source, with_review=with_review, rules=measured, groups=tuple(groups),
            review_checked=_count_value(obj.get("review_checked", 0)), review_wrong=_count_value(obj.get("review_wrong", 0)),
            review_dropped=_count_value(obj.get("review_dropped", 0)),
            review_abstained=_count_value(obj.get("review_abstained", 0)),
        )
    except (OSError, ValueError, KeyError, TypeError):
        # 無い・読めない・形が違う は、どれも「測定の結果が無い」と同じ(門が閉じる側)
        return None
