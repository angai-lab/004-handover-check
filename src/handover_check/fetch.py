"""取得(§2.2)。HTTP の呼び出しは HttpClient を差し替えられる(試験では応答を並べたものを渡す)。"""

from __future__ import annotations

import http.client
import json
import os
import socket
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Mapping, Protocol
from urllib.parse import quote, urlencode, urlsplit

from .config import Config
from .model import FetchResult, InputError, Post
from .state import Cursor, State

TOKEN_ENV = "HANDOVER_TOKEN"

# 1回の応答で読む大きさの上限。壊れた取得先が終わらない応答を返しても、メモリを使い切らないため
MAX_BODY_BYTES = 20 * 1024 * 1024
# やり直しの前に待つ秒数の上限。待ちは設定の retry_after_max_seconds も超えない
BACKOFF_MAX_SECONDS = 8
# 1回の実行で取るページの数の上限と、投稿が空のページが続いてよい回数。
# 取得先が印(next)を変えながら終わらない応答を返しても、回り続けないため。超えたら「取得が途中」
MAX_PAGES = 1000
MAX_EMPTY_PAGES = 20
# 添付の数の上限。これより大きい数は、この数に丸める(点検には使わない項目。巨大な整数で状態の書き込みが落ちないように)
MAX_ATTACHMENTS = 10_000
POSTED_AT_FORMAT = "%Y-%m-%dT%H:%M:%S"


class FetchConfigError(InputError):
    """401・404・トークンが無い・投稿の JSON の形が違う。設定の誤りとして止める(終了コード 1)。"""


class TransportError(Exception):
    """タイムアウト・接続の失敗。やり直しの対象。文にトークンと本文を入れない。"""


class ConnectFailed(TransportError):
    """相手につながる前の失敗(接続の拒否、名前が引けない)。こちらの求めは相手に届いていない、と言える。

    送信では、これと「届いたか分からない失敗」(応答の途中で切れた、時間切れ)を分ける。前者は次の実行で送り直してよいが、
    後者を送り直すと同じ文面が二度届きうる(§8.5)。
    """


@dataclass(frozen=True)
class HttpResponse:
    status: int
    headers: Mapping[str, str] = field(default_factory=dict)  # キーは小文字
    body: bytes = b""


class HttpClient(Protocol):
    """HTTP の1回の呼び出し。fetch と send が使う。つながらない・時間切れは TransportError を上げる。"""

    def request(
        self, method: str, url: str, headers: Mapping[str, str], body: bytes | None, timeout: float
    ) -> HttpResponse: ...


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # 転送先にトークンつきで通信すると、設定した取得先のほかに出てしまう(§15)。追わずに 3xx のまま返す
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class UrllibClient:
    """urllib(標準)での実装。リダイレクトを追わない(設定した取得先のほかに通信しない §15)。"""

    def __init__(self) -> None:
        # 環境変数のプロキシを使うと、取得先でない相手にトークンが通る。空の ProxyHandler で使わないと決める
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

    def request(
        self, method: str, url: str, headers: Mapping[str, str], body: bytes | None, timeout: float
    ) -> HttpResponse:
        # つながる前に手元で分かる誤り(url の形、ヘッダにできない字)は、ここで ConnectFailed にする。
        # 開いた後の例外の種類からは「相手に届く前だったか」を言い切れないので、開く前に自分で確かめる(§8.5.1)
        _check_before_connect(url, headers)
        try:
            req = urllib.request.Request(url, data=body, method=method, headers=dict(headers))
        except ValueError:
            raise ConnectFailed("求めを組み立てられない(url の形)") from None
        try:
            with self._opener.open(req, timeout=timeout) as resp:
                return _to_response(resp.status, resp.headers, resp.read(MAX_BODY_BYTES + 1))
        except urllib.error.HTTPError as e:
            # 4xx・5xx・追わなかった 3xx。状態コードで呼ぶ側が判断するので、例外にしない
            try:
                data = e.read(MAX_BODY_BYTES + 1)
            except OSError:
                data = b""
            return _to_response(e.code, e.headers, data)
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException, ValueError) as e:
            # http.client.HTTPException: 途中で切れた応答(IncompleteRead)、壊れた状態行(BadStatusLine)など。
            # ValueError: 読めない URL(InvalidURL)、文字の変換の失敗(UnicodeError)。どれも OSError の仲間ではない。
            # 例外の文には URL などが入りうる。種類の名前だけを残す
            cause = e.reason if isinstance(e, urllib.error.URLError) else e
            if isinstance(cause, (ConnectionRefusedError, socket.gaierror)):
                raise ConnectFailed(f"接続の失敗({type(cause).__name__})") from None
            raise TransportError(f"接続の失敗またはタイムアウト({type(e).__name__})") from None


