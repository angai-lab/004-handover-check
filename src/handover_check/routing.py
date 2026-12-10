"""届け先を決める(§8.1〜§8.4)。既定はすべて主任。迷ったら主任に倒す。"""

from __future__ import annotations

import re
from collections import Counter
from datetime import date
from typing import Mapping, Sequence

from .bizdays import Calendar
from .config import Config
from .model import (
    AUTHOR_RULES,
    DEST_AUTHOR,
    DEST_HOLD,
    DEST_SUPERVISOR,
    OUTCOME_LEDGER,
    OUTCOME_REASONED,
    OUTCOME_UNREADABLE,
    Block,
    DroppedReview,
    Finding,
    FindingId,
    GateDecision,
    Measurement,
    Report,
    ReviewResult,
    RouteDecision,
)
from .model import KIND_CANCEL, REASON_WORDS
from .normalize import (
    HANDOVER_UNDECIDED, READ_OK, VALUE_REASONED, canon_word, classify_value, parse_handover, parse_kind, squash,
    structural,
)

SOURCE_OWN, SOURCE_SAMPLE = "own", "sample"

# 理由の語。朝の一覧と run-log.json にそのまま出るので、本文・担当コードを入れない
REASON_HOLD_PARTIAL = "取得が途中(保留)"
REASON_BLOCK_REASONED = "ブロックに理由つきの欄がある"
REASON_BLOCK_WORD = "ブロックに事情を表す語がある"
REASON_BLOCK_LOOKS_REASONED = "理由つきに見える書き方がある"
REASON_REVIEW_DROPPED = "下読みの結果に捨てたものがある"
REASON_NO_REVIEW = "下読みを取り込んでいない"
REASON_REVIEW_MISSING = "下読みの結果が無い"
REASON_REVIEW_YES = "下読みが事情ありとした"
REASON_REVIEW_ABSTAIN = "下読みが判断できないとした"
REASON_TOO_MANY = "様式が伝わっていない"
REASON_TOO_OLD = "日報の日付から営業日がたちすぎている"
REASON_BEFORE_START = "本人あてを始めた日より前の日報"
REASON_NO_REPORT = "日報かブロックが見つからない"
_OUTCOME_REASONS = {
    OUTCOME_UNREADABLE: "読めなかった",
    OUTCOME_LEDGER: "台帳の確認",
    OUTCOME_REASONED: "理由つき",
}


def gate(
    cfg: Config, measurement: Measurement | None, disputes: Mapping[str, int], dry_run: bool
) -> dict[str, GateDecision]:
    """規則の門(§8.2)。M02〜M07 のそれぞれについて、本人あてが有効かと、閉じた理由を全部返す。

    measurement … measure.load_measurement の結果。ファイルが無い・読めないなら None
    disputes    … 規則ごとの「誤り」の件数(state.dispute_counts())
    dry_run     … 試し実行か(cfg.delivery.mode が "send" でない、または状態に鍵がかかっている)。
                  出どころが sample の測定は、このときだけ有効(§8.2 の 6)
    止めない。閉じた規則は主任あてに落ちる。
    """
    g = cfg.gate
    result: dict[str, GateDecision] = {}
    for rule in AUTHOR_RULES:
        reasons: list[str] = []
        if rule not in cfg.delivery.to_author:  # 1
            reasons.append("設定の to_author に無い")
        if measurement is None:  # 2
            reasons.append("測定の結果が無い")
        elif measurement.config_hash != cfg.config_hash:
            # 古い測定の数字は、いまの点検のしかたの数字ではない。3〜6 は見ずに、この理由だけを出す
            reasons.append("測定の後で点検の設定が変わった(測定をやり直す)")
        else:
            reasons.extend(_measure_reasons(rule, measurement, cfg, dry_run))
        if disputes.get(rule, 0) >= g.max_disputes:  # 7
            reasons.append(f"「誤り」の返信が上限に達した({disputes.get(rule, 0)} 件、上限 {g.max_disputes})")
        result[rule] = GateDecision(rule, not reasons, tuple(reasons))
    return result


def _measure_reasons(rule: str, m: Measurement, cfg: Config, dry_run: bool) -> list[str]:
    """§8.2 の 3〜6。測定の数字がいまの設定のものと分かっているときだけ呼ぶ。"""
    g = cfg.gate
    reasons: list[str] = []
    rm = m.rules.get(rule)
    returned = rm.returned if rm else 0
    wrong = rm.wrong if rm else 0
    if returned < g.min_returned:  # 3
        reasons.append(f"測定の件数が足りない({returned} 件、下限 {g.min_returned})")
    # 4。0 件のときは割合が決まらない。3 で閉じているので、ここでは足さない
    if returned > 0 and wrong / returned > g.max_wrong_rate:
        reasons.append(f"誤って本人に返した割合が上限を超えた({wrong}/{returned}、上限 {g.max_wrong_rate})")
    worst: tuple[float, str, int, int] | None = None  # 5
    for grp in m.groups:
        if grp.rule != rule or grp.returned < g.group_min_returned or grp.returned <= 0:
            continue
        rate = grp.wrong / grp.returned
        if worst is None or rate > worst[0]:
            worst = (rate, f"{grp.group}:{grp.name}", grp.wrong, grp.returned)
    if worst is not None and worst[0] > g.group_max_wrong_rate:
        reasons.append(
            f"組ごとの最悪の割合が上限を超えた({worst[1]} {worst[2]}/{worst[3]}、上限 {g.group_max_wrong_rate})"
        )
    if m.source == SOURCE_SAMPLE:  # 6
        if not dry_run:
            reasons.append("測定が見本の記録(sample)。自分の記録(own)で測定するまで、試し実行だけ")
    elif m.source != SOURCE_OWN:
        reasons.append("測定の出どころが分からない")
    if m.with_review and not cfg.delivery.require_review:
        # 仕様に無い安全側の判断: 下読みで主任に倒した数字を、下読みを使わない届け先の根拠にしない
        reasons.append("測定は下読みありの数字だが、設定は require_review = false")
    return reasons


