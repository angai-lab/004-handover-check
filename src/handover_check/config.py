"""設定(TOML)の読み込みと検査(§8.1、§10)。だめなら処理の前に止める(終了コード 1)。"""

from __future__ import annotations

import hashlib
import json
import ipaddress
import re
import tomllib
import unicodedata
from dataclasses import dataclass, field
from datetime import date, time
from pathlib import Path
from typing import Mapping
from urllib.parse import urlsplit

from .model import AUTHOR_RULES, FIELD_CUSTOMER, FIELD_NAMES, KINDS, RULES_H, RULES_M, STATUSES, InputError

MODES = ("stop", "dry_run", "send")
CHANNELS = ("direct", "thread")
SOURCE_KINDS = ("http", "file")
ITEM_MARK, TAIL_MARK = "---項目---", "---結び---"
TEMPLATE_KEYS = frozenset({"date", "block", "field", "description", "quote"})
HASHED_SECTIONS = ("format", "aliases", "rules", "circumstance")  # §10.2
ALL_RULES = RULES_M + RULES_H
# 設定の整数の上限。これより大きい数は、日数の計算や状態の読み書きで整数の幅を越えて落ちるので、処理の前に止める(§8.1)
MAX_INT = 1_000_000
MAX_DAYS = 36_500  # 日数・営業日のキー(100年)
_DAY_KEYS = frozenset({
    ("rules", "h01_grace_bizdays"), ("rules", "h02_open_days"), ("rules", "h03_window_days"),
    ("rules", "h04_grace_bizdays"), ("delivery", "max_report_age_bizdays"), ("delivery", "unanswered_bizdays"),
    ("retention", "days"),
})


class ConfigError(InputError):
    """設定の誤り。文は「何が・どこで・どう直すか」。"""


def _is_local_host(host: str | None) -> bool:
    """この機械だけを指す名前か(localhost と、127.0.0.0/8・::1)。暗号なしの http:// を許してよい相手。"""
    if not host:
        return False
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@dataclass(frozen=True)
class ReadLimits:
    """表(Excel/CSV)を読むときの上限。設定のキーにはしない(§10.1 に無い)。"""

    encodings: tuple[str, ...] = ("utf-8-sig", "cp932")
    max_rows: int = 50_000
    # 読む列は左からこの数まで。それより右は読まない(見出しに要る列は数個)。xlsx は、右の端に1文字あるだけで
    # 全部の行がその幅まで空のセルで埋まり、数KB のファイルでメモリを使い切る
    max_cols: int = 256
    # ためるセルの総数(行の右の端の空のセルは数えない)。超えたら、その表を読まずに止める
    max_cells: int = 2_000_000
    max_file_bytes: int = 20 * 1024 * 1024
    sheet: str = ""  # 空なら先頭のシート


@dataclass(frozen=True)
class Source:
    kind: str
    url: str
    file: Path | None
    channel: str
    timeout_seconds: float
    retries: int
    retry_after_max_seconds: int
    rate_limit_retries: int
    page_limit: int


@dataclass(frozen=True)
class Paths:
    customers: Path
    items: Path
    visit_plan: Path
    opening_state: Path | None
    supervisor_actions: Path | None
    holidays: Path | None
    state: Path
    output: Path
    template: Path
    measurement: Path


@dataclass(frozen=True)
class Format:
    author_code: re.Pattern
    customer_code: re.Pattern
    item_code: re.Pattern
    date_formats: tuple[str, ...]
    date_patterns: tuple[re.Pattern, ...]  # date_formats を正規表現にしたもの(名前つきの組 y, m, d)


@dataclass(frozen=True)
class Aliases:
    """読み替え表(§3.1 の 4)。キーは NFKC と空白の整理をかけた後の形で持つ。完全一致で引く。"""

    fields: Mapping[str, str]
    kinds: Mapping[str, str]
    statuses: Mapping[str, str]
    words: Mapping[str, str]


