"""投稿から「いまの日報」を組み立てる(§3、§4)。元の投稿は書き換えない。

ここは形を読むだけ。欄の値の良し悪し(M02〜M07)は rules が決める。
ログは出さない(本文と担当コードが混ざるのを避けるため。件数は ParseResult で返す §15)。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, replace
from datetime import date
from typing import Collection, Sequence

from .config import Config
from .model import (
    FIELD_CUSTOMER, MULTI_FIELDS, NOTE_EDITED, NOTE_REPLY_REJECTED, NOTE_UNREADABLE_BLOCK, NOTE_UNREADABLE_REPORT,
    Block, Dispute, FieldEntry, Note, ParseResult, Post, Reference, Report,
)
from .normalize import (
    REPORT_HEAD, canon_field, canon_word, field_value, has_substance, is_code, parse_date, split_field_line,
    split_reason, structural,
)

MARK = "■"
FIELD_REFERENCE = "参照"

# 読めなかった日報の理由(§3.2)。担当コードは書かない
WHY_HEAD = "1行目が「訪問日報 <日付> 担当:<担当コード>」の形でない"
WHY_DATE = "日付が読めない"
WHY_AUTHOR = "担当が読めない"
WHY_AUTHOR_MISMATCH = "担当の不一致"
WHY_SECOND = "同じ日の2本目"

# 読めなかったブロックの理由(§3.3、§3.6)
WHY_HEADING = "見出しが読めない"
WHY_DUPLICATE = "番号の重複"
WHY_NO_TARGET = "参照先が無い"
WHY_MIXED_REFERENCE = "参照とほかの欄が混ざっている"
WHY_CRASHED = "想定外の形で読めなかった"
# 参照が理由の「読めなかった」。番号は読めているので、本人の 訂正・取消 の相手にできる(§4)
_REFERENCE_WHYS = frozenset({WHY_NO_TARGET, WHY_MIXED_REFERENCE})

# 読めなかった日報の理由のうち、日報としては読めたもの(Report は残し、主任の一覧に1行出す)
WHY_NO_BLOCKS = "ブロック(■)が1つも無い"

# 番号の桁の上限。これより長い数字は番号として読まない(巨大な整数で状態の書き込みや int() が落ちないように)
MAX_NUMBER_DIGITS = 6

# 反映できなかった返信の理由(§4.3)
WHY_NO_BLOCK = "番号のブロックが無い"
WHY_VOID_EDIT = "取消済みのブロックへの訂正"
WHY_VOID_DISPUTE = "取消済みのブロックへの誤り"
WHY_VOID_AGAIN = "取消済みのブロックへの取消"
WHY_BAD_ADD = "番号が合わない追加"
WHY_NO_REASON = "取消に理由が無い"
WHY_EMPTY_EDIT = "訂正の2行目以降が空"
WHY_EMPTY_ADD = "追加の2行目以降が空"
WHY_BAD_NUMBER = "ブロックの番号が読めない"
WHY_BAD_FIELD = "欄の名前が読めない"
WHY_HEADING_IN_BODY = "2行目以降に見出し(■)がある"
WHY_TWO_CUSTOMERS = "得意先の行が2つある"
WHY_PARENT_UNREADABLE = "返信先の日報が読めなかった"

WHY_EDITED = "元の投稿が編集された"
WHY_REPLY_EDITED = "返信が編集された"

OP_EDIT, OP_ADD, OP_VOID, OP_DISPUTE = "訂正", "追加", "取消", "誤り"

_HEAD = re.compile(rf"^{REPORT_HEAD} ?(?P<date>\S+) ?担当 ?: ?(?P<author>\S+)$")
_OPENING = re.compile(rf"^(?P<op>{OP_EDIT}|{OP_ADD}|{OP_VOID}|{OP_DISPUTE}) ?{MARK}")
_OP_NUMBER = re.compile(rf"^\S+? ?{MARK} ?(?P<n>[0-9]+)(?P<rest>.*)$", re.S)
_REFERENCE = re.compile(rf"^(?P<author>\S+) ?{MARK} ?(?P<n>[0-9]{{1,{MAX_NUMBER_DIGITS}}})$")


def _lines(text: str) -> list[str]:
    # splitlines は改行でない字でも切るので使わない。CRLF の CR だけ落とす
    return [line[:-1] if line.endswith("\r") else line for line in text.split("\n")]


def _blank(line: str) -> bool:
    return not structural(line)


def _first_line(lines: Sequence[str]) -> tuple[int, str]:
    """最初の空でない行の位置と、その元の文字。全部空なら (len, "")。"""
    for i, line in enumerate(lines):
        if not _blank(line):
            return i, line
    return len(lines), ""


def _is_heading(line: str) -> bool:
    return structural(line).startswith(MARK)


def _is_digit(ch: str) -> bool:
    n = unicodedata.normalize("NFKC", ch)
    return len(n) == 1 and n in "0123456789"


@dataclass(frozen=True)
class _Heading:
    number: int  # 読めなければ 0
    customer: str | None
    customer_raw: str | None
    stray: bool = False  # 番号と `得意先:` のあいだに余分な字がある(得意先は書いてあるが、決まった書き方でない)


def _has_customer_label(rest: str, cfg: Config) -> bool:
    """見出しの残りのどこかに `得意先:`(読み替え表の言い換えを含む)があるか。"""
    for i, ch in enumerate(rest):
        if unicodedata.normalize("NFKC", ch) != ":":
            continue
        before = structural(rest[:i])
        # 余分な字の後ろに欄の名前が続く形(`. 得意先`、`(午前) 得意先`)を、後ろから見て拾う
        for start in range(len(before)):
            if canon_field(before[start:], cfg) == FIELD_CUSTOMER:
                return True
    return False


def _customer_value(raw: str, cfg: Config) -> str:
    return canon_word(structural(raw), cfg)


def _read_heading(line: str, cfg: Config) -> _Heading:
    """`■<番号> 得意先:<値>` を読む(§3.3)。得意先の値は元の文字も持つ(理由の引用を確かめるため)。"""
    rest = line.strip()
    rest = rest[rest.index(MARK) + 1:].lstrip() if MARK in rest else ""
    i = 0
    while i < len(rest) and _is_digit(rest[i]):
        i += 1
    number = int(unicodedata.normalize("NFKC", rest[:i])) if 0 < i <= MAX_NUMBER_DIGITS else 0
    if number < 1:  # 番号は1からの整数。■0 も、桁が多すぎる番号も、読めない見出しにする
        return _Heading(0, None, None)
    tail = rest[i:].strip()
    pair = split_field_line(tail, cfg)
    if pair is None or pair[0] != FIELD_CUSTOMER:
        # 得意先: が無い → rules が M02 の書き漏れにする(§3.3)。
        # ただし `■1. 得意先:C-001` のように、得意先は書いてあって書き方だけが合わないものは、
        # 書き漏れ(本人あての候補)ではなく「読めなかった → 主任」(§5、§6.2)
        return _Heading(number, None, None, stray=bool(tail) and _has_customer_label(tail, cfg))
    return _Heading(number, _customer_value(pair[1], cfg), pair[1])


@dataclass(frozen=True)
class _Body:
    fields: tuple[FieldEntry, ...]
    duplicated: frozenset[str]
    customers: tuple[str, ...]  # 返信の中の `得意先:` の行の値(元の文字)


def _read_body(lines: Sequence[str], cfg: Config, *, customer_line: bool) -> _Body:
    """ブロックの中の行を欄に分ける(§3.3)。

    customer_line が真(訂正・追加の返信)のときだけ、`得意先:` の行を得意先として抜き出す。
    日報の本体では `得意先:` は見出しにしか書けないので、ふつうの続きの行として扱う。
    """
    entries: list[list] = []  # [名前, 値の元の文字の並び, 元の行の並び]
    customers: list[str] = []
    for line in lines:
        if _blank(line):
            continue
        pair = split_field_line(line, cfg)
        if pair and pair[0] == FIELD_CUSTOMER:
            if customer_line:
                customers.append(pair[1])
                continue
            pair = None
        if pair:
            entries.append([pair[0], [pair[1]], [line]])
        elif entries:  # 直前の欄の続き。直前の欄が無ければ読み飛ばす
            entries[-1][1].append(line.strip())
            entries[-1][2].append(line)
    fields, seen, dup = [], set(), set()
    for name, raws, src in entries:
        raw = "\n".join(raws).strip()
        fields.append(FieldEntry(name, raw, field_value(name, raw, cfg), tuple(src)))
        if name in seen and name not in MULTI_FIELDS:
            dup.add(name)
        seen.add(name)
    return _Body(tuple(fields), frozenset(dup), tuple(customers))


def _block_text(heading_line: str, body_lines: Sequence[str]) -> str:
    lines = [heading_line, *body_lines]
    while len(lines) > 1 and _blank(lines[-1]):  # 末尾の空行でハッシュが変わらないように
        lines.pop()
    return "\n".join(lines)


def _make_block(
    number: int, ordinal: int, customer: str | None, customer_raw: str | None,
    heading_line: str, body_lines: Sequence[str], body: _Body, cfg: Config, unreadable: str = "",
) -> Block:
    reference = None
    names = [f.name for f in body.fields]
    if FIELD_REFERENCE in names and not unreadable:
        if names != [FIELD_REFERENCE]:
            # 参照と認めると、ほかの欄に規則がかからなくなる。主任に見せる側に倒す
            unreadable = WHY_MIXED_REFERENCE
        else:
            m = _REFERENCE.match(body.fields[0].value)
            if m and is_code(cfg.format.author_code, m.group("author")) and int(m.group("n")) >= 1:
                reference = Reference(m.group("author"), int(m.group("n")))
            else:
                unreadable = WHY_NO_TARGET
    return Block(
        number=number, ordinal=ordinal, customer=customer, customer_raw=customer_raw, fields=body.fields,
        block_text=_block_text(heading_line, body_lines), duplicated=body.duplicated,
        reference=reference, unreadable=unreadable,
    )


def _read_blocks(lines: Sequence[str], cfg: Config) -> list[Block]:
    """1行目より後の行をブロックに分ける。見出しより前の行は読み飛ばす(§3.3)。"""
    chunks: list[tuple[str, list[str]]] = []
    for line in lines:
        if _is_heading(line):
            chunks.append((line, []))
        elif chunks:
            chunks[-1][1].append(line)
    blocks: list[Block] = []
    numbers: set[int] = set()
    for ordinal, (heading_line, body_lines) in enumerate(chunks, start=1):
        head = _read_heading(heading_line, cfg)
        unreadable = ""
        if head.number == 0 or head.stray:
            unreadable = WHY_HEADING
        elif head.number in numbers:
            unreadable = WHY_DUPLICATE
        numbers.add(head.number)
        body = _read_body(body_lines, cfg, customer_line=False)
        blocks.append(_make_block(
            head.number, ordinal, head.customer, head.customer_raw, heading_line, body_lines, body, cfg, unreadable,
        ))
    return blocks


# ---- 日報(§3.2) ---------------------------------------------------------------


@dataclass
class _Draft:
    """組み立て中の日報。返信の反映で blocks を差し替える。"""

    post: Post
    day: date
    blocks: list[Block]


def _is_report(post: Post) -> bool:
    _, first = _first_line(_lines(post.text))
    return structural(first).startswith(REPORT_HEAD)


def _read_report(post: Post, cfg: Config) -> tuple[_Draft | None, Note | None]:
    lines = _lines(post.text)
    at, first = _first_line(lines)
    m = _HEAD.match(structural(first))
    if not m:
        return None, Note(NOTE_UNREADABLE_REPORT, post.id, reason=WHY_HEAD)
    day = parse_date(m.group("date"), cfg)
    if day is None:
        return None, Note(NOTE_UNREADABLE_REPORT, post.id, reason=WHY_DATE)
    if not is_code(cfg.format.author_code, m.group("author")):
        return None, Note(NOTE_UNREADABLE_REPORT, post.id, report_date=day, reason=WHY_AUTHOR)
    if m.group("author") != structural(post.author):
        return None, Note(NOTE_UNREADABLE_REPORT, post.id, report_date=day, reason=WHY_AUTHOR_MISMATCH)
    return _Draft(post, day, _read_blocks(lines[at + 1:], cfg)), None


# ---- 返信(§4) -----------------------------------------------------------------


def _find(draft: _Draft, number: int, *, for_reply: bool = False) -> int | None:
    """番号のブロックの位置。読めなかったブロック(番号の重複など)は相手にしない。

    for_reply(訂正・取消・誤り の相手を探すとき)は、参照が理由で読めなかったブロックも相手にする。
    番号は読めていてブロックは在るので、本人が出し直しで直せるようにする(§4、§4.3)。
    """
    for i, b in enumerate(draft.blocks):
        if b.number != number:
            continue
        if not b.unreadable or (for_reply and b.unreadable in _REFERENCE_WHYS):
            return i
    return None


def _code_or_blank(customer: str | None, cfg: Config) -> str:
    # 一覧に出すのはコードの形のものだけ(コードでない値には客先の名前が書かれうる)
    return customer if customer and is_code(cfg.format.customer_code, customer) else ""


class _Rejected(Exception):
    """書き出しは合うが反映できない返信(§4.3)。"""

    def __init__(self, reason: str, number: int | None = None, customer: str = ""):
        super().__init__(reason)
        self.reason, self.number, self.customer = reason, number, customer


def _reply_body(rest: Sequence[str], cfg: Config, number: int, empty: str, customer: str) -> _Body:
    if any(_is_heading(line) for line in rest):
        # 1返信は1つの操作。見出しが混ざると、どこまでがどのブロックか決められない
        raise _Rejected(WHY_HEADING_IN_BODY, number, customer)
    body = _read_body(rest, cfg, customer_line=True)
    if not body.fields and not body.customers:
        # 欄の行が1つも無い返信で置き換えると、ブロックが空になって本人に書き漏れが届く。反映しない
        raise _Rejected(empty, number, customer)
    if len(body.customers) > 1:
        raise _Rejected(WHY_TWO_CUSTOMERS, number, customer)
    return body


def _apply(reply: Post, draft: _Draft, cfg: Config) -> Dispute | None:
    """返信1つを反映する。反映できなければ _Rejected。"""
    lines = _lines(reply.text)
    at, first = _first_line(lines)
    rest = lines[at + 1:]
    first_norm = structural(first)
    op = _OPENING.match(first_norm).group("op")

    reason_parts = split_reason(first) if op == OP_VOID else None
    m = _OP_NUMBER.match(structural(reason_parts[0]) if reason_parts else first_norm)
    if not m or len(m.group("n")) > MAX_NUMBER_DIGITS or int(m.group("n")) < 1:
        raise _Rejected(WHY_BAD_NUMBER)
    number, tail = int(m.group("n")), m.group("rest").strip()
    at_block = _find(draft, number, for_reply=True)
    block = draft.blocks[at_block] if at_block is not None else None
    customer = _code_or_blank(block.customer, cfg) if block else ""

    if op == OP_ADD:
        if tail:
            raise _Rejected(WHY_BAD_NUMBER, number)
        top = max((b.number for b in draft.blocks), default=0)
        if number != top + 1:
            raise _Rejected(WHY_BAD_ADD, number)
        body = _reply_body(rest, cfg, number, WHY_EMPTY_ADD, "")
        raw = body.customers[0] if body.customers else None
        heading = f"{MARK}{number}" if raw is None else f"{MARK}{number} {FIELD_CUSTOMER}:{raw}"
        draft.blocks.append(_make_block(
            number, len(draft.blocks) + 1, None if raw is None else _customer_value(raw, cfg), raw,
            heading, rest, body, cfg,
        ))
        return None

    if op == OP_EDIT:
        if tail:
            raise _Rejected(WHY_BAD_NUMBER, number, customer)
        if block is None:
            raise _Rejected(WHY_NO_BLOCK, number)
        if block.voided:
            raise _Rejected(WHY_VOID_EDIT, number, customer)
        body = _reply_body(rest, cfg, number, WHY_EMPTY_EDIT, customer)
        new_customer, new_raw = block.customer, block.customer_raw
        heading = block.block_text.split("\n", 1)[0]  # 元の見出しの行はそのまま持つ
        if body.customers:
            new_raw = body.customers[0]
            new_customer = _customer_value(new_raw, cfg)
            # 得意先を変えた訂正では、古い得意先が書かれた元の見出しを引用や AI への依頼に残さない。
            # 追加と同じく、返信の `得意先:` の値で見出しの行を組み直す
            heading = f"{MARK}{number} {FIELD_CUSTOMER}:{new_raw}"
        draft.blocks[at_block] = _make_block(
            number, block.ordinal, new_customer, new_raw, heading, rest, body, cfg,
        )
        return None

    if op == OP_VOID:
        # 番号の後に何か書いてあっても、(理由:…) の形でなければ理由が無いものとして扱う
        if tail or reason_parts is None or not has_substance(reason_parts[1]):
            raise _Rejected(WHY_NO_REASON, number, customer)
        if block is None:
            raise _Rejected(WHY_NO_BLOCK, number)
        if block.voided:
            raise _Rejected(WHY_VOID_AGAIN, number, customer)
        draft.blocks[at_block] = replace(block, voided=True, void_reason=reason_parts[1])
        return None

    # 誤り ■n <欄の名前>
    field = canon_field(tail, cfg) if tail else None
    if field is None:
        raise _Rejected(WHY_BAD_FIELD, number, customer)
    if block is None:
        raise _Rejected(WHY_NO_BLOCK, number)
    if block.voided:
        raise _Rejected(WHY_VOID_DISPUTE, number, customer)
    return Dispute(draft.post.id, number, field, reply.id, draft.day)


# ---- 参照(§3.6) ---------------------------------------------------------------


def _check_references(drafts: Sequence[_Draft]) -> None:
    """有効でない参照を「参照先が無い」にする。出し直しを全部反映した後の姿で確かめる。"""
    by_key = {(d.post.author, d.day): d for d in drafts}
    for draft in drafts:
        for i, block in enumerate(draft.blocks):
            ref = block.reference
            if ref is None or block.unreadable or block.voided:
                continue
            other = by_key.get((ref.author, draft.day))
            at = _find(other, ref.number) if other and other is not draft else None
            target = other.blocks[at] if at is not None else None
            # 相手が取消・参照のブロックだと、その訪問を点検するブロックがどこにも無くなる。認めない
            ok = bool(target and target.checkable and block.customer and target.customer == block.customer)
            if not ok:
                draft.blocks[i] = replace(block, unreadable=WHY_NO_TARGET)


# ---- 入口 ----------------------------------------------------------------------


def build_reports(posts: Sequence[Post], cfg: Config, *, edited_ids: Collection[str] = ()) -> ParseResult:
    """投稿の一覧(日報と返信。順は問わない)から、いまの日報を組み立てる。

    - 並べ直しは (posted_at, id) の昇順(§4.1)。
    - 返信でない投稿: 前処理の後に `訪問日報` で始まらなければ雑談として数える(skipped_posts)。
      始まるのに日付か担当が読めない・担当が投稿者と違う・同じ担当と日付の2本目 → Note(unreadable_report)(§3.2)。
    - ブロック: §3.3。同じ欄の2回目は fields に足して Block.duplicated に名前を入れる(約束は除く)。
      読めなかったブロック(取消済みを除く)は Block.unreadable に理由を入れ、Note(unreadable_block) も出す。
    - 参照(§3.6): 同じ日付の相手の日報の同じ番号のブロックがあり、得意先が同じときだけ有効。
    - 返信(§4): reply_to が読めた日報の id を指すものだけを反映する。元の投稿者以外・決まった書き出しでないものは
      skipped_replies に数える。書き出しは合うが反映できないものは Note(reply_rejected) に理由つきで出す(§4.3)。
      `誤り ■n <欄>` は Dispute にして返す。
    - 同じ id が2回あり本文が違うとき、後に渡されたほうを使い、編集として扱う。edited_ids にある id も同じ(§4.5)。
    - 戻り値の reports は (date, post_id) の昇順、blocks は日報の中の順。
    - Note と Dispute に担当コードを書かない。
    """
    edited = set(edited_ids)
    by_id: dict[str, Post] = {}
    for post in posts:
        old = by_id.get(post.id)
        if old is not None and old.text != post.text:
            edited.add(post.id)
        by_id[post.id] = post
    ordered = sorted(by_id.values(), key=lambda p: p.order)

    notes: list[Note] = []
    drafts: dict[str, _Draft] = {}
    unreadable_parents: dict[str, Post] = {}
    taken: set[tuple[str, date]] = set()
    skipped_posts = 0
    for post in ordered:
        if post.reply_to is not None:
            continue
        if not _is_report(post):
            skipped_posts += 1
            continue
        try:
            draft, note = _read_report(post, cfg)
        except Exception:  # noqa: BLE001
            # 1本の日報の想定外の形で、全部の点検を止めない。その日報だけを主任の一覧に回す(§5)
            draft, note = None, Note(NOTE_UNREADABLE_REPORT, post.id, reason=WHY_CRASHED)
        if draft is not None and (draft.post.author, draft.day) in taken:
            draft, note = None, Note(NOTE_UNREADABLE_REPORT, post.id, report_date=draft.day, reason=WHY_SECOND)
        if draft is None:
            notes.append(note)
            unreadable_parents[post.id] = post
            continue
        taken.add((draft.post.author, draft.day))
        drafts[post.id] = draft

    disputes: list[Dispute] = []
    skipped_replies = 0
    edited_reply_parents: list[str] = []
    for reply in ordered:
        if reply.reply_to is None:
            continue
        draft = drafts.get(reply.reply_to)
        parent = draft.post if draft else unreadable_parents.get(reply.reply_to)
        _, first = _first_line(_lines(reply.text))
        if parent is None or reply.author != parent.author or not _OPENING.match(structural(first)):
            skipped_replies += 1  # 雑談への返信・返信への返信・別の人・決まった書き出しでない(§4.2、§4.6)
            continue
        if reply.id in edited:
            edited_reply_parents.append(parent.id)
        if draft is None:
            # 仕様に無い場合。黙って捨てると出し直しが消えるので、主任の一覧に出す
            notes.append(Note(NOTE_REPLY_REJECTED, parent.id, reason=WHY_PARENT_UNREADABLE))
            continue
        try:
            dispute = _apply(reply, draft, cfg)
        except _Rejected as e:
            notes.append(Note(NOTE_REPLY_REJECTED, parent.id, e.number, e.customer, draft.day, e.reason))
            continue
        except Exception:  # noqa: BLE001
            # 想定外の形の返信。反映せず、主任の一覧に出して続ける(本文は理由に書かない)
            notes.append(Note(NOTE_REPLY_REJECTED, parent.id, report_date=draft.day, reason=WHY_CRASHED))
            continue
        if dispute is not None:
            disputes.append(dispute)

    _check_references(list(drafts.values()))

    reports = sorted(
        (Report(d.post.id, d.day, d.post.author, d.post.posted_at, tuple(d.blocks)) for d in drafts.values()),
        key=lambda r: (r.date, r.post_id),
    )
    for report in reports:
        if not report.blocks:
            # 仕様に無い場合。見出しの記号を別の字で書いた日報などが、指摘も行も無く通ってしまうので、
            # 主任の一覧に1行出す(日報そのものは残す。後から 追加 ■1 が来れば、この行は出なくなる)
            notes.append(Note(NOTE_UNREADABLE_REPORT, report.post_id, report_date=report.date, reason=WHY_NO_BLOCKS))
        for block in report.blocks:
            if block.unreadable and not block.voided:
                reason = block.unreadable
                if block.number == 0:  # 番号が無いので、上から何番目かで場所を伝える
                    reason = f"{reason}(上から{block.ordinal}番目のブロック)"
                notes.append(Note(
                    NOTE_UNREADABLE_BLOCK, report.post_id, block.number or None,
                    _code_or_blank(block.customer, cfg), report.date, reason,
                ))
    for post in ordered:
        if post.id not in edited or post.reply_to is not None:
            continue
        if post.id in drafts:
            notes.append(Note(NOTE_EDITED, post.id, report_date=drafts[post.id].day, reason=WHY_EDITED))
        elif post.id in unreadable_parents:
            notes.append(Note(NOTE_EDITED, post.id, reason=WHY_EDITED))
    for parent_id in edited_reply_parents:
        day = drafts[parent_id].day if parent_id in drafts else None
        notes.append(Note(NOTE_EDITED, parent_id, report_date=day, reason=WHY_REPLY_EDITED))

    return ParseResult(tuple(reports), tuple(notes), skipped_posts, skipped_replies, tuple(disputes))
