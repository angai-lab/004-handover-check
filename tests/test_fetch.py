"""取得(§2.2)と模擬サーバの応答(§2.1)。待ち受けは使わず、応答を並べた差し替えで確かめる。データはすべて架空。"""

import json

import pytest

from handover_check import fetch as fetch_mod
from handover_check.fetch import (
    TOKEN_ENV,
    FetchConfigError,
    HttpResponse,
    TransportError,
    UrllibClient,
    fetch_posts,
    post_from_dict,
    read_posts_file,
)
from handover_check.mockserver import LIMIT_MAX, MockChat, decode_cursor, make_server, serve
from handover_check.model import InputError, Post
from handover_check.state import Cursor

TOKEN = "test-token-not-real"  # 架空の値。試験の中だけで使う
CHANNEL = "daily-report"
BODY_MARK = "本文の目印XYZ"  # 理由やエラーの文に本文が出ていないことを確かめる目印


class FakeState:
    """State の入口のうち、取得が使う3つだけを持つ差し替え(State の本体は別の部品)。"""

    def __init__(self):
        self.posts = {}
        self.cursor = None
        self.cursor_history = []

    def upsert_posts(self, posts):
        new, edited = [], []
        for p in posts:
            old = self.posts.get(p.id)
            if old is None:
                new.append(p.id)
            elif old.text_hash != p.text_hash:
                edited.append(p.id)
            self.posts[p.id] = p
        return tuple(new), tuple(edited)

    def get_cursor(self):
        return self.cursor

    def set_cursor(self, cursor):
        self.cursor = cursor
        self.cursor_history.append(cursor)


class Script:
    """応答(または例外)を順に返す差し替えの HttpClient。呼び出しを記録する。"""

    def __init__(self, *steps):
        self.steps = list(steps)
        self.calls = []

    def request(self, method, url, headers, body, timeout):
        self.calls.append((method, url, dict(headers), body, timeout))
        step = self.steps.pop(0)
        if isinstance(step, Exception):
            raise step
        return step


def make_posts(n, day="2027-04-12"):
    return [
        Post(id=f"p{i:03d}", author=f"T-{i % 3 + 1:02d}", posted_at=f"{day}T09:{i // 60:02d}:{i % 60:02d}",
             text=f"訪問日報 {BODY_MARK} {i}")
        for i in range(n)
    ]


def page(posts, nxt=None):
    items = [{"id": p.id, "author": p.author, "posted_at": p.posted_at, "text": p.text,
              "attachments": p.attachments, "reply_to": p.reply_to} for p in posts]
    return HttpResponse(200, {"content-type": "application/json"}, json.dumps({"posts": items, "next": nxt}).encode())


@pytest.fixture
def http_cfg(ws):
    ws.edit_config('kind = "file"', 'kind = "http"')
    return ws.load()


@pytest.fixture
def sleeps():
    return []


def run(cfg, state, client, sleeps, token=TOKEN):
    return fetch_posts(cfg, state, client=client, token=token, sleep=sleeps.append)


# ---- 投稿の形(§2) ----

def test_post_from_dict_reads_all_items():
    post = post_from_dict({"id": "p1", "author": "T-01", "posted_at": "2027-04-12T18:05:00", "text": "訪問日報",
                           "attachments": 2, "reply_to": "p0", "extra": "知らない項目は読み飛ばす"})
    assert post == Post("p1", "T-01", "2027-04-12T18:05:00", "訪問日報", 2, "p0")


def test_post_from_dict_defaults_for_optional_items():
    post = post_from_dict({"id": "p1", "author": "T-01", "posted_at": "2027-04-12T18:05:00", "text": ""})
    assert (post.attachments, post.reply_to) == (0, None)


@pytest.mark.parametrize("change", [
    {"id": None}, {"id": ""}, {"author": 3}, {"text": None}, {"posted_at": "2027-04-12 18:05:00"},
    {"posted_at": "2027-4-12T18:05:00"}, {"posted_at": "2027-04-12T18:05:00+09:00"}, {"posted_at": "2027-02-30T10:00:00"},
    {"attachments": "2"}, {"attachments": True}, {"attachments": -1}, {"attachments": 1.5},
    {"reply_to": 5}, {"reply_to": ""},
])
def test_post_from_dict_rejects_wrong_types(change):
    item = {"id": "p1", "author": "T-01", "posted_at": "2027-04-12T18:05:00", "text": BODY_MARK, **change}
    with pytest.raises(FetchConfigError) as e:
        post_from_dict(item)
    assert BODY_MARK not in str(e.value)  # 誤りの文に本文を出さない(§15)


