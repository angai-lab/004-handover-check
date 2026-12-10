"""文面と送信(§8.5)。待ち受けは使わず、応答を並べた差し替えで確かめる。データはすべて架空。"""

import inspect
import json
from dataclasses import replace
from datetime import date, datetime

import pytest

from handover_check import routing, send as send_mod
from handover_check.bizdays import Calendar
from handover_check.fetch import ConnectFailed, FetchConfigError, HttpResponse, TransportError
from handover_check.ledgers import Ledgers, Visit
from handover_check.model import (
    DEST_AUTHOR,
    DEST_SUPERVISOR,
    EXIT_HELD,
    EXIT_LIMIT,
    EXIT_LOCKED,
    EXIT_OK,
    EXIT_PARTIAL,
    OUTCOME_UNREADABLE,
    ST_PENDING,
    ST_SENT,
    ST_SUPERVISOR,
    InputError,
    ReviewResult,
    RouteDecision,
)
from handover_check.send import NO_LINE, plan_messages, send
from handover_check.state import State
from test_routing import MON, PLAIN, TUE, a0, mk_block, mk_cfg, mk_finding, mk_report, open_gate

WED = date(2027, 4, 14)
NOON = datetime(2027, 4, 13, 12, 0)
TOKEN = "test-token-not-real"


class FakeClient:
    """応答を並べた差し替え。None は「つながらない」。並びが尽きたら 201。"""

    def __init__(self, *statuses):
        self.statuses = list(statuses)
        self.calls = []

    def request(self, method, url, headers, body, timeout):
        self.calls.append((method, url, dict(headers), json.loads(body.decode("utf-8"))))
        status = self.statuses.pop(0) if self.statuses else 201
        if status is None:
            raise TransportError("応答が来ない")
        if isinstance(status, type):
            raise ConnectFailed("つながらない")
        return HttpResponse(status, {}, b'{"id": "m1"}')


def ledgers(authors=("T-01", "T-02", "T-03"), day=TUE, holidays=()):
    visits = tuple(Visit(day, a, "C-001") for a in authors)
    return Ledgers({}, {}, visits, (), (), Calendar(frozenset(holidays)))


@pytest.fixture
def st(tmp_path):
    with State(tmp_path / "state.sqlite3") as s:
        s.unlock()
        yield s


@pytest.fixture
def out(tmp_path):
    return tmp_path / "out" / "2027-04-13"


def setup(st, cfg, n_reports=2, **delivery):
    """日報 n 本に書き漏れを1件ずつ。pending にして、文面を作る。"""
    c = mk_cfg(cfg, **{"mode": "send", **delivery})
    reports = [mk_report(f"p{i}", author=f"T-{i:02d}") for i in range(1, n_reports + 1)]
    findings = [mk_finding(post_id=r.post_id) for r in reports]
    st.sync_findings(findings, {f.ident: RouteDecision(f.ident, DEST_AUTHOR) for f in findings}, reports, TUE)
    return c, reports, findings, plan_messages(findings, reports, c)


def files(folder):
    return sorted(p.name for p in folder.iterdir()) if folder.exists() else []


# ---- 文面(§8.5) ----


def test_message_text_follows_template(cfg):
    c = mk_cfg(cfg)
    f6 = mk_finding()
    f3 = mk_finding(rule="M03", field="約束", lines=())
    f2 = mk_finding(block=2, rule="M07", field="約束", lines=("約束:サンプルを届ける", "約束:見積を送る"))
    report = mk_report(blocks=[mk_block(1, PLAIN), mk_block(2, PLAIN, "C-002")])
    (m,) = plan_messages([f2, f6, f3], [report], c)
    assert m.post_id == "p1" and m.author == "T-01" and m.report_date == MON
    assert m.idents == (f3.ident, f6.ident, f2.ident)  # (ブロック, 規則, 欄) の順
    assert m.text == (
        "2027-04-12 の訪問日報について、次にその得意先へ行く人が読むときに、分かりにくい所がありました。\n"
        "■1 の「約束」: この欄が見当たりません\n"
        f"  いまの行: {NO_LINE}\n"
        "■1 の「引き継ぎ」: 次回予定の日付か、次回未定の理由が見当たりません\n"
        "  いまの行: 引き継ぎ:先方の返事を待つ\n"
        "■2 の「約束」: 約束の期日が見当たりません\n"
        "  いまの行: 約束:サンプルを届ける / 約束:見積を送る\n"
        "直すときは、日報と同じスレッドに「訂正 ■番号」と返信してください。2行目から、そのブロックの欄をまとめて書きます。\n"
        "この内容が違うときは、「誤り ■番号 欄の名前」と返信してください。主任が確かめます。\n"
    )


