"""査読(頑丈さの目)の指摘を直した所の試験。極端な数・日付・文字・壊れた応答でも、朝の一覧が出ること。

待ち受けは使わない(応答を並べた差し替え)。データはすべて架空。
"""

from __future__ import annotations

import http.client
import json
from datetime import date, timedelta

import pytest

from handover_check import cli, fetch as fetch_mod, parse as parse_mod, rules as rules_mod
from handover_check.bizdays import Calendar
from handover_check.config import ConfigError
from handover_check.fetch import (
    ConnectFailed, FetchConfigError, HttpResponse, TransportError, UrllibClient, fetch_posts, post_from_dict,
    read_posts_file,
)
from handover_check.model import NOTE_UNREADABLE_BLOCK, NOTE_UNREADABLE_REPORT, Post
from handover_check.parse import build_reports
from handover_check.rules import check_reports
from handover_check.state import State
from test_fetch import TOKEN, FakeState, Script, make_posts, page
from test_rules import AS_OF, make_ledgers

BIG = "9" * 5000
HEAD = "訪問日報 2027-04-24 担当:T-01\n"
BODY = "種別:定例\n状態:返事待ち\n内容:在庫を確認した。\n約束:{promise}\n引き継ぎ:{handover}\n"


def extra_post(text, pid="x001", reply_to=None, **over):
    item = {"id": pid, "author": "T-01", "posted_at": "2027-04-24T19:00:00", "text": text, "attachments": 0,
            "reply_to": reply_to}
    item.update(over)
    return item


def add_posts(dev, *items, raw=None):
    """開発用のデータの写しに、投稿を足す。raw は JSON の文字のまま足す1件(\\ud800 などを書くため)。"""
    data = json.loads(dev.posts_file.read_text(encoding="utf-8"))
    data["posts"].extend(items)
    text = json.dumps(data, ensure_ascii=False)
    if raw is not None:
        text = text[:text.rindex("]")] + "," + raw + "]}"
    dev.posts_file.write_text(text, encoding="utf-8")


def block(number="1", promise="なし", handover="次回予定 2027-04-30", items=None):
    extra = f"品目:{items}\n" if items else ""
    return f"■{number} 得意先:C-001\n" + BODY.format(promise=promise, handover=handover) + extra


# ---- 日報1本の中身で、全体を落とさない(§3.2、§5、C15) ----------------------------


@pytest.mark.parametrize("text", [
    HEAD + block(handover="次回予定 9999-12-31"),
    HEAD + block(promise="見積書を送る(期日 9999-12-31)"),
    HEAD + block(promise="見積書を送る(期日 0001-01-01)", handover="次回予定 0001-01-01"),
    HEAD + block(number="99999999999999999999"),
    HEAD + block(number=BIG),
    HEAD + "■1 得意先:C-001\n種別:商談\n状態:完了\n内容:見積を出した。\n品目:P-1001×" + BIG + "\n金額:見積 " + BIG + "円\n約束:なし\n引き継ぎ:なし\n",
    HEAD + "■1 得意先:C-001\n参照:T-02 ■" + BIG + "\n",
    "訪問日報 9999-12-31 担当:T-01\n" + block(),
], ids=["next-9999", "due-9999", "year-1", "number-20-digits", "number-5000-digits", "quantity-5000-digits",
        "reference-5000-digits", "report-date-9999"])
def test_extreme_values_in_one_report_do_not_stop_the_run(dev, text, capsys):
    add_posts(dev, extra_post(text))
    assert dev.run() == 0
    assert "Traceback" not in capsys.readouterr().err
    rows = dev.morning()
    assert len(rows) > 10  # ほかの日報の一覧は、いつもどおり出る
    # 2回めも落ちない(投稿は状態に写っている)
    assert dev.run() == 0


def test_far_dates_are_unreadable_not_crash(cfg):
    text = HEAD + block(promise="見積書を送る(期日 9999-12-31)", handover="次回予定 9999-12-31")
    result = build_reports([Post("p1", "T-01", "2027-04-23T19:00:00", text)], cfg)
    found = check_reports(result.reports, make_ledgers(), cfg, date(2027, 4, 26)).findings
    assert {(f.rule, f.outcome) for f in found} >= {("M06", "unreadable"), ("M07", "unreadable")}