@pytest.mark.parametrize("missing", ["id", "author", "posted_at", "text"])
def test_post_from_dict_rejects_missing_item(missing):
    item = {"id": "p1", "author": "T-01", "posted_at": "2027-04-12T18:05:00", "text": "x"}
    del item[missing]
    with pytest.raises(FetchConfigError, match=missing if missing != "id" else "id"):
        post_from_dict(item)


def test_post_from_dict_rejects_non_object():
    with pytest.raises(FetchConfigError):
        post_from_dict(["p1"])


# ---- ファイルから(§2) ----

def write_posts_file(path, posts, bom=False):
    items = [{"id": p.id, "author": p.author, "posted_at": p.posted_at, "text": p.text,
              "attachments": p.attachments, "reply_to": p.reply_to} for p in posts]
    path.write_text(json.dumps({"posts": items}, ensure_ascii=False), encoding="utf-8-sig" if bom else "utf-8")


def test_read_posts_file_reads_and_does_not_rewrite(tmp_path):
    path = tmp_path / "posts.json"
    write_posts_file(path, make_posts(3), bom=True)
    before = path.read_bytes()
    assert read_posts_file(path) == make_posts(3)
    assert path.read_bytes() == before  # 入力を書き換えない


@pytest.mark.parametrize("content", [b"{not json", b'[{"id": "p1"}]', b'{"posts": {}}', b"\xff\xfe\x00"])
def test_read_posts_file_rejects_wrong_shape(tmp_path, content):
    path = tmp_path / "posts.json"
    path.write_bytes(content)
    with pytest.raises(FetchConfigError, match="posts.json"):
        read_posts_file(path)


def test_read_posts_file_missing(tmp_path):
    with pytest.raises(FetchConfigError, match="ありません"):
        read_posts_file(tmp_path / "none.json")


def test_fetch_from_file_upserts_everything_and_detects_edits(ws):
    cfg = ws.load()
    posts = make_posts(3)
    write_posts_file(cfg.source.file, posts)
    state = FakeState()

    def no_http(*a, **k):
        raise AssertionError("file のときは通信しない")

    client = type("C", (), {"request": staticmethod(no_http)})()
    first = fetch_posts(cfg, state, client=client)  # トークンも要らない
    assert (first.fetched, first.partial, first.new_ids, first.edited_ids) == (3, False, ("p000", "p001", "p002"), ())
    assert state.cursor is None  # ファイルでは印を使わない

    edited = [posts[0], Post(posts[1].id, posts[1].author, posts[1].posted_at, "書き直した本文"), posts[2]]
    write_posts_file(cfg.source.file, edited)
    second = fetch_posts(cfg, state, client=client)
    assert (second.fetched, second.new_ids, second.edited_ids) == (3, (), ("p001",))


# ---- 認証と設定の誤り(§2.2) ----

def test_missing_token_stops_before_any_request(http_cfg, sleeps, monkeypatch):
    monkeypatch.delenv(TOKEN_ENV, raising=False)
    client = Script()
    with pytest.raises(FetchConfigError, match=TOKEN_ENV):
        fetch_posts(http_cfg, FakeState(), client=client, sleep=sleeps.append)
    assert client.calls == []


def test_token_comes_from_env_and_goes_into_bearer_header(http_cfg, sleeps, monkeypatch):
    monkeypatch.setenv(TOKEN_ENV, "  " + TOKEN + "\n")
    client = Script(page([], None))
    fetch_posts(http_cfg, FakeState(), client=client, sleep=sleeps.append)
    method, url, headers, body, timeout = client.calls[0]
    assert method == "GET" and body is None
    assert headers["Authorization"] == f"Bearer {TOKEN}"
    assert timeout == http_cfg.source.timeout_seconds
    assert url == f"http://127.0.0.1:8765/channels/{CHANNEL}/posts?limit=50"
    assert TOKEN not in url  # トークンを URL に入れない


