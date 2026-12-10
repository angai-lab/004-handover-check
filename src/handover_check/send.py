"""本人あての文面と送信(§8.5、§8.6)。催促しない。同じ指摘は二度と送らない。"""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import date, datetime
from pathlib import Path
from typing import Sequence
from urllib.parse import quote, urlsplit

from .config import Config
from .fetch import (
    TOKEN_ENV, ConnectFailed, FetchConfigError, HttpClient, TransportError, UrllibClient, clean_token,
)
from .ledgers import Ledgers
from .model import (
    EXIT_HELD,
    EXIT_LIMIT,
    EXIT_LOCKED,
    EXIT_OK,
    EXIT_PARTIAL,
    ST_PENDING,
    Finding,
    InputError,
    Message,
    Report,
    SendResult,
)
from .state import State
from .writers import write_text_atomic

NO_LINE = "(行がありません)"
MODE_STOP, MODE_DRY_RUN, MODE_SEND = "stop", "dry_run", "send"
CHANNEL_THREAD = "thread"

_SLOT = re.compile(r"\{(date|block|field|description|quote)\}")
_PLAIN_NAME = re.compile(r"[a-z0-9._-]+")
_HASH_TAIL = re.compile(r"-[0-9a-f]{8}\Z")
# そのまま名前にする ID の長さの上限。名前には `-<通し番号>.txt` と、書きかけの印(.tmp-…)が付く。合わせて 255 バイトに収める
_MAX_PLAIN_NAME = 80
# Windows で、ファイルとして開けない名前(拡張子を付けても同じ)
_DEVICE_NAMES = frozenset({"con", "prn", "aux", "nul"} | {f"{d}{i}" for d in ("com", "lpt") for i in range(1, 10)})


def _fill(part: str, values: dict[str, str]) -> str:
    """決まった差し込みだけを、1回の走査で置き換える。

    差し込んだ値(日報の行の引用)の中に波かっこや {field} があっても、もう一度は置き換えない。
    """
    return _SLOT.sub(lambda m: values.get(m.group(1), m.group(0)), part)


def plan_messages(pending: Sequence[Finding], reports: Sequence[Report], cfg: Config) -> list[Message]:
    """pending の指摘を、日報1本につき1通にまとめる(状態を見ない。通数の上限は send が見る)。

    - 文面は cfg.template(head / item / tail)。差し込みは {date} {block} {field} {description} {quote}。
      description は cfg.messages.rules[規則]、quote は Finding.lines を「/」でつないだもの(無ければ NO_LINE)。
      str.format は使わない(本文に波かっこがあっても崩れないよう、決まった差し込みだけを置き換える)。
    - AI の結果は文面に一切使わない(§7.4)。引数に下読みの結果を受け取らないことで守る。
    - 並びは post_id の昇順、1通の中は (block, rule, field)。宛先は Report.author。
    - 日報が見つからない指摘は、宛先が分からないので文面に入れない。本人あての候補でない指摘も入れない。
    """
    by_post = {r.post_id: r for r in reports}
    groups: dict[str, dict] = {}
    for f in pending:
        if not f.author_candidate or f.post_id not in by_post:
            continue
        # 同じ指摘が2回渡されても、文面には1回だけ
        groups.setdefault(f.post_id, {})[f.ident] = f
    messages: list[Message] = []
    for post_id in sorted(groups):
        report = by_post[post_id]
        items = sorted(groups[post_id].values(), key=lambda f: (f.block, f.rule, f.field, f.outcome))
        day = report.date.isoformat()
        parts = [_fill(cfg.template.head, {"date": day})]
        for f in items:
            description = cfg.messages.rules.get(f.rule)
            if not description:
                raise InputError(
                    f"設定の [messages.rules] に、規則 {f.rule} の説明がありません。"
                    f"本人あての文面に入れる短い説明を、{f.rule} = \"…\" の形で足してください。"
                )
            lines = [line.strip() for line in f.lines if line.strip()]
            parts.append(_fill(cfg.template.item, {
                "date": day,
                "block": str(f.block),
                "field": f.field,
                "description": description,
                "quote": " / ".join(lines) if lines else NO_LINE,
            }))
        parts.append(_fill(cfg.template.tail, {"date": day}))
        text = "\n".join(p for p in parts if p) + "\n"
        messages.append(Message(post_id, report.author, report.date, text, tuple(f.ident for f in items)))
    return messages