def test_block_number_with_too_many_digits_is_unreadable_heading(cfg):
    for number in ("99999999999999999999", BIG, "1234567"):
        result = build_reports([Post("p1", "T-01", "2027-04-23T19:00:00", HEAD + block(number=number))], cfg)
        (b,) = result.reports[0].blocks
        assert b.number == 0 and b.unreadable


def test_reply_with_huge_block_number_is_rejected_not_crash(dev):
    add_posts(dev, extra_post(HEAD + block()), extra_post("訂正 ■" + BIG + "\n種別:定例\n", pid="x002", reply_to="x001",
                                                           posted_at="2027-04-24T19:30:00"))
    assert dev.run() == 0
    assert any("反映できなかった返信" in r["内容"] and "番号" in r["内容"] for r in dev.morning())


def test_lone_surrogate_in_text_and_id_does_not_stop_the_run(dev, capsys):
    raw = ('{"id": "x\\ud800y", "author": "T-01", "posted_at": "2027-04-23T19:00:00", '
           '"text": "訪問日報 2027-04-23 担当:T-01\\n■1 得意先:C-001\\n種別:定例\\n状態:完了\\n内容:絵文字が切れた\\ud83d\\n約束:なし\\n引き継ぎ:なし\\n", '
           '"attachments": 0, "reply_to": null}')
    add_posts(dev, raw=raw)
    assert dev.run() == 0 and dev.run() == 0
    assert "Traceback" not in capsys.readouterr().err
    with dev.state() as st:
        assert any("�" in p.id for p in st.all_posts())


def test_post_from_dict_replaces_lone_surrogates_and_caps_attachments():
    post = post_from_dict({"id": "p\ud800", "author": "T-01", "posted_at": "2027-04-12T18:05:00", "text": "a\udfffb",
                           "attachments": 10**40, "reply_to": "q\ud800"})
    assert (post.id, post.text, post.reply_to) == ("p�", "a�b", "q�")
    assert post.attachments == fetch_mod.MAX_ATTACHMENTS
    post.text.encode("utf-8")  # UTF-8 にできる


def test_huge_attachments_does_not_stop_the_run(dev):
    add_posts(dev, extra_post(HEAD + block(), attachments=10**40))
    assert dev.run() == 0


def test_unexpected_error_in_one_report_goes_to_supervisor_list(cfg, monkeypatch):
    real = parse_mod._read_report

    def flaky(post, cfg):
        if post.id == "bad":
            raise RuntimeError("本文の目印XYZ")
        return real(post, cfg)

    monkeypatch.setattr(parse_mod, "_read_report", flaky)
    posts = [Post("ok", "T-01", "2027-04-23T19:00:00", HEAD + block()),
             Post("bad", "T-02", "2027-04-23T19:01:00", HEAD.replace("T-01", "T-02") + block())]
    result = build_reports(posts, cfg)
    assert [r.post_id for r in result.reports] == ["ok"]
    (note,) = [n for n in result.notes if n.kind == NOTE_UNREADABLE_REPORT]
    assert note.post_id == "bad" and "XYZ" not in note.reason


def test_unexpected_error_in_one_block_goes_to_supervisor_list(cfg, monkeypatch):
    real = rules_mod._check_block

    def flaky(report, block, ledgers, cfg, out):
        real(report, block, ledgers, cfg, out)
        if block.number == 2:
            raise RuntimeError("本文の目印XYZ")

    monkeypatch.setattr(rules_mod, "_check_block", flaky)
    text = HEAD + "■1\n種別:定例\n" + "■2\n種別:定例\n"
    result = build_reports([Post("p1", "T-01", "2027-04-23T19:00:00", text)], cfg)
    checked = check_reports(result.reports, make_ledgers(), cfg, date(2027, 4, 26))
    assert {f.block for f in checked.findings if f.rule != "M01"} == {1}  # 途中まで出た ■2 の指摘は捨てる
    (note,) = [n for n in checked.notes if n.kind == NOTE_UNREADABLE_BLOCK]
    assert (note.post_id, note.block) == ("p1", 2) and "XYZ" not in note.reason