def test_token_argument_wins_over_env(http_cfg, sleeps, monkeypatch):
    monkeypatch.setenv(TOKEN_ENV, "env-token")
    client = Script(page([], None))
    run(http_cfg, FakeState(), client, sleeps, token="arg-token")
    assert client.calls[0][2]["Authorization"] == "Bearer arg-token"


def test_token_with_newline_inside_is_rejected_without_showing_it(http_cfg, sleeps):
    client = Script()
    with pytest.raises(FetchConfigError) as e:
        run(http_cfg, FakeState(), client, sleeps, token="abc\r\nX-Evil: 1")
    assert "abc" not in str(e.value) and client.calls == []


@pytest.mark.parametrize("status,word", [(401, TOKEN_ENV), (404, "channel")])
def test_401_and_404_are_config_errors_without_retry(http_cfg, sleeps, status, word):
    client = Script(HttpResponse(status, {}, b"{}"))
    with pytest.raises(FetchConfigError, match=word) as e:
        run(http_cfg, FakeState(), client, sleeps)
    assert isinstance(e.value, InputError)  # cli が終了コード 1 にする
    assert TOKEN not in str(e.value)
    assert len(client.calls) == 1 and sleeps == []


def test_wrong_token_against_mock_is_config_error(http_cfg, sleeps):
    chat = MockChat(token=TOKEN, channel=CHANNEL, posts=make_posts(2))
    with pytest.raises(FetchConfigError, match="401"):
        run(http_cfg, FakeState(), chat, sleeps, token="wrong-token")


def test_wrong_channel_against_mock_is_config_error(http_cfg, sleeps):
    chat = MockChat(token=TOKEN, channel="other-channel", posts=make_posts(2))
    with pytest.raises(FetchConfigError, match="404"):
        run(http_cfg, FakeState(), chat, sleeps)


@pytest.mark.parametrize("body", [b"<html>", b"[]", b'{"posts": 1}', b'{"posts": [], "next": 5}', b'{"posts": [], "next": ""}'])
def test_200_with_wrong_body_is_config_error(http_cfg, sleeps, body):
    with pytest.raises(FetchConfigError):
        run(http_cfg, FakeState(), Script(HttpResponse(200, {}, body)), sleeps)


def test_bad_post_on_later_page_keeps_earlier_pages(http_cfg, sleeps):
    posts = make_posts(2)
    bad = HttpResponse(200, {}, json.dumps({"posts": [{"id": "x"}], "next": None}).encode())
    state = FakeState()
    # 1ページでも取れた後の読めない投稿は、止めずに「取得が途中」。取れた分で朝の一覧を作る(報告の deviations)
    result = run(http_cfg, state, Script(page(posts, "c1"), bad), sleeps)
    assert result.partial and result.fetched == 2
    assert sorted(state.posts) == ["p000", "p001"] and state.cursor.next == "c1"


# ---- ページ送りと印(§2.1、§2.2) ----

def test_paging_follows_next_and_saves_cursor_per_page(http_cfg, sleeps):
    posts = make_posts(5)
    client = Script(page(posts[:2], "c1"), page(posts[2:4], "c2"), page(posts[4:], None))
    state = FakeState()
    result = run(http_cfg, state, client, sleeps)
    assert (result.fetched, result.partial, result.reason) == (5, False, "")
    assert result.new_ids == tuple(p.id for p in posts) and result.edited_ids == ()
    urls = [c[1] for c in client.calls]
    assert "after=" not in urls[0] and "after=c1" in urls[1] and "after=c2" in urls[2]
    # 印はページごとに書く。next が null の最後のページでは、前の印を残す
    assert [c.next for c in state.cursor_history] == ["c1", "c2", "c2"]
    assert state.cursor == Cursor("c2", posts[-1].posted_at, posts[-1].id)


def test_cursor_is_sent_back_as_is(http_cfg, sleeps):
    state = FakeState()
    state.cursor = Cursor("a b/c+d=&é", "2027-04-11T10:00:00", "p0")
    client = Script(page([], None))
    run(http_cfg, state, client, sleeps)
    from urllib.parse import parse_qs, urlsplit
    assert parse_qs(urlsplit(client.calls[0][1]).query)["after"] == ["a b/c+d=&é"]
    assert state.cursor.next == "a b/c+d=&é" and state.cursor_history == []  # 何も来なければ印を動かさない