def _file_stem(post_id: str) -> str:
    """投稿ID をファイルの名前にする(§11、§11.1)。投稿ID は外から来る文字なので、フォルダの外に書けないようにする。

    そのまま名前にするのは、半角の小文字・数字・`.` `_` `-` だけで、長すぎない ID だけ(§11 の `<投稿ID>.txt`)。
    ほかは、使える字だけを残して切り詰め、元の文字のハッシュを添える。
    - 大文字がある ID をそのまま使うと、大文字と小文字を区別しない置き場(macOS・Windows の既定)で、
      大文字小文字だけが違う別の投稿の文面と控えを上書きする。
    - 長い ID をそのまま使うと、ファイルの名前の長さの上限に当たって send が止まり、ほかの日報の文面も出ない。
    """
    plain = (
        _PLAIN_NAME.fullmatch(post_id) is not None
        and not post_id.startswith(".")
        and len(post_id) <= _MAX_PLAIN_NAME
        # ハッシュを添えた名前と同じ形の ID は、そのまま使わない(別の投稿の、ハッシュつきの名前とぶつからないように)
        and _HASH_TAIL.search(post_id) is None
        and post_id.split(".", 1)[0] not in _DEVICE_NAMES
    )
    if plain:
        return post_id
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "_", post_id)[:40] or "post"
    # 置き換え・切り詰めで別の投稿と同じ名前にならないよう、元の文字のハッシュを添える
    return f"{cleaned}-{hashlib.sha256(post_id.encode('utf-8')).hexdigest()[:8]}"


# _post_message の結果のうち、状態コードでないもの
NOT_CONNECTED, NO_ANSWER = "not_connected", "no_answer"


def _post_message(m: Message, cfg: Config, client: HttpClient, token: str) -> int | str:
    """1通を送る。応答の状態コードを返す。やり直さない(二重に届けないため)。

    つながる前の失敗は NOT_CONNECTED(届いていない)、つながった後に応答が来なかったら NO_ANSWER(届いたか分からない)。
    """
    base = cfg.source.url.rstrip("/")
    if cfg.delivery.channel == CHANNEL_THREAD:
        url = f"{base}/channels/{quote(cfg.source.channel, safe='')}/posts"
        payload = {"reply_to": m.post_id, "text": m.text}
    else:
        url = f"{base}/direct/{quote(m.author, safe='')}"
        payload = {"text": m.text}
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=utf-8"}
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    try:
        return client.request("POST", url, headers, body, cfg.source.timeout_seconds).status
    except ConnectFailed:
        return NOT_CONNECTED
    except TransportError:
        return NO_ANSWER


def _delivery_unknown(status: int | str) -> bool:
    """届いたか分からない失敗か。応答が来なかった場合と、5xx(受け取った後で落ちたかもしれない)。"""
    return status == NO_ANSWER or (isinstance(status, int) and 500 <= status <= 599)