def test_one_message_per_report_sorted_by_post_id(cfg):
    c = mk_cfg(cfg)
    reports = [mk_report("p2", author="T-02"), mk_report("p1")]
    fs = [mk_finding(post_id="p2"), mk_finding(post_id="p1"), mk_finding(post_id="p2", rule="M03", field="約束")]
    ms = plan_messages(fs + fs, reports, c)  # 同じ指摘が2回渡されても1回
    assert [(m.post_id, m.author, len(m.idents)) for m in ms] == [("p1", "T-01", 1), ("p2", "T-02", 2)]


def test_braces_in_quoted_line_do_not_break_or_expand(cfg):
    c = mk_cfg(cfg)
    f = mk_finding(lines=("引き継ぎ:{field} と {0} と {description} を待つ }{",))
    (m,) = plan_messages([f], [mk_report()], c)
    assert "いまの行: 引き継ぎ:{field} と {0} と {description} を待つ }{" in m.text


def test_plan_skips_non_candidates_and_unknown_reports(cfg):
    c = mk_cfg(cfg)
    fs = [mk_finding(outcome=OUTCOME_UNREADABLE), mk_finding(post_id="p9")]
    assert plan_messages(fs, [mk_report()], c) == []


def test_missing_rule_description_is_an_input_error(cfg):
    c = replace(mk_cfg(cfg), messages=replace(cfg.messages, rules={}))
    with pytest.raises(InputError, match=r"\[messages.rules\].*M06"):
        plan_messages([mk_finding()], [mk_report()], c)


def test_message_has_no_evaluation_or_deadline_words(cfg):
    (m,) = plan_messages([mk_finding()], [mk_report()], mk_cfg(cfg))
    assert not [w for w in cfg.messages.forbidden_words if w in m.text]


def test_ai_result_never_reaches_author_message(cfg):
    # §7.4 の末尾: AI の結果は本人あての中身に使わない。文面を作る入口は、下読みの結果を受け取らない
    assert not {"reviews", "review", "results"} & set(inspect.signature(plan_messages).parameters)
    assert "review" not in inspect.getsource(send_mod).replace("require_review", "")
    c = mk_cfg(cfg)
    report = mk_report()
    f = mk_finding()
    marker = "下読みだけが書いた言い回し"
    reviews = [
        a0(report, 1, "なし"),
        ReviewResult(f"p1#1#{report.block(1).text_hash8}#A1", "A1", "p1", 1, choice="足りない", quote=marker),
    ]
    decisions = routing.decide([f], [report], reviews, open_gate(), c, TUE, False, calendar=Calendar())
    assert decisions[f.ident].dest == DEST_AUTHOR
    without = plan_messages([f], [report], c)
    assert marker not in without[0].text and "足りない" not in without[0].text
    # 下読みが違っても(あり → 主任あて)、文面そのものは下読みに左右されない。変わるのは送るかどうかだけ
    moved = routing.decide([f], [report], [a0(report, 1, "あり")], open_gate(), c, TUE, False, calendar=Calendar())
    assert moved[f.ident].dest == DEST_SUPERVISOR
    assert plan_messages([f], [report], c) == without


# ---- 動作(stop / dry_run / 鍵) ----


