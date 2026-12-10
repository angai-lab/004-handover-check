"""模擬サーバ(§2.1)。特定のサービスの形ではない、手元で動く見本。http.server(標準)で作る。"""

from __future__ import annotations

import base64
import hmac
import json
import sys
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Mapping, Sequence
from urllib.parse import parse_qs, unquote, urlsplit

from .fetch import TOKEN_ENV, HttpResponse
from .model import InputError, Post

LIMIT_DEFAULT = 50
LIMIT_MAX = 200
# 受け取る本文の大きさの上限。手元の見本でも、終わらない本文でメモリを使い切らないため
MAX_REQUEST_BYTES = 1024 * 1024
# 127.0.0.1 のほかで待ち受けると、同じ網のほかの機械から日報が読める
LOCAL_HOSTS = ("127.0.0.1", "localhost")


def _json(status: int, obj: object, extra: Mapping[str, str] | None = None) -> HttpResponse:
    headers = {"content-type": "application/json; charset=utf-8", **(extra or {})}
    return HttpResponse(status=status, headers=headers, body=json.dumps(obj, ensure_ascii=False).encode("utf-8"))


def _error(status: int, message: str, extra: Mapping[str, str] | None = None) -> HttpResponse:
    return _json(status, {"error": message}, extra)


def _bounded_int(raw: str, ceiling: int) -> int | None:
    """外から来た数字を読む。ASCII の数字だけでなければ None。ceiling より大きい値は、どれも ceiling + 1 で返す。

    int() にそのまま渡さない理由が2つある。isdigit だけだと「²」のような字も通って int() が落ちる。
    ASCII の数字だけでも、桁が多いと int() が断る(既定で 4300 桁を超えると ValueError。ヘッダ1行や URL に収まる長さ)。
    どちらも応答が切れてスタックが出るので、先頭の 0 を除いた桁数を先に見て、長いものは int() に渡さない。
    先頭の 0 は値を変えないので、0 が何個あっても同じ値として読む(桁数だけで断ると「00012」と扱いが割れる)。
    """
    if not (raw.isascii() and raw.isdigit()):
        return None
    digits = raw.lstrip("0")
    if len(digits) > len(str(ceiling)):
        return ceiling + 1
    return min(int(digits or "0"), ceiling + 1)


def encode_cursor(order: tuple[str, str]) -> str:
    """印を作る。使う側が中を読んで頼らないよう、そのままでは読めない形にする(§2.1「中身を解釈しない」)。"""
    return base64.urlsafe_b64encode(json.dumps(list(order)).encode("utf-8")).decode("ascii").rstrip("=")


def decode_cursor(cursor: str) -> tuple[str, str] | None:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        value = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if isinstance(value, list) and len(value) == 2 and all(isinstance(v, str) for v in value):
        return (value[0], value[1])
    return None


def _post_dict(post: Post) -> dict:
    return {
        "id": post.id, "author": post.author, "posted_at": post.posted_at, "text": post.text,
        "attachments": post.attachments, "reply_to": post.reply_to,
    }


