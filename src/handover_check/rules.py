"""機械の点検 M01〜M07(§5、§6.1〜§6.7)。AI を使わない。"""

from __future__ import annotations

import re
from datetime import date, timedelta
from typing import Sequence

from . import normalize as nz
from .config import Config
from .ledgers import Ledgers
from .model import (
    FIELD_CUSTOMER, KIND_CANCEL, KIND_DEAL, MULTI_FIELDS, NOTE_OFF_PLAN, NOTE_UNREADABLE_BLOCK, OUTCOME_GAP,
    OUTCOME_LEDGER,
    OUTCOME_REASONED, OUTCOME_UNREADABLE, REQUIRED_FIELDS, STATUS_DONE, WORD_NONE,
    Block, FieldEntry, Finding, Note, Report, RulesResult,
)

# 理由つき・同じ欄の重複を、どの規則の指摘として出すか(その欄を見る規則)
_RULE_OF_FIELD = {FIELD_CUSTOMER: "M02", "金額": "M04", "品目": "M05", "引き継ぎ": "M06", "約束": "M07"}

_AMOUNT_OK = re.compile(r"(見積|受注) ?(?=[\d,]*\d)[\d,]+円")
_HAS_DIGIT = re.compile(r"\d")
# 漢数字。算用数字が無くても、これがあれば金額を書こうとしている(§14-3 の `12万円` と同じ側に倒す)
_KANJI_NUMERAL = re.compile(r"[〇一二三四五六七八九十百千万億兆壱弐参]")
_ITEM_SEP = "、"
# 数量の桁の上限。これより長い数字は数量として読まない(巨大な整数で int() が落ちないように)
MAX_QUANTITY_DIGITS = 9

DETAIL_REASONED = "理由つき"
DETAIL_DUPLICATED = "同じ欄が2回ある"
DETAIL_NO_REPORT = "日報が無い"
DETAIL_NO_RECORD = "記録が無い"
REASON_OFF_PLAN = "予定表外"
REASON_CRASHED = "点検の途中で想定外の誤りが起きた"


def rule_of_field(name: str) -> str:
    return _RULE_OF_FIELD.get(name, "M03")


def _line_of(entry: FieldEntry) -> tuple[str, ...]:
    return tuple(entry.lines)


class _Collector:
    """同じ (post_id, block, rule, field, outcome) を1件にまとめる(行と説明は足していく)。"""

    def __init__(self) -> None:
        self._items: dict[tuple, Finding] = {}

    def add(self, f: Finding, serial: int = 0) -> None:
        # M01 は投稿もブロックも持たないので、5つ組だけでは同じ日の別の得意先が重なる。得意先も足して見分ける。
        # serial は、同じ日・同じ得意先の M01 を担当ごとに1件ずつ保つための通し番号(担当コードではない §6.1)
        key = (*f.ident, f.customer, serial)
        old = self._items.get(key)
        if old is None:
            self._items[key] = f
            return
        detail = old.detail if f.detail in old.detail.split(" / ") else f"{old.detail} / {f.detail}"
        self._items[key] = Finding(
            old.post_id, old.block, old.rule, old.field, old.customer, old.report_date, old.outcome,
            detail, old.lines + tuple(ln for ln in f.lines if ln not in old.lines),
        )

    def sorted(self) -> tuple[Finding, ...]:
        return tuple(sorted(
            self._items.values(),
            key=lambda f: (f.customer, f.report_date or date.min, f.block, f.rule, f.field, f.outcome, f.detail),
        ))

    def merge(self, other: "_Collector") -> None:
        for f in other._items.values():
            self.add(f)


def customer_code(block: Block, cfg: Config) -> str:
    """見出しの得意先が、得意先コードの形なら、そのコード。違えば ""(名前などを一覧の得意先の列に出さない)。"""
    if block.customer is None:
        return ""
    value = nz.structural(block.customer)
    return value if nz.is_code(cfg.format.customer_code, value) else ""