def test_dry_run_writes_only_dryrun_files(cfg, st, out):
    c, _, findings, ms = setup(st, cfg, mode="dry_run")
    client = FakeClient()
    r = send(ms, c, st, ledgers(), TUE, NOON, out, client=client, token=TOKEN)
    assert (r.mode, r.written, r.sent, r.exit_code) == ("dry_run", 2, 0, EXIT_OK)
    assert files(out / "dryrun") == ["p1.txt", "p2.txt"]
    assert (out / "dryrun" / "p1.txt").read_text(encoding="utf-8") == ms[0].text
    assert not (out / "outbox").exists() and client.calls == []
    assert {x.status for x in st.records()} == {ST_PENDING} and st.sent_count("p1") == 0


def test_dry_run_ignores_window_and_needs_no_token(cfg, st, out, monkeypatch):
    monkeypatch.delenv("HANDOVER_TOKEN", raising=False)
    c, _, _, ms = setup(st, cfg, mode="dry_run")
    r = send(ms, c, st, ledgers(authors=()), TUE, datetime(2027, 4, 17, 23, 0), out)
    assert r.written == 2 and r.exit_code == EXIT_OK


def test_stop_does_nothing(cfg, st, out):
    c, _, _, ms = setup(st, cfg, mode="stop")
    client = FakeClient()
    r = send(ms, c, st, ledgers(), TUE, NOON, out, client=client, token=TOKEN)
    assert (r.mode, r.sent, r.written, r.exit_code) == ("stop", 0, 0, EXIT_OK)
    assert not out.exists() and client.calls == []


@pytest.mark.parametrize("mode", ["send", "dry_run", "stop"])
def test_locked_state_forces_dry_run_and_exit_5(cfg, tmp_path, out, mode):
    with State(tmp_path / "fresh.sqlite3") as st:  # 作ったばかり = 鍵がかかっている
        c, _, _, ms = setup(st, cfg, mode=mode)
        client = FakeClient()
        r = send(ms, c, st, ledgers(), TUE, NOON, out, client=client, token=TOKEN)
        assert (r.mode, r.written, r.sent, r.exit_code) == ("dry_run", 2, 0, EXIT_LOCKED)
        assert client.calls == [] and not (out / "outbox").exists()
        assert files(out / "dryrun") == ["p1.txt", "p2.txt"]
        assert {x.status for x in st.records()} == {ST_PENDING}
        st.unlock()
        if mode == "send":
            assert send(ms, c, st, ledgers(), TUE, NOON, out, client=client, token=TOKEN).sent == 2


# ---- 送信 ----


def test_send_direct(cfg, st, out):
    c, _, findings, ms = setup(st, cfg)
    client = FakeClient()
    r = send(ms, c, st, ledgers(), TUE, NOON, out, client=client, token=TOKEN)
    assert (r.mode, r.sent, r.held, r.failed, r.exit_code) == ("send", 2, 0, False, EXIT_OK)
    assert [(m, u) for m, u, _, _ in client.calls] == [
        ("POST", "http://127.0.0.1:8765/direct/T-01"), ("POST", "http://127.0.0.1:8765/direct/T-02")]
    assert client.calls[0][2]["Authorization"] == f"Bearer {TOKEN}"
    assert client.calls[0][3] == {"text": ms[0].text}
    assert files(out / "outbox") == ["p1-1.txt", "p2-1.txt"]
    assert (out / "outbox" / "p1-1.txt").read_text(encoding="utf-8") == ms[0].text
    assert not (out / "dryrun").exists()
    recs = st.records()
    assert {x.status for x in recs} == {ST_SENT} and {x.sent_on for x in recs} == {TUE}


def test_send_thread_replies_to_the_report(cfg, st, out):
    c, _, _, ms = setup(st, cfg, n_reports=1, channel="thread")
    client = FakeClient()
    assert send(ms, c, st, ledgers(), TUE, NOON, out, client=client, token=TOKEN).sent == 1
    method, url, _, body = client.calls[0]
    assert (method, url) == ("POST", "http://127.0.0.1:8765/channels/daily-report/posts")
    assert body == {"reply_to": "p1", "text": ms[0].text}