@dataclass(frozen=True)
class Rules:
    h01_grace_bizdays: int
    h02_open_days: int
    h03_window_days: int
    h03_count: int
    h04_grace_bizdays: int


@dataclass(frozen=True)
class Delivery:
    to_author: tuple[str, ...]
    enabled_since: Mapping[str, date]
    mode: str
    channel: str
    window_start: time
    window_end: time
    max_findings_per_report: int  # §8.4a。この件数以上なら日報ごと主任あて
    max_report_age_bizdays: int  # §8.4b
    max_messages_per_report: int  # 1つの日報に生涯で送る通数(§8.5)
    max_messages_per_run: int  # 1回の実行で出す通数(§8.5)
    unanswered_bizdays: int  # 送ってから「未対応」に載せるまで(§9.2)
    require_review: bool  # §8.3c


@dataclass(frozen=True)
class Gate:
    min_returned: int
    max_wrong_rate: float
    group_min_returned: int
    group_max_wrong_rate: float
    max_disputes: int


@dataclass(frozen=True)
class Messages:
    rules: Mapping[str, str]  # 規則ごとの短い説明
    forbidden_words: tuple[str, ...]


@dataclass(frozen=True)
class MessageTemplate:
    """ひな形を3つに分けたもの。item は指摘1件ごとにくり返す。"""

    head: str
    item: str
    tail: str


@dataclass(frozen=True)
class Config:
    path: Path
    base_dir: Path
    source: Source
    paths: Paths
    format: Format
    aliases: Aliases
    rules: Rules
    circumstance_words: tuple[str, ...]
    delivery: Delivery
    gate: Gate
    messages: Messages
    retention_days: int
    template: MessageTemplate
    config_hash: str  # 点検のハッシュ(§10.2)
    limits: ReadLimits = field(default_factory=ReadLimits)


# ---- 検査の表 ----------------------------------------------------------------
# (型, 必須か)。必須でないものの既定は _DEFAULTS。しきい値はすべて必須(欠落は誤り §8.1)。

_INT, _NUM, _STR, _BOOL, _LIST, _TABLE = "整数", "数", "文字列", "true か false", "文字列の並び", "表"
_SCHEMA: dict[str, dict[str, tuple[str, bool]]] = {
    "source": {
        "kind": (_STR, True), "url": (_STR, False), "file": (_STR, False), "channel": (_STR, True),
        "timeout_seconds": (_NUM, True), "retries": (_INT, True),
        "retry_after_max_seconds": (_INT, True), "rate_limit_retries": (_INT, True), "page_limit": (_INT, False),
    },
    "paths": {
        "customers": (_STR, True), "items": (_STR, True), "visit_plan": (_STR, True),
        "opening_state": (_STR, False), "supervisor_actions": (_STR, False), "holidays": (_STR, False),
        "state": (_STR, True), "output": (_STR, True), "template": (_STR, True), "measurement": (_STR, True),
    },
    "format": {
        "author_code": (_STR, True), "customer_code": (_STR, True), "item_code": (_STR, True),
        "date_formats": (_LIST, True),
    },
    "aliases": {"fields": (_TABLE, False), "kinds": (_TABLE, False), "statuses": (_TABLE, False), "words": (_TABLE, False)},
    "rules": {
        "h01_grace_bizdays": (_INT, True), "h02_open_days": (_INT, True), "h03_window_days": (_INT, True),
        "h03_count": (_INT, True), "h04_grace_bizdays": (_INT, True),
    },
    "circumstance": {"words": (_LIST, True)},
    "delivery": {
        "to_author": (_LIST, False), "enabled_since": (_TABLE, False), "mode": (_STR, False), "channel": (_STR, False),
        "window_start": (_STR, True), "window_end": (_STR, True),
        "max_findings_per_report": (_INT, True), "max_report_age_bizdays": (_INT, True),
        "max_messages_per_report": (_INT, True), "max_messages_per_run": (_INT, True),
        "unanswered_bizdays": (_INT, True), "require_review": (_BOOL, False),
    },
    "gate": {
        "min_returned": (_INT, True), "max_wrong_rate": (_NUM, True), "group_min_returned": (_INT, True),
        "group_max_wrong_rate": (_NUM, True), "max_disputes": (_INT, True),
    },
    "messages": {"rules": (_TABLE, True), "forbidden_words": (_LIST, True)},
    "retention": {"days": (_INT, True)},
}
# 既定は安全側: 本人あて無し・試し実行・本人にだけ見える経路・下読みが要る(§8)
_DEFAULTS = {
    ("delivery", "to_author"): [], ("delivery", "enabled_since"): {}, ("delivery", "mode"): "dry_run",
    ("delivery", "channel"): "direct", ("delivery", "require_review"): True, ("source", "page_limit"): 50,
    ("source", "url"): "", ("source", "file"): "",
}