# `(理由` `【理由` や `理由:` の並び。理由つきの書き方(§3.5)を使おうとした跡として見る
_REASON_MARK = re.compile(r"[(\[{<【〔〈《「『]\s?理由|理由\s?:")


def _looks_reasoned(block: Block, cfg: Config) -> bool:
    """理由つき(§3.5)を書こうとして、形が少し崩れたように見えるか。仕様に無い、粗い網。

    崩れた形は理由つきと認められず、書き漏れとして本人あての候補になる。事情を書いた本人に「見当たりません」を
    返さないよう、次のどちらかがあれば主任に倒す:
    - ブロックの本文のどこかに「理由」と区切り(かっこ・コロン)の並びがある(欄の外や、続きの行でも)
    - 欄の値(見出しの得意先を含む)が 不可・不明・台帳外 で始まる
    決まった書き方の `種別:中止(理由:…)` は、崩れた形ではないので除く(§3.4)。
    """
    skip: set[str] = set()
    kind_entry = block.get("種別")
    if kind_entry is not None and "種別" not in block.duplicated:
        kind = parse_kind(kind_entry.raw, cfg)
        if kind.state == READ_OK and kind.word == KIND_CANCEL:
            skip.update(kind_entry.lines)
    text = "\n".join(line for line in block.block_text.split("\n") if line not in skip)
    if _REASON_MARK.search(structural(text)):
        return True
    raws = [block.customer_raw] + [f.raw for f in block.fields]
    for raw in raws:
        if raw is None:
            continue
        value = structural(raw)
        if any(value.startswith(w) or canon_word(value, cfg).startswith(w) for w in REASON_WORDS):
            return True
    return False


def _block_reasons(block: Block, has_reasoned_finding: bool, cfg: Config) -> list[str]:
    """§8.3 の a・b。"""
    reasons: list[str] = []
    raws = [block.customer_raw] + [f.raw for f in block.fields]
    # 引き継ぎの `次回未定(理由:…)` も理由つき(§6.6)。§3.5 の3つの語とは別の形なので、別に見る
    undecided = any(parse_handover(f.raw, cfg).kind == HANDOVER_UNDECIDED for f in block.all("引き継ぎ"))
    if has_reasoned_finding or undecided or any(
        classify_value(r, cfg) == VALUE_REASONED for r in raws if r is not None
    ):
        reasons.append(REASON_BLOCK_REASONED)
    elif _looks_reasoned(block, cfg):
        reasons.append(REASON_BLOCK_LOOKS_REASONED)
    # 語の途中に空白や見えない字(ゼロ幅の空白など)が入っても当たるよう、両方から除いて比べる
    text = squash(block.block_text)
    hits = [w for w in cfg.circumstance_words if squash(w) and squash(w) in text]
    if hits:
        # 語は設定のもの(本文ではない)なので、理由に並べてよい
        reasons.append(f"{REASON_BLOCK_WORD}({'、'.join(hits)})")
    return reasons


def _review_reasons(
    post_id: str, block: Block, reviews: Sequence[ReviewResult] | None, dropped_ids: frozenset[str] = frozenset()
) -> list[str]:
    """§8.3 の c。A0 の、検査を通った結果が `なし` でなければ主任。

    同じ依頼の結果に捨てたものが1件でもあれば、通った結果が `なし` でも主任(§8.3c の「捨てられた」)。
    「なし」と「あり」の2件が来たとき、後のものだけが重複で落ちて「なし」が通る、ということを防ぐ。
    """
    if reviews is None:
        return [REASON_NO_REVIEW]
    # ブロックの本文が変わった後の古い結果を使わないよう、いまの本文のハッシュつきの依頼IDで引く
    request_id = f"{post_id}#{block.number}#{block.text_hash8}#A0"
    mine = [r for r in reviews if r.aspect == "A0" and r.request_id == request_id]
    if not mine:
        return [REASON_REVIEW_MISSING]
    reasons: list[str] = []
    if request_id in dropped_ids:
        reasons.append(REASON_REVIEW_DROPPED)
    for r in mine:
        if r.choice == "なし":
            continue
        reason = REASON_REVIEW_ABSTAIN if r.abstained else REASON_REVIEW_YES
        if reason not in reasons:
            reasons.append(reason)
    return reasons