def test_full_fetch_from_mock_with_small_pages(ws, sleeps):
    ws.edit_config('kind = "file"', 'kind = "http"')
    ws.edit_config("page_limit = 50", "page_limit = 7")
    cfg = ws.load()
    posts = make_posts(30)
    chat = MockChat(token=TOKEN, channel=CHANNEL, posts=list(reversed(posts)))
    state = FakeState()
    result = run(cfg, state, chat, sleeps)
    assert result.fetched == 30 and not result.partial
    assert result.new_ids == tuple(p.id for p in posts)  # (posted_at, id) の昇順で来る
    assert state.cursor.last_id == "p029" and state.cursor.last_posted_at == posts[-1].posted_at


def test_second_run_fetches_only_after_the_mark(http_cfg, sleeps):
    posts = make_posts(4)
    chat = MockChat(token=TOKEN, channel=CHANNEL, posts=posts[:3])
    state = FakeState()
    assert run(http_cfg, state, chat, sleeps).fetched == 3
    calls_before = chat.calls

    again = run(http_cfg, state, chat, sleeps)  # 増えていなければ 0 件
    assert (again.fetched, again.new_ids) == (0, ()) and chat.calls == calls_before + 1

    chat.posts.append(posts[3])
    third = run(http_cfg, state, chat, sleeps)
    assert (third.fetched, third.new_ids, third.edited_ids) == (1, ("p003",), ())
    assert state.cursor.last_id == "p003"


def test_same_id_coming_again_with_new_text_is_edited(http_cfg, sleeps):
    posts = make_posts(3)
    state = FakeState()
    run(http_cfg, state, Script(page(posts, None)), sleeps)
    changed = Post(posts[1].id, posts[1].author, posts[1].posted_at, "編集した本文")
    result = run(http_cfg, state, Script(page([posts[0], changed, posts[2]], None)), sleeps)
    assert (result.fetched, result.new_ids, result.edited_ids) == (3, (), ("p001",))
    assert state.posts["p001"].text == "編集した本文"


def test_same_text_coming_again_is_neither_new_nor_edited(http_cfg, sleeps):
    posts = make_posts(2)
    state = FakeState()
    run(http_cfg, state, Script(page(posts, None)), sleeps)
    result = run(http_cfg, state, Script(page(posts, None)), sleeps)
    assert (result.new_ids, result.edited_ids) == ((), ())


def test_cursor_that_does_not_advance_stops_as_partial(http_cfg, sleeps):
    posts = make_posts(2)
    client = Script(page(posts[:1], "c1"), page(posts[1:], "c1"))
    result = run(http_cfg, FakeState(), client, sleeps)
    assert result.partial and "印" in result.reason and result.fetched == 2


# ---- 429(§2.2) ----

def test_429_waits_retry_after_and_continues(http_cfg, sleeps):
    posts = make_posts(2)
    client = Script(HttpResponse(429, {"retry-after": "7"}, b""), page(posts, None))
    result = run(http_cfg, FakeState(), client, sleeps)
    assert result.fetched == 2 and not result.partial and sleeps == [7.0]


@pytest.mark.parametrize("header,expected", [
    ({"retry-after": "9999"}, 30.0),  # 上限(見本 30 秒)で切る
    ({}, 30.0), ({"retry-after": "soon"}, 30.0), ({"retry-after": "-5"}, 30.0), ({"retry-after": "nan"}, 30.0),
    ({"retry-after": "0"}, 0.0), ({"retry-after": " 2 "}, 2.0),
])
def test_429_wait_is_capped_and_safe_when_unreadable(http_cfg, sleeps, header, expected):
    run(http_cfg, FakeState(), Script(HttpResponse(429, header, b""), page([], None)), sleeps)
    assert sleeps == [expected]


