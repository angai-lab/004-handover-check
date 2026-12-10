"""朝の一覧・未決の一覧・実行の記録を書く(§11)。書き出しは writers(一時ファイル→名前を変える)。

決まり:
- 入力は RunResult と Config だけ。現在時刻・環境・状態のファイルを見ない(同じ入力なら同じバイト)。
- 機械が決めた事実(指摘・履歴・Note)は、下読み(AI)の有無に関係なく全件載せる。AI の結果は最後の節にだけ置く(§7.4)。
- 担当コード・投稿者・投稿の時刻の列を作らない。CSV では、引用した日報の文に担当コードの形があっても伏せる。
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path

from . import normalize, writers
from .config import Config
from .model import (
    ABSTAIN,
    AUTHOR_RULES,
    DEST_AUTHOR,
    DEST_HOLD,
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
    ST_SENT,
    ST_SUPERVISOR,
    Finding,
    HFinding,
    RunResult,
)

MORNING_HEADER = ["節", "得意先", "日報の日付", "ブロック", "規則", "欄", "内容", "何日目", "出どころ"]
OPEN_ITEMS_HEADER = ["得意先", "種類", "始まった日", "次回予定・期日", "何日目", "主任の扱い", "理由"]

# morning.md の節の順(§11)。morning.csv の「節」の列にも同じ語を入れる
SECTIONS = (
    "取得の状況", "先に見るもの", "新しく出たもの", "続いているもの", "書き漏れ",
    "本人に確認中で未対応", "理由つき", "読めなかった・台帳の確認・予定表との差・反映できなかった返信", "AI の下読み",
)
(S_FETCH, S_FIRST, S_NEW, S_CONT, S_GAP, S_UNANSWERED, S_REASONED, S_MISC, S_AI) = SECTIONS

SOURCE_MACHINE, SOURCE_AI = "機械", "AI"

# 状態で主任あてに固定した訳(FindingRecord.pin)の、朝の一覧での言い方(§8.5、§8.6)
PIN_REASONS = {
    "dispute": "本人から誤りの申し出", "cap": "1つの日報に送る通数の上限を超えた",
    "uncertain": "送信の応答が切れて、本人に届いたか分からない(再送はしません。届いたかを本人に確かめてください)",
    "reappeared": "本人に送った後に、また出た(同じ指摘は二度送りません)",
}
UNCERTAIN = "未確定(取得が途中)"  # §6.15
NO_REVIEW = "下読み無し"
REVIEW_NOT_MEASURED = "下読みの当たり外れは、まだ数えていません"
EMPTY = "(ありません)"

RULE_LABELS = {
    "M01": "予定の訪問の記録", "M02": "得意先コード", "M03": "必須の欄", "M04": "金額", "M05": "品目",
    "M06": "次の予定", "M07": "約束の期日",
    "H01": "宙に浮いた持ち越し", "H02": "未決の滞留", "H03": "繰り返す苦情", "H04": "期日を過ぎた約束",
}
OUTCOME_LABELS = {
    OUTCOME_GAP: "書き漏れ", OUTCOME_UNREADABLE: "読めなかった", OUTCOME_LEDGER: "台帳の確認", OUTCOME_REASONED: "理由つき",
}
# 最後から2つめの節の中の小見出し(md だけ。CSV では「内容」の頭に [語] で入れる)
SUB_UNREADABLE, SUB_LEDGER, SUB_PLAN, SUB_REPLY, SUB_OTHER = "読めなかった", "台帳の確認", "予定表との差", "反映できなかった返信", "そのほか"
SUB_ORDER = (SUB_UNREADABLE, SUB_LEDGER, SUB_PLAN, SUB_REPLY, SUB_OTHER)
NOTE_SUB = {
    NOTE_UNREADABLE_REPORT: (SUB_UNREADABLE, "読めなかった日報"),
    NOTE_UNREADABLE_BLOCK: (SUB_UNREADABLE, "読めなかったブロック"),
    NOTE_OFF_PLAN: (SUB_PLAN, "予定表外"),
    NOTE_REPLY_REJECTED: (SUB_REPLY, "反映できなかった返信"),
    NOTE_DONE_UNMATCHED: (SUB_OTHER, "済の相手が見つからない"),
    NOTE_EDITED: (SUB_OTHER, "元の投稿が編集された"),
}
# 先に見るもの(§11): 期日を過ぎた約束、宙に浮いた持ち越し の新しく出たもの
FIRST_RULES = ("H04", "H01")
# 主任が読む価値のある下読みの答え。`続けられる` `漏れなし` `なし` は件数だけ出す(一覧を埋めないため)
AI_NOTEWORTHY = {"A0": "あり", "A1": "足りない", "A2": "漏れあり"}
ASPECT_LABELS = {
    "A0": "書けなかった事情", "A1": "次の人が話を続けられるか", "A2": "内容にある約束・宿題の漏れ", "A3": "理由つきの事情と手配",
}


@dataclass(frozen=True)
class _Row:
    """朝の一覧の1行。md と CSV の両方を、同じ行の並びから作る(中身がずれないように)。"""

    section: str
    content: str
    customer: str = ""
    report_date: date | None = None
    block: int | None = None
    rule: str = ""
    field: str = ""
    day: int | None = None
    source: str = SOURCE_MACHINE
    sub: str = ""  # 節の中の小見出し
    post_id: str = ""  # md にだけ出す。当日ぶんの日報の指摘のときだけ入れる(§11)
    quotes: tuple[str, ...] = ()  # 日報の元の行。md では引用、CSV では「内容」の後ろにつなぐ
    extras: tuple[str, ...] = ()  # 主任あての理由など、機械が書いた補足
    pinned: bool = False  # 節の頭に置く行(取得が途中、AI の節の頭の文)

    @property
    def sort_key(self):
        return (
            SECTIONS.index(self.section), 0 if self.pinned else 1,
            SUB_ORDER.index(self.sub) if self.sub else 0,
            self.customer, self.report_date.isoformat() if self.report_date else "", self.block or 0,
            self.rule, self.field, self.content, self.quotes,
        )


def _iso(day: date | None) -> str:
    return day.isoformat() if day else ""


def _latest_report_date(run: RunResult) -> date | None:
    """「当日ぶん」の日報の日付。基準日以前でいちばん新しい日報の日付とする。

    朝に動かすと基準日の日報はまだ無く、前の営業日のものがいちばん新しい。休業日の表を持たずに決められる形にした。
    """
    days = [r.date for r in run.parse.reports if r.date <= run.as_of]
    return max(days) if days else None


def _post_id_for(run: RunResult, latest: date | None, post_id: str, report_date: date | None) -> str:
    if post_id and report_date is not None and (report_date == run.as_of or report_date == latest):
        return post_id
    return ""


def _quote_lines(lines) -> tuple[str, ...]:
    out: list[str] = []
    for line in lines:
        out.extend(part for part in str(line).splitlines() if part.strip())
    return tuple(out)


def _finding_row(run: RunResult, latest, f: Finding, section: str, *, sub: str = "", extras=()) -> _Row:
    label = OUTCOME_LABELS.get(f.outcome, f.outcome)
    content = f"{label}: {f.detail}" if f.detail else label
    if f.rule == "M01":
        # M01 は欄の書き漏れではなく、予定の訪問の記録が無いこと(§6.1)。判定の語を頭に付けない
        content = f.detail or "予定の訪問の記録が無い"
    return _Row(
        section=section, content=content, customer=f.customer, report_date=f.report_date,
        block=f.block or None, rule=f.rule, field=f.field, sub=sub,
        post_id=_post_id_for(run, latest, f.post_id, f.report_date),
        quotes=_quote_lines(f.lines), extras=tuple(extras),
    )


def _h_row(h: HFinding, section: str) -> _Row:
    parts: list[str] = []
    if h.subject:
        parts.append(f"約束「{h.subject}」")
    if h.started:
        parts.append(f"始まった日 {_iso(h.started)}")
    if h.due:
        parts.append(("期日 " if h.rule == "H04" else "次回予定 ") + _iso(h.due))
    if h.detail:
        parts.append(h.detail)
    parts.append(f"最初に出るはずの日 {_iso(h.first_date)}")
    content = "、".join(parts)
    if h.uncertain:
        content = f"{UNCERTAIN} {content}"
    return _Row(
        section=section, content=content, customer=h.customer, rule=h.rule,
        day=None if h.is_new else h.day_count,
    )


def _gap_rows(run: RunResult, latest) -> list[_Row]:
    """書き漏れのうち、主任が見るもの。本人あてに決まり、状態でも本人あてのままのものだけを外す。

    届け先が決まっていない指摘は主任あてとして載せる(既定は主任 §8)。
    """
    records = {r.ident: r for r in run.records}
    rows: list[_Row] = []
    for f in run.findings:
        if f.outcome != OUTCOME_GAP or f.rule not in AUTHOR_RULES:
            continue
        decision = run.decisions.get(f.ident)
        record = records.get(f.ident)
        status = record.status if record else ""
        if decision is not None and decision.dest == DEST_AUTHOR and status != ST_SUPERVISOR:
            continue
        extras: list[str] = []
        if decision is None:
            extras.append("主任あての理由: 届け先が決まっていない")
        elif decision.dest == DEST_HOLD:
            why = "/".join(decision.reasons) or "取得が途中"
            extras.append(f"保留(本人あてにも主任あてにもしていません): {why}")
        elif decision.dest == DEST_AUTHOR:
            # 届け先は本人だが、状態で主任あてになっている(通数の上限、本人から誤りの申し出 など §8.5、§8.6)
            pin = record.pin if record else ""
            why = PIN_REASONS.get(pin, "送信の上限か、本人からの誤りの申し出で、主任あてに移した")
            extras.append(f"主任あての理由: {why}")
        else:
            why = "/".join(decision.reasons) or "既定(本人あてにする設定が無い)"
            extras.append(f"主任あての理由: {why}")
        if record and record.pin and not (decision is not None and decision.dest == DEST_AUTHOR):
            # 届け先の理由とは別に、状態で主任あてに固定した訳も出す(§8.6「本人から誤りの申し出」)
            extras.append(f"主任あての理由: {PIN_REASONS.get(record.pin, record.pin)}")
        if status == ST_SENT:
            extras.append(f"本人には送信済み({_iso(record.sent_on)})")
        rows.append(_finding_row(run, latest, f, S_GAP, extras=extras))
    return rows


def _unanswered_rows(run: RunResult, latest) -> list[_Row]:
    by_ident = {f.ident: f for f in run.findings}
    records = {r.ident: r for r in run.records}
    rows: list[_Row] = []
    for ident in run.unanswered:
        record = records.get(ident)
        sent = f"({_iso(record.sent_on)} に送信)" if record and record.sent_on else ""
        extra = f"本人に送ってから決めた営業日を過ぎても、同じ指摘が出ています{sent}。再送はしません"
        f = by_ident.get(ident)
        if f is not None:
            rows.append(_finding_row(run, latest, f, S_UNANSWERED, extras=(extra,)))
            continue
        # いまの点検に無い鍵(通常は来ない)。履歴の行だけから、鍵と日付を出す
        post_id, block, rule, field, outcome = ident
        rows.append(_Row(
            section=S_UNANSWERED, content=OUTCOME_LABELS.get(outcome, outcome),
            customer=record.customer if record else "", report_date=record.report_date if record else None,
            block=block or None, rule=rule, field=field, extras=(extra,),
        ))
    return rows


def _misc_rows(run: RunResult, latest) -> list[_Row]:
    rows: list[_Row] = []
    for f in run.findings:
        if f.rule == "M01":
            row = _finding_row(run, latest, f, S_MISC, sub=SUB_PLAN)
            if run.fetch.partial:
                row = replace(row, content=f"{UNCERTAIN} {row.content}")
            rows.append(row)
        elif f.outcome == OUTCOME_UNREADABLE:
            rows.append(_finding_row(run, latest, f, S_MISC, sub=SUB_UNREADABLE))
        elif f.outcome == OUTCOME_LEDGER:
            rows.append(_finding_row(run, latest, f, S_MISC, sub=SUB_LEDGER))
        elif f.outcome == OUTCOME_GAP and f.rule not in AUTHOR_RULES:
            # 知らない規則の書き漏れ(通常は来ない)。落とさず主任に見せる
            rows.append(_finding_row(run, latest, f, S_MISC, sub=SUB_OTHER))
        elif f.outcome not in (OUTCOME_GAP, OUTCOME_REASONED):
            rows.append(_finding_row(run, latest, f, S_MISC, sub=SUB_OTHER))
    for n in run.notes:
        sub, label = NOTE_SUB.get(n.kind, (SUB_OTHER, n.kind))
        content = f"{label}: {n.reason}" if n.reason else label
        rows.append(_Row(
            section=S_MISC, content=content, customer=n.customer, report_date=n.report_date, block=n.block,
            sub=sub, post_id=_post_id_for(run, latest, n.post_id, n.report_date),
        ))
    return rows


def ai_head(run: RunResult) -> str:
    """AI の節の頭の文(§11)。"""
    if run.reviews is None:
        return NO_REVIEW
    m = run.measurement
    if m is not None and m.review_checked > 0:
        return f"読み違いがあります。検証では {m.review_checked} 件中 {m.review_wrong} 件が正解と違いました"
    return REVIEW_NOT_MEASURED


def _ai_rows(run: RunResult, latest) -> list[_Row]:
    rows = [_Row(section=S_AI, content=ai_head(run), source=SOURCE_AI, pinned=True)]
    if run.reviews is None:
        return rows
    where = {}
    for rep in run.parse.reports:
        for b in rep.blocks:
            if not b.unreadable:
                where[(rep.post_id, b.number)] = (rep.date, b.customer or "")
    for r in run.reviews:
        if r.abstained:
            continue
        if r.aspect == "A3":
            answer = f"事情の種類「{r.kind}」、次に要る手配「{r.next_step}」"
        elif AI_NOTEWORTHY.get(r.aspect) == r.choice:
            answer = r.choice
        else:
            continue
        report_date, customer = where.get((r.post_id, r.block), (None, ""))
        rows.append(_Row(
            section=S_AI, content=f"{ASPECT_LABELS.get(r.aspect, r.aspect)}: {answer}", customer=customer,
            report_date=report_date, block=r.block or None, rule=r.aspect, source=SOURCE_AI,
            post_id=_post_id_for(run, latest, r.post_id, report_date),
            quotes=_quote_lines((r.quote,)) if r.quote else (),
        ))
    return rows


def _review_counts(run: RunResult) -> dict:
    reviews = run.reviews or ()
    return {
        "imported": run.reviews is not None,
        "requests": len(run.request_set.requests),
        "passed": len(reviews),
        "abstained": sum(1 for r in reviews if r.abstained),
        "dropped": len(run.dropped_reviews),
    }


def _fetch_rows(run: RunResult, cfg: Config) -> list[_Row]:
    f = run.fetch
    rows: list[_Row] = []
    if f.partial:
        why = f"(理由: {f.reason})" if f.reason else ""
        rows.append(_Row(
            section=S_FETCH, pinned=True,
            content=f"取得が途中です{why}。M01 と H の節は未確定です。本人あての送信はしていません",
        ))
    rows.append(_Row(
        section=S_FETCH,
        content=f"取得した投稿 {f.fetched} 件(新しい投稿 {len(f.new_ids)} 件、編集された投稿 {len(f.edited_ids)} 件)",
        field="1",
    ))
    blocks = sum(len(r.blocks) for r in run.parse.reports)
    rows.append(_Row(section=S_FETCH, content=f"読めた日報 {len(run.parse.reports)} 本、ブロック {blocks} 個", field="2"))
    rows.append(_Row(
        section=S_FETCH, field="3",
        content=f"日報でない投稿の読み飛ばし {run.parse.skipped_posts} 件、"
                f"反映しなかった返信(元の投稿者以外・決まった書き出しでない){run.parse.skipped_replies} 件",
    ))
    return rows


def _gate_lines(run: RunResult, cfg: Config) -> list[str]:
    """本人あての門の様子(§8.2「理由を一覧と記録に出す」)。書き漏れの節の頭に置く。"""
    lines: list[str] = []
    for rule in AUTHOR_RULES:
        g = run.gate.get(rule)
        if g is None:
            if rule in cfg.delivery.to_author:
                lines.append(f"{rule}: 主任あて(門の判定がありません)")
            continue
        if g.open:
            lines.append(f"{rule}: 本人あてが有効")
        elif rule in cfg.delivery.to_author:
            lines.append(f"{rule}: 主任あてに落としました(理由: {'/'.join(g.reasons) or '記録なし'})")
    if not cfg.delivery.to_author:
        lines.append("本人あてにする規則は設定されていません。書き漏れはすべて主任あてです")
    return lines


def _rows(run: RunResult, cfg: Config) -> list[_Row]:
    latest = _latest_report_date(run)
    rows = _fetch_rows(run, cfg)
    for h in run.hfindings:
        if h.is_new:
            rows.append(_h_row(h, S_FIRST if h.rule in FIRST_RULES else S_NEW))
        else:
            rows.append(_h_row(h, S_CONT))
    rows.extend(_gap_rows(run, latest))
    rows.extend(_unanswered_rows(run, latest))
    rows.extend(_finding_row(run, latest, f, S_REASONED) for f in run.findings if f.outcome == OUTCOME_REASONED)
    rows.extend(_misc_rows(run, latest))
    rows.extend(_ai_rows(run, latest))
    return sorted(rows, key=lambda r: r.sort_key)


# ---- morning.md --------------------------------------------------------------


def _md_item(row: _Row) -> list[str]:
    head = [row.customer or "(得意先なし)"] if row.section not in (S_FETCH,) else []
    if row.report_date:
        head.append(_iso(row.report_date))
    if row.block:
        head.append(f"■{row.block}")
    if row.rule:
        label = RULE_LABELS.get(row.rule)
        head.append(f"{row.rule}({label})" if label else row.rule)
    if row.field and row.section != S_FETCH:
        head.append(f"予定の日 {row.field}" if row.rule == "M01" else f"欄「{row.field}」")
    text = row.content
    if row.day is not None:
        text += f"({row.day}日目)"
    if row.post_id:
        text += f"〔投稿 {row.post_id}〕"
    lines = [f"- {' '.join(head)}: {text}" if head else f"- {text}"]
    lines.extend(f"  - {e}" for e in row.extras)
    # 日報の文は、区切りの記号として働かないよう引用の行にする
    lines.extend(f"  > {q}" for q in row.quotes)
    return lines


def render_morning(run: RunResult, cfg: Config) -> str:
    """morning.md の中身。実行時刻を埋めない。担当コードを書かない(当日ぶんの日報の指摘にだけ投稿IDを添える)。"""
    rows = _rows(run, cfg)
    out = [f"# 朝の一覧(基準日 {run.as_of.isoformat()})", ""]
    counts = _review_counts(run)
    for section in SECTIONS:
        mine = [r for r in rows if r.section == section]
        out.append(f"## {section}")
        out.append("")
        if section in (S_FIRST, S_NEW, S_CONT) and run.fetch.partial:
            out.extend([f"**{UNCERTAIN}**", ""])
        if section == S_GAP:
            out.extend(["主任あてになった書き漏れです。本人あてにしなかった理由を添えています。", ""])
            out.extend(f"- {line}" for line in _gate_lines(run, cfg))
            out.append("")
        if section == S_AI:
            head = mine[0]
            out.extend([f"**{head.content}**", ""])
            mine = mine[1:]
            if run.reviews is None:
                continue
            out.append(
                f"AI が読んだ結果です。機械の点検とは別のもので、本人あての中身には使っていません。"
                f"依頼 {counts['requests']} 件、検査を通った結果 {counts['passed']} 件"
                f"(うち「{ABSTAIN}」{counts['abstained']} 件)、捨てた結果 {counts['dropped']} 件。"
            )
            out.append("")
        if section == S_MISC:
            if run.fetch.partial:
                out.extend([f"予定表との差(M01)は **{UNCERTAIN}**", ""])
            if not mine:
                out.extend([EMPTY, ""])
                continue
            for sub in SUB_ORDER:
                part = [r for r in mine if r.sub == sub]
                if not part:
                    continue
                out.extend([f"### {sub}", ""])
                for r in part:
                    out.extend(_md_item(r))
                out.append("")
            continue
        if not mine:
            out.extend([EMPTY, ""])
            continue
        for r in mine:
            out.extend(_md_item(r))
        out.append("")
    return "\n".join(out).rstrip("\n") + "\n"


# ---- CSV ---------------------------------------------------------------------


def _author_code_mask(cfg: Config):
    """CSV の文字の中の担当コードの形を伏せる関数を返す。

    なぜ: 表計算で並べ替え・集計される表に、担当を見分ける手がかりを残さないため(§11)。
    日報の行や主任の理由は自由な文なので、列を置かないだけでは入りうる。
    """
    pattern = re.compile(r"(?<![0-9A-Za-z])(?:" + cfg.format.author_code.pattern + r")(?![0-9A-Za-z])")

    def mask(value):
        if not isinstance(value, str) or not value:
            return value
        # 全角で書かれた担当コードも同じ形として扱う。形が見つかったときだけ、正規化した文で置き換える
        normalized = normalize.structural(value)
        if pattern.search(value):
            value = pattern.sub("(担当)", value)
        elif pattern.search(normalized):
            value = pattern.sub("(担当)", normalized)
        # ハイフンを別の字(− ‐ – ー など)で書いた担当コードも伏せる。形が見つかったときだけ、そろえた文で置き換える
        folded = normalize.fold_dashes(normalize.structural(value))
        if pattern.search(folded):
            value = pattern.sub("(担当)", folded)
        return value

    return mask


def morning_rows(run: RunResult, cfg: Config) -> list[list]:
    """morning.csv の行(MORNING_HEADER の順)。並びは節 → 得意先 → 日報の日付 → ブロック → 規則 → 欄。"""
    mask = _author_code_mask(cfg)
    out: list[list] = []
    for r in _rows(run, cfg):
        content = f"[{r.sub}] {r.content}" if r.sub else r.content
        for e in r.extras:
            content += f" / {e}"
        if r.quotes:
            content += " / 該当の行: " + " ⏎ ".join(r.quotes)
        field = "" if r.section == S_FETCH else r.field
        out.append([
            r.section, mask(r.customer), _iso(r.report_date), r.block if r.block else "", r.rule, mask(field),
            mask(content), r.day if r.day is not None else "", r.source,
        ])
    return out


def open_item_rows(run: RunResult, cfg: Config | None = None) -> list[list]:
    """open-items.csv の行(OPEN_ITEMS_HEADER の順)。並びは 得意先 → 種類 → 始まった日 → 次回予定・期日。

    cfg を渡すと、理由の文の中の担当コードの形を伏せる(write_outputs は必ず渡す)。
    """
    mask = _author_code_mask(cfg) if cfg is not None else (lambda v: v)
    items = sorted(
        run.open_items,
        key=lambda i: (i.customer, i.kind, _iso(i.started), _iso(i.next_or_due), i.handling, i.reason),
    )
    return [
        [
            mask(i.customer), i.kind, _iso(i.started), _iso(i.next_or_due),
            i.day_count if i.day_count is not None else "", i.handling, mask(i.reason),
        ]
        for i in items
    ]


# ---- run-log.json ------------------------------------------------------------


def _rate(part: int, whole: int) -> float:
    return round(part / whole, 4) if whole else 0.0


def _circumstance_stats(run: RunResult, cfg: Config) -> dict:
    """本人あての候補(M02〜M07 の書き漏れ)のうち、理由つき・事情の語に当たった割合(規則ごと・欄ごと)。

    届け先の理由の文には頼らず、ここで数え直す(routing の文の言い回しが変わっても数字が動かないように)。
    """
    reasoned_blocks = {(f.post_id, f.block) for f in run.findings if f.outcome == OUTCOME_REASONED}
    word_blocks: set[tuple[str, int]] = set()
    for rep in run.parse.reports:
        for b in rep.blocks:
            if b.unreadable:
                continue
            text = normalize.structural(b.block_text)
            if any(w and w in text for w in cfg.circumstance_words):
                word_blocks.add((rep.post_id, b.number))
    by_rule: dict[str, Counter] = {}
    by_field: dict[str, Counter] = {}
    for f in run.findings:
        if not f.author_candidate:
            continue
        where = (f.post_id, f.block)
        for table, name in ((by_rule, f.rule), (by_field, f.field)):
            c = table.setdefault(name, Counter())
            c["candidates"] += 1
            c["reasoned"] += where in reasoned_blocks
            c["circumstance_word"] += where in word_blocks

    def shape(table: dict[str, Counter]) -> dict:
        return {
            name: {
                "candidates": c["candidates"], "reasoned": c["reasoned"], "circumstance_word": c["circumstance_word"],
                "reasoned_rate": _rate(c["reasoned"], c["candidates"]),
                "circumstance_word_rate": _rate(c["circumstance_word"], c["candidates"]),
            }
            for name, c in sorted(table.items())
        }

    return {"by_rule": shape(by_rule), "by_field": shape(by_field)}


def _ident_text(ident) -> str:
    return "#".join(str(p) for p in ident)


def build_run_log(run: RunResult, cfg: Config) -> dict:
    """run-log.json の中身(§11)。件数と鍵だけ。本文・引用・トークン・担当コードを入れない。"""
    finding_counts: dict[str, dict[str, int]] = {}
    for f in run.findings:
        per = finding_counts.setdefault(f.rule, {})
        per[f.outcome] = per.get(f.outcome, 0) + 1
    dest_counts: dict[str, dict[str, int]] = {}
    reason_counts: Counter = Counter()
    for f in run.findings:
        d = run.decisions.get(f.ident)
        dest = d.dest if d else "undecided"
        per = dest_counts.setdefault(f.rule, {})
        per[dest] = per.get(dest, 0) + 1
        if d and d.dest != DEST_AUTHOR and f.author_candidate:
            reason_counts.update(d.reasons)
    h_counts: dict[str, dict[str, int]] = {}
    for h in run.hfindings:
        per = h_counts.setdefault(h.rule, {"new": 0, "continuing": 0, "uncertain": 0})
        per["new" if h.is_new else "continuing"] += 1
        per["uncertain"] += h.uncertain
    aspects = Counter(r.aspect for r in run.request_set.requests)
    review = _review_counts(run)
    review["requests_by_aspect"] = dict(sorted(aspects.items()))
    review["request_set"] = run.request_set.request_set
    review["head"] = ai_head(run)
    review["request_set_matches"] = run.review_set_matches
    # 捨てた下読みは、鍵(request_id)と理由の語だけ。引用は入れない(§15)
    review["dropped_items"] = sorted(
        ({"request_id": d.request_id, "reason": d.reason} for d in run.dropped_reviews),
        key=lambda x: (x["request_id"], x["reason"]),
    )
    review["dropped_by_reason"] = dict(sorted(Counter(d.reason for d in run.dropped_reviews).items()))
    m = run.measurement
    return {
        "as_of": run.as_of.isoformat(),
        "config_hash": cfg.config_hash,
        "fetch": {
            "fetched": run.fetch.fetched, "partial": run.fetch.partial, "reason": run.fetch.reason,
            "new": len(run.fetch.new_ids), "edited": len(run.fetch.edited_ids),
        },
        "counts": {
            "reports": len(run.parse.reports),
            "blocks": sum(len(r.blocks) for r in run.parse.reports),
            "skipped_posts": run.parse.skipped_posts,
            "skipped_replies": run.parse.skipped_replies,
            "disputes": len(run.parse.disputes),
            "findings": {rule: dict(sorted(per.items())) for rule, per in sorted(finding_counts.items())},
            "history_findings": dict(sorted(h_counts.items())),
            "open_items": len(run.open_items),
            "notes": dict(sorted(Counter(n.kind for n in run.notes).items())),
            "records": dict(sorted(Counter(r.status for r in run.records).items())),
            "unanswered": len(run.unanswered),
        },
        "skipped_replies": run.parse.skipped_replies,
        "review": review,
        "gate": {
            rule: {"open": g.open, "reasons": list(g.reasons)} for rule, g in sorted(run.gate.items())
        },
        "routing": {
            "by_rule": {rule: dict(sorted(per.items())) for rule, per in sorted(dest_counts.items())},
            "supervisor_reasons": dict(sorted(reason_counts.items())),
        },
        "circumstance": _circumstance_stats(run, cfg),
        "unanswered": sorted(_ident_text(i) for i in run.unanswered),
        "measurement": None if m is None else {
            "config_hash": m.config_hash, "source": m.source, "with_review": m.with_review,
            "matches_config": m.config_hash == cfg.config_hash,
            "review_checked": m.review_checked, "review_wrong": m.review_wrong,
        },
    }


# ---- 書き出し ----------------------------------------------------------------


def write_outputs(run: RunResult, cfg: Config) -> Path:
    """<出力>/<基準日>/ に morning.md・morning.csv・open-items.csv・review-request.json・run-log.json を書き、
    そのフォルダを返す。同じ入力なら、2回書いてもバイト単位で同じ。
    """
    out_dir = Path(cfg.paths.output) / run.as_of.isoformat()
    writers.write_text_atomic(out_dir / "morning.md", render_morning(run, cfg))
    writers.write_csv_atomic(out_dir / "morning.csv", MORNING_HEADER, morning_rows(run, cfg))
    writers.write_csv_atomic(out_dir / "open-items.csv", OPEN_ITEMS_HEADER, open_item_rows(run, cfg))
    writers.write_json_atomic(out_dir / "review-request.json", run.request_set.to_dict())
    writers.write_json_atomic(out_dir / "run-log.json", build_run_log(run, cfg))
    return out_dir
