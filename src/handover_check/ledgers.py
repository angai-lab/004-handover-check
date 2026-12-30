"""台帳・品目表・訪問予定表・開始時点の状態・主任の処理・休業日を読んで型にする。

入力は読むだけ。形が違う行は、処理の前に止める(終了コード 1)。場所(ファイルと行)と直し方を出す。
日報に書かれたコードが台帳に無い、という話はここでは扱わない(それは rules が「台帳の確認」にする)。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Mapping

from .bizdays import Calendar
from .config import Config
from .model import ACTION_HOLD, ACTION_RESOLVE, ITEM_CARRYOVER, ITEM_COMPLAINT, ITEM_PROMISE, InputError
from .normalize import parse_date, structural
from .readers import FileRejected, read_table, too_many_columns

CUSTOMER_ACTIVE, CUSTOMER_SUSPENDED = "取引中", "休止"
OPENING_OPEN, OPENING_COMPLAINT, OPENING_PROMISE = "未決", "過去の苦情", "約束"
OPENING_KINDS = (OPENING_OPEN, OPENING_COMPLAINT, OPENING_PROMISE)
ACTION_TARGETS = (ITEM_CARRYOVER, ITEM_COMPLAINT, ITEM_PROMISE)
ACTIONS = (ACTION_RESOLVE, ACTION_HOLD)

# 見出しの名前(左が型の項目、右が受ける見出し。先頭が正式な名前)
_CUSTOMER_COLS = {"code": ("得意先コード", "得意先"), "name": ("名称", "得意先名"), "status": ("状態",)}
_ITEM_COLS = {"code": ("品番",), "name": ("名称", "品名")}
_VISIT_COLS = {"date": ("日付",), "author": ("担当コード", "担当"), "customer": ("得意先コード", "得意先")}
_OPENING_COLS = {
    "customer": ("得意先コード", "得意先"), "kind": ("種類",), "started": ("始まった日",),
    "next_or_due": ("次回予定・期日", "次回予定か期日"), "memo": ("メモ",),
}
_ACTION_COLS = {
    "customer": ("得意先", "得意先コード"), "target": ("対象",), "action": ("扱い",),
    "until": ("期限",), "reason": ("理由",), "entered": ("記入日",),
}
_HOLIDAY_COLS = {"date": ("日付",)}


class LedgerError(InputError):
    """台帳などの入力の誤り。"""


@dataclass(frozen=True)
class Customer:
    code: str
    name: str
    active: bool  # False = 休止


@dataclass(frozen=True)
class Visit:
    """訪問予定表の1行。担当コードの出どころはここだけ。"""

    date: date
    author: str
    customer: str


@dataclass(frozen=True)
class OpeningItem:
    """開始時点の状態の1行(§6.8)。

    未決       … started = 始まった日、next_or_due = 次回予定(無くてもよい)
    過去の苦情 … started = 苦情の日
    約束       … memo = 約束の内容、next_or_due = 期日(必須)。started は無くてもよい
    """

    customer: str
    kind: str  # OPENING_*
    started: date | None
    next_or_due: date | None
    memo: str


@dataclass(frozen=True)
class SupervisorAction:
    """主任の処理の1行(§6.13)。"""

    customer: str
    target: str  # 持ち越し/苦情/約束
    action: str  # 解決/保留
    until: date | None  # 保留の期限(その日を含む)
    reason: str
    entered: date  # 記入日


@dataclass(frozen=True)
class Ledgers:
    customers: Mapping[str, Customer]
    items: Mapping[str, str]  # 品番 -> 名称
    visits: tuple[Visit, ...]
    opening: tuple[OpeningItem, ...]
    actions: tuple[SupervisorAction, ...]
    calendar: Calendar

    def customer_ok(self, code: str) -> bool:
        """台帳にあり、休止でない(§6.2、§6.8 の「台帳で確かめられる」)。"""
        c = self.customers.get(code)
        return c is not None and c.active

    def planned_authors(self, day: date) -> frozenset[str]:
        """その日の訪問予定表に載っている担当(§8.5 の送る条件)。"""
        return frozenset(v.author for v in self.visits if v.date == day)


def _text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value == int(value):  # Excel が 20 を 20.0 で返すことがある
        value = int(value)
    return structural(str(value))


def _read(path: Path, cols: dict[str, tuple[str, ...]], optional: tuple[str, ...], label: str, cfg: Config):
    """表を読み、(行番号, {項目: セルの値}) を順に返す。見出しが足りなければ止める。"""
    try:
        data = path.read_bytes()
    except OSError:
        raise LedgerError(
            f"{label}のファイル {path} を開けません。設定の [paths] の場所を確かめてください。"
        ) from None
    if len(data) > cfg.limits.max_file_bytes:
        raise LedgerError(f"{label} {path.name} が大きすぎます({cfg.limits.max_file_bytes // (1024 * 1024)}MB まで)。シートを分けてください。")
    if path.suffix.lower() not in (".csv", ".xlsx"):
        raise LedgerError(f"{label} {path.name} は .csv か .xlsx で用意してください。")
    try:
        header, body = read_table(path, data, cfg.limits)
    except FileRejected as e:
        raise LedgerError(f"{label} {path.name} を読めません。{e}") from None
    names = [_text(h) for h in header]
    index: dict[str, int] = {}
    for key, accepted in cols.items():
        hits = [i for i, n in enumerate(names) if n in accepted]
        if len(hits) > 1:
            raise LedgerError(f"{label} {path.name} の見出しに「{accepted[0]}」に当たる列が2つあります。1つにしてください。")
        if hits:
            index[key] = hits[0]
        elif key not in optional:
            raise LedgerError(
                f"{label} {path.name} の見出しに「{accepted[0]}」の列がありません。"
                f"1行目に {'、'.join(a[0] for a in cols.values())} を書いてください。"
            )
    rows = []
    for number, values in body:
        if len(values) > len(header):
            raise LedgerError(f"{label} {path.name} の {number} 行目は、{too_many_columns(len(header), len(values))}")
        rows.append((number, {key: (values[i] if i < len(values) else None) for key, i in index.items()}))
    return rows


def _date(value, label: str, name: str, number: int, column: str, cfg: Config, required: bool = True) -> date | None:
    if isinstance(value, datetime):  # Excel の日付のセル
        return value.date()
    if isinstance(value, date):
        return value
    text = _text(value)
    if not text:
        if required:
            raise LedgerError(f"{label} {name} の {number} 行目の「{column}」が空です。日付を YYYY-MM-DD で書いてください。")
        return None
    parsed = parse_date(text, cfg)
    if parsed is None:
        raise LedgerError(f"{label} {name} の {number} 行目の「{column}」を日付として読めません。YYYY-MM-DD で書いてください。")
    return parsed


def _code(value, pattern, label: str, name: str, number: int, column: str) -> str:
    text = _text(value)
    if not pattern.fullmatch(text):
        raise LedgerError(
            f"{label} {name} の {number} 行目の「{column}」が、設定の [format] のコードの形に合いません。"
            "コードを確かめるか、設定の形を直してください。"
        )
    return text


def _choice(value, allowed: tuple[str, ...], label: str, name: str, number: int, column: str) -> str:
    text = _text(value)
    if text not in allowed:
        raise LedgerError(f"{label} {name} の {number} 行目の「{column}」は {'/'.join(allowed)} のどれかで書いてください。")
    return text


def read_customers(path: Path, cfg: Config) -> dict[str, Customer]:
    label, out = "得意先の台帳", {}
    for n, row in _read(path, _CUSTOMER_COLS, ("name",), label, cfg):
        code = _code(row["code"], cfg.format.customer_code, label, path.name, n, "得意先コード")
        if code in out:
            raise LedgerError(f"{label} {path.name} の {n} 行目の得意先コード {code} が、上の行と重なっています。1行にしてください。")
        status = _choice(row["status"], (CUSTOMER_ACTIVE, CUSTOMER_SUSPENDED), label, path.name, n, "状態")
        out[code] = Customer(code, _text(row.get("name")), status == CUSTOMER_ACTIVE)
    return out


def read_items(path: Path, cfg: Config) -> dict[str, str]:
    label, out = "品目表", {}
    for n, row in _read(path, _ITEM_COLS, ("name",), label, cfg):
        code = _code(row["code"], cfg.format.item_code, label, path.name, n, "品番")
        if code in out:
            raise LedgerError(f"{label} {path.name} の {n} 行目の品番 {code} が、上の行と重なっています。1行にしてください。")
        out[code] = _text(row.get("name"))
    return out


def read_visits(path: Path, cfg: Config) -> tuple[Visit, ...]:
    """訪問予定表。得意先コードは台帳と突き合わせない(古い予定表・古い台帳でも落とさない)。"""
    label, out = "訪問予定表", []
    for n, row in _read(path, _VISIT_COLS, (), label, cfg):
        out.append(Visit(
            _date(row["date"], label, path.name, n, "日付", cfg),
            _code(row["author"], cfg.format.author_code, label, path.name, n, "担当コード"),
            _code(row["customer"], cfg.format.customer_code, label, path.name, n, "得意先コード"),
        ))
    return tuple(sorted(set(out), key=lambda v: (v.date, v.author, v.customer)))


def read_opening(path: Path, cfg: Config) -> tuple[OpeningItem, ...]:
    label, out = "開始時点の状態", []
    for n, row in _read(path, _OPENING_COLS, ("memo",), label, cfg):
        kind = _choice(row["kind"], OPENING_KINDS, label, path.name, n, "種類")
        started = _date(row["started"], label, path.name, n, "始まった日", cfg, required=kind != OPENING_PROMISE)
        next_or_due = _date(row["next_or_due"], label, path.name, n, "次回予定・期日", cfg, required=kind == OPENING_PROMISE)
        memo = _text(row.get("memo"))
        if kind == OPENING_PROMISE and not memo:
            raise LedgerError(f"{label} {path.name} の {n} 行目は約束なのに「メモ」が空です。約束の内容を書いてください。")
        out.append(OpeningItem(
            _code(row["customer"], cfg.format.customer_code, label, path.name, n, "得意先コード"),
            kind, started, next_or_due, memo,
        ))
    return tuple(out)


def read_actions(path: Path, cfg: Config) -> tuple[SupervisorAction, ...]:
    label, out = "主任の処理", []
    for n, row in _read(path, _ACTION_COLS, (), label, cfg):
        action = _choice(row["action"], ACTIONS, label, path.name, n, "扱い")
        out.append(SupervisorAction(
            _code(row["customer"], cfg.format.customer_code, label, path.name, n, "得意先"),
            _choice(row["target"], ACTION_TARGETS, label, path.name, n, "対象"),
            action,
            _date(row["until"], label, path.name, n, "期限", cfg, required=action == ACTION_HOLD),
            _text(row["reason"]),
            _date(row["entered"], label, path.name, n, "記入日", cfg),
        ))
    return tuple(out)


def read_holidays(path: Path, cfg: Config) -> Calendar:
    label = "休業日"
    days = [_date(row["date"], label, path.name, n, "日付", cfg) for n, row in _read(path, _HOLIDAY_COLS, (), label, cfg)]
    return Calendar(frozenset(days))


def load_ledgers(cfg: Config) -> Ledgers:
    """設定の [paths] にある表を全部読む。開始時点の状態・主任の処理・休業日は、設定に無ければ空として扱う。"""
    p = cfg.paths
    return Ledgers(
        customers=read_customers(p.customers, cfg),
        items=read_items(p.items, cfg),
        visits=read_visits(p.visit_plan, cfg),
        opening=read_opening(p.opening_state, cfg) if p.opening_state else (),
        actions=read_actions(p.supervisor_actions, cfg) if p.supervisor_actions else (),
        calendar=read_holidays(p.holidays, cfg) if p.holidays else Calendar(),
    )