def test_429_over_the_limit_is_partial_and_keeps_fetched_pages(http_cfg, sleeps):
    posts = make_posts(2)
    limit = http_cfg.source.rate_limit_retries  # 見本 5
    client = Script(page(posts, "c1"), *[HttpResponse(429, {"retry-after": "1"}, b"") for _ in range(limit + 1)])
    state = FakeState()
    result = run(http_cfg, state, client, sleeps)
    assert result.partial and "429" in result.reason
    assert result.fetched == 2 and result.new_ids == ("p000", "p001")
    assert sleeps == [1.0] * limit  # 最後の 429 の後は待たずに止める
    assert sorted(state.posts) == ["p000", "p001"] and state.cursor.next == "c1"  # 取れた分は残る
    assert len(client.calls) == 1 + limit + 1


def test_429_count_restarts_for_each_page(ws, sleeps):
    ws.edit_config('kind = "file"', 'kind = "http"')
    ws.edit_config("page_limit = 50", "page_limit = 3")
    cfg = ws.load()
    # 2回に1回 429。ページごとに数え直すので、合計が上限(5)を超えても最後まで取れる
    chat = MockChat(token=TOKEN, channel=CHANNEL, posts=make_posts(40), rate_limit_every=2, retry_after=3)
    result = run(cfg, FakeState(), chat, sleeps)
    assert result.fetched == 40 and not result.partial
    assert len(sleeps) > cfg.source.rate_limit_retries and set(sleeps) == {3.0}


def test_mock_rate_limit_every_call_ends_partial(http_cfg, sleeps):
    chat = MockChat(token=TOKEN, channel=CHANNEL, posts=make_posts(3), rate_limit_every=1, retry_after=120)
    result = run(http_cfg, FakeState(), chat, sleeps)
    assert result.partial and result.fetched == 0
    assert sleeps == [30.0] * http_cfg.source.rate_limit_retries  # 上限つきで待つ


# ---- タイムアウト・接続の失敗・5xx(§2.2) ----

def test_transport_error_is_retried_then_succeeds(http_cfg, sleeps):
    posts = make_posts(1)
    client = Script(TransportError("timeout"), HttpResponse(503, {}, b""), page(posts, None))
    result = run(http_cfg, FakeState(), client, sleeps)
    assert result.fetched == 1 and not result.partial
    assert sleeps == [1.0, 2.0]  # やり直しの前に間を空ける(実際には待たない)


@pytest.mark.parametrize("failure", [TransportError(f"secret {TOKEN}"), HttpResponse(500, {}, BODY_MARK.encode())])
def test_failure_after_retries_is_partial_and_reason_hides_token_and_body(http_cfg, sleeps, failure):
    posts = make_posts(2)
    retries = http_cfg.source.retries  # 見本 3
    client = Script(page(posts, "c1"), *[failure for _ in range(retries + 1)])
    state = FakeState()
    result = run(http_cfg, state, client, sleeps)
    assert result.partial and result.reason
    assert TOKEN not in result.reason and BODY_MARK not in result.reason
    assert result.fetched == 2 and sorted(state.posts) == ["p000", "p001"]  # 取れた分は状態に入れる
    assert len(client.calls) == 1 + retries + 1 and len(sleeps) == retries


def test_partial_run_resumes_from_saved_cursor(http_cfg, sleeps):
    posts = make_posts(4)
    retries = http_cfg.source.retries
    state = FakeState()
    first = run(http_cfg, state, Script(page(posts[:2], "c1"), *[TransportError("x")] * (retries + 1)), sleeps)
    assert first.partial
    client = Script(page(posts[2:], None))
    second = run(http_cfg, state, client, sleeps)
    assert "after=c1" in client.calls[0][1]
    assert (second.partial, second.new_ids) == (False, ("p002", "p003")) and len(state.posts) == 4


def test_zero_retries_means_one_attempt(ws, sleeps):
    ws.edit_config('kind = "file"', 'kind = "http"')
    ws.edit_config("retries = 3", "retries = 0")
    client = Script(TransportError("x"))
    result = run(ws.load(), FakeState(), client, sleeps)
    assert result.partial and len(client.calls) == 1 and sleeps == []


@pytest.mark.parametrize("status", [302, 400, 403])
def test_unexpected_status_is_partial_without_retry(http_cfg, sleeps, status):
    client = Script(HttpResponse(status, {"location": "http://example.invalid/"}, b""))
    result = run(http_cfg, FakeState(), client, sleeps)
    assert result.partial and str(status) in result.reason and len(client.calls) == 1 and sleeps == []