def send(
    messages: Sequence[Message],
    cfg: Config,
    state: State,
    ledgers: Ledgers,
    as_of: date,
    now: datetime,
    out_dir: Path,
    client: HttpClient | None = None,
    token: str | None = None,
) -> SendResult:
    """コマンド send の中身(§8.5)。

    - mode が stop → 何もしない。鍵がかかっていれば mode に関係なく試し実行で、終了コード 5(§9.3)。
    - dry_run → out_dir/dryrun/<投稿ID>.txt に文面を書くだけ(writers.write_text_atomic)。
    - send → 条件(now が時間帯の中、now の日が営業日、宛先が ledgers.planned_authors(now の日) にいる)を
      満たす通だけ送る。外れたものは保留で、1件でもあれば終了コード 3。
      1回の通数が cfg.delivery.max_messages_per_run を超えるなら、1通も出さずに終了コード 4。
      日報ごとの通数が max_messages_per_report に達していれば、その指摘を state.to_supervisor で主任あてに。
      channel が direct なら POST /direct/{author}、thread なら POST /channels/{channel}/posts(reply_to=投稿ID)。
      1通ごとに state.record_sent し、out_dir/outbox/<投稿ID>-<通し番号>.txt にも書く。
      途中で失敗したら、そこで止めて終了コード 2(送れた分は記録済み)。
      届いていないと言える失敗(接続の拒否、4xx など)の通は pending のまま残し、次の実行で送る。
      届いたか分からない失敗(応答が切れた、5xx)の通は、主任あてに固定して二度と送らない(§8.5「二度と送らない」)。
    - now は引数だけから決める(呼ぶ側が --now か現在の時刻を渡す)。
    - 状態で pending でない指摘・宛先が状態と違う指摘を含む通は、出さない(二重に送らない §8.5)。
    """
    out_dir = Path(out_dir)
    locked = state.is_locked()
    mode = cfg.delivery.mode
    if locked or mode == MODE_DRY_RUN:
        written = 0
        for m in messages:
            write_text_atomic(out_dir / "dryrun" / f"{_file_stem(m.post_id)}.txt", m.text)
            written += 1
        return SendResult(MODE_DRY_RUN, written=written, exit_code=EXIT_LOCKED if locked else EXIT_OK)
    if mode != MODE_SEND:
        return SendResult(MODE_STOP)

    if not cfg.source.url:
        raise InputError("設定の [source] url が空です。送り先の URL を書いてください(例: url = \"http://127.0.0.1:8765\")。")
    # ここから下の2つは、1通も出す前に確かめる。送る途中で手元の誤りに当たると、その通を
    # 「届いたか分からない」と取り違えて主任あてに固定し、戻せなくなる(§8.5.1 は、つながる前の失敗を「届いていない」と定める)
    try:
        scheme = urlsplit(cfg.source.url).scheme
    except ValueError:
        scheme = ""
    if scheme not in ("http", "https"):
        raise InputError(
            "設定の [source] url が http:// か https:// で始まっていません。送り先の URL を書き直してください"
            "(例: url = \"http://127.0.0.1:8765\")。1通も送っていません。"
        )
    token = clean_token(token or os.environ.get(TOKEN_ENV))

    # 二重に送らない: いま pending で、宛先が状態と同じ指摘だけの通に絞る
    pending = {r.ident for r in state.records(ST_PENDING)}
    fresh = [
        m for m in messages
        if m.idents and all(i in pending and state.recipient(i) == m.author for i in m.idents)
    ]

    # 生涯の上限(§8.5)。達した日報の残りは主任あて
    moved = 0
    todo: list[Message] = []
    for m in fresh:
        if state.sent_count(m.post_id) >= cfg.delivery.max_messages_per_report:
            state.to_supervisor(m.idents, as_of)
            moved += len(m.idents)
        else:
            todo.append(m)

    # 出す条件(§8.5)。終わりの時刻ちょうどは外にする(迷ったら送らない側)
    today = now.date()
    in_window = cfg.delivery.window_start <= now.time() < cfg.delivery.window_end
    day_ok = in_window and ledgers.calendar.is_bizday(today)
    planned = ledgers.planned_authors(today)
    ready = [m for m in todo if day_ok and m.author in planned]
    held = len(todo) - len(ready)

    if len(ready) > cfg.delivery.max_messages_per_run:
        # 想定より多いのは、設定か点検の誤りのしるし。1通も出さない
        return SendResult(MODE_SEND, held=held, to_supervisor=moved, exit_code=EXIT_LIMIT)

    client = client or UrllibClient()
    sent = 0
    failed = False
    for m in ready:
        status = _post_message(m, cfg, client, token)
        if _delivery_unknown(status):
            # 相手が受け取った後で応答だけが切れたかもしれない。pending に残すと、次の実行で同じ文面がもう一度届く
            state.record_uncertain(m, as_of)
            failed = True
            break
        if not isinstance(status, int) or not 200 <= status < 300:
            if status in (401, 404) and sent == 0:
                # 1通も出していないので「処理の前に止めた」と言える(§2.2 と同じ扱い)
                raise FetchConfigError(
                    f"送り先が {status} を返しました。401 ならトークン(環境変数 {TOKEN_ENV})、"
                    "404 なら設定の [source] url と channel を確かめてください。"
                )
            failed = True
            break
        # 先に状態へ記録する。記録の前に落ちると、次の実行で同じ文面をもう一度送ってしまう
        number = state.record_sent(m, today)
        write_text_atomic(out_dir / "outbox" / f"{_file_stem(m.post_id)}-{number}.txt", m.text)
        sent += 1
    exit_code = EXIT_PARTIAL if failed else EXIT_HELD if held else EXIT_OK
    return SendResult(MODE_SEND, sent=sent, held=held, to_supervisor=moved, failed=failed, exit_code=exit_code)
