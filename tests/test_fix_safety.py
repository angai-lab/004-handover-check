"""査読(安全の目)の指摘を直した所の試験。「本人に二度送らない・迷ったら主任」を、入口(cli.main)から確かめる。

待ち受けは使わない(MockChat と、応答を並べた差し替え)。データはすべて架空。
"""

from __future__ import annotations

import json
import re
import unicodedata

import pytest

from handover_check import cli
from handover_check.fetch import ConnectFailed, HttpResponse, TransportError
from handover_check.model import EXIT_INPUT, EXIT_LOCKED, EXIT_OK, EXIT_PARTIAL, ST_PENDING, ST_SENT, ST_SUPERVISOR
from handover_check.state import PIN_REAPPEARED, PIN_UNCERTAIN, State
from test_e2e import Scenario, post

GAP = "■1 得意先:C-001\n種別:定例\n内容:在庫を確認した。\n約束:なし\n引き継ぎ:なし\n"
FIX = "訂正 ■1\n種別:定例\n状態:完了\n内容:在庫を確認した。\n約束:なし\n引き継ぎ:なし\n"
BREAK = "訂正 ■1\n種別:定例\n内容:在庫を確認した。\n約束:なし\n引き継ぎ:なし\n"
K_STATUS = ("r1", 1, "M03", "状態", "gap")
D13, D14, D16 = "2027-04-13", "2027-04-14", "2027-04-16"


def rep(body, day="2027-04-12", who="T-01"):
    return f"訪問日報 {day} 担当:{who}\n" + body


def report_post(body=GAP, pid="r1", who="T-01", at="2027-04-12T17:30:00", day="2027-04-12"):
    return post(pid, who, at, rep(body, day, who))


def run_with(s, day, a0=lambda r: "なし"):
    """run → 下読みの結果を作って取り込む。a0 は A0 の依頼ごとの答え(語、または結果の並び)。"""
    assert s.cli("run", "--as-of", day) == 0
    requests = json.loads((s.out(day) / "review-request.json").read_text(encoding="utf-8"))["requests"]
    results = []
    for r in requests:
        if r["aspect"] == "A3":
            results.append({"request_id": r["request_id"], "kind": "判断できない", "next_step": "判断できない", "quote": ""})
        elif r["aspect"] == "A0":
            answer = a0(r)
            results.extend(answer if isinstance(answer, list) else [{"request_id": r["request_id"], "choice": answer, "quote": ""}])
        else:
            choice = "続けられる" if r["aspect"] == "A1" else "漏れなし"
            results.append({"request_id": r["request_id"], "choice": choice, "quote": ""})
    (s.out(day) / "review-result.json").write_text(json.dumps({"results": results}, ensure_ascii=False), encoding="utf-8")
    assert s.cli("import-review", "--as-of", day) == 0
    return requests


def send(s, day=D13, now=None):
    return s.cli("send", "--as-of", day, "--now", now or f"{day}T10:00")


def ready(ws, monkeypatch, *posts):
    s = Scenario(ws, monkeypatch)
    s.publish(*(posts or (report_post(),)))
    run_with(s, D13)
    assert s.cli("unlock") == 0
    return s


def statuses(s):
    return {ident: r.status for ident, r in s.status().items()}


# ---- 届いたか分からない失敗では、再送しない(§8.5、C08) ---------------------------


class Flaky:
    """相手には届けるが、決めた回の応答を返さずに切る差し替え。"""

    def __init__(self, chat, fail=(1,), error=TransportError("応答の前に切れた"), status=None):
        self.chat, self.fail, self.error, self.status, self.n = chat, set(fail), error, status, 0

    def request(self, method, url, headers, body, timeout=0):
        self.n += 1
        if self.n in self.fail and isinstance(self.error, ConnectFailed):
            raise self.error  # つながっていないので、相手には届いていない
        resp = self.chat.request(method, url, headers, body, timeout)
        if self.n in self.fail:
            if self.status is not None:
                return HttpResponse(self.status, {}, b"{}")
            raise self.error
        return resp


def test_timeout_after_delivery_is_not_resent(ws, monkeypatch):
    s = ready(ws, monkeypatch)
    monkeypatch.setattr(cli, "HTTP_CLIENT", Flaky(s.chat))
    assert send(s) == EXIT_PARTIAL
    record = s.status()[K_STATUS]
    assert (record.status, record.pin) == (ST_SUPERVISOR, PIN_UNCERTAIN)
    assert send(s, now=f"{D13}T10:05") == EXIT_OK
    assert len(s.chat.direct) == 1  # 2通めは出ない
    # 朝の一覧に「届いたか分からない」と出る。次の点検でも本人あてに戻らない
    run_with(s, D13)
    assert "届いたか分からない" in s.morning(D13)
    assert s.status()[K_STATUS].status == ST_SUPERVISOR
    assert send(s, now=f"{D13}T10:10") == EXIT_OK and len(s.chat.direct) == 1