def _check_before_connect(url: str, headers: Mapping[str, str]) -> None:
    """求めを外に出す前に、手元で必ず失敗する形を見つけて ConnectFailed にする。文に url とヘッダの値を入れない。

    ここで止めた求めは、1バイトも相手に届いていない。送信では「届いていない」の側(次の実行で送る)に分かれる。
    """
    # urlsplit は、url の中のタブと改行を黙って落とす。落とす前の文字で確かめる(標準の部品は、送る前にこれを断る)
    if any(ord(c) < 0x21 or ord(c) == 0x7F for c in url):
        raise ConnectFailed("url に、空白か改行などの制御の字がある")
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        raise ConnectFailed("url を読めない") from None
    # urllib は file: なども開ける。取得先は http(s) だけ、とここでも確かめる
    if parts.scheme not in ("http", "https") or not host:
        raise ConnectFailed("url が http:// か https:// で始まっていない")
    # 求めの1行目に入る所(パスと問い合わせ)は、ASCII の見える字だけ。それ以外は標準の部品が送る前に断る
    if any(not 0x21 <= ord(c) <= 0x7E for c in parts.path + parts.query):
        raise ConnectFailed("url に、空白か ASCII でない字がある")
    for name, value in headers.items():
        try:
            f"{name}{value}".encode("latin-1")
        except UnicodeEncodeError:
            raise ConnectFailed("ヘッダにできない字がある") from None
        if not name or any(ord(c) < 0x20 or ord(c) == 0x7F for c in f"{name}{value}"):
            # 改行などが入った値は、ヘッダを壊して別の行を差し込める。標準の部品も送る前に断る
            raise ConnectFailed("ヘッダに改行などの制御の字がある")


def clean_token(token: str | None) -> str:
    """トークンを整えて確かめる。取得と送信が、1つも外に出す前に、同じこの関数を通す。値は文に出さない。

    送信だけがこの検査を飛ばすと、取得は通るのに送信がつながる前に落ち、原因に気づきにくい。
    """
    if not token or not token.strip():
        raise FetchConfigError(
            f"トークンがありません。環境変数 {TOKEN_ENV} に取得先のトークンを入れてから、もう一度実行してください"
            "(設定ファイルには書きません)。"
        )
    token = token.strip()
    # 改行などが入ったトークンは、ヘッダを壊して別の行を差し込める。ASCII でない字は、ヘッダにできずに手元で落ちる
    if any(not 0x21 <= ord(c) <= 0x7E for c in token):
        raise FetchConfigError(
            f"環境変数 {TOKEN_ENV} のトークンに、空白・改行か、半角の英数字と記号でない字が入っています。入れ直してください。"
        )
    return token


def _to_response(status: int, headers, data: bytes) -> HttpResponse:
    if len(data) > MAX_BODY_BYTES:
        raise TransportError("応答が大きすぎます。")
    return HttpResponse(status=status, headers={k.lower(): v for k, v in (headers or {}).items()}, body=data)


def _encodable(text: str) -> str:
    """UTF-8 にできない字(対にならないサロゲート。切り詰められた絵文字で起こる)を、置き換え文字にする。

    そのままだと、本文のハッシュや状態への書き込みで落ち、1件の投稿で全部の点検が止まる。
    """
    try:
        text.encode("utf-8")
        return text
    except UnicodeEncodeError:
        return "".join("\ufffd" if 0xD800 <= ord(c) <= 0xDFFF else c for c in text)