@dataclass
class MockChat:
    """サーバの中身。待ち受け無しで確かめられるよう、応答の組み立てはここに置く。

    handle は HttpClient.request と同じ引数を受けるので、試験では MockChat をそのまま差し替えに使える
    (request = handle)。
    rate_limit_every … n 回に1回 429 を返す(0 なら返さない)。Retry-After は retry_after 秒
    direct / thread   … POST を受けた記録(宛先や返信先と本文)。試験が中を見る
    error_every       … n 回に1回 503 を返す(0 なら返さない)。やり直しの試験用
    delay_seconds     … 応答の前に待つ秒数(0 なら待たない)。タイムアウトの試験用。待ちは sleep で差し替えられる

    429・503 の回数は、認証を通った呼び出しだけを数える。
    next は、投稿を1件でも返したら必ず付ける(そのページの最後の投稿を指す印)。null は、返す投稿が無いときだけ。
    こうすると、最後まで取った後の印が「いちばん新しい投稿の後」を指し、次の回は新しい分だけが返る。
    スレッドへの POST は thread に記録するだけで、posts には足さない(ツールの送った文面を、次の取得で
    日報への返信として読み直さないため)。
    """

    token: str
    channel: str
    posts: list[Post] = field(default_factory=list)
    rate_limit_every: int = 0
    retry_after: int = 1
    direct: list[tuple[str, str]] = field(default_factory=list)  # (author, text)
    thread: list[tuple[str, str]] = field(default_factory=list)  # (reply_to, text)
    error_every: int = 0
    delay_seconds: float = 0.0
    sleep: Callable[[float], None] = field(default_factory=lambda: time.sleep, repr=False, compare=False)
    calls: int = field(default=0, compare=False)  # 認証を通った呼び出しの数
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    def handle(
        self, method: str, url: str, headers: Mapping[str, str], body: bytes | None, timeout: float = 0
    ) -> HttpResponse:
        """§2.1 の4つの受け口。url は絶対でもパスだけでもよい。"""
        if self.delay_seconds > 0:
            self.sleep(self.delay_seconds)
        if not self._authorized(headers):
            return _error(401, "認証が要ります(Authorization: Bearer <token>)。", {"www-authenticate": "Bearer"})
        # ThreadingHTTPServer は呼び出しごとに別のスレッドで来る。数と記録が崩れないよう、1つずつ通す
        with self._lock:
            self.calls += 1
            if self.rate_limit_every > 0 and self.calls % self.rate_limit_every == 0:
                return _error(429, "回数制限です。少し待ってください。", {"retry-after": str(self.retry_after)})
            if self.error_every > 0 and self.calls % self.error_every == 0:
                return _error(503, "いまは応答できません。")
            return self._route(method.upper(), url, body)

    request = handle

    def _authorized(self, headers: Mapping[str, str]) -> bool:
        value = next((v for k, v in headers.items() if k.lower() == "authorization"), "")
        scheme, _, given = value.partition(" ")
        if scheme.lower() != "bearer" or not self.token:
            return False
        # 比べる時間の差からトークンを当てられないようにする
        return hmac.compare_digest(given.strip().encode("utf-8"), self.token.encode("utf-8"))

    def _route(self, method: str, url: str, body: bytes | None) -> HttpResponse:
        parts = urlsplit(url)
        segments = [unquote(s) for s in parts.path.strip("/").split("/")]
        if len(segments) == 3 and segments[0] == "channels" and segments[2] == "posts":
            if segments[1] != self.channel:
                return _error(404, "そのチャンネルはありません。")
            if method == "GET":
                return self._list(parse_qs(parts.query, keep_blank_values=True))
            if method == "POST":
                return self._reply(body)
            return _error(405, "GET か POST だけです。", {"allow": "GET, POST"})
        if len(segments) == 2 and segments[0] == "direct" and segments[1]:
            if method != "POST":
                return _error(405, "POST だけです。", {"allow": "POST"})
            return self._direct(segments[1], body)
        return _error(404, "その受け口はありません。")

    def _list(self, query: Mapping[str, list[str]]) -> HttpResponse:
        limit = LIMIT_DEFAULT
        if "limit" in query:
            asked = _bounded_int(query["limit"][-1], LIMIT_MAX)
            if asked is None or asked < 1:
                return _error(400, "limit は 1 以上の整数にしてください。")
            limit = min(asked, LIMIT_MAX)
        after: tuple[str, str] | None = None
        if "after" in query:
            after = decode_cursor(query["after"][-1])
            if after is None:
                return _error(400, "after の印が読めません。前に受け取った next をそのまま渡してください。")
        # 返信も親に関係なく、同じ並びで返す(§2.1)
        ordered = sorted(self.posts, key=lambda p: p.order)
        rest = [p for p in ordered if after is None or p.order > after]
        page = rest[:limit]
        nxt = encode_cursor(page[-1].order) if page else None
        return _json(200, {"posts": [_post_dict(p) for p in page], "next": nxt})

    def _text(self, body: bytes | None) -> dict | None:
        try:
            payload = json.loads((body or b"").decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None
        if not isinstance(payload, dict) or not isinstance(payload.get("text"), str) or not payload["text"]:
            return None
        return payload

    def _direct(self, author: str, body: bytes | None) -> HttpResponse:
        payload = self._text(body)
        if payload is None:
            return _error(400, "本文は {\"text\": \"...\"} の形にしてください。")
        self.direct.append((author, payload["text"]))
        return _json(201, {"id": f"D-{len(self.direct):04d}"})

    def _reply(self, body: bytes | None) -> HttpResponse:
        payload = self._text(body)
        if payload is None or not isinstance(payload.get("reply_to"), str) or not payload["reply_to"]:
            return _error(400, "本文は {\"reply_to\": \"...\", \"text\": \"...\"} の形にしてください。")
        if all(p.id != payload["reply_to"] for p in self.posts):
            return _error(404, "返信先の投稿がありません。")
        self.thread.append((payload["reply_to"], payload["text"]))
        return _json(201, {"id": f"R-{len(self.thread):04d}"})


class _Server(ThreadingHTTPServer):
    daemon_threads = True  # Ctrl+C のとき、応答の途中のスレッドを待って固まらないように
    chat: MockChat


class _Handler(BaseHTTPRequestHandler):
    server_version = "handover-check-mock"
    sys_version = ""
    protocol_version = "HTTP/1.0"  # 1呼び出しごとに切る。つなぎっぱなしの面倒を持たない

    def _serve(self) -> None:
        # 数字として読めないものも、上限を超えるものも、本文を読まずに断る(読み方は _bounded_int。limit と同じ)
        length = _bounded_int(self.headers.get("Content-Length") or "0", MAX_REQUEST_BYTES)
        if length is None or length > MAX_REQUEST_BYTES:
            resp = _error(413, "本文が大きすぎます。")
        else:
            body = self.rfile.read(length) if length else None
            resp = self.server.chat.handle(self.command, self.path, dict(self.headers.items()), body)  # type: ignore[attr-defined]
        self.send_response(resp.status)
        for key, value in resp.headers.items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(resp.body)))
        self.end_headers()
        self.wfile.write(resp.body)

    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = _serve

    def log_message(self, format: str, *args) -> None:
        # 既定のログは呼び出しの行(パスに担当コードが入る)を出す。出すのは方法と状態コードだけ(§15)
        pass

    def log_request(self, code="-", size="-") -> None:
        sys.stderr.write(f"{self.command} -> {code}\n")