def _check_block(report: Report, block: Block, ledgers: Ledgers, cfg: Config, out: _Collector) -> None:
    cust = customer_code(block, cfg)

    def emit(rule: str, name: str, outcome: str, detail: str, lines: tuple[str, ...] = ()) -> None:
        out.add(Finding(report.post_id, block.number, rule, name, cust, report.date, outcome, detail, lines))

    # ---- M02 得意先コード(§6.2)。中止のブロックにもかける
    head = tuple(block.block_text.split("\n")[:1]) if block.block_text else ()
    raw_customer = block.customer_raw if block.customer_raw is not None else block.customer
    state = nz.classify_value(raw_customer, cfg)
    if state == nz.VALUE_EMPTY:
        emit("M02", FIELD_CUSTOMER, OUTCOME_GAP, "得意先コードが無い", head)
    elif state == nz.VALUE_REASONED:
        emit("M02", FIELD_CUSTOMER, OUTCOME_REASONED, DETAIL_REASONED, head)
    elif not cust:
        emit("M02", FIELD_CUSTOMER, OUTCOME_UNREADABLE, "得意先コードの形でない", head)
    elif cust not in ledgers.customers:
        emit("M02", FIELD_CUSTOMER, OUTCOME_LEDGER, "台帳に無い", head)
    elif not ledgers.customers[cust].active:
        emit("M02", FIELD_CUSTOMER, OUTCOME_LEDGER, "台帳で休止", head)

    dup = block.duplicated

    def single(name: str) -> FieldEntry | None:
        return None if name in dup else block.get(name)

    # ---- 同じ欄が2回(§3.3)。その欄は読めなかったとし、中身の判定はしない
    for name in sorted(dup):
        if name in MULTI_FIELDS:
            continue
        lines = tuple(ln for e in block.all(name) for ln in e.lines)
        emit(rule_of_field(name), name, OUTCOME_UNREADABLE, DETAIL_DUPLICATED, lines)

    # ---- 理由つきは、必須かどうかに関係なく、どの欄でも必ず出す(§3.5、§5)
    for entry in block.fields:
        if entry.name in dup and entry.name not in MULTI_FIELDS:
            continue
        if nz.classify_value(entry.raw, cfg) == nz.VALUE_REASONED:
            emit(rule_of_field(entry.name), entry.name, OUTCOME_REASONED, DETAIL_REASONED, _line_of(entry))

    # ---- M03 種別(§6.3)
    kind_entry = single("種別")
    kind = nz.parse_kind(kind_entry.raw if kind_entry else None, cfg)
    kind_word = kind.word if kind.state == nz.READ_OK and "種別" not in dup else None
    if "種別" not in dup:
        if kind.state == nz.READ_EMPTY:
            emit("M03", "種別", OUTCOME_GAP, "種別が無い", _line_of(kind_entry) if kind_entry else ())
        elif kind.state == nz.READ_UNREADABLE:
            emit("M03", "種別", OUTCOME_UNREADABLE, "種別が決まった語でない", _line_of(kind_entry))
    if kind_word == KIND_CANCEL:
        return  # 中止は種別だけが必須(§3.4)。ほかの欄は見ない(§14-24)

    required = REQUIRED_FIELDS[kind_word]

    def gap_if_missing(name: str, entry: FieldEntry | None) -> bool:
        """必須の欄の行が無い・値が空なら M03 の書き漏れを出して True。"""
        if name in dup:
            return True  # 重複は上で「読めなかった」にした
        if nz.classify_value(entry.raw if entry else None, cfg) != nz.VALUE_EMPTY:
            return False
        if name in required:
            emit("M03", name, OUTCOME_GAP, f"{name}が無い", _line_of(entry) if entry else ())
        return True

    # ---- M03 状態
    status_entry = single("状態")
    status = nz.parse_status(status_entry.raw if status_entry else None, cfg)
    status_word = status.word if status.state == nz.READ_OK and "状態" not in dup else None
    if not gap_if_missing("状態", status_entry) and status.state == nz.READ_UNREADABLE:
        emit("M03", "状態", OUTCOME_UNREADABLE, "状態が決まった語でない", _line_of(status_entry))

    # ---- M03 内容
    gap_if_missing("内容", single("内容"))

    # ---- M04 金額・M05 品目(商談だけ §6.4、§6.5)
    if kind_word == KIND_DEAL:
        amount = single("金額")
        if not gap_if_missing("金額", amount) and nz.classify_value(amount.raw, cfg) == nz.VALUE_PLAIN:
            _check_amount(amount, cfg, emit)
        items = single("品目")
        if not gap_if_missing("品目", items) and nz.classify_value(items.raw, cfg) == nz.VALUE_PLAIN:
            _check_items(items, ledgers, cfg, emit)

    # ---- M03 引き継ぎ・M06 次の予定(§6.6)
    handover_entry = single("引き継ぎ")
    if not gap_if_missing("引き継ぎ", handover_entry) and status_word is not None and status_word != STATUS_DONE:
        h = nz.parse_handover(handover_entry.raw, cfg)
        lines = _line_of(handover_entry)
        if h.kind == nz.HANDOVER_NEXT:
            if h.date <= report.date:
                emit("M06", "引き継ぎ", OUTCOME_GAP, "次回予定が過去", lines)
        elif h.kind == nz.HANDOVER_NEXT_UNREADABLE:
            emit("M06", "引き継ぎ", OUTCOME_UNREADABLE, "次回予定の日付を読めない", lines)
        elif h.kind == nz.HANDOVER_UNDECIDED:
            emit("M06", "引き継ぎ", OUTCOME_REASONED, "次回未定(理由つき)", lines)
        elif h.kind == nz.HANDOVER_UNDECIDED_BARE:
            emit("M06", "引き継ぎ", OUTCOME_GAP, "次回未定の理由が無い", lines)
        elif h.kind == nz.HANDOVER_NONE:
            emit("M06", "引き継ぎ", OUTCOME_GAP, "次回予定も次回未定も無い", lines)

    # ---- M03 約束・M07 約束の期日(§6.7)。1行が1つの約束
    promises = block.all("約束")
    filled = [e for e in promises if nz.classify_value(e.raw, cfg) != nz.VALUE_EMPTY]
    if not filled:
        if "約束" in required:
            emit("M03", "約束", OUTCOME_GAP, "約束が無い", tuple(ln for e in promises for ln in e.lines))
    for entry in filled:
        p = nz.parse_promise(entry.raw, cfg)
        if p.kind == nz.PROMISE_UNDATED:
            emit("M07", "約束", OUTCOME_GAP, "期日が無い", _line_of(entry))
        elif p.kind == nz.PROMISE_UNREADABLE:
            emit("M07", "約束", OUTCOME_UNREADABLE, "期日の日付を読めない", _line_of(entry))