def post_from_dict(item: object) -> Post:
    """投稿の JSON 1件を Post にする(§2 の表)。項目が足りない・型が違えば FetchConfigError。"""
    if not isinstance(item, dict):
        raise FetchConfigError("投稿の形が違います(1件は {\"id\": ..., \"author\": ...} の形にしてください)。")
    # 誤りの文に本文を出さない(§15)。どの投稿かは id だけで示す
    raw_id = item.get("id")
    where = f"投稿 {raw_id}" if isinstance(raw_id, str) and raw_id else "投稿(id なし)"
    for key in ("id", "author", "posted_at", "text"):
        if key not in item:
            raise FetchConfigError(f"{where} に項目 {key} がありません。取得先の投稿の形(仕様 §2)を確かめてください。")
        if not isinstance(item[key], str):
            raise FetchConfigError(f"{where} の {key} が文字列ではありません。取得先の投稿の形(仕様 §2)を確かめてください。")
    if not item["id"] or not item["author"]:
        raise FetchConfigError(f"{where} の id か author が空です。取得先の投稿の形(仕様 §2)を確かめてください。")
    posted_at = item["posted_at"]
    try:
        # 並びと差分は文字列のまま比べる(§4.1)。形がそろっていないと順が狂うので、ここで形を確かめる
        ok = datetime.strptime(posted_at, POSTED_AT_FORMAT).strftime(POSTED_AT_FORMAT) == posted_at
    except ValueError:
        ok = False
    if not ok:
        raise FetchConfigError(f"{where} の posted_at を YYYY-MM-DDTHH:MM:SS の形にしてください(時刻帯は付けません)。")
    attachments = item.get("attachments", 0)
    if attachments is None:
        attachments = 0
    # bool は int の仲間なので、別に弾く
    if isinstance(attachments, bool) or not isinstance(attachments, int) or attachments < 0:
        raise FetchConfigError(f"{where} の attachments を 0 以上の整数にしてください。")
    reply_to = item.get("reply_to")
    if reply_to is not None and (not isinstance(reply_to, str) or not reply_to):
        raise FetchConfigError(f"{where} の reply_to を、返信先の投稿ID(文字列)か null にしてください。")
    return Post(
        id=_encodable(item["id"]), author=_encodable(item["author"]), posted_at=posted_at,
        text=_encodable(item["text"]), attachments=min(attachments, MAX_ATTACHMENTS),
        reply_to=None if reply_to is None else _encodable(reply_to),
    )


def _posts_from_payload(payload: object, where: str) -> list[Post]:
    if not isinstance(payload, dict) or not isinstance(payload.get("posts"), list):
        raise FetchConfigError(f"{where} の形が違います。{{\"posts\": [...]}} の形にしてください。")
    return [post_from_dict(item) for item in payload["posts"]]


def read_posts_file(path: Path) -> list[Post]:
    """`{"posts": [...]}` の形のファイルを読む。読むだけで、書き換えない。"""
    path = Path(path)
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        raise FetchConfigError(f"投稿のファイル {path} がありません。設定の [source] file の場所を確かめてください。") from None
    except OSError as e:
        raise FetchConfigError(f"投稿のファイル {path} を開けません({type(e).__name__})。読める場所に置いてください。") from None
    try:
        # utf-8-sig: メモ帳などが付ける BOM があっても読めるように
        payload = json.loads(data.decode("utf-8-sig"))
    except UnicodeDecodeError:
        raise FetchConfigError(f"投稿のファイル {path} が UTF-8 ではありません。UTF-8 で保存し直してください。") from None
    except json.JSONDecodeError as e:
        raise FetchConfigError(f"投稿のファイル {path} が JSON として読めません({e.lineno} 行目のあたり)。書き方を確かめてください。") from None
    except RecursionError:
        raise FetchConfigError(
            f"投稿のファイル {path} が JSON として読めません(かっこの入れ子が深すぎます)。{{\"posts\": [...]}} の形かを確かめてください。"
        ) from None
    return _posts_from_payload(payload, f"投稿のファイル {path}")


def _page_url(cfg: Config, after: str | None) -> str:
    query = {"limit": str(cfg.source.page_limit)}
    if after is not None:
        query = {"after": after, **query}
    return f"{cfg.source.url.rstrip('/')}/channels/{quote(cfg.source.channel, safe='')}/posts?{urlencode(query)}"


def _retry_after_seconds(headers: Mapping[str, str], cap: int) -> float:
    """Retry-After を秒で読む。上限 cap を超えない。読めなければ cap(短く待って叩き続けない側に倒す)。"""
    raw = headers.get("retry-after")
    try:
        seconds = float(str(raw).strip())
    except (TypeError, ValueError):
        return float(cap)
    if seconds != seconds or seconds < 0:  # NaN と負の数
        return float(cap)
    return min(seconds, float(cap))


class _Partial(Exception):
    """「取得が途中」(§2.2)。fetch_posts の中だけで使い、外には FetchResult で返す。"""