def test_5xx_after_delivery_is_not_resent(ws, monkeypatch):
    s = ready(ws, monkeypatch)
    monkeypatch.setattr(cli, "HTTP_CLIENT", Flaky(s.chat, status=502))
    assert send(s) == EXIT_PARTIAL
    assert s.status()[K_STATUS].pin == PIN_UNCERTAIN
    assert send(s, now=f"{D13}T10:05") == EXIT_OK and len(s.chat.direct) == 1


def test_uncertain_failure_counts_toward_report_cap(ws, monkeypatch):
    s = ready(ws, monkeypatch)
    monkeypatch.setattr(cli, "HTTP_CLIENT", Flaky(s.chat))
    send(s)
    with State(s.cfg.paths.state) as st:
        assert st.sent_count("r1") == 1  # 届いたかもしれない通は、通数に数える(送りすぎない側)


def test_refused_connection_is_sent_next_time(ws, monkeypatch):
    # 確実に届いていない失敗(接続の拒否)は、次の実行で残りを送る(§8.5)
    s = ready(ws, monkeypatch)
    monkeypatch.setattr(cli, "HTTP_CLIENT", Flaky(s.chat, error=ConnectFailed("つながらない")))
    assert send(s) == EXIT_PARTIAL
    assert s.status()[K_STATUS].status == ST_PENDING and s.chat.direct == []
    assert send(s, now=f"{D13}T10:05") == EXIT_OK
    assert len(s.chat.direct) == 1 and s.status()[K_STATUS].status == ST_SENT


def test_4xx_is_sent_next_time(ws, monkeypatch):
    s = ready(ws, monkeypatch, report_post(), report_post(pid="r2", day="2027-04-13", at="2027-04-13T08:00:00"))

    class Reject:
        n = 0

        def request(self, method, url, headers, body, timeout=0):
            Reject.n += 1
            if Reject.n == 2:
                return HttpResponse(400, {}, b"{}")  # 受け取りを断られた(届いていない)
            return s.chat.request(method, url, headers, body, timeout)

    monkeypatch.setattr(cli, "HTTP_CLIENT", Reject())
    assert send(s) == EXIT_PARTIAL
    assert sorted(statuses(s).values()) == [ST_PENDING, ST_SENT]
    assert send(s, now=f"{D13}T10:05") == EXIT_OK and len(s.chat.direct) == 2


# ---- 送った後にまた出た指摘は、もう送らない(§8.5 と §9.2 の食い違い。安全側) -------


def test_reappeared_sent_finding_goes_to_supervisor(ws, monkeypatch):
    s = ready(ws, monkeypatch)
    assert send(s) == EXIT_OK and len(s.chat.direct) == 1
    s.publish(post("c1", "T-01", "2027-04-13T13:00:00", FIX, "r1"))
    run_with(s, D14)
    assert s.status()[K_STATUS].status == "resolved"
    s.publish(post("c2", "T-01", "2027-04-14T13:00:00", BREAK, "r1"))
    run_with(s, D16)
    record = s.status()[K_STATUS]
    assert (record.status, record.pin) == (ST_SUPERVISOR, PIN_REAPPEARED)
    assert send(s, D16) == EXIT_OK
    assert len(s.chat.direct) == 1
    assert "送った後に、また出た" in s.morning(D16)


# ---- 基準日の打ちまちがいで履歴を消さない(§9.3、§9.4、§8.5) ----------------------


def test_far_future_as_of_stops_before_purge(ws, monkeypatch, capsys):
    s = ready(ws, monkeypatch)
    send(s)
    before = statuses(s)
    capsys.readouterr()
    assert s.cli("run", "--as-of", "2028-04-14") == EXIT_INPUT  # 年の打ちまちがい
    err = capsys.readouterr().err
    assert "2028-04-14" in err and "--allow-date-jump" in err
    assert statuses(s) == before
    with State(s.cfg.paths.state) as st:
        assert st.sent_count("r1") == 1 and len(st.all_posts()) == 1
    run_with(s, D14)
    assert send(s, D14) == EXIT_OK and len(s.chat.direct) == 1  # 再送しない


def test_four_months_ahead_also_stops(ws, monkeypatch):
    s = ready(ws, monkeypatch)
    assert s.cli("run", "--as-of", "2027-08-26") == EXIT_INPUT


