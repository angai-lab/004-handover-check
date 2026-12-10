"""読み取りの前処理(§3.1)、日付の読み取り、理由つきの判定(§3.5)。

parse・rules・history・review・routing が同じ読み方をするよう、欄の値の読み方はここに集める。
内容の文と理由の文には前処理をかけない(引用を一字一句で確かめるため。本文に命令が書かれていても構造は変わらない §14-28)。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import date

from .config import Config
from .model import (
    FIELD_CUSTOMER, FIELD_NAMES, FREE_TEXT_FIELDS, KIND_CANCEL, KINDS, REASON_WORDS, STATUSES, WORD_NONE,
)

REPORT_HEAD = "訪問日報"
# 日付として読む年の範囲。外の日付(9999-12-31 など)は「読めなかった」にする。日数の計算が date の上限を越えて
# 落ちるのを防ぐため。基準日(--as-of)も同じ範囲に限る
MIN_YEAR, MAX_YEAR = 2000, 2100
WORD_NEXT, WORD_UNDECIDED, WORD_DUE, WORD_DONE = "次回予定", "次回未定", "期日", "済"

_TIMES = re.compile(r"\s*[xX*×]\s*(?=\d)")
_ISO = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
# 元の文字のまま理由の文を取り出すための形。全角・半角のかっことコロンの両方を受ける
_REASON_RAW = re.compile(r"^\s*(?P<head>[^(（]*?)\s*[(（]\s*理由\s*[:：](?P<reason>.*)[)）]\s*$", re.S)
_REASON_NORM = re.compile(r"^(?P<head>[^(]*?)\s?\(理由\s?:(?P<reason>.*)\)$", re.S)
_UNDECIDED_RAW = re.compile(r"次回未定\s*[(（]\s*理由\s*[:：](?P<reason>[^)）]*)[)）]")
_DUE_TAIL = re.compile(r"^(?P<content>.*?)\s?\(期日\s?(?P<token>[^()]*)\)$", re.S)
_TOKEN_END = re.compile(r"[\s)、。,]")


# ---- §3.1 の 1〜3 ------------------------------------------------------------


def structural(text: str) -> str:
    """NFKC にし、行ごとに両端の空白を除き、連続する空白を1つにする(§3.1 の 1・2)。改行は残す。"""
    lines = unicodedata.normalize("NFKC", text).split("\n")
    return "\n".join(" ".join(line.split()) for line in lines)


# ハイフンに似た字。担当コードの `-` をこれらで書いた本文も、担当コードとして見つけるためにそろえる(§7.2)。
# 長音(ー ｰ)も入れる: 「Tー07」と書かれると、読めばだれか分かる
_DASHES = str.maketrans({c: "-" for c in "‐‑‒–—―−ー－ｰ﹣"})


def fold_dashes(text: str) -> str:
    """ハイフンに似た字を `-` にそろえる。担当コードの形を探すときだけ使う(構造の読み取りには使わない)。"""
    return text.translate(_DASHES)


def squash(text: str) -> str:
    """NFKC にし、空白と書式用の字(Unicode の文字種 Cf。ゼロ幅の空白など)を全部除く。

    事情の語を探すときだけ使う(§8.3b)。貼り付けで語の途中に見えない字が入っても、当たるようにする。
    """
    return "".join(
        c for c in unicodedata.normalize("NFKC", text) if not c.isspace() and unicodedata.category(c) != "Cf"
    )


def fix_times(text: str) -> str:
    """数量の前の x X * を × にし、× の前後の空白を除く(§3.1 の 3)。品目の欄にだけ使う。"""
    return _TIMES.sub("×", text)


def has_substance(text: str) -> bool:
    """文字か数字(Unicode の文字種 L か N)が1つでもあるか(§3.5)。"""
    return any(unicodedata.category(c)[0] in "LN" for c in text)


# ---- §3.1 の 4(読み替え表) --------------------------------------------------


def canon_field(name: str, cfg: Config) -> str | None:
    """欄の名前を決まった名前にする。決まった欄(と「得意先」)でなければ None。"""
    n = structural(name)
    n = cfg.aliases.fields.get(n, n)
    return n if n in FIELD_NAMES or n == FIELD_CUSTOMER else None


def canon_word(value: str, cfg: Config) -> str:
    """決まった語の言い換え(完全一致)。value は前処理の後の値。"""
    return cfg.aliases.words.get(value, value)


def split_field_line(line: str, cfg: Config) -> tuple[str, str] | None:
    """`<欄の名前>:<値>` の行を(決まった欄の名前, 値の元の文字)に分ける。欄の行でなければ None(§3.3)。

    コロンは全角でも半角でもよい。値は両端の空白だけ除き、ほかは元の文字のまま返す。
    """
    for i, ch in enumerate(line):
        if unicodedata.normalize("NFKC", ch) == ":":
            name = canon_field(line[:i], cfg)
            return (name, line[i + 1:].strip()) if name else None
    return None


def field_value(name: str, raw: str, cfg: Config) -> str:
    """欄の値に、その欄に合う前処理をかける(FieldEntry.value に入れる値)。

    内容の欄はかけない。品目は × の読み替えまで。ほかは 1・2 と、決まった語の言い換え。
    種別・状態は parse_kind / parse_status が読み替え表を引く(ここでは値を変えない)。
    """
    if name in FREE_TEXT_FIELDS:
        return raw
    value = structural(raw)
    if name == "品目":
        value = fix_times(value)
    return canon_word(value, cfg)


# ---- §3.1 の 5(日付) --------------------------------------------------------


def parse_date(token: str, cfg: Config) -> date | None:
    """日付1つを読む。YYYY-MM-DD と、設定の date_formats の形だけ。前後に余分があれば読めない。"""
    token = structural(token)
    m = _ISO.fullmatch(token)
    parts = (m.group(1), m.group(2), m.group(3)) if m else None
    if parts is None:
        for pattern in cfg.format.date_patterns:
            m = pattern.fullmatch(token)
            if m:
                parts = (m.group("y"), m.group("m"), m.group("d"))
                break
    if parts is None:
        return None
    try:
        day = date(int(parts[0]), int(parts[1]), int(parts[2]))
    except ValueError:  # 2027-02-30 のような、無い日
        return None
    return day if MIN_YEAR <= day.year <= MAX_YEAR else None


@dataclass(frozen=True)
class DateRead:
    present: bool  # 語があったか
    token: str = ""  # 語の後に書かれていた文字
    date: date | None = None  # 読めた日付。読めなければ None


def date_after(label: str, value: str, cfg: Config) -> DateRead:
    """value の中の `<語> <日付>` を読む(`次回予定 2027-04-19` など)。value は前処理の後の値。"""
    i = value.find(label)
    if i < 0:
        return DateRead(False)
    rest = value[i + len(label):].lstrip()
    end = _TOKEN_END.search(rest)
    token = rest[:end.start()] if end else rest
    return DateRead(True, token, parse_date(token, cfg))


# ---- §3.5(理由つき) ---------------------------------------------------------


def split_reason(raw: str) -> tuple[str, str] | None:
    """`<語>(理由:<文>)` の形なら(前処理をかけた語, 理由の文の元の文字)。違えば None。"""
    m = _REASON_RAW.match(raw)
    if m and structural(m.group("head")) and "\n" not in m.group("head"):
        return structural(m.group("head")), m.group("reason").strip()
    m = _REASON_NORM.match(structural(raw))  # めずらしい字形のかっこ。理由の文は前処理の後のもので代える
    if m and m.group("head"):
        return m.group("head"), m.group("reason").strip()
    return None


@dataclass(frozen=True)
class Reasoned:
    word: str  # 不可/不明/台帳外
    reason: str  # 理由の文(元の文字)。A3 の引用を探す原文


def reasoned(raw: str, cfg: Config) -> Reasoned | None:
    """理由つきの書き方なら Reasoned。理由に文字か数字が無ければ認めない(None)。"""
    parts = split_reason(raw)
    if parts is None:
        return None
    word = canon_word(parts[0], cfg)
    if word in REASON_WORDS and has_substance(parts[1]):
        return Reasoned(word, parts[1])
    return None


VALUE_EMPTY, VALUE_REASONED, VALUE_PLAIN = "empty", "reasoned", "plain"


def classify_value(raw: str | None, cfg: Config) -> str:
    """欄の値を 空/理由つき/ふつうの値 に分ける。

    行が無い(None)・空白だけ・理由が記号だけの理由つき(§3.5)は「空」。
    """
    if raw is None or not structural(raw).replace("\n", ""):
        return VALUE_EMPTY
    if reasoned(raw, cfg):
        return VALUE_REASONED
    parts = split_reason(raw)
    if parts and canon_word(parts[0], cfg) in REASON_WORDS:
        return VALUE_EMPTY
    return VALUE_PLAIN


# ---- 欄ごとの読み方 ----------------------------------------------------------

READ_OK, READ_EMPTY, READ_REASONED, READ_UNREADABLE = "ok", "empty", "reasoned", "unreadable"


@dataclass(frozen=True)
class WordRead:
    state: str  # READ_*
    word: str | None = None  # 決まった語(state が ok のとき)
    reason: str = ""  # 中止の理由(元の文字)


def parse_kind(raw: str | None, cfg: Config) -> WordRead:
    """種別の欄を読む(§3.4、§6.3)。`中止` は `(理由:…)` が付き、理由に文字か数字があるときだけ読めたとする。"""
    state = classify_value(raw, cfg)
    if state != VALUE_PLAIN:
        return WordRead(READ_EMPTY if state == VALUE_EMPTY else READ_REASONED)
    value = structural(raw)
    word = cfg.aliases.kinds.get(value, value)
    if word in KINDS and word != KIND_CANCEL:
        return WordRead(READ_OK, word)
    parts = split_reason(raw)
    if parts and cfg.aliases.kinds.get(parts[0], parts[0]) == KIND_CANCEL and has_substance(parts[1]):
        return WordRead(READ_OK, KIND_CANCEL, parts[1])
    return WordRead(READ_UNREADABLE)


def parse_status(raw: str | None, cfg: Config) -> WordRead:
    """状態の欄を読む(§3.4、§6.3)。"""
    state = classify_value(raw, cfg)
    if state != VALUE_PLAIN:
        return WordRead(READ_EMPTY if state == VALUE_EMPTY else READ_REASONED)
    value = structural(raw)
    word = cfg.aliases.statuses.get(value, value)
    return WordRead(READ_OK, word) if word in STATUSES else WordRead(READ_UNREADABLE)


HANDOVER_NEXT, HANDOVER_NEXT_UNREADABLE = "next", "next_unreadable"
HANDOVER_UNDECIDED, HANDOVER_UNDECIDED_BARE, HANDOVER_NONE = "undecided_reasoned", "undecided_bare", "none"


@dataclass(frozen=True)
class Handover:
    """引き継ぎの欄の読み(§6.6)。kind は READ_EMPTY / READ_REASONED / HANDOVER_*。

    next の date が日報の日付より後かどうかは、rules(M06)が比べる。
    """

    kind: str
    date: date | None = None  # 次回予定
    reason: str = ""  # 次回未定の理由(元の文字)


def _search_undecided(text: str) -> re.Match | None:
    """`次回未定(理由:…)` の形を探す。結果は _UNDECIDED_RAW.search(text) と同じ。

    そのまま探すと、閉じかっこの無い `次回未定(理由:` がくり返された欄で、始まりの数だけ欄の終わりまで読み直し、
    字数の2乗の時間がかかる(日報1本で朝の点検が止まる)。当たりは必ず閉じかっこで終わるので、最後の閉じかっこ
    までに限って探す。その範囲では、形の頭が合った所から先に必ず閉じかっこがあるので、読み直しが起きない。
    """
    last = max(text.rfind(")"), text.rfind("）"))
    if last < 0:
        return None
    return _UNDECIDED_RAW.search(text, 0, last + 1)


def parse_handover(raw: str | None, cfg: Config) -> Handover:
    state = classify_value(raw, cfg)
    if state != VALUE_PLAIN:
        return Handover(READ_EMPTY if state == VALUE_EMPTY else READ_REASONED)
    value = structural(raw)
    read = date_after(WORD_NEXT, value, cfg)
    if read.present:
        return Handover(HANDOVER_NEXT, read.date) if read.date else Handover(HANDOVER_NEXT_UNREADABLE)
    if WORD_UNDECIDED in value:
        m = _search_undecided(raw) or _search_undecided(value)
        if m and has_substance(m.group("reason")):
            return Handover(HANDOVER_UNDECIDED, reason=m.group("reason").strip())
        return Handover(HANDOVER_UNDECIDED_BARE)
    return Handover(HANDOVER_NONE)


PROMISE_NONE, PROMISE_DONE, PROMISE_DATED = "none", "done", "dated"
PROMISE_UNDATED, PROMISE_UNREADABLE = "undated", "unreadable"


@dataclass(frozen=True)
class Promise:
    """約束の行1つの読み(§6.7、§6.8)。kind は READ_EMPTY / READ_REASONED / PROMISE_*。

    content は前処理をかけた内容(済との突き合わせは、この完全一致で行う)。
    """

    kind: str
    content: str = ""
    due: date | None = None


def parse_promise(raw: str | None, cfg: Config) -> Promise:
    state = classify_value(raw, cfg)
    if state != VALUE_PLAIN:
        return Promise(READ_EMPTY if state == VALUE_EMPTY else READ_REASONED)
    value = canon_word(structural(raw), cfg)
    if value == WORD_NONE:
        return Promise(PROMISE_NONE)
    if value.startswith(WORD_DONE + " "):
        return Promise(PROMISE_DONE, value[len(WORD_DONE) + 1:].strip())
    m = _DUE_TAIL.match(value)
    if m:
        due = parse_date(m.group("token"), cfg)
        content = m.group("content").strip()
        return Promise(PROMISE_DATED, content, due) if due else Promise(PROMISE_UNREADABLE, content)
    if WORD_DUE in value:
        return Promise(PROMISE_UNREADABLE, value)
    return Promise(PROMISE_UNDATED, value)


def is_code(pattern: re.Pattern, value: str) -> bool:
    """コードの形に、全体が合うか(担当・得意先・品番)。"""
    return pattern.fullmatch(value) is not None