def _type_ok(value, kind: str) -> bool:
    if kind == _INT:
        return isinstance(value, int) and not isinstance(value, bool)
    if kind == _NUM:
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if kind == _STR:
        return isinstance(value, str)
    if kind == _BOOL:
        return isinstance(value, bool)
    if kind == _LIST:
        return isinstance(value, list) and all(isinstance(v, str) for v in value)
    return isinstance(value, dict)


def _nfkc(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).split())


def _check_shape(data: dict, name: str) -> None:
    for section in data:
        if section not in _SCHEMA:
            raise ConfigError(
                f"設定 {name} に知らない節 [{section}] があります。"
                f"使える節は {', '.join(_SCHEMA)} です。つづりを確かめるか、その節を消してください。"
            )
    for section, keys in _SCHEMA.items():
        if section not in data:
            raise ConfigError(f"設定 {name} に節 [{section}] がありません。sample-data/config.toml から写して足してください。")
        table = data[section]
        if not isinstance(table, dict):
            raise ConfigError(f"設定 {name} の [{section}] は表で書いてください(例: [{section}] の下に キー = 値)。")
        for key in table:
            if key not in keys:
                raise ConfigError(
                    f"設定 {name} の [{section}] に知らないキー {key} があります。"
                    f"使えるキーは {', '.join(keys)} です。つづりを確かめるか、その行を消してください。"
                )
        for key, (kind, required) in keys.items():
            if key not in table:
                if required:
                    raise ConfigError(
                        f"設定 {name} の [{section}] に {key} がありません。"
                        f"{kind}で書いてください(見本は sample-data/config.toml)。"
                    )
                continue
            if not _type_ok(table[key], kind):
                raise ConfigError(f"設定 {name} の [{section}] {key} の型が違います。{kind}で書いてください。")
            if kind == _INT:
                limit = MAX_DAYS if (section, key) in _DAY_KEYS else MAX_INT
                if table[key] > limit:
                    raise ConfigError(
                        f"設定 {name} の [{section}] {key} が大きすぎます。{limit} 以下で書いてください(桁の打ちまちがいが無いかを確かめてください)。"
                    )


def _walk_keys(value, trail: str):
    if isinstance(value, dict):
        for k, v in value.items():
            here = f"{trail}.{k}" if trail else k
            yield k, here
            yield from _walk_keys(v, here)


def _pattern(table: dict, key: str, name: str) -> re.Pattern:
    try:
        return re.compile(table[key])
    except re.error as e:
        raise ConfigError(f"設定 {name} の [format] {key} が正規表現として読めません({e})。例: \"T-[0-9]{{2}}\"") from None


_DATE_TOKEN = re.compile(r"YYYY|MM|M|DD|D")
_DATE_PARTS = {"YYYY": r"(?P<y>\d{4})", "MM": r"(?P<m>\d{2})", "M": r"(?P<m>\d{1,2})", "DD": r"(?P<d>\d{2})", "D": r"(?P<d>\d{1,2})"}


