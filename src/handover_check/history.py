"""得意先ごとの履歴の点検 H01〜H04(§6.8〜§6.14)。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Sequence

from . import normalize as nz
from .bizdays import calendar_days, day_count
from .config import Config
from .ledgers import OPENING_COMPLAINT, OPENING_OPEN, OPENING_PROMISE, Ledgers, SupervisorAction
from .model import (
    ACTION_HOLD, ACTION_RESOLVE, ITEM_CARRYOVER, ITEM_COMPLAINT, ITEM_PROMISE, KIND_CANCEL, KIND_COMPLAINT,
    NOTE_DONE_UNMATCHED, STATUS_DONE, HFinding, HistoryResult, Note, OpenItem, Report,
)

REASON_DONE_UNMATCHED = "済の相手が見つからない"
_ONE = timedelta(days=1)

# 同じ日の中の並び: 開始時点の状態 → その日のブロック(投稿の時刻の順)→ 主任の「解決」
_ORD_OPENING, _ORD_BLOCK, _ORD_RESOLVE = 0, 1, 2


@dataclass(frozen=True)
class _Step:
    """得意先の履歴の1こま(未決の計算に使う)。"""

    day: date
    order: int
    posted_at: str
    number: int
    done: bool
    next_date: date | None = None

    @property
    def key(self):
        return (self.day, self.order, self.posted_at, self.number)


@dataclass(frozen=True)
class _PromiseRow:
    content: str
    due: date
    made: tuple  # 約束した日報の順(日付, 投稿の時刻)。開始時点の状態は (date.min, "")
    started: date | None


@dataclass(frozen=True)
class _DoneRow:
    content: str
    made: tuple
    post_id: str
    block: int
    report_date: date


def _open_run(steps: list[_Step]) -> tuple[date, date | None] | None:
    """未決なら(始まった日, いちばん新しいブロックの次回予定)。未決でなければ None(§6.8)。"""
    started = None
    last = None
    for s in sorted(steps, key=lambda s: s.key):
        started = None if s.done else (started or s.day)
        last = s
    if last is None or last.done:
        return None
    return started, last.next_date


def _active(actions: Sequence[SupervisorAction], customer: str, target: str, as_of: date) -> list[SupervisorAction]:
    """その得意先・対象の、基準日の時点で書かれている主任の処理。

    記入日が基準日より後の行は、まだ無いものとして扱う(過去の基準日で数え直しても同じ結果にするため)。
    """
    return [a for a in actions if a.customer == customer and a.target == target and a.entered <= as_of]


def _hold(acts: Sequence[SupervisorAction], as_of: date) -> SupervisorAction | None:
    """期限の日まで(その日を含む)効いている保留(§6.13)。期限が無い保留は効かせない(主任に見せる側)。"""
    live = [a for a in acts if a.action == ACTION_HOLD and a.until is not None and as_of <= a.until]
    return max(live, key=lambda a: (a.until, a.entered)) if live else None


def _hold_columns(acts: Sequence[SupervisorAction], hold: SupervisorAction | None) -> tuple[str, str]:
    """未決の一覧の「主任の扱い」と「理由」。期限が過ぎて戻った保留も、理由は残す(§6.13「理由は未決の一覧に残す」)。"""
    if hold is not None:
        return ACTION_HOLD, hold.reason
    past = [a for a in acts if a.action == ACTION_HOLD and a.until is not None]
    if not past:
        return "", ""
    last = max(past, key=lambda a: (a.until, a.entered))
    return "", f"保留の期限({last.until.isoformat()})が過ぎた: {last.reason}"


def _resolve(acts: Sequence[SupervisorAction]) -> SupervisorAction | None:
    """いちばん新しい解決。"""
    done = [a for a in acts if a.action == ACTION_RESOLVE]
    return max(done, key=lambda a: a.entered) if done else None


def _complaint_first_date(days: Sequence[date], as_of: date, window: int, count: int) -> date | None:
    """H03 が当たっていれば、回数が届いた苦情の日。当たっていなければ None。

    基準日から1日ずつさかのぼり、当たり続けている最初の日を取る(§6.14 の「最初に出るはずの日」)。
    回数が増えるのは苦情の日だけなので、その日は必ず苦情の日になる。
    """

    def hit(t: date) -> bool:
        return sum(1 for d in days if d <= t and calendar_days(d, t) <= window) >= count

    if not hit(as_of):
        return None
    first = as_of
    while hit(first - _ONE):
        first -= _ONE
    return first


def check_history(
    reports: Sequence[Report], ledgers: Ledgers, cfg: Config, as_of: date, *, fetch_partial: bool = False
) -> HistoryResult:
    """H01〜H04 の指摘、未決の一覧の行、Note(済の相手が見つからない)を返す。

    - 材料(§6.8): 日報の日付が as_of 以前のブロック(中止・参照・取消済み・読めなかった・
      ledgers.customer_ok でない得意先を除く)、ledgers.opening、ledgers.actions。
    - 日数は bizdays.Calendar(ledgers.calendar)と calendar_days で数える。現在時刻を使わない。
      H01: calendar.bizdays_since(次回予定, as_of) > h01_grace_bizdays。最初の日は nth_bizday_after(次回予定, 猶予+1)。
      H02: calendar_days(始まった日, as_of) > h02_open_days。最初の日は 始まった日 + 日数 + 1。
      H03: as_of までの h03_window_days 暦日の苦情が h03_count 以上。最初の日は、回数が届いた苦情の日。
      H04: 済みでない約束で bizdays_since(期日, as_of) > h04_grace_bizdays。最初の日は nth_bizday_after(期日, 猶予+1)。
    - 新しい・続きは calendar.is_new(first_date, as_of)、何日目は bizdays.day_count(§6.14)。
    - 主任の処理(§6.13)で出さなくなった件も、OpenItem には handling と reason つきで残す。
    - fetch_partial なら HFinding.uncertain = True(§6.15)。
    - 並びは (customer, rule, first_date, subject)。
    """
    cal = ledgers.calendar
    rules = cfg.rules
    steps: dict[str, list[_Step]] = {}
    complaints: dict[str, set[date]] = {}
    promises: dict[str, list[_PromiseRow]] = {}
    dones: dict[str, list[_DoneRow]] = {}

    # ---- 材料を集める(§6.8)
    for o in ledgers.opening:
        if o.kind == OPENING_OPEN and o.started is not None:
            steps.setdefault(o.customer, []).append(_Step(o.started, _ORD_OPENING, "", 0, False, o.next_or_due))
        elif o.kind == OPENING_COMPLAINT and o.started is not None:
            complaints.setdefault(o.customer, set()).add(o.started)
        elif o.kind == OPENING_PROMISE and o.next_or_due is not None:
            promises.setdefault(o.customer, []).append(
                _PromiseRow(nz.structural(o.memo), o.next_or_due, (date.min, ""), o.started)
            )

    for r in reports:
        if r.date > as_of:
            continue
        made = (r.date, r.posted_at)
        for b in r.blocks:
            if not b.checkable or b.customer is None:
                continue
            customer = nz.structural(b.customer)
            if not ledgers.customer_ok(customer):
                continue
            kind_dup = "種別" in b.duplicated
            kind_entry = b.get("種別")
            kind = nz.parse_kind(kind_entry.raw if kind_entry else None, cfg)
            kind_word = kind.word if kind.state == nz.READ_OK and not kind_dup else None
            if kind_word == KIND_CANCEL:
                continue

            # 状態を読めないブロックは「完了」と確かめられないので、未決の側に数える(主任に見せる側)
            status_entry = b.get("状態")
            status = nz.parse_status(status_entry.raw if status_entry else None, cfg)
            done = status.state == nz.READ_OK and "状態" not in b.duplicated and status.word == STATUS_DONE
            next_date = None
            handover = b.get("引き継ぎ")
            if handover is not None and "引き継ぎ" not in b.duplicated:
                h = nz.parse_handover(handover.raw, cfg)
                if h.kind == nz.HANDOVER_NEXT:
                    next_date = h.date
            steps.setdefault(customer, []).append(_Step(r.date, _ORD_BLOCK, r.posted_at, b.number, done, next_date))

            if kind_word == KIND_COMPLAINT:
                complaints.setdefault(customer, set()).add(r.date)

            for entry in b.all("約束"):
                p = nz.parse_promise(entry.raw, cfg)
                if p.kind == nz.PROMISE_DATED:
                    promises.setdefault(customer, []).append(_PromiseRow(p.content, p.due, made, r.date))
                elif p.kind == nz.PROMISE_DONE:
                    dones.setdefault(customer, []).append(_DoneRow(p.content, made, r.post_id, b.number, r.date))

    findings: list[HFinding] = []
    items: list[OpenItem] = []
    notes: list[Note] = []

    def finding(rule: str, customer: str, first: date, detail: str, **kw) -> None:
        findings.append(HFinding(
            rule, customer, first, day_count(first, as_of), cal.is_new(first, as_of), detail,
            uncertain=fetch_partial, **kw,
        ))

    # ---- 未決(H01・H02 §6.9、§6.10)
    for customer in sorted(steps):
        acts = _active(ledgers.actions, customer, ITEM_CARRYOVER, as_of)
        resolve, hold = _resolve(acts), _hold(acts, as_of)
        raw = _open_run(steps[customer])
        eff_steps = list(steps[customer])
        if resolve is not None:
            # 解決は「記入日の終わりに完了が入った」と同じ。記入日より後のブロックから数え直す(§6.13)
            eff_steps.append(_Step(resolve.entered, _ORD_RESOLVE, "", 0, True))
        eff = _open_run(eff_steps)
        if eff is None:
            if raw is not None and resolve is not None:
                items.append(OpenItem(
                    customer, ITEM_CARRYOVER, raw[0], raw[1], day_count(raw[0], as_of), ACTION_RESOLVE, resolve.reason,
                ))
            continue
        started, next_date = eff
        items.append(OpenItem(
            customer, ITEM_CARRYOVER, started, next_date, day_count(started, as_of),
            *_hold_columns(acts, hold),
        ))
        if hold:
            continue
        if next_date is not None and cal.bizdays_since(next_date, as_of) > rules.h01_grace_bizdays:
            first = cal.nth_bizday_after(next_date, rules.h01_grace_bizdays + 1)
            finding("H01", customer, first, f"次回予定 {next_date.isoformat()} を過ぎても、次の記録が無い",
                    started=started, due=next_date)
        if calendar_days(started, as_of) > rules.h02_open_days:
            first = started + timedelta(days=rules.h02_open_days + 1)
            finding("H02", customer, first, f"{started.isoformat()} から未決のまま", started=started)

    # ---- 苦情(H03 §6.11)
    for customer in sorted(complaints):
        acts = _active(ledgers.actions, customer, ITEM_COMPLAINT, as_of)
        resolve, hold = _resolve(acts), _hold(acts, as_of)
        raw_days = sorted(d for d in complaints[customer] if d <= as_of)
        eff_days = [d for d in raw_days if resolve is None or d > resolve.entered]
        window, count = rules.h03_window_days, rules.h03_count

        def in_window(days: list[date]) -> list[date]:
            return [d for d in days if calendar_days(d, as_of) <= window]

        first = _complaint_first_date(eff_days, as_of, window, count)
        if first is None:
            if resolve is not None and _complaint_first_date(raw_days, as_of, window, count) is not None:
                start = in_window(raw_days)[0]
                items.append(OpenItem(
                    customer, ITEM_COMPLAINT, start, None, day_count(start, as_of), ACTION_RESOLVE, resolve.reason,
                ))
            continue
        hits = in_window(eff_days)
        items.append(OpenItem(
            customer, ITEM_COMPLAINT, hits[0], None, day_count(hits[0], as_of),
            *_hold_columns(acts, hold),
        ))
        if not hold:
            finding("H03", customer, first, f"{window}日のあいだに苦情が{len(hits)}回", started=hits[0])

    # ---- 約束(H04 §6.12)
    for customer in sorted(set(promises) | set(dones)):
        acts = _active(ledgers.actions, customer, ITEM_PROMISE, as_of)
        resolve, hold = _resolve(acts), _hold(acts, as_of)
        mine = promises.get(customer, [])
        for dn in dones.get(customer, []):
            # 同じ日報か、後の日報の「済」だけが相手になる(§6.8)
            if not any(p.content == dn.content and p.made <= dn.made for p in mine):
                notes.append(Note(NOTE_DONE_UNMATCHED, dn.post_id, dn.block, customer, dn.report_date, REASON_DONE_UNMATCHED))
        seen: set[tuple[str, date]] = set()
        for p in sorted(mine, key=lambda p: (p.due, p.content, p.made)):
            # 同じ(得意先, 内容, 期日)は1件(§6.8)。次の日報に同じ行を写しても増えない
            if (p.content, p.due) in seen:
                continue
            seen.add((p.content, p.due))
            same = [q for q in mine if q.content == p.content and q.due == p.due]
            if any(dn.content == p.content and any(q.made <= dn.made for q in same) for dn in dones.get(customer, [])):
                continue
            count_from = p.started
            n = day_count(count_from, as_of) if count_from is not None else None
            if resolve is not None and p.due <= resolve.entered:
                items.append(OpenItem(customer, ITEM_PROMISE, count_from, p.due, n, ACTION_RESOLVE, resolve.reason))
                continue
            items.append(OpenItem(
                customer, ITEM_PROMISE, count_from, p.due, n, *_hold_columns(acts, hold),
            ))
            if hold:
                continue
            if cal.bizdays_since(p.due, as_of) > rules.h04_grace_bizdays:
                first = cal.nth_bizday_after(p.due, rules.h04_grace_bizdays + 1)
                finding("H04", customer, first, f"期日 {p.due.isoformat()} を過ぎた約束", due=p.due, subject=p.content)

    findings.sort(key=lambda f: (f.customer, f.rule, f.first_date, f.subject))
    items.sort(key=lambda i: (i.customer, i.kind, i.started or date.min, i.next_or_due or date.min, i.handling))
    notes.sort(key=lambda n: (n.customer, n.report_date or date.min, n.block or 0, n.post_id))
    return HistoryResult(tuple(findings), tuple(items), tuple(notes))