def test_main_last_resort_prints_kind_and_place_only(dev, monkeypatch, capsys):
    def boom(args):
        raise RuntimeError("本文の目印XYZ T-01")

    monkeypatch.setattr(cli, "cmd_run", boom)
    assert dev.run() == 1
    err = capsys.readouterr().err
    assert "RuntimeError" in err and "XYZ" not in err and "T-01" not in err and "Traceback" not in err


# ---- 営業日の数え方は、日数の差が大きくても1日ずつ回らない ------------------------


def test_bizdays_since_matches_day_by_day_count():
    holidays = frozenset({date(2027, 4, 29), date(2027, 5, 3), date(2027, 5, 8)})  # 最後は土曜(もともと休み)
    cal = Calendar(holidays)

    def slow(start, end):
        n, d = 0, start + timedelta(days=1)
        while d <= end:
            n += cal.is_bizday(d)
            d += timedelta(days=1)
        return n

    for s in range(0, 14):
        for length in (0, 1, 2, 5, 6, 7, 8, 13, 30, 61):
            start = date(2027, 4, 5) + timedelta(days=s)
            end = start + timedelta(days=length)
            assert cal.bizdays_since(start, end) == slow(start, end), (start, end)
    assert cal.bizdays_since(date(2027, 4, 20), date(2027, 4, 12)) == 0


def test_bizdays_since_handles_the_ends_of_the_calendar():
    cal = Calendar()
    assert cal.bizdays_since(date.max, date.max) == 0
    assert cal.bizdays_since(date.min, date.max) > 2_000_000
    assert cal.bizdays_since(date(2027, 4, 12), date.max) > 0


# ---- 取得: 終わらないページ送り(§2.2) ---------------------------------------------


class Endless:
    def __init__(self, nexts):
        self.nexts, self.calls = nexts, 0

    def request(self, method, url, headers, body, timeout):
        self.calls += 1
        if self.calls > 5000:
            raise AssertionError("終わらないページ送り")
        return HttpResponse(200, {}, json.dumps({"posts": [], "next": self.nexts(self.calls)}).encode())


@pytest.fixture
def http_cfg(ws):
    ws.edit_config('kind = "file"', 'kind = "http"')
    return ws.load()


def test_fetch_stops_on_ever_changing_cursor_with_empty_pages(http_cfg):
    client = Endless(lambda n: f"c{n}")
    result = fetch_posts(http_cfg, FakeState(), client=client, token=TOKEN, sleep=lambda s: None)
    assert result.partial and result.reason and client.calls <= fetch_mod.MAX_PAGES


def test_fetch_stops_on_cursor_cycle(http_cfg):
    client = Endless(lambda n: f"c{n % 2}")
    result = fetch_posts(http_cfg, FakeState(), client=client, token=TOKEN, sleep=lambda s: None)
    assert result.partial and client.calls < 10


def test_fetch_stops_after_page_limit_even_with_posts(http_cfg, monkeypatch):
    monkeypatch.setattr(fetch_mod, "MAX_PAGES", 5)
    posts = make_posts(20)
    client = Script(*[page(posts[i:i + 1], f"c{i}") for i in range(20)])
    state = FakeState()
    result = fetch_posts(http_cfg, state, client=client, token=TOKEN, sleep=lambda s: None)
    assert result.partial and len(client.calls) == 5 and result.fetched == 5 and len(state.posts) == 5


# ---- 取得: 壊れた応答(§2.2、§13) --------------------------------------------------


class _Opener:
    def __init__(self, error):
        self.error = error

    def open(self, req, timeout=None):
        raise self.error


@pytest.mark.parametrize("error", [
    http.client.IncompleteRead(b"x"), http.client.BadStatusLine("x"), http.client.InvalidURL("x"),
    UnicodeError("x"), http.client.RemoteDisconnected("x"), TimeoutError("x"),
])
def test_urllib_client_turns_broken_answers_into_transport_error(error):
    client = UrllibClient()
    client._opener = _Opener(error)
    with pytest.raises(TransportError) as e:
        client.request("GET", "http://127.0.0.1:8765/x", {}, None, 1)
    assert not isinstance(e.value, ConnectFailed)