def test_token_comes_from_environment_and_is_required(cfg, st, out, monkeypatch, capsys):
    c, _, _, ms = setup(st, cfg, n_reports=1)
    monkeypatch.delenv("HANDOVER_TOKEN", raising=False)
    with pytest.raises(FetchConfigError, match="HANDOVER_TOKEN"):
        send(ms, c, st, ledgers(), TUE, NOON, out, client=FakeClient())
    monkeypatch.setenv("HANDOVER_TOKEN", "env-token-not-real")
    client = FakeClient()
    assert send(ms, c, st, ledgers(), TUE, NOON, out, client=client).sent == 1
    assert client.calls[0][2]["Authorization"] == "Bearer env-token-not-real"
    # トークンと本文を画面に出さない
    printed = capsys.readouterr()
    assert printed.out == "" and printed.err == ""
    assert "env-token-not-real" not in (out / "outbox" / "p1-1.txt").read_text(encoding="utf-8")


@pytest.mark.parametrize("now,ok", [
    (datetime(2027, 4, 13, 8, 59), False), (datetime(2027, 4, 13, 9, 0), True),
    (datetime(2027, 4, 13, 16, 59), True), (datetime(2027, 4, 13, 17, 0), False),
])
def test_hold_outside_delivery_window(cfg, st, out, now, ok):
    c, _, _, ms = setup(st, cfg)
    client = FakeClient()
    r = send(ms, c, st, ledgers(), TUE, now, out, client=client, token=TOKEN)
    if ok:
        assert (r.sent, r.held, r.exit_code) == (2, 0, EXIT_OK)
    else:
        assert (r.sent, r.held, r.exit_code) == (0, 2, EXIT_HELD)
        assert client.calls == [] and not (out / "outbox").exists()
        assert {x.status for x in st.records()} == {ST_PENDING}


@pytest.mark.parametrize("now,holidays", [
    (datetime(2027, 4, 17, 12, 0), ()),                  # 土曜
    (datetime(2027, 4, 13, 12, 0), (date(2027, 4, 13),)),  # 休業日の表にある日
])
def test_hold_on_non_business_day(cfg, st, out, now, holidays):
    c, _, _, ms = setup(st, cfg)
    client = FakeClient()
    r = send(ms, c, st, ledgers(day=now.date(), holidays=holidays), TUE, now, out, client=client, token=TOKEN)
    assert (r.sent, r.held, r.exit_code) == (0, 2, EXIT_HELD) and client.calls == []


def test_hold_only_the_author_not_on_visit_plan_that_day(cfg, st, out):
    c, _, findings, ms = setup(st, cfg)
    client = FakeClient()
    r = send(ms, c, st, ledgers(authors=("T-02",)), TUE, NOON, out, client=client, token=TOKEN)
    assert (r.sent, r.held, r.exit_code) == (1, 1, EXIT_HELD)
    assert [u for _, u, _, _ in client.calls] == ["http://127.0.0.1:8765/direct/T-02"]
    status = {x.ident[0]: x.status for x in st.records()}
    assert status == {"p1": ST_PENDING, "p2": ST_SENT}
    # 予定表は --now の日付で見る(前の日に載っていても出さない)
    r = send(ms, c, st, ledgers(authors=("T-01",), day=MON), TUE, NOON, out, client=client, token=TOKEN)
    assert (r.sent, r.held) == (0, 1)
    # 次の日に予定表に載っていれば、残りだけ出る
    r = send(ms, c, st, ledgers(authors=("T-01",), day=WED), WED, datetime(2027, 4, 14, 10, 0), out, client=client, token=TOKEN)
    assert (r.sent, r.held, r.exit_code) == (1, 0, EXIT_OK)
    assert len(client.calls) == 2


def test_never_sends_the_same_finding_twice(cfg, st, out):
    c, _, _, ms = setup(st, cfg)
    client = FakeClient()
    send(ms, c, st, ledgers(), TUE, NOON, out, client=client, token=TOKEN)
    again = send(ms, c, st, ledgers(), TUE, NOON, out, client=client, token=TOKEN)
    assert (again.sent, again.held, again.exit_code) == (0, 0, EXIT_OK)
    assert len(client.calls) == 2 and files(out / "outbox") == ["p1-1.txt", "p2-1.txt"]
    assert st.sent_count("p1") == 1