def test_two_weeks_gap_is_allowed(ws, monkeypatch):
    s = ready(ws, monkeypatch)
    assert s.cli("run", "--as-of", "2027-04-27") == EXIT_OK  # 連休明け。最後の run から 14 日


def test_allowed_date_jump_locks_state_when_sent_history_is_purged(ws, monkeypatch, capsys):
    s = ready(ws, monkeypatch)
    send(s)
    assert s.cli("run", "--as-of", "2028-04-14", "--allow-date-jump") == EXIT_OK
    assert "鍵" in capsys.readouterr().out
    with State(s.cfg.paths.state) as st:
        assert st.is_locked() and st.get_cursor() is None
    # 正しい日付に戻しても、鍵がかかっているので送らない(試し実行。終了コード 5)
    run_with(s, D14)
    assert send(s, D14) == EXIT_LOCKED and len(s.chat.direct) == 1


# ---- 同じ依頼に結果が2件(§7.4 の検査3、§8.3c) ------------------------------------


def _two(first, second):
    return lambda r: [{"request_id": r["request_id"], **first}, {"request_id": r["request_id"], **second}]


@pytest.mark.parametrize("answers", [
    _two({"choice": "なし", "quote": ""}, {"choice": "あり", "quote": "在庫"}),
    _two({"choice": "なし", "quote": ""}, {"choice": "判断できない", "quote": ""}),
    _two({"choice": "あり", "quote": "在庫", "note": "x"}, {"choice": "なし", "quote": ""}),
    _two({"choice": "あり", "quote": "ZZZ"}, {"choice": "なし", "quote": ""}),
], ids=["nashi-ari", "nashi-abstain", "badshape-nashi", "badquote-nashi"])
def test_contradicting_duplicate_a0_goes_to_supervisor(ws, monkeypatch, answers):
    s = Scenario(ws, monkeypatch)
    s.publish(report_post())
    run_with(s, D13, a0=answers)
    s.cli("unlock")
    assert s.status()[K_STATUS].status == ST_SUPERVISOR
    assert send(s) == EXIT_OK and s.chat.direct == []


# ---- send は、送る時点でもう一度確かめる(§8.4a〜c、§8.5) --------------------------


def test_send_stops_when_now_is_another_day(ws, monkeypatch, capsys):
    s = ready(ws, monkeypatch)
    s.publish(post("c1", "T-01", "2027-04-13T13:00:00", FIX, "r1"))  # 本人は直したが、まだ取得していない
    capsys.readouterr()
    assert send(s, D13, now="2027-04-19T10:00") == EXIT_INPUT
    assert "run" in capsys.readouterr().err
    assert s.chat.direct == [] and s.status()[K_STATUS].status == ST_PENDING


@pytest.mark.parametrize("old,new", [
    ("M03 = 2027-04-01", "M03 = 2027-05-01"),
    ("max_findings_per_report = 10", "max_findings_per_report = 1"),
    ("max_report_age_bizdays = 30", "max_report_age_bizdays = 0"),
    ("words = [", 'words = ["在庫", '),
    ('to_author = ["M02", "M03", "M04", "M05", "M06", "M07"]', 'to_author = ["M02"]'),
], ids=["enabled_since", "max_findings", "age", "circumstance", "to_author"])
def test_stricter_config_after_import_is_respected_by_send(ws, monkeypatch, old, new):
    s = ready(ws, monkeypatch)
    ws.edit_config(old, new)
    assert send(s) == EXIT_OK
    assert s.chat.direct == []


def test_send_without_config_change_still_sends(ws, monkeypatch):
    s = ready(ws, monkeypatch)
    assert send(s) == EXIT_OK and len(s.chat.direct) == 1


# ---- 理由つきに見える書き方は、主任に倒す(§8.3a、§3.5) ----------------------------

DEAL = "■1 得意先:C-001\n種別:商談\n状態:完了\n内容:見積を出した。\n品目:P-1001×10\n{amount}\n約束:なし\n引き継ぎ:なし\n"


@pytest.mark.parametrize("amount", [
    "金額:不明(理由:先方の予算がまだ出ていない)。",
    "金額:不明(理由:先方の予算がまだ出ていない)です",
    "金額:不明 理由:先方の予算がまだ出ていない",
    "金額:不明【理由:先方の予算がまだ出ていない】",
    "金額:未定(理由:先方の予算がまだ出ていない)",
    "金額:不明(理由 先方の予算がまだ出ていない)",
    "金額:不明(先方の予算がまだ出ていない)",
    "金額:不可(事情:先方の予算がまだ出ていない)",
])
def test_near_miss_reasoned_amount_is_not_sent(ws, monkeypatch, amount):
    s = ready(ws, monkeypatch, report_post(DEAL.format(amount=amount)))
    assert all(v == ST_SUPERVISOR for v in statuses(s).values()) and statuses(s)
    assert send(s) == EXIT_OK and s.chat.direct == []
    assert "理由つきに見える書き方がある" in s.morning(D13)