def test_urllib_client_marks_refused_connection_as_not_connected():
    import urllib.error

    client = UrllibClient()
    client._opener = _Opener(urllib.error.URLError(ConnectionRefusedError(61, "refused")))
    with pytest.raises(ConnectFailed):
        client.request("POST", "http://127.0.0.1:8765/x", {}, b"{}", 1)


DEEP = b"[" * 200_000


def test_deeply_nested_json_on_first_page_is_config_error(http_cfg):
    with pytest.raises(FetchConfigError):
        fetch_posts(http_cfg, FakeState(), client=Script(HttpResponse(200, {}, DEEP)), token=TOKEN, sleep=lambda s: None)


def test_deeply_nested_posts_file_is_input_error(tmp_path):
    path = tmp_path / "posts.json"
    path.write_bytes(DEEP)
    with pytest.raises(FetchConfigError) as e:
        read_posts_file(path)
    assert "JSON" in str(e.value)


@pytest.mark.parametrize("body", [b"<html>gateway</html>", DEEP, b"\xff\xfe", b'["posts"]', b'{"posts": [], "next": 5}'])
def test_unreadable_answer_after_a_good_page_is_partial_not_config_error(http_cfg, body):
    # 1ページでも取れた後の読めない応答は、やり直してから「取得が途中」。取れた分で一覧を作れるようにする
    posts = make_posts(3)
    retries = http_cfg.source.retries
    client = Script(page(posts, "c1"), *[HttpResponse(200, {}, body)] * (retries + 1))
    state, sleeps = FakeState(), []
    result = fetch_posts(http_cfg, state, client=client, token=TOKEN, sleep=sleeps.append)
    assert result.partial and result.fetched == 3 and len(state.posts) == 3
    assert len(client.calls) == 1 + retries + 1
    assert "gateway" not in result.reason


def test_unreadable_answer_midway_recovers_on_retry(http_cfg):
    posts = make_posts(4)
    client = Script(page(posts[:2], "c1"), HttpResponse(200, {}, b"<html>"), page(posts[2:], None))
    result = fetch_posts(http_cfg, FakeState(), client=client, token=TOKEN, sleep=lambda s: None)
    assert not result.partial and result.fetched == 4


def test_run_writes_morning_list_when_second_page_is_not_json(dev, monkeypatch, capsys):
    posts = dev.posts()

    class Gateway:
        calls = 0

        def request(self, method, url, headers, body, timeout):
            Gateway.calls += 1
            if Gateway.calls == 1:
                return page(posts[:40], "c1")
            return HttpResponse(200, {}, b"<html>gateway</html>")

    dev.use_http(monkeypatch, Gateway())
    assert dev.run() == 2
    assert len(dev.morning()) > 5 and dev.run_log()["fetch"]["partial"] is True


# ---- 設定の url(§2.2、§15) ---------------------------------------------------------


def test_config_rejects_unparsable_url(ws):
    ws.edit_config('url = "http://127.0.0.1:8765"', 'url = "http://[bad"')
    with pytest.raises(ConfigError) as e:
        ws.load()
    assert "url" in str(e.value)


@pytest.mark.parametrize("kind", ["file", "http"])
def test_config_rejects_url_with_user_and_password(ws, kind):
    ws.edit_config('kind = "file"', f'kind = "{kind}"')
    ws.edit_config('url = "http://127.0.0.1:8765"', 'url = "http://user:PASSWORD1@127.0.0.1:8765"')
    with pytest.raises(ConfigError) as e:
        ws.load()
    assert "PASSWORD1" not in str(e.value) and "HANDOVER_TOKEN" in str(e.value)


# ---- 引数・設定・出力先の誤りは、日本語の直し方で止める(§8.1、§13、C15) ------------


@pytest.mark.parametrize("day", ["9999-12-31", "0001-01-01", "1999-12-31", "2101-01-01"])
def test_as_of_out_of_range_is_an_argument_error(dev, day, capsys):
    for argv in (["run", "--as-of", day], ["import-review", "--as-of", day], ["send", "--as-of", day],
                 ["measure", "--as-of", day, "--posts", str(dev.posts_file), "--truth", str(dev.dir / "truth.csv")]):
        with pytest.raises(SystemExit) as e:
            cli.main([argv[0], "--config", str(dev.config), *argv[1:]])
        assert e.value.code == 1
        assert "年" in capsys.readouterr().err
    assert not (dev.dir / "state").exists()  # 何も消さず、何も作らない