def test_message_with_an_already_sent_finding_is_not_sent(cfg, st, out):
    # 古い材料で作った文面(送った指摘が混ざる)は、まるごと出さない
    c, reports, findings, ms = setup(st, cfg, n_reports=1)
    client = FakeClient()
    send(ms, c, st, ledgers(), TUE, NOON, out, client=client, token=TOKEN)
    extra = mk_finding(post_id="p1", rule="M03", field="約束")
    both = findings + [extra]
    st.sync_findings(both, {f.ident: RouteDecision(f.ident, DEST_AUTHOR) for f in both}, reports, WED)
    stale = plan_messages(both, reports, c)
    assert send(stale, c, st, ledgers(), TUE, NOON, out, client=client, token=TOKEN).sent == 0
    fresh = plan_messages([extra], reports, c)
    assert send(fresh, c, st, ledgers(), TUE, NOON, out, client=client, token=TOKEN).sent == 1
    assert files(out / "outbox") == ["p1-1.txt", "p1-2.txt"]


def test_message_for_a_different_recipient_is_not_sent(cfg, st, out):
    c, _, _, ms = setup(st, cfg, n_reports=1)
    client = FakeClient()
    wrong = [replace(ms[0], author="T-02")]
    assert send(wrong, c, st, ledgers(), TUE, NOON, out, client=client, token=TOKEN).sent == 0
    assert client.calls == []


def test_lifetime_limit_per_report_moves_the_rest_to_supervisor(cfg, st, out):
    c, reports, findings, ms = setup(st, cfg, n_reports=1)  # 見本の上限は 2 通
    client = FakeClient()
    send(ms, c, st, ledgers(), TUE, NOON, out, client=client, token=TOKEN)
    second = mk_finding(post_id="p1", rule="M03", field="約束")
    third = mk_finding(post_id="p1", rule="M07", field="約束")
    for i, f in enumerate([second, third]):
        now_all = findings + [second] + ([third] if i else [])
        st.sync_findings(now_all, {x.ident: RouteDecision(x.ident, DEST_AUTHOR) for x in now_all}, reports, WED)
        r = send(plan_messages([f], reports, c), c, st, ledgers(), TUE, NOON, out, client=client, token=TOKEN)
    assert (r.sent, r.to_supervisor, r.exit_code) == (0, 1, EXIT_OK)
    assert len(client.calls) == 2 and files(out / "outbox") == ["p1-1.txt", "p1-2.txt"]
    status = {x.ident[2]: x.status for x in st.records()}
    assert status == {"M06": ST_SENT, "M03": ST_SENT, "M07": ST_SUPERVISOR}
    assert st.recipient(third.ident) is None


def test_run_limit_sends_nothing_and_exits_4(cfg, st, out):
    c, _, _, ms = setup(st, cfg, n_reports=3, max_messages_per_run=2)
    client = FakeClient()
    r = send(ms, c, st, ledgers(), TUE, NOON, out, client=client, token=TOKEN)
    assert (r.sent, r.exit_code) == (0, EXIT_LIMIT)
    assert client.calls == [] and not (out / "outbox").exists()
    assert {x.status for x in st.records()} == {ST_PENDING}
    # ちょうど上限なら出す
    c3 = mk_cfg(cfg, mode="send", max_messages_per_run=3)
    assert send(ms, c3, st, ledgers(), TUE, NOON, out, client=client, token=TOKEN).sent == 3


class Refused:
    """つながる前の失敗(相手に届いていない、と言える)。FakeClient の並びに置く印。"""


@pytest.mark.parametrize("bad", [500, 503, None])
def test_uncertain_failure_is_pinned_to_supervisor_and_never_resent(cfg, st, out, bad):
    # 応答が切れた(None)・5xx は、相手が受け取った後かもしれない。pending に残すと同じ文面が二度届く(§8.5)
    c, _, _, ms = setup(st, cfg, n_reports=3)
    client = FakeClient(201, bad)
    r = send(ms, c, st, ledgers(), TUE, NOON, out, client=client, token=TOKEN)
    assert (r.sent, r.failed, r.exit_code) == (1, True, EXIT_PARTIAL)
    assert len(client.calls) == 2  # 失敗した所で止める。やり直さない
    by_post = {x.ident[0]: (x.status, x.pin) for x in st.records()}
    assert by_post == {"p1": (ST_SENT, ""), "p2": (ST_SUPERVISOR, "uncertain"), "p3": (ST_PENDING, "")}
    assert st.sent_count("p2") == 1 and st.recipient(ms[1].idents[0]) is None
    again = send(ms, c, st, ledgers(), TUE, NOON, out, client=client, token=TOKEN)
    assert (again.sent, again.failed, again.exit_code) == (1, False, EXIT_OK)
    assert [u.rsplit("/", 1)[1] for _, u, _, _ in client.calls[2:]] == ["T-03"]
    assert files(out / "outbox") == ["p1-1.txt", "p3-1.txt"]