def _source_name(url: str) -> str:
    """誤りの文に出す、取得先の呼び名。scheme と host(と port)だけにする。

    url のパスや問い合わせには、鍵のような字が書かれうる(webhook の形の取得先など)。誤りの文は画面とログに出るので、
    そこは出さない(§15)。どの設定かは「設定の [source] url」と書いて示す。
    """
    try:
        parts = urlsplit(url)
        host, port = parts.hostname or "", parts.port
    except ValueError:
        return "(設定の [source] url)"
    if ":" in host:
        host = f"[{host}]"
    origin = f"{parts.scheme}://{host}" + (f":{port}" if port else "")
    return f"{origin}(設定の [source] url)"


def _read_page(body: bytes, where: str) -> dict:
    """200 の本文を読む。JSON でない・形が違えば FetchConfigError(文に本文を入れない)。"""
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        raise FetchConfigError(
            f"取得先 {where} の応答が JSON として読めません。設定の [source] url が投稿の取得先かを確かめてください。"
        ) from None
    if not isinstance(payload, dict) or not isinstance(payload.get("posts"), list):
        raise FetchConfigError(f"取得先 {where} の応答の形が違います({{\"posts\": [...], \"next\": ...}} の形が要ります)。")
    nxt = payload.get("next")
    if nxt is not None and (not isinstance(nxt, str) or not nxt):
        raise FetchConfigError(f"取得先 {where} の応答の next が、文字列でも null でもありません。")
    return payload


def _get_page(
    cfg: Config, client: HttpClient, token: str, url: str, sleep: Callable[[float], None], *, first: bool = True
) -> dict:
    """1ページを取る。やり直しと 429 の待ちはここ。だめなら _Partial、設定の誤りなら FetchConfigError。

    200 なのに読めない応答(中継の機器の案内のページなど)は、最初のページなら設定の誤り(url が取得先でない)。
    1ページでも取れた後(first が偽)なら、やり直してから「取得が途中」にする。取れた分で朝の一覧を作れるほうが、
    主任に何も届かないより安全(仕様 §2.2 に無い場合の決め)。
    """
    src = cfg.source
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    failures = 0  # タイムアウト・接続の失敗・5xx の回数(このページについて)
    limited = 0  # 429 の回数(このページについて)
    while True:
        try:
            resp = client.request("GET", url, headers, None, src.timeout_seconds)
        except TransportError:
            # 例外の文は差し替えた部品が作る。トークンが混ざりうるので、理由には決まった文だけを書く
            failure = "接続の失敗またはタイムアウト"
        else:
            status = resp.status
            if status == 200:
                try:
                    return _read_page(resp.body, _source_name(src.url))
                except FetchConfigError:
                    if first:
                        raise
                    failure = "取得先の応答が読めない"
            elif status == 401:
                raise FetchConfigError(
                    f"取得先 {_source_name(src.url)} に認証を断られました(401)。環境変数 {TOKEN_ENV} のトークンを確かめてください。"
                )
            elif status == 404:
                raise FetchConfigError(
                    f"取得先 {_source_name(src.url)} にチャンネル {src.channel} がありません(404)。"
                    "設定の [source] url と channel を確かめてください。"
                )
            elif status == 429:
                limited += 1
                if limited > src.rate_limit_retries:
                    raise _Partial(f"回数制限(429)が {src.rate_limit_retries} 回の待ちの後も続いた")
                sleep(_retry_after_seconds(resp.headers, src.retry_after_max_seconds))
                continue
            elif 500 <= status <= 599:
                failure = f"取得先の誤り({status})"
            else:
                # 仕様に無い状態コード(転送の 3xx、403 など)。やり直しても変わらないので、すぐ「途中」にする
                raise _Partial(f"取得先が想定しない状態コード({status})を返した")
        failures += 1
        if failures > src.retries:
            raise _Partial(f"{failure}が {src.retries} 回のやり直しの後も続いた")
        # 落ちている相手を続けて叩かない。1, 2, 4… 秒と空ける
        sleep(float(min(2 ** (failures - 1), BACKOFF_MAX_SECONDS, src.retry_after_max_seconds)))