def make_server(chat: MockChat, host: str = "127.0.0.1", port: int = 8765) -> ThreadingHTTPServer:
    """chat.handle を呼ぶだけの HTTP サーバを作る(serve_forever は呼ぶ側)。127.0.0.1 のほかでは待ち受けない。"""
    if host not in LOCAL_HOSTS:
        raise InputError(
            f"模擬サーバは 127.0.0.1 でだけ待ち受けます(--host が {host} になっています)。--host を 127.0.0.1 にしてください。"
        )
    try:
        server = _Server(("127.0.0.1", port), _Handler)
    except OSError as e:
        raise InputError(
            f"模擬サーバを 127.0.0.1:{port} で始められません({type(e).__name__})。"
            "ほかのプログラムが同じ番号を使っていないか確かめ、--port で別の番号にしてください。"
        ) from None
    server.chat = chat
    return server


def serve(posts: Sequence[Post], token: str, channel: str, host: str = "127.0.0.1", port: int = 8765) -> int:
    """コマンド serve の本体。Ctrl+C まで動かす。ログに本文とトークンを出さない。"""
    if not token or not token.strip():
        raise InputError(f"トークンがありません。環境変数 {TOKEN_ENV} に、模擬サーバで使うトークンを入れてから始めてください。")
    chat = MockChat(token=token.strip(), channel=channel, posts=list(posts))
    server = make_server(chat, host, port)
    try:
        print(f"模擬サーバを http://127.0.0.1:{server.server_address[1]} で始めました(投稿 {len(chat.posts)} 件)。止めるには Ctrl+C。")
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    print(f"模擬サーバを止めました(直接あて {len(chat.direct)} 件、スレッド返信 {len(chat.thread)} 件を受けました)。")
    return 0