@pytest.mark.parametrize("bad", [400, 429, 302, Refused])
def test_failure_midway_records_what_was_sent_and_next_run_sends_the_rest(cfg, st, out, bad):
    # 届いていないと言える失敗(断られた・つながらなかった)は、次の実行で残りを送る
    c, _, _, ms = setup(st, cfg, n_reports=3)
    client = FakeClient(201, bad)
    r = send(ms, c, st, ledgers(), TUE, NOON, out, client=client, token=TOKEN)
    assert (r.sent, r.failed, r.exit_code) == (1, True, EXIT_PARTIAL)
    assert len(client.calls) == 2  # 失敗した所で止める。やり直さない
    assert files(out / "outbox") == ["p1-1.txt"]
    assert {x.ident[0]: x.status for x in st.records()} == {"p1": ST_SENT, "p2": ST_PENDING, "p3": ST_PENDING}
    again = send(ms, c, st, ledgers(), TUE, NOON, out, client=client, token=TOKEN)
    assert (again.sent, again.failed, again.exit_code) == (2, False, EXIT_OK)
    assert [u.rsplit("/", 1)[1] for _, u, _, _ in client.calls[2:]] == ["T-02", "T-03"]
    assert files(out / "outbox") == ["p1-1.txt", "p2-1.txt", "p3-1.txt"]


@pytest.mark.parametrize("status", [401, 404])
def test_auth_or_address_error_before_anything_is_sent_is_an_input_error(cfg, st, out, status):
    c, _, _, ms = setup(st, cfg)
    with pytest.raises(FetchConfigError) as e:
        send(ms, c, st, ledgers(), TUE, NOON, out, client=FakeClient(status), token=TOKEN)
    assert TOKEN not in str(e.value) and "HANDOVER_TOKEN" in str(e.value)
    assert {x.status for x in st.records()} == {ST_PENDING}


def test_auth_error_after_some_were_sent_is_a_partial_failure(cfg, st, out):
    c, _, _, ms = setup(st, cfg)
    r = send(ms, c, st, ledgers(), TUE, NOON, out, client=FakeClient(201, 401), token=TOKEN)
    assert (r.sent, r.exit_code) == (1, EXIT_PARTIAL)


def test_empty_url_is_an_input_error(cfg, st, out):
    c, _, _, ms = setup(st, cfg)
    c = replace(c, source=replace(c.source, url=""))
    with pytest.raises(InputError, match=r"\[source\] url"):
        send(ms, c, st, ledgers(), TUE, NOON, out, client=FakeClient(), token=TOKEN)


def test_post_id_cannot_escape_output_folder(cfg, st, out):
    c = mk_cfg(cfg, mode="dry_run")
    report = mk_report("../../evil")
    f = mk_finding(post_id="../../evil")
    ms = plan_messages([f], [report], c)
    send(ms, c, st, ledgers(), TUE, NOON, out, client=FakeClient(), token=TOKEN)
    (name,) = files(out / "dryrun")
    assert "/" not in name and not name.startswith(".") and name.endswith(".txt")
    assert files(out) == ["dryrun"] and files(out.parent) == [out.name]


def test_no_messages_is_ok(cfg, st, out):
    c = mk_cfg(cfg, mode="send")
    r = send([], c, st, ledgers(), TUE, NOON, out, client=FakeClient(), token=TOKEN)
    assert (r.sent, r.held, r.exit_code) == (0, 0, EXIT_OK)