def _fetch_http(
    cfg: Config, state: State, client: HttpClient, token: str, sleep: Callable[[float], None]
) -> FetchResult:
    cursor = state.get_cursor()
    after = cursor.next if cursor else None
    last = (cursor.last_posted_at, cursor.last_id) if cursor else ("", "")
    fetched = 0
    new_ids: list[str] = []
    edited_ids: list[str] = []

    def result(partial: bool = False, reason: str = "") -> FetchResult:
        return FetchResult(
            fetched=fetched, partial=partial, reason=reason,
            new_ids=tuple(dict.fromkeys(new_ids)), edited_ids=tuple(dict.fromkeys(edited_ids)),
        )

    pages = 0  # この実行で取れたページの数
    empty_run = 0  # 投稿が空のページが続いた回数
    seen_cursors = {after}
    while True:
        if pages >= MAX_PAGES:
            return result(True, f"ページの数が上限({MAX_PAGES})に達した")
        try:
            payload = _get_page(cfg, client, token, _page_url(cfg, after), sleep, first=pages == 0)
        except _Partial as e:
            return result(True, str(e))
        try:
            posts = [post_from_dict(item) for item in payload["posts"]]
        except FetchConfigError:
            if pages == 0:
                raise
            # 1ページでも取れた後は、取れた分で一覧を作る(読めない応答と同じ扱い)。文に投稿の中身を入れない
            return result(True, "取得先の投稿の形が読めなかった")
        pages += 1
        nxt = payload.get("next")
        if posts:
            # ページごとに写しと印を書く。次のページで落ちても、ここまでの分は残る(§2.2)
            new, edited = state.upsert_posts(posts)
            new_ids.extend(new)
            edited_ids.extend(edited)
            fetched += len(posts)
            last = max(last, max(p.order for p in posts))
        if nxt is not None or posts:
            # next が null のページ(終わり)では、前の印を残す。印は中身を解釈しない(§2.1)ので、自分では作れない
            state.set_cursor(Cursor(nxt if nxt is not None else after, last[0], last[1]))
        if nxt is None:
            return result()
        if nxt == after:
            if not posts:
                return result()
            # 印が進まないのに投稿が来る取得先は、回し続けると終わらない
            return result(True, "取得先の印(next)が進まなかった")
        if nxt in seen_cursors:
            # 前に受け取った印に戻る取得先(2つの印を行き来するなど)も、回し続けると終わらない
            return result(True, "取得先の印(next)が前のものに戻った")
        seen_cursors.add(nxt)
        empty_run = 0 if posts else empty_run + 1
        if empty_run >= MAX_EMPTY_PAGES:
            return result(True, f"投稿が空のページが {MAX_EMPTY_PAGES} 回続いた")
        after = nxt


def fetch_posts(
    cfg: Config,
    state: State,
    client: HttpClient | None = None,
    token: str | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> FetchResult:
    """取得先から投稿を取り、state に写す。

    - cfg.source.kind が "file" なら read_posts_file の中身を全部 upsert する(印は使わない)。
    - "http" なら state.get_cursor() の後だけを、ページ送りで取る。ページごとに upsert と set_cursor をする
      (途中で落ちても、取れた分は残る)。
    - 401・404 → FetchConfigError。429 → Retry-After(上限 cfg.source.retry_after_max_seconds)だけ sleep して続け、
      cfg.source.rate_limit_retries を超えたら partial。TransportError・5xx は cfg.source.retries 回やり直し、
      だめなら partial(§2.2)。partial は例外にせず FetchResult で返す。
    - token は引数 → 環境変数 HANDOVER_TOKEN の順。ログと reason に出さない。
    - sleep は試験で差し替える(実際には待たない)。

    fetched は、この実行で取得先から受け取った投稿の数(前に取った投稿が再び来た分も数える)。
    429 とやり直しの回数は、1ページごとに数え直す。
    """
    src = cfg.source
    if src.kind == "file":
        if src.file is None:
            raise FetchConfigError("設定の [source] kind が file なのに、file がありません。投稿の JSON の場所を書いてください。")
        posts = read_posts_file(src.file)
        new, edited = state.upsert_posts(posts)
        return FetchResult(fetched=len(posts), new_ids=tuple(new), edited_ids=tuple(edited))
    if src.kind != "http":
        raise FetchConfigError(f"設定の [source] kind を file か http にしてください(いまは \"{src.kind}\")。")
    if urlsplit(src.url).scheme not in ("http", "https"):
        raise FetchConfigError("設定の [source] url を http:// か https:// から書いてください(例: \"http://127.0.0.1:8765\")。")
    token = clean_token(token if token is not None else os.environ.get(TOKEN_ENV))
    return _fetch_http(cfg, state, client if client is not None else UrllibClient(), token, sleep)