def date_format_pattern(fmt: str) -> re.Pattern:
    """`YYYY/M/D` の形を正規表現にする。年・月・日が1回ずつ無ければ ValueError。"""
    out, pos, seen = [], 0, []
    for m in _DATE_TOKEN.finditer(fmt):
        out.append(re.escape(fmt[pos:m.start()]))
        out.append(_DATE_PARTS[m.group()])
        seen.append(m.group()[0])
        pos = m.end()
    out.append(re.escape(fmt[pos:]))
    if sorted(seen) != ["D", "M", "Y"]:
        raise ValueError(fmt)
    return re.compile("".join(out))


def _alias_table(aliases: dict, key: str, allowed: tuple[str, ...] | None, name: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for src, dst in aliases.get(key, {}).items():
        if not isinstance(dst, str):
            raise ConfigError(f"設定 {name} の [aliases.{key}] \"{src}\" の値は文字列で書いてください。")
        if allowed is not None and dst not in allowed:
            raise ConfigError(
                f"設定 {name} の [aliases.{key}] \"{src}\" の読み替え先 \"{dst}\" は決まった語ではありません。"
                f"右側は {'・'.join(allowed)} のどれかにしてください。"
            )
        out[_nfkc(src)] = dst
    return out


def _clock(table: dict, key: str, name: str) -> time:
    try:
        return time.fromisoformat(table[key])
    except ValueError:
        raise ConfigError(f"設定 {name} の [delivery] {key} が時刻として読めません。\"09:00\" の形で書いてください。") from None


def _non_negative(table: dict, section: str, keys: tuple[str, ...], name: str, minimum: int = 0) -> None:
    for key in keys:
        if table[key] < minimum:
            raise ConfigError(f"設定 {name} の [{section}] {key} は {minimum} 以上で書いてください(いまは {table[key]})。")


def _rate(table: dict, key: str, name: str) -> None:
    if not 0 <= table[key] <= 1:
        raise ConfigError(f"設定 {name} の [gate] {key} は 0 から 1 の割合で書いてください(例: 0.05)。")


def parse_template(text: str, where: str) -> MessageTemplate:
    """ひな形を「頭/項目/結び」に分ける。印の行が無い・知らない差し込みがあれば止める。"""
    lines = text.splitlines()
    marks = [i for i, line in enumerate(lines) if line.strip() in (ITEM_MARK, TAIL_MARK)]
    if len(marks) != 2 or lines[marks[0]].strip() != ITEM_MARK or lines[marks[1]].strip() != TAIL_MARK:
        raise ConfigError(
            f"ひな形 {where} に、区切りの行「{ITEM_MARK}」と「{TAIL_MARK}」が、この順で1つずつ要ります。"
            "templates/author_message.txt の形に合わせてください。"
        )
    parts = ("\n".join(lines[:marks[0]]), "\n".join(lines[marks[0] + 1:marks[1]]), "\n".join(lines[marks[1] + 1:]))
    for part in parts:
        for key in re.findall(r"\{([^{}]*)\}", part):
            if key not in TEMPLATE_KEYS:
                raise ConfigError(
                    f"ひな形 {where} に知らない差し込み {{{key}}} があります。"
                    f"使えるのは {', '.join('{' + k + '}' for k in sorted(TEMPLATE_KEYS))} だけです。"
                )
        if re.search(r"[{}]", re.sub(r"\{[^{}]*\}", "", part)):
            raise ConfigError(f"ひな形 {where} の波かっこが閉じていません。差し込みは {{date}} の形で書いてください。")
    return MessageTemplate(*parts)


def compute_config_hash(data: Mapping) -> str:
    """点検のハッシュ(§10.2)。[format] [aliases] [rules] [circumstance] だけを、キーの順に並べた JSON にして SHA-256。"""
    picked = {name: data.get(name, {}) for name in HASHED_SECTIONS}
    text = json.dumps(picked, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def load_config(path: Path) -> Config:
    """設定とひな形を読み、検査して返す。入力のファイルは読むだけ。相対のパスは設定ファイルの場所から。"""
    path = Path(path)
    name = path.name
    try:
        raw = path.read_bytes()
    except OSError:
        raise ConfigError(f"設定ファイル {path} を開けません。--config の場所を確かめてください。") from None
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
        raise ConfigError(f"設定 {name} を TOML として読めません({e})。その行の引用符やかっこを確かめてください。") from None
    _check_shape(data, name)
    base = path.resolve().parent

    fmt = data["format"]
    author_code = _pattern(fmt, "author_code", name)
    customer_code = _pattern(fmt, "customer_code", name)
    item_code = _pattern(fmt, "item_code", name)
    date_patterns = []
    for f in fmt["date_formats"]:
        try:
            date_patterns.append(date_format_pattern(f))
        except ValueError:
            raise ConfigError(
                f"設定 {name} の [format] date_formats \"{f}\" を読めません。"
                "YYYY と M(か MM)と D(か DD)を1回ずつ使って書いてください(例: \"YYYY/M/D\")。"
            ) from None

    # 担当ごとに届け先やしきい値を変える設定を作らせない(§8.1)。個人を測る入口になるため
    for key, trail in _walk_keys(data, ""):
        if author_code.fullmatch(_nfkc(key)):
            raise ConfigError(
                f"設定 {name} の {trail} は、担当コードをキーにしています。"
                "担当ごとに変える設定は使えません。その行を消し、規則ごとの設定にしてください。"
            )

    al = data["aliases"]
    aliases = Aliases(
        fields=_alias_table(al, "fields", FIELD_NAMES + (FIELD_CUSTOMER,), name),
        kinds=_alias_table(al, "kinds", KINDS, name),
        statuses=_alias_table(al, "statuses", STATUSES, name),
        words=_alias_table(al, "words", None, name),
    )

    r = data["rules"]
    _non_negative(r, "rules", ("h01_grace_bizdays", "h04_grace_bizdays"), name)
    _non_negative(r, "rules", ("h02_open_days", "h03_window_days", "h03_count"), name, 1)
    rules = Rules(**{k: r[k] for k in _SCHEMA["rules"]})

    retention_days = data["retention"]["days"]
    for key in ("h02_open_days", "h03_window_days"):
        if retention_days < r[key]:
            raise ConfigError(
                f"設定 {name} の [retention] days({retention_days})が [rules] {key}({r[key]})より短いです。"
                f"その規則に要る日報が先に消えてしまいます。days を {r[key]} 以上にしてください。"
            )

    words = tuple(w for w in (_nfkc(w) for w in data["circumstance"]["words"]) if w)

    d = {**{k: v for (s, k), v in _DEFAULTS.items() if s == "delivery"}, **data["delivery"]}
    for rule in d["to_author"]:
        if rule not in ALL_RULES and not re.fullmatch(r"A[0-3]", rule):
            raise ConfigError(f"設定 {name} の [delivery] to_author に知らない規則 {rule} があります。M02〜M07 から選んでください。")
        if rule not in AUTHOR_RULES:
            raise ConfigError(
                f"設定 {name} の [delivery] to_author に {rule} があります。"
                "本人あてにできるのは M02〜M07 だけです(M01・H・A は主任だけが見ます)。その規則を外してください。"
            )
    if len(set(d["to_author"])) != len(d["to_author"]):
        raise ConfigError(f"設定 {name} の [delivery] to_author に同じ規則が2回あります。1回にしてください。")
    enabled_since: dict[str, date] = {}
    for rule, value in d["enabled_since"].items():
        if rule not in AUTHOR_RULES:
            raise ConfigError(f"設定 {name} の [delivery.enabled_since] に知らない規則 {rule} があります。M02〜M07 だけを書いてください。")
        if isinstance(value, str):
            try:
                value = date.fromisoformat(value)
            except ValueError:
                value = None
        if not isinstance(value, date) or hasattr(value, "hour"):
            raise ConfigError(f"設定 {name} の [delivery.enabled_since] {rule} は日付で書いてください(例: {rule} = 2027-04-01)。")
        enabled_since[rule] = value
    for rule in d["to_author"]:
        if rule not in enabled_since:
            raise ConfigError(
                f"設定 {name} の [delivery.enabled_since] に {rule} の日付がありません。"
                f"本人あてを始めた日を {rule} = 2027-04-01 の形で足してください。"
            )
    if d["mode"] not in MODES:
        raise ConfigError(f"設定 {name} の [delivery] mode は {' / '.join(MODES)} のどれかにしてください(いまは \"{d['mode']}\")。")
    if d["channel"] not in CHANNELS:
        raise ConfigError(f"設定 {name} の [delivery] channel は {' / '.join(CHANNELS)} のどちらかにしてください(いまは \"{d['channel']}\")。")
    window_start, window_end = _clock(d, "window_start", name), _clock(d, "window_end", name)
    if window_start >= window_end:
        raise ConfigError(f"設定 {name} の [delivery] window_start は window_end より前の時刻にしてください。")
    _non_negative(d, "delivery", ("max_report_age_bizdays", "unanswered_bizdays"), name)
    _non_negative(d, "delivery", ("max_findings_per_report", "max_messages_per_report", "max_messages_per_run"), name, 1)
    delivery = Delivery(
        to_author=tuple(d["to_author"]), enabled_since=enabled_since, mode=d["mode"], channel=d["channel"],
        window_start=window_start, window_end=window_end,
        max_findings_per_report=d["max_findings_per_report"], max_report_age_bizdays=d["max_report_age_bizdays"],
        max_messages_per_report=d["max_messages_per_report"], max_messages_per_run=d["max_messages_per_run"],
        unanswered_bizdays=d["unanswered_bizdays"], require_review=d["require_review"],
    )

    g = data["gate"]
    _non_negative(g, "gate", ("min_returned", "group_min_returned", "max_disputes"), name, 1)
    _rate(g, "max_wrong_rate", name)
    _rate(g, "group_max_wrong_rate", name)
    gate = Gate(**{k: g[k] for k in _SCHEMA["gate"]})

    s = {**{k: v for (sec, k), v in _DEFAULTS.items() if sec == "source"}, **data["source"]}
    if s["kind"] not in SOURCE_KINDS:
        raise ConfigError(f"設定 {name} の [source] kind は {' / '.join(SOURCE_KINDS)} のどちらかにしてください(いまは \"{s['kind']}\")。")
    if s["kind"] == "http" and not re.match(r"https?://", s["url"]):
        raise ConfigError(f"設定 {name} の [source] url を http:// から書いてください(例: \"http://127.0.0.1:8765\")。")
    if delivery.mode == "send" and not re.match(r"https?://", s["url"]):
        # url は送り先にも使う(§10.1.1)。取得がファイルでも、送る動作なら処理の前に形を確かめる。
        # 送る途中で気づくと、つながる前の失敗なのに通を失う
        raise ConfigError(
            f"設定 {name} の [delivery] mode が send のときは、[source] url に送り先を http:// か https:// から"
            "書いてください(例: \"http://127.0.0.1:8765\")。取得がファイルのときも要ります。"
        )
    if s["url"]:
        # url は送信にも使うので、取得がファイルのときも確かめる。誤りの文に url そのものは出さない(秘密が書かれうる)
        try:
            parts = urlsplit(s["url"])
            parts.port  # 読めないポートは、ここで ValueError になる
        except ValueError:
            raise ConfigError(
                f"設定 {name} の [source] url を URL として読めません。\"http://127.0.0.1:8765\" の形で書いてください。"
            ) from None
        if parts.username is not None or parts.password is not None:
            raise ConfigError(
                f"設定 {name} の [source] url に、利用者名かパスワードが書かれています。url からは外し、"
                "トークンは環境変数 HANDOVER_TOKEN に入れてください(設定ファイルには秘密を書きません)。"
            )
        if parts.scheme == "http" and not _is_local_host(parts.hostname):
            # http:// は暗号なし。手元の模擬サーバのほかに向けると、トークンと日報が、途中の網からそのまま読める
            raise ConfigError(
                f"設定 {name} の [source] url が、手元(127.0.0.1・localhost)でない相手を http:// で指しています。"
                "http:// は暗号なしで、トークンと日報がそのまま流れます。手元の模擬サーバのほかは https:// で書いてください。"
            )
    if s["kind"] == "file" and not s["file"]:
        raise ConfigError(f"設定 {name} の [source] kind が file のときは、file に投稿の JSON の場所を書いてください。")
    if s["timeout_seconds"] <= 0:
        raise ConfigError(f"設定 {name} の [source] timeout_seconds は 0 より大きい数にしてください。")
    _non_negative(s, "source", ("retries", "retry_after_max_seconds", "rate_limit_retries"), name)
    if not 1 <= s["page_limit"] <= 200:
        raise ConfigError(f"設定 {name} の [source] page_limit は 1 から 200 にしてください(取得先の上限が 200 です)。")
    source = Source(
        kind=s["kind"], url=s["url"].rstrip("/"), file=(base / s["file"]) if s["file"] else None, channel=s["channel"],
        timeout_seconds=float(s["timeout_seconds"]), retries=s["retries"],
        retry_after_max_seconds=s["retry_after_max_seconds"], rate_limit_retries=s["rate_limit_retries"],
        page_limit=s["page_limit"],
    )

    p = data["paths"]
    paths = Paths(**{k: (base / p[k]) if p.get(k) else None for k in _SCHEMA["paths"]})

    m = data["messages"]
    forbidden = tuple(w for w in m["forbidden_words"] if w)
    for rule, text in m["rules"].items():
        if rule not in AUTHOR_RULES:
            raise ConfigError(f"設定 {name} の [messages.rules] に知らない規則 {rule} があります。M02〜M07 だけを書いてください。")
        if not isinstance(text, str) or not text.strip():
            raise ConfigError(f"設定 {name} の [messages.rules] {rule} は、空でない文字列で書いてください。")
    for rule in delivery.to_author:
        if rule not in m["rules"]:
            raise ConfigError(f"設定 {name} の [messages.rules] に {rule} の短い説明がありません。本人あての文面に要ります。足してください。")
    try:
        template_text = paths.template.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        raise ConfigError(
            f"ひな形 {paths.template} を UTF-8 で読めません。設定 {name} の [paths] template の場所を確かめてください。"
        ) from None
    # 本人あての文面に、評価・期限・催促の語を入れさせない(§8.5)。日報を書くのが嫌にならないように
    for where, text in [(f"ひな形 {paths.template.name}", template_text)] + [
        (f"設定 {name} の [messages.rules] {rule}", text) for rule, text in m["rules"].items()
    ]:
        for word in forbidden:
            if word in text:
                raise ConfigError(
                    f"{where} に、使わないと決めた語「{word}」があります。"
                    "評価・期限・催促に読める言い方を避けて、書き直してください([messages] forbidden_words)。"
                )
    template = parse_template(template_text, paths.template.name)

    return Config(
        path=path, base_dir=base, source=source, paths=paths,
        format=Format(author_code, customer_code, item_code, tuple(fmt["date_formats"]), tuple(date_patterns)),
        aliases=aliases, rules=rules, circumstance_words=words, delivery=delivery, gate=gate,
        messages=Messages(rules=dict(m["rules"]), forbidden_words=forbidden),
        retention_days=retention_days, template=template, config_hash=compute_config_hash(data),
    )