@pytest.mark.parametrize("body", [
    "■1 得意先:C-001\n種別:定例\n内容:状態は不明(理由:店が閉まっていて会えなかった)とのこと。\n約束:なし\n引き継ぎ:なし\n",
    "■1 得意先:C-001\n種別:定例\n内容:在庫を確認した。\n約束:なし\n引き継ぎ:なし\n備考:状態は不明(理由:店が閉まっていた)\n",
])
def test_reason_written_outside_its_field_is_not_sent(ws, monkeypatch, body):
    s = ready(ws, monkeypatch, report_post(body))
    assert send(s) == EXIT_OK and s.chat.direct == []


def test_valid_cancel_reason_does_not_trip_the_net(ws, monkeypatch):
    # `中止(理由:…)` は決まった書き方(§3.4)。これだけで主任に倒さない
    body = "■1\n種別:中止(理由:道が混んで行けなかった)\n"
    s = ready(ws, monkeypatch, report_post(body))
    assert statuses(s) == {("r1", 1, "M02", "得意先", "gap"): ST_PENDING}


# ---- 担当コードのハイフンが別の字(§7.2、C10) ------------------------------------


def test_author_code_with_lookalike_hyphen_stays_out_of_request_and_csv(ws, monkeypatch):
    body = (
        "■1 得意先:C-001\n種別:定例\n内容:T−04 と T‐05 と T–06 と Tー07 と T‑08 と T—09 と Tｰ10 が来た。\n約束:T−04 と Tー07 に渡す\n引き継ぎ:なし\n"
        + GAP.replace("■1", "■2")
    )
    s = Scenario(ws, monkeypatch)
    s.publish(report_post(body))
    requests = run_with(s, D13)
    assert sorted({r["request_id"].split("#")[1] for r in requests}) == ["2"]
    lookalike = re.compile(r"T[-−‐‑–—ーｰ][0-9]{2}")
    for name in ("review-request.json", "morning.csv", "open-items.csv"):
        text = unicodedata.normalize("NFKC", (s.out(D13) / name).read_text(encoding="utf-8-sig"))
        assert lookalike.findall(text) == [], name
    assert "(担当)" in (s.out(D13) / "morning.csv").read_text(encoding="utf-8-sig")


# ---- 事情の語の途中の空白・見えない字(§8.3b) -------------------------------------


@pytest.mark.parametrize("word", ["不 在", "不​在", "不　在", "入⁠院", "不在"])
def test_circumstance_word_with_inner_space_or_format_char(ws, monkeypatch, word):
    body = f"■1 得意先:C-001\n種別:定例\n内容:店長が{word}だった。\n約束:なし\n引き継ぎ:なし\n"
    s = ready(ws, monkeypatch, report_post(body))
    assert statuses(s)[K_STATUS] == ST_SUPERVISOR
    assert "事情を表す語がある" in s.morning(D13)


# ---- run より前の send・import-review・unlock で、鍵をすり抜けない(§9.3) --------------
def test_send_and_import_before_run_do_not_create_state(ws, monkeypatch, capsys):
    s = Scenario(ws, monkeypatch)
    s.publish(report_post())
    state_file = s.cfg.paths.state
    assert send(s) == EXIT_INPUT and "先に handover-check run" in capsys.readouterr().err
    assert not state_file.exists()
    assert s.cli("import-review", "--as-of", D13) == EXIT_INPUT
    assert not state_file.exists()
    assert s.cli("unlock") == EXIT_INPUT  # 無い状態の鍵は外せない
    assert not state_file.exists()


def test_empty_state_cannot_be_unlocked_and_first_run_locks_it(ws, monkeypatch, capsys):
    s = Scenario(ws, monkeypatch)
    s.publish(report_post())
    state_file = s.cfg.paths.state
    with State(state_file):  # run が終わる前に止まった実行の残り(表だけあって、run の記録が無い)
        pass
    assert s.cli("unlock") == EXIT_INPUT and "run の記録がありません" in capsys.readouterr().err
    with State(state_file) as st:
        st.unlock()  # 古い版や手作業で、鍵だけ外れていた場合
    run_with(s, D13)
    with State(state_file) as st:
        assert st.is_locked()  # 最初の run で鍵が戻る
    assert send(s) == EXIT_LOCKED
    assert s.cli("unlock") == EXIT_OK and send(s) == EXIT_OK