def test_send_now_out_of_range_is_an_argument_error(dev):
    with pytest.raises(SystemExit) as e:
        dev.cli("send", "--now", "9999-12-31T10:00")
    assert e.value.code == 1


@pytest.mark.parametrize("key,value", [
    ("h02_open_days", "99999999999"), ("h03_window_days", "99999999999"), ("h01_grace_bizdays", "99999999999"),
    ("h04_grace_bizdays", "99999999999"), ("days", "999999999999"), ("max_report_age_bizdays", "99999999999"),
    ("unanswered_bizdays", "99999999999"), ("h03_count", "99999999999999999999"),
])
def test_config_integers_have_an_upper_bound(dev, key, value, capsys):
    dev.set(key, value)
    if key in ("h02_open_days", "h03_window_days"):
        dev.set("days", "36500")  # 保持の日数との大小の検査より先に、上限で止まること
    assert dev.run() == 1
    err = capsys.readouterr().err
    assert key in err and "以下" in err and "Traceback" not in err


def test_output_path_that_is_a_file_stops_with_a_hint(dev, capsys):
    dev.replace('output = "out"', 'output = "posts.json"')
    assert dev.run() == 1
    err = capsys.readouterr().err
    assert "[paths] output" in err and "Traceback" not in err


def test_measure_out_that_is_a_file_stops_with_a_hint(dev, tmp_path, capsys):
    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")
    rc = dev.cli("measure", "--posts", str(dev.posts_file), "--truth", str(dev.dir / "truth.csv"), "--out", str(blocker))
    assert rc == 1 and "--out" in capsys.readouterr().err


def _truth_with(dev, tmp_path, old, new):
    text = (dev.dir / "truth.csv").read_text(encoding="utf-8-sig")
    assert old in text
    path = tmp_path / "truth.csv"
    path.write_text(text.replace(old, new, 1), encoding="utf-8-sig")
    return path


@pytest.mark.parametrize("day", ["9999-12-31", "0001-01-01"])
def test_truth_as_of_out_of_range_is_input_error(dev, tmp_path, day, capsys):
    rows = dev.truth()
    old = next(r["as_of"] for r in rows if r["as_of"])
    path = _truth_with(dev, tmp_path, old, day)
    rc = dev.cli("measure", "--posts", str(dev.posts_file), "--truth", str(path), "--out", str(tmp_path / "m"))
    err = capsys.readouterr().err
    assert rc == 1 and "as_of" in err and "Traceback" not in err


def test_truth_block_with_too_many_digits_is_input_error(dev, tmp_path, capsys):
    row = next(r for r in dev.truth() if r["block"])
    old = f'{row["post_id"]},{row["block"]},'
    path = _truth_with(dev, tmp_path, old, f'{row["post_id"]},{BIG},')
    rc = dev.cli("measure", "--posts", str(dev.posts_file), "--truth", str(path), "--out", str(tmp_path / "m"))
    assert rc == 1 and "block" in capsys.readouterr().err


# ---- 保持: 消した数に「送った記録」が入る ------------------------------------------


def test_purge_reports_sent_rows_and_posts_left(tmp_path):
    from test_routing import mk_finding, mk_report
    from handover_check.model import DEST_AUTHOR, Message, RouteDecision

    with State(tmp_path / "s.sqlite3") as st:
        f = mk_finding()
        report = mk_report()
        st.upsert_posts([Post("p1", "T-01", "2027-04-12T18:00:00", "x")])
        st.sync_findings([f], {f.ident: RouteDecision(f.ident, DEST_AUTHOR)}, [report], date(2027, 4, 13))
        st.record_sent(Message("p1", "T-01", report.date, "x", (f.ident,)), date(2027, 4, 13))
        assert tuple(st.purge(date(2027, 4, 14), 120)) == (0, 0, 0, 1)
        assert tuple(st.purge(date(2028, 4, 14), 120)) == (1, 1, 1, 0)