def decide(
    findings: Sequence[Finding],
    reports: Sequence[Report],
    reviews: Sequence[ReviewResult] | None,
    gate: Mapping[str, GateDecision],
    cfg: Config,
    as_of: date,
    fetch_partial: bool,
    *,
    calendar: Calendar,
    provisional: bool = False,
    dropped: Sequence[DroppedReview] = (),
) -> dict[FindingId, RouteDecision]:
    """指摘1件ずつの届け先(§8、§8.3、§8.4)。findings の全件について返す。

    - 本人あてになりうるのは Finding.author_candidate で、門が開いている規則だけ。ほかは主任(理由つき)。
    - §8.3: ブロックで主任に倒す(a 理由つきの欄、b 事情を表す語、c A0 が `なし` でない)。当たった理由は全部入れる。
      b は Block.block_text に normalize.structural をかけ、cfg.circumstance_words のどれかを含むかで見る。
      c は cfg.delivery.require_review のときだけ。reviews が None(下読みを取り込んでいない)なら、候補は全部主任。
    - §8.4: 日報で主任に倒す(a 件数、b calendar.bizdays_since(日報の日付, as_of)、c enabled_since)。
      a の件数は、その日報の候補(M02〜M07 の書き漏れ)の全部で数える(門や §8.3 で主任に落ちた分も入れる)。
    - §8.4d: fetch_partial なら、本人あてになるはずだった指摘は DEST_HOLD(主任あてにも落とさない)。
    - reviews は、どの設定でも「主任に倒す」側にしか使わない(§7.4)。
    - calendar は ledgers.calendar(引数の一覧に無かったので、名前つきの引数で足した)。
    - provisional は測定のための仮の届け先(§12.2)。§8.4 の b・c・d を見ない。門を外すのは呼ぶ側
      (全部 open の gate を渡す)。
    - dropped は、下読みの検査で捨てた結果(review.validate_results の2つめ)。同じ依頼に捨てた結果があるブロックは主任。
    """
    dropped_ids = frozenset(d.request_id for d in dropped if d.request_id)
    by_post = {r.post_id: r for r in reports}
    candidates = [f for f in findings if f.author_candidate]
    per_report = Counter(f.post_id for f in candidates)
    reasoned_blocks = {(f.post_id, f.block) for f in findings if f.outcome == OUTCOME_REASONED}
    block_cache: dict[tuple[str, int], list[str] | None] = {}

    def block_side(f: Finding) -> list[str] | None:
        """ブロックで主任に倒す理由(§8.3)。日報かブロックが無ければ None。"""
        key = (f.post_id, f.block)
        if key not in block_cache:
            report = by_post.get(f.post_id)
            block = report.block(f.block) if report else None
            if block is None or not block.checkable:
                block_cache[key] = None
            else:
                reasons = _block_reasons(block, key in reasoned_blocks, cfg)
                if cfg.delivery.require_review:
                    reasons.extend(_review_reasons(f.post_id, block, reviews, dropped_ids))
                block_cache[key] = reasons
        return block_cache[key]

    result: dict[FindingId, RouteDecision] = {}
    for f in findings:
        if not f.author_candidate:
            # 読めなかった・台帳の確認・理由つき・M01 は、どの設定でも主任(§8)
            reason = _OUTCOME_REASONS.get(f.outcome, "本人あてにできない規則")
            if f.rule not in AUTHOR_RULES:
                reason = "本人あてにできない規則"
            result[f.ident] = RouteDecision(f.ident, DEST_SUPERVISOR, (reason,))
            continue
        reasons: list[str] = []
        decision = gate.get(f.rule)
        if decision is None:
            reasons.append("門: 判定が無い")
        elif not decision.open:
            reasons.extend(f"門: {r}" for r in decision.reasons or ("閉じている",))
        report = by_post.get(f.post_id)
        side = block_side(f)
        if report is None or side is None:
            reasons.append(REASON_NO_REPORT)
        else:
            reasons.extend(side)
            if per_report[f.post_id] >= cfg.delivery.max_findings_per_report:  # §8.4a
                reasons.append(REASON_TOO_MANY)
            if not provisional:
                if calendar.bizdays_since(report.date, as_of) > cfg.delivery.max_report_age_bizdays:  # §8.4b
                    reasons.append(REASON_TOO_OLD)
                since = cfg.delivery.enabled_since.get(f.rule)
                # 始めた日が無い規則は、始まっていないものとして主任に倒す
                if since is None or report.date < since:  # §8.4c
                    reasons.append(REASON_BEFORE_START)
        if reasons:
            result[f.ident] = RouteDecision(f.ident, DEST_SUPERVISOR, tuple(reasons))
        elif fetch_partial and not provisional:  # §8.4d
            result[f.ident] = RouteDecision(f.ident, DEST_HOLD, (REASON_HOLD_PARTIAL,))
        else:
            result[f.ident] = RouteDecision(f.ident, DEST_AUTHOR)
    return result
