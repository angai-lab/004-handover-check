"""模擬サーバを実際に待ち受けさせる試験。囲いの中では listen が拒否されるので、既定では外れる(実行は -m listen)。"""

import json
import threading

import pytest

from handover_check.fetch import HttpResponse, TransportError, UrllibClient, fetch_posts
from handover_check.mockserver import MockChat, make_server
from handover_check.model import Post

pytestmark = pytest.mark.listen

TOKEN = "test-token-not-real"  # 架空の値
CHANNEL = "daily-report"


class FakeState:
    def __init__(self):
        self.posts, self.cursor = {}, None

    def upsert_posts(self, posts):
        new = tuple(p.id for p in posts if p.id not in self.posts)
        edited = tuple(p.id for p in posts if p.id in self.posts and self.posts[p.id].text_hash != p.text_hash)
        self.posts.update({p.id: p for p in posts})
        return new, edited

    def get_cursor(self):
        return self.cursor

    def set_cursor(self, cursor):
        self.cursor = cursor


def make_posts(n):
    return [Post(f"p{i:03d}", "T-01", f"2027-04-12T09:00:{i:02d}", f"訪問日報 {i}") for i in range(n)]


@pytest.fixture
def running():
    """空いている番号(port=0)で立て、終わったら止める。"""
    started = []

    def start(chat):
        server = make_server(chat, "127.0.0.1", 0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        started.append((server, thread))
        return f"http://127.0.0.1:{server.server_address[1]}"

    yield start
    for server, thread in started:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def http_cfg(ws, base, extra=()):
    ws.edit_config('kind = "file"', 'kind = "http"')
    ws.edit_config('url = "http://127.0.0.1:8765"', f'url = "{base}"')
    for old, new in extra:
        ws.edit_config(old, new)
    return ws.load()


def test_fetch_over_real_http_with_paging_and_rate_limit(ws, running):
    chat = MockChat(token=TOKEN, channel=CHANNEL, posts=make_posts(12), rate_limit_every=3, retry_after=1)
    cfg = http_cfg(ws, running(chat), [("page_limit = 50", "page_limit = 5")])
    sleeps = []
    state = FakeState()
    result = fetch_posts(cfg, state, token=TOKEN, sleep=sleeps.append)
    assert result.fetched == 12 and not result.partial and len(state.posts) == 12
    assert sleeps and set(sleeps) == {1.0}


def test_wrong_token_over_real_http_is_401(running):
    base = running(MockChat(token=TOKEN, channel=CHANNEL))
    resp = UrllibClient().request("GET", f"{base}/channels/{CHANNEL}/posts", {"Authorization": "Bearer wrong"}, None, 5)
    assert isinstance(resp, HttpResponse) and resp.status == 401


def test_direct_and_thread_over_real_http(running):
    chat = MockChat(token=TOKEN, channel=CHANNEL, posts=make_posts(1))
    base = running(chat)
    headers = {"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"}
    client = UrllibClient()
    r1 = client.request("POST", f"{base}/direct/T-01", headers, json.dumps({"text": "文面1"}).encode(), 5)
    r2 = client.request("POST", f"{base}/channels/{CHANNEL}/posts", headers,
                        json.dumps({"reply_to": "p000", "text": "文面2"}).encode(), 5)
    assert (r1.status, r2.status) == (201, 201) and json.loads(r1.body)["id"]
    assert chat.direct == [("T-01", "文面1")] and chat.thread == [("p000", "文面2")]


def test_slow_server_times_out_and_fetch_ends_partial(ws, running):
    chat = MockChat(token=TOKEN, channel=CHANNEL, posts=make_posts(1), delay_seconds=1.5)
    base = running(chat)
    with pytest.raises(TransportError):
        UrllibClient().request("GET", f"{base}/channels/{CHANNEL}/posts", {"Authorization": f"Bearer {TOKEN}"}, None, 0.2)
    cfg = http_cfg(ws, base, [("timeout_seconds = 10", "timeout_seconds = 0.2"), ("retries = 3", "retries = 1")])
    result = fetch_posts(cfg, FakeState(), token=TOKEN, sleep=lambda s: None)
    assert result.partial and result.fetched == 0 and TOKEN not in result.reason


def test_nothing_listening_is_transport_error(running):
    base = running(MockChat(token=TOKEN, channel=CHANNEL))
    port = int(base.rsplit(":", 1)[1])
    # 立てたサーバとは別の、だれも待ち受けていない番号を使う(1 は特権の番号で、ふつう空いている)
    assert port != 1
    with pytest.raises(TransportError):
        UrllibClient().request("GET", "http://127.0.0.1:1/x", {}, None, 2)


def test_very_long_numbers_over_real_http_get_an_answer_and_no_traceback(running, capfd):
    # A15: 桁の多い数字で int() が落ちると、待ち受けでは応答が切れて標準エラーにスタックが出る。見せかけのソケットの
    # 試験(tests/test_fix_security.py)では分からない「実際の待ち受けでの見え方」を、ここで見る
    import http.client

    chat = MockChat(token=TOKEN, channel=CHANNEL, posts=make_posts(3))
    host, port = running(chat).removeprefix("http://").split(":")

    def ask(method, path, content_length=None):
        conn = http.client.HTTPConnection(host, int(port), timeout=5)
        try:
            conn.putrequest(method, path)
            conn.putheader("Authorization", f"Bearer {TOKEN}")
            if content_length is not None:
                conn.putheader("Content-Length", content_length)
            conn.endheaders()
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read().decode("utf-8"))
        finally:
            conn.close()

    status, payload = ask("POST", "/direct/T-01", "9" * 5000)
    assert status == 413 and "error" in payload
    status, payload = ask("GET", f"/channels/{CHANNEL}/posts?limit={'9' * 5000}")
    assert status == 200 and len(payload["posts"]) == 3
    # 直後のふつうの求めにも答える
    status, payload = ask("GET", f"/channels/{CHANNEL}/posts?limit=2")
    assert status == 200 and len(payload["posts"]) == 2
    assert "Traceback" not in capfd.readouterr().err