def test_mock_error_every_is_recovered_by_retry(http_cfg, sleeps):
    chat = MockChat(token=TOKEN, channel=CHANNEL, posts=make_posts(10), error_every=2)
    result = run(http_cfg, FakeState(), chat, sleeps)
    assert result.fetched == 10 and not result.partial and sleeps


def test_default_sleep_is_time_sleep_and_replaceable():
    import inspect
    import time
    assert inspect.signature(fetch_posts).parameters["sleep"].default is time.sleep


# ---- UrllibClient(通信しないところだけ) ----

def test_urllib_client_refuses_non_http_scheme(tmp_path):
    target = tmp_path / "secret.txt"
    target.write_text("x", encoding="utf-8")
    with pytest.raises(TransportError):
        UrllibClient().request("GET", target.as_uri(), {}, None, 1)


def test_urllib_client_does_not_follow_redirects_or_use_proxies():
    import urllib.request
    client = UrllibClient()
    handlers = client._opener.handlers
    redirect = [h for h in handlers if isinstance(h, urllib.request.HTTPRedirectHandler)]
    assert len(redirect) == 1 and redirect[0].redirect_request(None, None, 302, "", {}, "http://x.invalid/") is None
    assert all(not getattr(h, "proxies", None) for h in handlers if isinstance(h, urllib.request.ProxyHandler))


def test_fetch_uses_urllib_client_by_default(http_cfg, sleeps, monkeypatch):
    made = []

    class Fake:
        def __init__(self):
            made.append(self)

        def request(self, *a):
            return page([], None)

    monkeypatch.setattr(fetch_mod, "UrllibClient", Fake)
    fetch_posts(http_cfg, FakeState(), token=TOKEN, sleep=sleeps.append)
    assert len(made) == 1


# ---- 模擬サーバの応答(§2.1。待ち受け無し) ----

AUTH = {"Authorization": f"Bearer {TOKEN}"}


def body_of(resp):
    return json.loads(resp.body.decode("utf-8"))


@pytest.fixture
def chat():
    posts = make_posts(5)
    reply = Post("r001", "T-01", "2027-04-12T09:00:02", "訂正 ■1", 0, "p000")  # 返信も同じ並びに入る
    return MockChat(token=TOKEN, channel=CHANNEL, posts=posts + [reply])


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer nope"}, {"Authorization": TOKEN},
                                     {"Authorization": f"Basic {TOKEN}"}, {"Authorization": "Bearer "}])
def test_mock_401_without_valid_token(chat, headers):
    for method, url in [("GET", f"/channels/{CHANNEL}/posts"), ("POST", "/direct/T-01"), ("GET", "/nowhere")]:
        resp = chat.handle(method, url, headers, None)
        assert resp.status == 401 and TOKEN not in resp.body.decode()
    assert chat.direct == [] and chat.calls == 0


def test_mock_accepts_lowercase_header_and_absolute_url(chat):
    resp = chat.request("GET", f"http://127.0.0.1:8765/channels/{CHANNEL}/posts", {"authorization": f"bearer {TOKEN}"}, None, 3)
    assert resp.status == 200 and resp.headers["content-type"].startswith("application/json")


def test_mock_list_is_sorted_and_includes_replies(chat):
    data = body_of(chat.handle("GET", f"/channels/{CHANNEL}/posts", AUTH, None))
    ids = [p["id"] for p in data["posts"]]
    assert ids == ["p000", "p001", "p002", "r001", "p003", "p004"]  # (posted_at, id) の昇順
    assert data["posts"][3]["reply_to"] == "p000" and data["posts"][0]["reply_to"] is None
    assert set(data["posts"][0]) == {"id", "author", "posted_at", "text", "attachments", "reply_to"}
    assert isinstance(data["next"], str)