def _check_amount(entry: FieldEntry, cfg: Config, emit) -> None:
    value = nz.field_value(entry.name, entry.raw, cfg).replace("\n", " ")
    if _AMOUNT_OK.fullmatch(value):
        return
    lines = _line_of(entry)
    if not _HAS_DIGIT.search(value) and _KANJI_NUMERAL.search(value):
        # 仕様に無い場合(`見積 十二万円`)。数字を書いた人に「数字が見当たりません」を返さないよう、主任に見せる側に倒す
        emit("M04", "金額", OUTCOME_UNREADABLE, "金額の書き方を読めない", lines)
    elif not _HAS_DIGIT.search(value):
        emit("M04", "金額", OUTCOME_GAP, "数値が無い", lines)
    elif "円" not in value:
        emit("M04", "金額", OUTCOME_GAP, "単位が無い", lines)
    else:
        emit("M04", "金額", OUTCOME_UNREADABLE, "金額の書き方を読めない", lines)


def _check_items(entry: FieldEntry, ledgers: Ledgers, cfg: Config, emit) -> None:
    value = nz.field_value(entry.name, entry.raw, cfg).replace("\n", " ")
    if value == WORD_NONE:
        return
    lines = _line_of(entry)
    code = cfg.format.item_code
    for piece in value.split(_ITEM_SEP):
        piece = piece.strip()
        left, sep, qty = piece.partition("×")
        qty_ok = qty.isascii() and qty.isdigit() and len(qty) <= MAX_QUANTITY_DIGITS and int(qty) >= 1
        if sep and nz.is_code(code, left) and qty_ok:
            if left not in ledgers.items:
                # 品番は台帳の語で、本文の自由な文ではないので、説明に書いてよい
                emit("M05", "品目", OUTCOME_LEDGER, f"品目表に無い品番 {left}", lines)
        elif nz.is_code(code, piece):
            emit("M05", "品目", OUTCOME_GAP, "数量が無い", lines)
        else:
            emit("M05", "品目", OUTCOME_UNREADABLE, "品目の書き方を読めない", lines)


def _recorded_customers(report: Report, cfg: Config) -> set[str]:
    """M01 で「記録がある」と数える得意先。中止・参照は含め、取消済みと読めなかったブロックは含めない。"""
    return {
        code for b in report.blocks
        if not b.voided and not b.unreadable and (code := customer_code(b, cfg))
    }


