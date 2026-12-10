"""待ち受けを使う通し(C01 の「待ち受けの通し」)。囲いの中では listen が拒否されるので、既定では外れる。

実行: .venv/bin/python -m pytest -q -m listen tests/test_e2e_listen.py
"""

from __future__ import annotations

import threading
from datetime import date

import pytest

from devdata import FIXTURES, TOKEN
from handover_check.mockserver import MockChat, make_server
from handover_check.model import ST_SENT

pytestmark = pytest.mark.listen


@pytest.fixture
def server(dev, monkeypatch):
    chat = MockChat(token=TOKEN, channel="daily-report", posts=list(dev.posts()))
    srv = make_server(chat, "127.0.0.1", 0)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    dev.replace('kind = "file"', 'kind = "http"')
    dev.replace('url = "http://127.0.0.1:8765"', f'url = "http://127.0.0.1:{srv.server_address[1]}"')
    monkeypatch.setenv("HANDOVER_TOKEN", TOKEN)
    yield chat
    srv.shutdown()
    srv.server_close()
    thread.join(timeout=5)


def test_C01_listen_fetch_all_pages_over_real_http_with_rate_limit(dev, server):
    server.rate_limit_every = 3
    server.retry_after = 0
    assert dev.run() == 0
    assert dev.run_log()["fetch"]["fetched"] == 102 and dev.run_log()["fetch"]["partial"] is False


def test_C01_listen_wrong_token_over_real_http_is_exit_1(dev, server, monkeypatch):
    monkeypatch.setenv("HANDOVER_TOKEN", "wrong-token-not-real")
    assert dev.run() == 1


def test_C01_listen_slow_server_ends_partial_and_does_not_send(dev, server):
    dev.set("timeout_seconds", "0.2")
    dev.set("retries", "0")
    server.delay_seconds = 1.0
    assert dev.run() == 2
    assert "取得が途中" in dev.morning_md()
    assert dev.send("2027-04-26T10:00") == 2
    assert server.direct == []


def test_e2e_listen_run_import_send_over_real_http(dev, server):
    dev.relaxed()
    dev.replace('mode = "dry_run"', 'mode = "send"')
    dev.open_gate()
    d27 = date(2027, 4, 27)
    assert dev.run(d27) == 0 and dev.import_review(d27, FIXTURES / "review-result.json") == 0
    assert dev.unlock() == 0
    assert dev.send("2027-04-27T10:00", d27) == 0
    sent_reports = {r.ident[0] for r in dev.records(ST_SENT)}
    assert sent_reports and len(server.direct) == len(sent_reports)
    assert dev.send("2027-04-27T10:05", d27) == 0
    assert len(server.direct) == len(sent_reports)  # 二重に送らない