def test_mock_paging_with_after_and_limit(chat):
    first = body_of(chat.handle("GET", f"/channels/{CHANNEL}/posts?limit=4", AUTH, None))
    assert len(first["posts"]) == 4
    second = body_of(chat.handle("GET", f"/channels/{CHANNEL}/posts?after={first['next']}&limit=4", AUTH, None))
    assert [p["id"] for p in second["posts"]] == ["p003", "p004"]
    last = body_of(chat.handle("GET", f"/channels/{CHANNEL}/posts?after={second['next']}", AUTH, None))
    assert last == {"posts": [], "next": None}
    assert decode_cursor(second["next"]) == ("2027-04-12T09:00:04", "p004")


def test_mock_limit_default_and_max():
    many = MockChat(token=TOKEN, channel=CHANNEL, posts=make_posts(250))
    assert len(body_of(many.handle("GET", f"/channels/{CHANNEL}/posts", AUTH, None))["posts"]) == 50
    assert len(body_of(many.handle("GET", f"/channels/{CHANNEL}/posts?limit=9999", AUTH, None))["posts"]) == LIMIT_MAX


@pytest.mark.parametrize("query", ["limit=0", "limit=-1", "limit=abc", "limit=", "after=%%%", "after=bm90LWpzb24"])
def test_mock_400_for_bad_query(chat, query):
    assert chat.handle("GET", f"/channels/{CHANNEL}/posts?{query}", AUTH, None).status == 400


@pytest.mark.parametrize("method,url,status", [
    ("GET", "/channels/other/posts", 404), ("GET", "/channels", 404), ("GET", "/", 404),
    ("DELETE", f"/channels/{CHANNEL}/posts", 405), ("GET", "/direct/T-01", 405), ("POST", "/direct/", 404),
])
def test_mock_404_and_405(chat, method, url, status):
    assert chat.handle(method, url, AUTH, None).status == status


def test_mock_direct_records_author_and_text(chat):
    resp = chat.handle("POST", "/direct/T-01", AUTH, json.dumps({"text": "ご確認ください"}).encode())
    assert resp.status == 201 and body_of(resp) == {"id": "D-0001"}
    assert chat.direct == [("T-01", "ご確認ください")] and chat.thread == []


def test_mock_thread_reply_records_and_does_not_join_posts(chat):
    before = len(chat.posts)
    resp = chat.handle("POST", f"/channels/{CHANNEL}/posts", AUTH, json.dumps({"reply_to": "p001", "text": "文面"}).encode())
    assert resp.status == 201 and body_of(resp)["id"]
    assert chat.thread == [("p001", "文面")] and chat.direct == []
    assert len(chat.posts) == before  # 送った文面を、次の取得で返信として読み直さない


@pytest.mark.parametrize("url,body,status", [
    ("/direct/T-01", None, 400), ("/direct/T-01", b"{", 400), ("/direct/T-01", b'{"text": 1}', 400),
    ("/direct/T-01", b'{"text": ""}', 400), ("/direct/T-01", b'["x"]', 400),
    (f"/channels/{CHANNEL}/posts", b'{"text": "x"}', 400), (f"/channels/{CHANNEL}/posts", b'{"reply_to": 1, "text": "x"}', 400),
    (f"/channels/{CHANNEL}/posts", b'{"reply_to": "none", "text": "x"}', 404),
])
def test_mock_post_rejects_bad_body(chat, url, body, status):
    assert chat.handle("POST", url, AUTH, body).status == status
    assert chat.direct == [] and chat.thread == []


def test_mock_rate_limit_every_third_call(chat):
    chat.rate_limit_every, chat.retry_after = 3, 12
    statuses = [chat.handle("GET", f"/channels/{CHANNEL}/posts", AUTH, None) for _ in range(6)]
    assert [r.status for r in statuses] == [200, 200, 429, 200, 200, 429]
    assert statuses[2].headers["retry-after"] == "12"


def test_mock_delay_uses_replaceable_sleep():
    waited = []
    slow = MockChat(token=TOKEN, channel=CHANNEL, posts=[], delay_seconds=2.5, sleep=waited.append)
    assert slow.handle("GET", f"/channels/{CHANNEL}/posts", AUTH, None).status == 200 and waited == [2.5]


def test_make_server_refuses_other_hosts(chat):
    with pytest.raises(InputError, match="127.0.0.1"):
        make_server(chat, host="0.0.0.0", port=0)


def test_serve_needs_token():
    with pytest.raises(InputError, match=TOKEN_ENV):
        serve([], "", CHANNEL)