def _check_plan(reports: Sequence[Report], ledgers: Ledgers, cfg: Config, as_of: date, out: _Collector) -> list[Note]:
    by_author_day: dict[tuple[str, date], list[Report]] = {}
    for r in reports:
        by_author_day.setdefault((r.author, r.date), []).append(r)

    oldest = as_of - timedelta(days=cfg.retention_days)
    planned: dict[tuple[str, date], list[str]] = {}
    for v in ledgers.visits:
        customers = planned.setdefault((v.author, v.date), [])
        if v.customer not in customers:
            customers.append(v.customer)

    # 担当の順に依らない結果にするため、日付と予定の得意先で並べてから見る(担当コードは結果に出さない)
    missing_by_day: dict[date, list[list[str]]] = {}
    unrecorded: dict[tuple[date, str], int] = {}  # (日付, 得意先) → 記録が無い担当の人数
    for (author, day), customers in planned.items():
        if not (oldest <= day < as_of):
            continue
        day_reports = by_author_day.get((author, day))
        if not day_reports:
            missing_by_day.setdefault(day, []).append(sorted(customers))
            continue
        seen: set[str] = set()
        for r in day_reports:
            seen |= _recorded_customers(r, cfg)
        for c in customers:
            if c not in seen:
                unrecorded[(day, c)] = unrecorded.get((day, c), 0) + 1
    # 件数は担当ごとに保つ(§6.1)。同じ日・同じ鍵が重なる分は、担当コードでない通し番号(何人のうち何人め)で分ける
    for (day, c), people in unrecorded.items():
        for i in range(1, people + 1):
            which = f"(この得意先を予定していた{people}人のうち{i}人め)" if people > 1 else ""
            out.add(Finding("", 0, "M01", day.isoformat(), c, day, OUTCOME_GAP, f"{DETAIL_NO_RECORD}{which}"), serial=i)
    for day, groups in missing_by_day.items():
        people = len(groups)
        for i, group in enumerate(sorted(groups), start=1):
            which = f"{people}人のうち{i}人め。" if people > 1 else ""
            out.add(Finding(
                "", 0, "M01", day.isoformat(), "", day, OUTCOME_GAP,
                f"{DETAIL_NO_REPORT}({which}予定の得意先: {'、'.join(group)})",
            ), serial=i)

    notes: list[Note] = []
    for r in reports:
        plan = planned.get((r.author, r.date), [])
        for b in r.blocks:
            if b.voided or b.unreadable:
                continue
            code = customer_code(b, cfg)
            if code and code not in plan:
                notes.append(Note(NOTE_OFF_PLAN, r.post_id, b.number, code, r.date, REASON_OFF_PLAN))
    notes.sort(key=lambda n: (n.customer, n.report_date or date.min, n.block or 0, n.post_id))
    return notes


def check_reports(reports: Sequence[Report], ledgers: Ledgers, cfg: Config, as_of: date) -> RulesResult:
    """いまの日報に M01〜M07 をかけ、指摘(Finding)と Note(予定表外)を返す。

    - M02〜M07 は Block.checkable なブロックにだけかける(取消・有効な参照・読めなかったブロックを除く)。
    - 欄の読み方は normalize の classify_value / parse_kind / parse_status / parse_handover / parse_promise を使う
      (history と同じ読みにするため)。Block.duplicated にある欄は「読めなかった」(§3.3)。
    - 判定は OUTCOME_GAP / UNREADABLE / LEDGER / REASONED(§5)。理由つきの欄も Finding(outcome=reasoned)で必ず出す。
      理由つきの規則は、その欄を見る規則(金額→M04、品目→M05、引き継ぎ→M06、約束→M07、得意先→M02、ほか→M03)。
    - 同じ (post_id, block, rule, field, outcome) は1件にまとめる。M05 は種類ごとに1件(§6.5)、
      M07 は同じ判定の約束の行を1件にまとめて lines に並べる。
    - M01(§6.1): 訪問予定表の、日付が as_of より前で保持の期間内(as_of - retention_days 以後)の行。
      Finding(post_id="", block=0, rule="M01", field=<日付>, customer=<得意先>, outcome=gap)。
      「日報が無い」は担当×日付で1件、customer="" で detail に予定の得意先を並べる(担当コードは書かない)。
      同じ日に何人ぶんもあるときは、担当ごとに1件ずつ出し、detail に「何人のうち何人め」と書いて見分ける。
    - 予定表に無いブロックは Note(off_plan)。
    - 戻り値の findings は (customer, report_date, block, rule, field, outcome) の昇順(§11 の並び)。
    """
    out = _Collector()
    crashed: list[Note] = []
    for report in reports:
        for block in report.blocks:
            if not block.checkable:
                continue
            mine = _Collector()
            try:
                _check_block(report, block, ledgers, cfg, mine)
            except Exception:  # noqa: BLE001
                # 1つのブロックの想定外の形で、全部の点検を止めない。途中まで出た指摘は捨て(本人に半端な指摘を
                # 返さない)、そのブロックを主任の一覧に回す(§5)。理由に本文を書かない
                crashed.append(Note(
                    NOTE_UNREADABLE_BLOCK, report.post_id, block.number or None, customer_code(block, cfg),
                    report.date, REASON_CRASHED,
                ))
                continue
            out.merge(mine)
    notes = _check_plan(reports, ledgers, cfg, as_of, out)
    return RulesResult(out.sorted(), tuple(crashed) + tuple(notes))
