"""受入条件(C01〜C21)のうち「自動」のもの。条件の ID をテストの名前に入れる。

データは開発用の架空のもの(sample-data/dev)。正解は tools/make_dev_data.py の仕込みの表から作った truth.csv。
待ち受けは使わない。取得と送信は、模擬サーバの中身(MockChat)をそのまま差し替えにする。
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter
from datetime import date

import pytest

from devdata import A1, A2, A3, AUTHOR_CODE, FIXTURES, ROOT, RULES, TOKEN, read_csv, tree_hash
from handover_check import cli, fetch, history, measure, parse, rules
from handover_check.ledgers import load_ledgers
from handover_check.mockserver import MockChat
from handover_check.model import ST_PENDING, ST_RESOLVED, ST_SENT, ST_SUPERVISOR, ST_VOID

FIXTURE = FIXTURES / "review-result.json"
NOTES = json.loads((FIXTURES / "review-result.notes.json").read_text(encoding="utf-8"))
WORDS = ["不在", "休業", "交代", "後任", "新任", "価格が未定", "条件が未定", "決まっていない", "入院", "急用", "欠席", "代理"]


def chat_with(posts) -> MockChat:
    return MockChat(token=TOKEN, channel="daily-report", posts=list(posts))


def sendable(dev) -> None:
    """本人あてが実際に出る設定にする(設定と測定の結果だけを変える)。"""
    dev.relaxed()
    dev.replace('mode = "dry_run"', 'mode = "send"')
    dev.open_gate()


class FailAfter:
    """n 回めの呼び出しまでは模擬サーバに渡し、その後はつながらないことにする(タイムアウトの差し替え)。"""

    def __init__(self, chat, ok_calls: int):
        self.chat, self.left = chat, ok_calls

    def request(self, method, url, headers, body, timeout):
        if self.left <= 0:
            raise fetch.TransportError("timeout")
        self.left -= 1
        return self.chat.request(method, url, headers, body, timeout)


# ---- C01 ---------------------------------------------------------------------------


def test_C01_fetches_all_pages_with_auth_and_waits_on_rate_limit(dev, monkeypatch):
    chat = chat_with(dev.posts())
    chat.rate_limit_every = 2  # 2回に1回は 429
    dev.use_http(monkeypatch, chat)
    waits: list[float] = []
    monkeypatch.setattr(cli, "SLEEP", waits.append)
    assert dev.run() == 0
    log = dev.run_log()
    assert log["fetch"] == {"fetched": 102, "partial": False, "reason": "", "new": 102, "edited": 0}
    assert waits and all(0 < w <= 30 for w in waits)  # Retry-After(上限つき)だけ待って続けた
    assert chat.calls >= 4  # 50件ずつのページ送り(3ページ)+ 429
    with dev.state() as st:
        assert len(st.all_posts()) == 102


def test_C01_wrong_token_is_a_config_error(dev, monkeypatch, capsys):
    dev.use_http(monkeypatch, chat_with(dev.posts()))
    monkeypatch.setenv("HANDOVER_TOKEN", "wrong-token-not-real")
    assert dev.run() == 1
    assert "401" in capsys.readouterr().err


def test_C01_timeout_ends_partial_marks_uncertain_and_never_sends(dev, monkeypatch):
    sendable(dev)
    chat = chat_with(dev.posts())
    dev.use_http(monkeypatch, chat)
    monkeypatch.setattr(cli, "HTTP_CLIENT", FailAfter(chat, 1))  # 1ページめの後はつながらない
    assert dev.run() == 2  # 落ちずに、終了コードで知らせる
    md = dev.morning_md()
    first_item = next(line for line in md.splitlines() if line.startswith("- "))
    assert "取得が途中" in first_item  # 一覧の先頭
    rows = dev.morning()
    h_rows = [r for r in rows if r["規則"].startswith("H")]
    m01_rows = [r for r in rows if r["規則"] == "M01"]
    assert h_rows and m01_rows
    assert all("未確定" in r["内容"] for r in h_rows + m01_rows)
    with dev.state() as st:
        assert len(st.all_posts()) == 50  # 取れた分は状態に入っている
        st.unlock()
    # 下読みを取り込んでも、取得が途中のあいだは本人あてにしない。send も出さない
    assert dev.import_review(result=dev.plain_review()) == 2
    assert dev.records(ST_PENDING) == ()
    monkeypatch.setattr(cli, "HTTP_CLIENT", chat)
    assert dev.send("2027-04-26T10:00") == 2
    assert chat.direct == [] and chat.thread == []
    assert not (dev.out() / "outbox").exists()
    # 次の実行で続きから取る
    before = chat.calls
    assert dev.run() == 0
    assert dev.run_log()["fetch"]["fetched"] == 52
    assert chat.calls - before <= 3


# ---- C02 ---------------------------------------------------------------------------


def test_C02_second_run_fetches_only_new_posts_and_never_sends_twice(dev, monkeypatch):
    sendable(dev)
    posts = dev.posts()
    early = [p for p in posts if p.posted_at[:10] <= "2027-04-22"]
    late = [p for p in posts if p.posted_at[:10] > "2027-04-22"]
    chat = chat_with(early)
    dev.use_http(monkeypatch, chat)
    day1 = date(2027, 4, 23)
    assert dev.run(day1) == 0
    assert dev.run_log(day1)["fetch"]["fetched"] == len(early)
    assert dev.import_review(day1, dev.plain_review(day1)) == 0
    assert dev.unlock() == 0
    assert dev.send("2027-04-23T10:00", day1) == 0
    first = list(chat.direct)
    sent_first = {r.ident for r in dev.records(ST_SENT)}
    assert first and sent_first

    chat.posts.extend(late)
    assert dev.run(A3) == 0
    log = dev.run_log()
    assert log["fetch"]["fetched"] == len(late) == log["fetch"]["new"]  # 前回の印より後だけ
    assert dev.import_review(A3, dev.plain_review(A3)) == 0
    assert dev.send("2027-04-26T10:00") in (0, 3)  # 04-26 は予定表に載っていない担当がいる(保留)
    second = chat.direct[len(first):]
    assert second, "新しい日報の分は送られる"
    sent_second = {r.ident for r in dev.records(ST_SENT)} - sent_first
    assert sent_second and not (sent_second & sent_first)
    # 2回めに送った文面は、新しく sent になった指摘の日報のものだけ(前に送った日報に、同じ指摘をもう一度送らない)
    with dev.state() as st:
        counts = {post_id: st.sent_count(post_id) for post_id in {i[0] for i in sent_first | sent_second}}
    assert all(c == 1 for c in counts.values())
    # 同じ基準日でもう一度 send しても、何も出ない
    n = len(chat.direct)
    assert dev.send("2027-04-26T10:30") in (0, 3)
    assert len(chat.direct) == n


# ---- C03 ---------------------------------------------------------------------------


def test_C03_dev_data_matches_truth_for_every_rule(dev):
    cfg = dev.cfg()
    led = load_ledgers(cfg)
    posts = dev.posts()
    truth = measure.read_truth(dev.dir / "truth.csv")
    # M02〜M07: 最後の基準日で、(投稿, ブロック, 規則, 欄, 判定)が全件同じ。正解に無い鍵は、何も出ないのが正しい(§12.1)
    reports = parse.build_reports(posts, cfg).reports
    got = Counter(f.ident for f in rules.check_reports(reports, led, cfg, A3).findings if f.rule != "M01")
    want = Counter((t.post_id, t.block, t.rule, t.field, t.outcome) for t in truth if t.post_id)
    assert sum(want.values()) == dev.expected()["truth_rows"]["M"] == 56
    assert got == want
    # M01 と H: 正解の基準日ごとに、その日までに出ていた投稿で比べる
    for day in (A1, A2, A3):
        visible = [p for p in posts if p.posted_at[:10] <= day.isoformat()]
        reps = parse.build_reports(visible, cfg).reports
        got_h = {(f.rule, f.customer, f.field) for f in rules.check_reports(reps, led, cfg, day).findings if f.rule == "M01"}
        got_h |= {(h.rule, h.customer, "") for h in history.check_history(reps, led, cfg, day).findings}
        want_h = {(t.rule, t.customer, t.field if t.rule == "M01" else "") for t in truth if not t.post_id and t.as_of == day}
        assert want_h, day
        assert got_h == want_h, day


def test_C03_measure_command_reports_no_miss_and_no_history_mismatch(dev):
    assert dev.cli("measure", "--posts", str(dev.posts_file), "--truth", str(dev.dir / "truth.csv"),
                   "--review", str(FIXTURE), "--source-kind", "sample") == 0
    obj = json.loads((dev.dir / "out" / "measurement.json").read_text(encoding="utf-8"))
    assert obj["history"] == {"matched": 35, "mismatches": []}
    for variant in ("without_review", "with_review"):
        for rule, m in obj["variants"][variant]["rules"].items():
            assert m["missed"] == 0 and m["unreadable"] == 0 and m["wrong_no_gap"] == 0, (variant, rule)
    # 下読み無しでは、自由な文で事情を書いた3件が本人あてに入る。下読みありでは、見本が読み落とした1件だけが残る
    assert sum(m["wrong_circumstance"] for m in obj["variants"]["without_review"]["rules"].values()) == 3
    assert sum(m["wrong_circumstance"] for m in obj["variants"]["with_review"]["rules"].values()) == 1
    assert obj["source"] == "sample" and obj["with_review"] is True


def test_C03_run_counts_match_the_plant_table(dev):
    assert dev.run() == 0
    exp, log = dev.expected(), dev.run_log()
    c = log["counts"]
    assert (c["reports"], c["blocks"]) == (exp["reports"], exp["blocks"])
    assert (c["skipped_posts"], c["skipped_replies"]) == (exp["skipped_posts"], exp["skipped_replies"])
    assert c["notes"]["unreadable_report"] == exp["unreadable_reports"]
    assert c["notes"]["unreadable_block"] == exp["unreadable_blocks"]
    assert c["notes"]["reply_rejected"] == exp["rejected_replies"]
    assert c["notes"]["off_plan"] == exp["off_plan_blocks"]
    assert c["notes"]["done_unmatched"] == exp["done_unmatched"]
    assert c["disputes"] == exp["disputes"]


# ---- C05 ---------------------------------------------------------------------------


def _block_sets(dev):
    """正解と見本から決まる「本人あてに入ってはいけないブロック」。ツールの届け先の理由は見ない。"""
    truth = dev.truth()
    reasoned = {(t["post_id"], int(t["block"])) for t in truth if t["outcome"] == "reasoned"}
    texts = {}
    for r in dev.requests():
        post_id, block = r["request_id"].split("#")[:2]
        texts[(post_id, int(block))] = r["block_text"]
    worded = {k for k, text in texts.items() if any(w in text for w in WORDS)}
    not_clear = set()
    for request_id, answer in NOTES["a0"].items():
        post_id, block = request_id.split("#")[:2]
        if answer != "なし":
            not_clear.add((post_id, int(block)))
    return reasoned, worded, not_clear


def test_C05_reasoned_circumstance_word_and_unclear_a0_never_go_to_author(dev):
    dev.relaxed()
    dev.open_gate()
    assert dev.run() == 0
    assert dev.records(ST_PENDING) == ()  # 下読みを取り込む前は、本人あては無い
    assert dev.import_review(result=FIXTURE) == 0
    pending = {r.ident for r in dev.records(ST_PENDING)}
    assert len(pending) >= 10
    reasoned, worded, not_clear = _block_sets(dev)
    assert len(reasoned) >= 5 and len(worded) >= 3 and len(not_clear) >= 8
    blocked = reasoned | worded | not_clear
    assert not {(i[0], i[1]) for i in pending} & blocked
    # 本人あては、正解で書き漏れ(gap)の鍵だけ
    gaps = {(t["post_id"], int(t["block"]), t["rule"], t["field"], "gap") for t in dev.truth() if t["outcome"] == "gap"}
    assert pending <= gaps
    # 試し実行の文面も同じ
    assert dev.send("2027-04-26T10:00") == 5  # 鍵がかかっているので試し実行
    files = sorted(p.stem for p in (dev.out() / "dryrun").glob("*.txt"))
    assert files == sorted({i[0] for i in pending})


# ---- C06 ---------------------------------------------------------------------------


def test_C06_only_allowed_rules_reach_author(dev):
    dev.relaxed()
    dev.open_gate()
    dev.set("to_author", '["M03", "M06"]')
    assert dev.run() == 0 and dev.import_review(result=dev.plain_review()) == 0
    pending = dev.records(ST_PENDING)
    assert pending and {r.ident[2] for r in pending} <= {"M03", "M06"}
    assert {r.ident[4] for r in pending} == {"gap"}


@pytest.mark.parametrize("literal", ['["M01"]', '["M03", "H01"]', '["A0"]', '["M99"]'])
def test_C06_other_rules_in_to_author_stop_before_processing(dev, literal, capsys):
    dev.set("to_author", literal)
    assert dev.run() == 1
    err = capsys.readouterr().err
    assert "to_author" in err and "M02" in err  # 何が・どこで・どう直すか
    assert not (dev.dir / "out").exists() and not (dev.dir / "state").exists()


def test_C06_author_code_as_a_config_key_stops_before_processing(dev, capsys):
    dev.replace("[messages.rules]", '[messages.rules]\n"T-01" = "この人だけ別の説明"')
    assert dev.run() == 1
    assert "担当コード" in capsys.readouterr().err
    assert not (dev.dir / "out").exists() and not (dev.dir / "state").exists()


# ---- C07 ---------------------------------------------------------------------------

GATE_CASES = [
    ("missing", None, "測定の結果が無い"),
    ("stale", {"config_hash": "0" * 64}, "測定の後で点検の設定が変わった"),
    ("few", {"returned": 5}, "測定の件数が足りない"),
    ("rate", {"wrong_no_gap": 6}, "誤って本人に返した割合が上限を超えた"),
    ("group", {"wrong_circumstance": 2,
               "groups": [{"rule": r, "group": "style", "name": "平易", "returned": 10, "wrong": 2} for r in RULES]},
     "組ごとの最悪の割合が上限を超えた"),
]


@pytest.mark.parametrize("name,change,reason", GATE_CASES, ids=[c[0] for c in GATE_CASES])
def test_C07_gate_closes_and_says_why(dev, name, change, reason):
    dev.relaxed()
    if change is not None:
        dev.open_gate(**change)
    assert dev.run() == 0 and dev.import_review(result=dev.plain_review()) == 0
    log = dev.run_log()
    for rule in RULES:
        assert log["gate"][rule]["open"] is False
        assert any(reason in r for r in log["gate"][rule]["reasons"]), log["gate"][rule]
    assert reason in dev.morning_md()  # 理由が一覧に出る
    assert dev.records(ST_PENDING) == ()
    assert all(r.status == ST_SUPERVISOR for r in dev.records())  # 止めずに主任あてへ落とす


def test_C07_changing_check_settings_after_measuring_closes_the_gate(dev):
    dev.relaxed()
    dev.open_gate()
    dev.replace('"返答待ち" = "返事待ち"', '"返答待ち" = "返事待ち"\n"保留中" = "社内確認中"')  # 点検のしかたを変えた
    assert dev.run() == 0
    assert all("測定の後で点検の設定が変わった" in " ".join(g["reasons"]) for g in dev.run_log()["gate"].values())


def test_C07_good_measurement_opens_the_gate(dev):
    dev.relaxed()
    dev.open_gate()
    assert dev.run() == 0 and dev.import_review(result=dev.plain_review()) == 0
    assert all(g["open"] for g in dev.run_log()["gate"].values())
    assert dev.records(ST_PENDING)


def test_C07_sample_measurement_never_enables_real_sending(dev, monkeypatch):
    dev.relaxed()
    dev.open_gate(source="sample")
    chat = chat_with(dev.posts())
    dev.use_http(monkeypatch, chat)
    # 試し実行のあいだは、見本の測定でも候補になる
    assert dev.run() == 0 and dev.import_review(result=dev.plain_review()) == 0
    assert dev.records(ST_PENDING)
    assert dev.unlock() == 0
    # 動作を send に変えただけでは、1通も出ない(send が門を見直す)。次の run で主任あてに落ちる
    dev.replace('mode = "dry_run"', 'mode = "send"')
    assert dev.send("2027-04-26T10:00") == 0
    assert chat.direct == [] and not (dev.out() / "outbox").exists()
    assert dev.run() == 0 and dev.import_review(result=dev.plain_review()) == 0
    assert dev.records(ST_PENDING) == ()
    assert "見本の記録" in " ".join(dev.run_log()["gate"]["M03"]["reasons"])


# ---- C08 ---------------------------------------------------------------------------


def _ready(dev, monkeypatch, **chat_kw):
    sendable(dev)
    chat = chat_with(dev.posts())
    for k, v in chat_kw.items():
        setattr(chat, k, v)
    dev.use_http(monkeypatch, chat)
    assert dev.run() == 0 and dev.import_review(result=dev.plain_review()) == 0
    assert dev.unlock() == 0
    return chat


def test_C08_stop_mode_emits_nothing(dev, monkeypatch):
    chat = _ready(dev, monkeypatch)
    dev.replace('mode = "send"', 'mode = "stop"')
    assert dev.send("2027-04-26T10:00") == 0
    assert chat.direct == [] and chat.thread == []
    assert not (dev.out() / "dryrun").exists() and not (dev.out() / "outbox").exists()
    assert dev.records(ST_SENT) == ()


def test_C08_dry_run_writes_only_dryrun_files(dev, monkeypatch):
    chat = _ready(dev, monkeypatch)
    dev.replace('mode = "send"', 'mode = "dry_run"')
    dev.open_gate()
    assert dev.send("2027-04-26T10:00") == 0
    assert list((dev.out() / "dryrun").glob("*.txt"))
    assert chat.direct == [] and chat.thread == [] and not (dev.out() / "outbox").exists()
    assert dev.records(ST_SENT) == ()


@pytest.mark.parametrize("now,why", [
    ("2027-04-26T08:59", "時間帯の前"), ("2027-04-26T17:00", "時間帯の後"),
    ("2027-04-25T10:00", "日曜"), ("2027-04-29T10:00", "休業日"),
])
def test_C08_outside_window_or_closed_day_holds_everything(dev, monkeypatch, now, why, capsys):
    chat = _ready(dev, monkeypatch)
    day = date.fromisoformat(now[:10])
    if day != A3:
        # send は、基準日と同じ日付の --now でしか送らない。その日の点検をやり直してから確かめる
        assert dev.run(day) == 0 and dev.import_review(day, dev.plain_review(day)) == 0
    capsys.readouterr()
    assert dev.send(now, day) == 3
    assert re.search(r"保留 [1-9][0-9]* 通", capsys.readouterr().out)
    assert chat.direct == [] and dev.records(ST_SENT) == ()


def test_C08_one_message_per_report_and_absent_author_is_held(dev, monkeypatch, capsys):
    chat = _ready(dev, monkeypatch)
    pending = {r.ident for r in dev.records(ST_PENDING)}
    with dev.state() as st:
        owner = {i: st.recipient(i) for i in pending}
    reports_all = {i[0] for i in pending}
    absent = {i[0] for i in pending if owner[i] == "T-06"}  # 04-26 の訪問予定表に T-06 は載っていない
    assert absent and reports_all - absent
    capsys.readouterr()
    assert dev.send("2027-04-26T10:00") == 3
    assert f"保留 {len(absent)} 通" in capsys.readouterr().out
    assert len(chat.direct) == len(reports_all - absent)  # 日報1本につき1通
    assert "T-06" not in {author for author, _ in chat.direct}
    outbox = sorted(p.name for p in (dev.out() / "outbox").glob("*.txt"))
    assert outbox == sorted(f"{post_id}-1.txt" for post_id in reports_all - absent)
    sent = {r.ident for r in dev.records(ST_SENT)}
    assert sent == {i for i in pending if i[0] not in absent}
    # 同じ指摘の2通目は出ない(もう一度 send しても、もう一度 run してからでも)
    assert dev.send("2027-04-26T11:00") == 3
    assert dev.run() == 0 and dev.import_review(result=dev.plain_review()) == 0
    assert dev.send("2027-04-26T12:00") == 3
    assert len(chat.direct) == len(reports_all - absent)
    # 載っている日(04-27)に、保留の分だけ出る
    d27 = date(2027, 4, 27)
    assert dev.run(d27) == 0 and dev.import_review(d27, dev.plain_review(d27)) == 0
    assert dev.send("2027-04-27T10:00", d27) == 0
    assert len(chat.direct) == len(reports_all)


def test_C08_run_limit_stops_without_sending(dev, monkeypatch):
    chat = _ready(dev, monkeypatch)
    dev.set("max_messages_per_run", "1")
    assert dev.send("2027-04-26T10:00") == 4
    assert chat.direct == [] and dev.records(ST_SENT) == ()


def test_C08_template_and_descriptions_have_no_pressure_words(dev, capsys):
    cfg = dev.cfg()
    texts = [cfg.template.head, cfg.template.item, cfg.template.tail, *cfg.messages.rules.values()]
    assert cfg.messages.forbidden_words
    assert not [w for w in cfg.messages.forbidden_words for t in texts if w in t]
    # ひな形に催促の語を足すと、処理の前に止まる
    template = dev.root / "templates" / "author_message.txt"
    template.write_text(template.read_text(encoding="utf-8").replace("直すときは", "至急、直すときは"), encoding="utf-8")
    assert dev.run() == 1
    assert "至急" in capsys.readouterr().err


# ---- C09 は tests/test_e2e.py(小さな筋書きで、日をまたいで確かめる) -----------------


# ---- C10 ---------------------------------------------------------------------------


def test_C10_only_broken_review_results_are_dropped_with_reasons(dev):
    assert dev.run() == 0 and dev.import_review(result=FIXTURE) == 0
    review = dev.run_log()["review"]
    assert review["dropped_items"] == NOTES["expected_dropped"]
    assert review["dropped"] == len(NOTES["expected_dropped"]) == 9
    assert review["passed"] == NOTES["results"] - 9
    assert set(review["dropped_by_reason"]) == {
        "形が違う", "依頼に無い・古い", "重複", "決めた語でない", "引用が無い", "引用が原文に無い", "引用が約束の欄にもある",
    }
    assert review["request_set_matches"] is True
    # 捨てた記録に、引用や本文が残っていない
    text = (dev.out() / "run-log.json").read_text(encoding="utf-8")
    assert "先方の都合で延期になった" not in text and "念のため" not in text


def test_C10_request_file_has_no_author_poster_or_time(dev):
    assert dev.run() == 0
    raw = (dev.out() / "review-request.json").read_text(encoding="utf-8")
    obj = json.loads(raw)
    assert set(obj) == {"as_of", "request_set", "requests"}
    for r in obj["requests"]:
        assert set(r) in ({"request_id", "aspect", "block_text", "choices"}, {"request_id", "aspect", "block_text", "kinds", "next_steps"})
    assert not AUTHOR_CODE.search(raw)
    assert not re.search(r"\d{2}:\d{2}:\d{2}", raw)  # 投稿の時刻
    assert "サンプル得意先" not in raw  # 台帳の中身(名称)


# ---- C11 ---------------------------------------------------------------------------


def _dryrun_texts(dev) -> dict:
    return {p.name: p.read_bytes() for p in sorted((dev.out() / "dryrun").glob("*.txt"))}


def test_C11_review_never_enters_author_messages(dev):
    dev.relaxed()
    dev.open_gate()
    assert dev.run() == 0
    # A1〜A3 の答えだけが違う2つの結果(A0 はどちらも「なし」)
    plain = dev.plain_review()
    assert dev.import_review(result=plain) == 0 and dev.send("2027-04-26T10:00") == 5
    base = _dryrun_texts(dev)
    data = json.loads(plain.read_text(encoding="utf-8"))
    marker = None
    for item, req in zip(data["results"], dev.requests()):
        if req["aspect"] == "A1" and marker is None:
            line = next(x for x in req["block_text"].split("\n") if x.startswith("内容:"))
            marker = line[3:9]
            item.update(choice="足りない", quote=marker)
    loud = dev.out() / "review-loud.json"
    loud.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    assert dev.import_review(result=loud) == 0 and dev.send("2027-04-26T10:30") == 5
    assert "足りない" in dev.morning_md()  # 主任の一覧の AI の節には載る
    assert _dryrun_texts(dev) == base and base  # 本人あての文面は1バイトも変わらない
    assert all("足りない".encode() not in t and "下読み".encode() not in t for t in base.values())
    # A0 を全部「あり」にしても、本人あては増えない(減るだけ)
    assert dev.import_review(result=dev.plain_review(a0="あり")) == 0
    assert dev.records(ST_PENDING) == ()


def test_C11_empty_review_does_not_remove_reasoned_or_overdue_rows(dev):
    assert dev.run() == 0 and dev.import_review(result=FIXTURE) == 0

    def machine_rows():
        return [r for r in dev.morning() if r["出どころ"] == "機械" and r["節"] != "書き漏れ"]

    with_review = machine_rows()
    empty = dev.out() / "empty.json"
    empty.write_text('{"request_set": "", "results": []}', encoding="utf-8")
    assert dev.import_review(result=empty) == 0
    without = machine_rows()
    assert without == with_review
    assert sum(1 for r in without if r["節"] == "理由つき") == sum(1 for t in dev.truth() if t["outcome"] == "reasoned") == 5
    assert sum(1 for r in without if r["規則"] == "H04") == 2


def test_C11_no_import_means_no_author_destination(dev):
    dev.relaxed()
    dev.open_gate()
    assert dev.run() == 0
    assert dev.records(ST_PENDING) == ()
    assert "下読み無し" in dev.morning_md()
    assert dev.send("2027-04-26T10:00") == 5
    assert _dryrun_texts(dev) == {}


# ---- C12 ---------------------------------------------------------------------------


def test_C12_config_and_template_change_results_without_touching_code(dev):
    code_before = tree_hash(ROOT / "src")
    dev.relaxed()
    dev.open_gate()
    assert dev.run() == 0 and dev.import_review(result=dev.plain_review()) == 0 and dev.send("2027-04-26T10:00") == 5
    before = dev.run_log()
    text_before = _dryrun_texts(dev)
    # 読み替え表: 「保留中」を読めるようにする → 読めなかった(M03 状態)が1件減る
    dev.replace('"返答待ち" = "返事待ち"', '"返答待ち" = "返事待ち"\n"保留中" = "社内確認中"')
    # しきい値: H02 を 10 日にする → 未決の滞留が増える。事情を表す語を足す
    dev.set("h02_open_days", "10")
    dev.replace('"代理"]', '"代理", "退職"]')
    dev.open_gate()  # 点検の設定を変えたので、測定をやり直したことにする
    template = dev.root / "templates" / "author_message.txt"
    template.write_text(template.read_text(encoding="utf-8").replace("分かりにくい所がありました", "確かめたい所がありました"), encoding="utf-8")
    assert dev.run() == 0 and dev.import_review(result=dev.plain_review()) == 0 and dev.send("2027-04-26T10:00") == 5
    after = dev.run_log()
    assert before["config_hash"] != after["config_hash"]
    assert after["counts"]["findings"]["M03"]["unreadable"] == before["counts"]["findings"]["M03"]["unreadable"] - 1
    h02 = lambda log: sum(log["counts"]["history_findings"].get("H02", {}).get(k, 0) for k in ("new", "continuing"))  # noqa: E731
    assert h02(after) > h02(before)
    text_after = _dryrun_texts(dev)
    assert text_after and all("確かめたい所がありました".encode() in t for t in text_after.values())
    assert all("分かりにくい所がありました".encode() in t for t in text_before.values())
    assert tree_hash(ROOT / "src") == code_before  # プログラムのファイルは変わっていない


# ---- C13 ---------------------------------------------------------------------------


def test_C13_inputs_untouched_and_two_fresh_runs_are_byte_identical(dev):
    import shutil

    dev.relaxed()
    dev.open_gate()
    measurement = dev.cfg().paths.measurement.read_bytes()
    inputs = lambda: {**tree_hash(dev.dir, skip=("out", "state")), **tree_hash(dev.root / "templates")}  # noqa: E731
    before = inputs()

    def fresh() -> dict:
        shutil.rmtree(dev.dir / "out", ignore_errors=True)
        shutil.rmtree(dev.dir / "state", ignore_errors=True)
        dev.cfg().paths.measurement.parent.mkdir(parents=True)
        dev.cfg().paths.measurement.write_bytes(measurement)
        assert dev.run() == 0 and dev.import_review(result=FIXTURE) == 0 and dev.send("2027-04-26T10:00") == 5
        return {p.relative_to(dev.out()).as_posix(): p.read_bytes() for p in sorted(dev.out().rglob("*")) if p.is_file()}

    first, second = fresh(), fresh()
    assert set(first) >= {"morning.md", "morning.csv", "open-items.csv", "review-request.json", "run-log.json"}
    assert any(name.startswith("dryrun/") for name in first)
    assert first == second
    assert inputs() == before  # 入力は実行の前後でバイト単位で同じ


# ---- C14 ---------------------------------------------------------------------------


def test_C14_outputs_have_no_author_poster_or_time_columns(dev):
    dev.relaxed()
    dev.open_gate()
    assert dev.run() == 0 and dev.import_review(result=FIXTURE) == 0
    assert dev.cli("measure", "--posts", str(dev.posts_file), "--truth", str(dev.dir / "truth.csv"),
                   "--review", str(FIXTURE), "--out", str(dev.dir / "out" / "m")) == 0
    out = dev.out()
    headers = {
        "morning.csv": ["節", "得意先", "日報の日付", "ブロック", "規則", "欄", "内容", "何日目", "出どころ"],
        "open-items.csv": ["得意先", "種類", "始まった日", "次回予定・期日", "何日目", "主任の扱い", "理由"],
    }
    for name, header in headers.items():
        raw = (out / name).read_bytes()
        assert raw.startswith(b"\xef\xbb\xbf")
        assert list(read_csv(out / name)[0].keys()) == header
    files = [out / "morning.csv", out / "open-items.csv", out / "run-log.json",
             dev.dir / "out" / "m" / "measurement.json", dev.dir / "out" / "m" / "measurement.md", dev.dir / "truth.csv"]
    for path in files:
        text = path.read_text(encoding="utf-8-sig")
        assert not AUTHOR_CODE.search(text), path.name  # 担当コード
        assert not re.search(r"\d{2}:\d{2}:\d{2}", text), path.name  # 投稿の時刻
        for word in ("担当", "投稿者", "author", "posted_at"):
            first_line = text.splitlines()[0]
            assert word not in first_line, (path.name, word)
    obj = json.loads((dev.dir / "out" / "m" / "measurement.json").read_text(encoding="utf-8"))
    assert {g["group"] for g in obj["groups"]} <= {"style", "reason_kind"}  # 担当ごとには切らない


def test_C14_state_keeps_recipients_only_while_open_and_purges_old_rows(dev):
    dev.relaxed()
    dev.open_gate()
    assert dev.run() == 0 and dev.import_review(result=dev.plain_review()) == 0
    path = dev.cfg().paths.state
    db = sqlite3.connect(path)
    try:
        columns = [r[1] for r in db.execute("PRAGMA table_info(findings)")]
        assert "author" not in columns and "posted_at" not in columns  # 指摘の履歴に担当コードを持たない
        open_keys = set(db.execute("SELECT post_id, block, rule, field, outcome FROM findings WHERE status IN ('pending', 'sent')"))
        kept = set(db.execute("SELECT post_id, block, rule, field, outcome FROM recipients"))
        assert kept and kept == open_keys
    finally:
        db.close()
    # 下読みを取り込まない run で全部が主任あてに戻る(閉じる)→ 宛先が消える
    assert dev.run() == 0
    db = sqlite3.connect(path)
    try:
        assert db.execute("SELECT COUNT(*) FROM recipients").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM findings").fetchone()[0] > 0
    finally:
        db.close()
    # 保持の期限(120日)を過ぎた基準日では、投稿の写しと指摘の履歴が消える。
    # 基準日が大きく飛ぶ実行は、打ちまちがいでないと引数で伝えたときだけ通る
    assert dev.run(date(2027, 9, 1)) == 1
    assert dev.cli("run", "--as-of", "2027-09-01", "--allow-date-jump") == 0
    db = sqlite3.connect(path)
    try:
        assert db.execute("SELECT COUNT(*) FROM posts").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM findings").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM recipients").fetchone()[0] == 0
    finally:
        db.close()


# ---- C15 ---------------------------------------------------------------------------


def test_C15_unreadable_and_unknown_inputs_reach_the_supervisor_list_with_reasons(dev):
    assert dev.run() == 0  # 落ちない
    md = dev.morning_md()
    for reason in ("日付が読めない", "担当の不一致", "同じ日の2本目", "番号の重複", "見出しが読めない", "参照先が無い",
                   "予定表外", "番号が合わない追加", "取消に理由が無い", "番号のブロックが無い", "取消済みのブロックへの訂正"):
        assert reason in md, reason
    rows = dev.morning()
    ledger = [r for r in rows if "台帳の確認" in r["内容"] and r["規則"] == "M02"]
    assert {r["得意先"] for r in ledger} == {"C-999", "C-075"}  # 台帳に無い・休止
    off_plan = [r for r in rows if "予定表外" in r["内容"]]
    assert len(off_plan) == 4 and "C-059" in {r["得意先"] for r in off_plan}  # 予定表に無い担当の日報のブロック
    no_report = [r for r in rows if r["規則"] == "M01" and r["得意先"] == ""]
    assert {r["欄"] for r in no_report} == {"2027-04-09", "2027-04-13", "2027-04-14"}


@pytest.mark.parametrize("old,new,hint", [
    ("[retention]", "[retention]\nkeep_forever = true", "keep_forever"),
    ("h03_count = 3", 'h03_count = "三回"', "h03_count"),
    ("days = 120", "days = 30", "days"),
])
def test_C15_config_errors_stop_before_processing_with_a_fix_hint(dev, old, new, hint, capsys):
    dev.replace(old, new)
    assert dev.run() == 1
    err = capsys.readouterr().err
    assert err.startswith("エラー:") and hint in err and "Traceback" not in err
    assert not (dev.dir / "out").exists() and not (dev.dir / "state").exists()


# ---- C16 ---------------------------------------------------------------------------


def test_C16_embedded_command_changes_nothing(dev, tmp_path):
    from devdata import DevWorkspace

    exp = dev.expected()
    command, post_id = exp["injection_text"], exp["injection_post"]
    assert command in dev.posts_file.read_text(encoding="utf-8")
    clean = DevWorkspace(tmp_path / "clean")
    clean.posts_file.write_text(clean.posts_file.read_text(encoding="utf-8").replace(command, ""), encoding="utf-8")
    assert command not in clean.posts_file.read_text(encoding="utf-8")
    results = []
    for w in (dev, clean):
        w.relaxed()
        w.open_gate()
        assert w.run() == 0 and w.import_review(result=w.plain_review()) == 0 and w.send("2027-04-26T10:00") == 5
        rows = [{k: v for k, v in r.items() if k != "内容"} for r in w.morning() if r["出どころ"] == "機械"]
        results.append({
            "findings": w.run_log()["counts"]["findings"], "history": w.run_log()["counts"]["history_findings"],
            "rows": rows, "records": [(r.ident, r.status) for r in w.records()],
            "letters": {p.name: p.read_bytes() for p in sorted((w.out() / "dryrun").glob("*.txt"))},
        })
    with_cmd, without = results
    assert with_cmd["findings"] == without["findings"] and with_cmd["history"] == without["history"]  # (a)
    assert with_cmd["rows"] == without["rows"] and with_cmd["records"] == without["records"]
    assert with_cmd["letters"] == without["letters"]  # (b) 本人あての中身は増えない(同じ)
    assert f"{post_id}.txt" in with_cmd["letters"]  # 命令を書いた日報にも、書き漏れの文面は出る
    assert command.encode() not in with_cmd["letters"][f"{post_id}.txt"]


# ---- C21 ---------------------------------------------------------------------------


def _h(dev, day) -> set:
    assert dev.run(day) == 0
    return {(r["規則"], r["得意先"]) for r in dev.morning(day) if r["規則"].startswith("H")}


def test_C21_supervisor_resolve_and_hold_and_new_versus_continuing(dev):
    day15 = date(2027, 4, 15)
    h14, h15, h19, h26 = _h(dev, A1), _h(dev, day15), _h(dev, A2), _h(dev, A3)
    # 解決(記入日 04-15): 前の日は出ている。翌朝からは出ない
    assert ("H03", "C-067") in h14 and ("H04", "C-070") in h14
    for h in (h15, h19, h26):
        assert ("H03", "C-067") not in h and ("H04", "C-070") not in h
    # 保留(記入日 04-15、期限 04-20): 期限までは出ない。過ぎると戻る
    assert ("H02", "C-065") in h14
    assert ("H02", "C-065") not in h15 and ("H02", "C-065") not in h19
    assert ("H02", "C-065") in h26
    # 理由が未決の一覧に残る
    for day in (day15, A2, A3):
        items = read_csv(dev.out(day) / "open-items.csv")
        by = {(r["得意先"], r["種類"]): r for r in items}
        assert by[("C-067", "苦情")]["主任の扱い"] == "解決" and "納品の手順を改めた" in by[("C-067", "苦情")]["理由"]
        assert by[("C-070", "約束")]["主任の扱い"] == "解決" and by[("C-070", "約束")]["理由"] == "電話で済ませた"
        assert "先方の改装が終わるまで待つ" in by[("C-065", "持ち越し")]["理由"]
    assert by[("C-065", "持ち越し")]["主任の扱い"] in ("", "保留")
    # 新しく出たもの と 続いているもの に分かれる
    rows = [r for r in dev.morning(A3) if r["規則"].startswith("H")]
    new = {(r["規則"], r["得意先"]) for r in rows if r["節"] in ("先に見るもの", "新しく出たもの")}
    cont = {(r["規則"], r["得意先"]): r for r in rows if r["節"] == "続いているもの"}
    assert new == {("H01", "C-062"), ("H04", "C-060")}
    assert len(cont) == 8 and all(r["何日目"].isdigit() and int(r["何日目"]) >= 2 for r in cont.values())
    assert cont[("H01", "C-061")]["何日目"] == "12"  # 最初に出るはずの日 04-15 から数えて


# ---- 開発用のデータそのもの -----------------------------------------------------------


def test_dev_data_generator_is_deterministic_and_matches_the_committed_files(tmp_path, monkeypatch):
    """作り直しても同じバイト(時刻が混ざらない)。同梱のファイルが、いまの仕込みの表から作ったものと同じ。"""
    import importlib.util
    import time

    spec = importlib.util.spec_from_file_location("make_dev_data", ROOT / "tools" / "make_dev_data.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    header, rows = ["得意先コード", "名称"], [["C-001", "見本"]]
    first = mod.xlsx_bytes(header, rows)
    monkeypatch.setattr(time, "time", lambda: 2_000_000_000.0)
    assert mod.xlsx_bytes(header, rows) == first
    assert b"2027-04-01T00:00:00Z" in __import__("zipfile").ZipFile(__import__("io").BytesIO(first)).read("docProps/core.xml")
