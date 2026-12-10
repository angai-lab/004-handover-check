"""通しの試験。コマンドの入口(cli.main)から、取得 → 点検 → 下読みの取り込み → 送信 までをつなぐ。

待ち受けは使わない(模擬サーバの中身 MockChat を差し替えにする)。待ち受けが要る通しは tests/test_e2e_listen.py。
受入条件 C09(出し直し)は、小さな筋書きを日をまたいで流して確かめる。データはすべて架空。
"""

from __future__ import annotations

import json
from datetime import date

import pytest

from conftest import ACTION_HEADER, HOLIDAY_HEADER, OPENING_HEADER, VISIT_HEADER
from devdata import A3, FIXTURES, TOKEN
from handover_check import cli, fetch
from handover_check.mockserver import MockChat
from handover_check.model import ST_PENDING, ST_RESOLVED, ST_SENT, ST_SUPERVISOR, ST_VOID
from handover_check.state import State

R1 = "r1"
REPORT = """訪問日報 2027-04-12 担当:T-01
■1 得意先:C-001
種別:定例
内容:在庫を確認した。
約束:なし
引き継ぎ:なし
■2 得意先:C-002
種別:商談
状態:完了
内容:見積を出した。
品目:P-1001×10
金額:見積 50000
約束:なし
引き継ぎ:なし
■3 得意先:C-001
種別:定例
状態:完了
内容:棚を確認した。
引き継ぎ:なし
■4 得意先:C-002
種別:定例
状態:完了
内容:サンプルを頼まれた。
約束:サンプルを届ける
引き継ぎ:なし
"""
K_STATUS = (R1, 1, "M03", "状態", "gap")
K_HANDOVER = (R1, 1, "M03", "引き継ぎ", "gap")
K_AMOUNT = (R1, 2, "M04", "金額", "gap")
K_PROMISE3 = (R1, 3, "M03", "約束", "gap")
K_DUE = (R1, 4, "M07", "約束", "gap")
K_PROMISE5 = (R1, 5, "M03", "約束", "gap")


def post(pid, author, at, text, reply_to=None) -> dict:
    return {"id": pid, "author": author, "posted_at": at, "text": text, "attachments": 0, "reply_to": reply_to}


DAY2 = [
    post("c1", "T-01", "2027-04-13T13:00:00", "訂正 ■1\n種別:定例\n状態:完了\n内容:在庫を確認した。\n約束:なし\n", R1),
    post("c2", "T-01", "2027-04-13T13:01:00", "誤り ■2 金額\n", R1),
    post("c3", "T-01", "2027-04-13T13:02:00", "取消 ■3(理由:■1 と同じ訪問を二重に書いた)\n", R1),
    post("c4", "T-01", "2027-04-13T13:03:00", "追加 ■5\n得意先:C-002\n種別:定例\n状態:完了\n内容:帰りに寄った。\n約束:なし\n引き継ぎ:なし\n", R1),
    post("c5", "T-01", "2027-04-13T13:04:00", "訂正 ■3\n種別:定例\n状態:完了\n内容:棚を確認した。\n約束:なし\n引き継ぎ:なし\n", R1),
    post("c6", "T-01", "2027-04-13T13:05:00", "追加 ■9\n得意先:C-001\n種別:定例\n状態:完了\n内容:追加。\n約束:なし\n引き継ぎ:なし\n", R1),
    post("c7", "T-01", "2027-04-13T13:06:00", "訂正 ■一\n種別:定例\n", R1),
    post("c8", "T-02", "2027-04-13T13:07:00", "訂正 ■1\n種別:定例\n状態:完了\n内容:代わりに直します。\n約束:なし\n引き継ぎ:なし\n", R1),
]
DAY4 = [post("c9", "T-01", "2027-04-16T13:00:00", "訂正 ■5\n種別:定例\n状態:完了\n内容:帰りに寄った。\n引き継ぎ:なし\n", R1)]


class Scenario:
    """同梱の見本の設定(sample-data/config.toml)を写した作業場で、投稿を少しずつ増やす。"""

    def __init__(self, ws, monkeypatch):
        self.ws = ws
        ws.basic_ledgers()
        ws.csv("visit-plan.csv", VISIT_HEADER, [[f"2027-04-{d}", "T-01", "C-001"] for d in (12, 13, 14, 16, 19)] + [["2027-04-12", "T-01", "C-002"]])
        ws.csv("opening-state.csv", OPENING_HEADER, [])
        ws.csv("supervisor-actions.csv", ACTION_HEADER, [])
        ws.csv("holidays.csv", HOLIDAY_HEADER, [])
        ws.edit_config("to_author = []", 'to_author = ["M02", "M03", "M04", "M05", "M06", "M07"]')
        ws.edit_config('mode = "dry_run"', 'mode = "send"')
        ws.edit_config("max_findings_per_report = 4", "max_findings_per_report = 10")
        ws.edit_config("max_report_age_bizdays = 3", "max_report_age_bizdays = 30")
        self.cfg = ws.load()
        rule = {"returned": 60, "wrong_no_gap": 0, "wrong_circumstance": 0, "missed": 0, "unreadable": 0}
        self.cfg.paths.measurement.parent.mkdir(parents=True)
        self.cfg.paths.measurement.write_text(json.dumps({
            "config_hash": self.cfg.config_hash, "source": "own", "with_review": True,
            "rules": {r: rule for r in ("M02", "M03", "M04", "M05", "M06", "M07")}, "groups": [],
        }), encoding="utf-8")
        self.posts: list[dict] = []
        self.chat = MockChat(token=TOKEN, channel="daily-report")
        monkeypatch.setenv("HANDOVER_TOKEN", TOKEN)
        monkeypatch.setattr(cli, "HTTP_CLIENT", self.chat)

    def publish(self, *posts: dict) -> None:
        self.posts.extend(posts)
        (self.ws.data / "posts.json").write_text(json.dumps({"posts": self.posts}, ensure_ascii=False), encoding="utf-8")

    def cli(self, command: str, *argv: str) -> int:
        return cli.main([command, "--config", str(self.ws.config), *argv])

    def out(self, day: str):
        return self.cfg.paths.output / day

    def morning(self, day: str) -> str:
        return (self.out(day) / "morning.md").read_text(encoding="utf-8")

    def log(self, day: str) -> dict:
        return json.loads((self.out(day) / "run-log.json").read_text(encoding="utf-8"))

    def run_and_import(self, day: str) -> None:
        """run → 全部「事情なし」の下読みを取り込む(AI は呼ばない)。"""
        assert self.cli("run", "--as-of", day) == 0
        requests = json.loads((self.out(day) / "review-request.json").read_text(encoding="utf-8"))["requests"]
        answers = {"A0": "なし", "A1": "続けられる", "A2": "漏れなし"}
        results = [
            {"request_id": r["request_id"], "kind": "判断できない", "next_step": "判断できない", "quote": ""}
            if r["aspect"] == "A3" else {"request_id": r["request_id"], "choice": answers[r["aspect"]], "quote": ""}
            for r in requests
        ]
        (self.out(day) / "review-result.json").write_text(json.dumps({"results": results}, ensure_ascii=False), encoding="utf-8")
        assert self.cli("import-review", "--as-of", day) == 0  # 置き場を省くと <出力>/<基準日>/review-result.json

    def status(self) -> dict:
        with State(self.cfg.paths.state) as st:
            return {r.ident: r for r in st.records()}

    def recipient(self, ident):
        with State(self.cfg.paths.state) as st:
            return st.recipient(ident)


def test_C09_corrections_additions_cancellations_and_disputes_across_days(ws, monkeypatch):
    s = Scenario(ws, monkeypatch)

    # ---- 1日め(基準日 04-13): 書き漏れ4件が本人に1通で届く
    s.publish(post(R1, "T-01", "2027-04-12T17:30:00", REPORT))
    s.run_and_import("2027-04-13")
    assert {i: r.status for i, r in s.status().items()} == {k: ST_PENDING for k in (K_STATUS, K_AMOUNT, K_PROMISE3, K_DUE)}
    assert s.cli("send", "--as-of", "2027-04-13", "--now", "2027-04-13T10:00") == 5  # 新しい状態には鍵(§9.3)
    assert s.chat.direct == []
    assert s.cli("unlock") == 0
    assert s.cli("send", "--as-of", "2027-04-13", "--now", "2027-04-13T10:00") == 0
    assert len(s.chat.direct) == 1 and s.chat.direct[0][0] == "T-01"
    letter = s.chat.direct[0][1]
    assert "■1 の「状態」" in letter and "(行がありません)" in letter
    assert "金額:見積 50000" in letter and "約束:サンプルを届ける" in letter
    assert "訂正 ■番号" in letter and "誤り ■番号 欄の名前" in letter
    assert not [w for w in s.cfg.messages.forbidden_words if w in letter]
    assert (s.out("2027-04-13") / "outbox" / "r1-1.txt").read_text(encoding="utf-8") == letter
    assert all(r.status == ST_SENT for r in s.status().values())

    # ---- 2日め(基準日 04-14): 出し直しの返信が来る。元の投稿も編集された
    edited = REPORT + "(追記)写真は別に送ります。\n"
    s.posts[0] = post(R1, "T-01", "2027-04-12T17:30:00", edited)
    s.publish(*DAY2)
    s.run_and_import("2027-04-14")
    st = s.status()
    assert st[K_STATUS].status == ST_RESOLVED  # 訂正で直った指摘が閉じる
    assert st[K_HANDOVER].status == ST_PENDING  # 訂正で新しく生まれた書き漏れを拾う
    assert st[K_PROMISE3].status == ST_VOID  # 取消
    assert st[K_AMOUNT].status == ST_SUPERVISOR and st[K_AMOUNT].pin == "dispute"  # 誤りの申し出
    assert st[K_DUE].status == ST_SENT  # 直っていない指摘は残る
    assert set(st) == {K_STATUS, K_HANDOVER, K_AMOUNT, K_PROMISE3, K_DUE}  # 追加の ■5 は問題なし
    for closed in (K_STATUS, K_PROMISE3, K_AMOUNT):
        assert s.recipient(closed) is None  # 閉じた指摘の宛先は消える(C14)
    assert s.recipient(K_HANDOVER) == "T-01" and s.recipient(K_DUE) == "T-01"
    log = s.log("2027-04-14")
    assert log["counts"]["blocks"] == 5  # 追加が反映された
    assert log["skipped_replies"] == 1  # 元の投稿者以外の返信は反映せず、件数が出る
    assert log["counts"]["notes"] == {"edited": 1, "reply_rejected": 3}
    assert log["counts"]["disputes"] == 1 and log["fetch"]["edited"] == 1
    md = s.morning("2027-04-14")
    for reason in ("取消済みのブロックへの訂正", "番号が合わない追加", "ブロックの番号が読めない", "元の投稿が編集された",
                   "本人から誤りの申し出"):
        assert reason in md, reason
    # 再送しない: 2通めに入るのは、新しい書き漏れ(引き継ぎ)だけ
    assert s.cli("send", "--as-of", "2027-04-14", "--now", "2027-04-14T10:00") == 0
    assert len(s.chat.direct) == 2
    second = s.chat.direct[1][1]
    assert "■1 の「引き継ぎ」" in second
    assert "サンプルを届ける" not in second and "金額" not in second and "「状態」" not in second
    assert s.status()[K_HANDOVER].status == ST_SENT
    assert "本人に確認中で未対応" in md and "サンプルを届ける" not in md.split("## 本人に確認中で未対応")[1].split("## ")[0]

    # ---- 3日め(基準日 04-16): 送ってから2営業日を過ぎても残っている指摘が「未対応」に載る。再送はしない
    s.run_and_import("2027-04-16")
    log = s.log("2027-04-16")
    assert log["unanswered"] == ["#".join(str(p) for p in K_DUE)]
    section = s.morning("2027-04-16").split("## 本人に確認中で未対応")[1].split("## ")[0]
    assert "約束:サンプルを届ける" in section and "再送はしません" in section
    assert s.cli("send", "--as-of", "2027-04-16", "--now", "2027-04-16T10:00") == 0
    assert len(s.chat.direct) == 2
    # 2回めの「誤り」の取り込みで、件数が増えない(同じ返信は1回だけ数える)
    with State(s.cfg.paths.state) as state:
        assert state.dispute_counts() == {"M04": 1}

    # ---- 4日め(基準日 04-19): 新しい書き漏れが出ても、1つの日報に送る通数の上限(2通)を超える分は主任あて
    s.publish(*DAY4)
    s.run_and_import("2027-04-19")
    assert s.status()[K_PROMISE5].status == ST_PENDING
    assert s.cli("send", "--as-of", "2027-04-19", "--now", "2027-04-19T10:00") == 0
    assert len(s.chat.direct) == 2
    assert s.status()[K_PROMISE5].status == ST_SUPERVISOR and s.recipient(K_PROMISE5) is None
    s.run_and_import("2027-04-19")
    assert s.status()[K_PROMISE5].status == ST_SUPERVISOR  # 届け先が本人でも、主任あてのまま
    assert "1つの日報に送る通数の上限を超えた" in s.morning("2027-04-19")


def test_C09_dispute_without_a_sent_finding_is_listed_as_not_applied(ws, monkeypatch):
    s = Scenario(ws, monkeypatch)
    s.publish(post(R1, "T-01", "2027-04-12T17:30:00", REPORT),
              post("c2", "T-01", "2027-04-12T18:00:00", "誤り ■2 金額\n", R1))
    s.run_and_import("2027-04-13")
    assert "誤りの申し出に当たる、本人に送った指摘が無い" in s.morning("2027-04-13")
    assert s.status()[K_AMOUNT].status == ST_PENDING
    with State(s.cfg.paths.state) as state:
        assert state.dispute_counts() == {}


# ---- 開発用のデータでの通し ----------------------------------------------------------


def _chat(dev) -> MockChat:
    return MockChat(token=TOKEN, channel="daily-report", posts=list(dev.posts()))


def _prepare(dev, monkeypatch, channel: str = "direct") -> MockChat:
    dev.relaxed()
    dev.replace('mode = "dry_run"', 'mode = "send"')
    if channel != "direct":
        dev.replace('channel = "direct"', f'channel = "{channel}"')
    dev.open_gate()
    chat = _chat(dev)
    dev.use_http(monkeypatch, chat)
    assert dev.run() == 0 and dev.import_review(result=FIXTURES / "review-result.json") == 0
    assert dev.unlock() == 0
    return chat


def test_e2e_direct_messages_reach_only_the_report_authors(dev, monkeypatch):
    chat = _prepare(dev, monkeypatch)
    pending = {r.ident for r in dev.records(ST_PENDING)}
    author_of = {p.id: p.author for p in dev.posts()}
    d27 = date(2027, 4, 27)
    assert dev.send("2027-04-27T10:00", d27) == 1  # 基準日 04-27 の run がまだ無い
    assert dev.run(d27) == 0 and dev.import_review(d27, FIXTURES / "review-result.json") == 0
    assert dev.send("2027-04-27T10:00", d27) == 0  # 04-27 は全員が訪問予定表に載っている
    reports = sorted({i[0] for i in pending})
    assert sorted(a for a, _ in chat.direct) == sorted(author_of[p] for p in reports)
    assert chat.thread == []
    for p in reports:
        text = (dev.out(d27) / "outbox" / f"{p}-1.txt").read_text(encoding="utf-8")
        assert (author_of[p], text) in chat.direct
    assert {r.ident for r in dev.records(ST_SENT)} == pending
    # AI の答え・引用・理由つきの文は、本人あての文面に入っていない
    for _, text in chat.direct:
        assert "下読み" not in text and "事情" not in text and "理由つき" not in text


def test_e2e_thread_channel_replies_to_the_report(dev, monkeypatch):
    chat = _prepare(dev, monkeypatch, channel="thread")
    d27 = date(2027, 4, 27)
    assert dev.run(d27) == 0 and dev.import_review(d27, FIXTURES / "review-result.json") == 0
    assert dev.send("2027-04-27T10:00", d27) == 0
    assert chat.direct == []
    assert sorted(reply_to for reply_to, _ in chat.thread) == sorted({r.ident[0] for r in dev.records(ST_SENT)})


class FailOnPost:
    """n 通めの送信だけ失敗させる差し替え。"""

    def __init__(self, chat, fail_at: int):
        self.chat, self.fail_at, self.posts = chat, fail_at, 0

    def request(self, method, url, headers, body, timeout):
        if method == "POST":
            self.posts += 1
            if self.posts == self.fail_at:
                raise fetch.TransportError("connection reset")
        return self.chat.request(method, url, headers, body, timeout)


def test_e2e_send_failure_midway_records_what_was_sent_and_resumes(dev, monkeypatch, capsys):
    chat = _prepare(dev, monkeypatch)
    d27 = date(2027, 4, 27)
    assert dev.run(d27) == 0 and dev.import_review(d27, FIXTURES / "review-result.json") == 0
    total = len({r.ident[0] for r in dev.records(ST_PENDING)})
    assert total >= 3
    monkeypatch.setattr(cli, "HTTP_CLIENT", FailOnPost(chat, 3))
    assert dev.send("2027-04-27T10:00", d27) == 2
    assert len(chat.direct) == 2 and len({r.ident[0] for r in dev.records(ST_SENT)}) == 2
    monkeypatch.setattr(cli, "HTTP_CLIENT", chat)
    # 応答が切れた通は、届いたか分からないので主任あてに固定し、送り直さない(二度送らない §8.5)。残りだけ送る
    assert len({r.ident[0] for r in dev.records(ST_SUPERVISOR) if r.pin == "uncertain"}) == 1
    assert dev.send("2027-04-27T10:05", d27) == 0
    assert len(chat.direct) == total - 1
    assert len({text for _, text in chat.direct}) == total - 1
    assert dev.records(ST_PENDING) == ()


def test_e2e_rebuilt_state_is_locked_again(dev, monkeypatch):
    import shutil

    chat = _prepare(dev, monkeypatch)
    shutil.rmtree(dev.dir / "state")  # 状態が消えた
    d27 = date(2027, 4, 27)
    assert dev.run(d27) == 0 and dev.import_review(d27, FIXTURES / "review-result.json") == 0  # 取得し直して組み立て直す
    assert dev.send("2027-04-27T10:00", d27) == 5  # 直後は試し実行に戻る
    assert chat.direct == [] and list((dev.out(d27) / "dryrun").glob("*.txt"))


def test_e2e_commands_out_of_order_stop_with_a_hint(dev, capsys, monkeypatch):
    assert dev.unlock() == 1  # 状態が無いのに鍵は外せない
    assert "run" in capsys.readouterr().err
    assert not (dev.dir / "state").exists()
    assert dev.import_review(result=FIXTURES / "review-result.json") == 1
    assert "先に handover-check run" in capsys.readouterr().err
    assert dev.run() == 0
    assert dev.import_review() == 1  # 結果のファイルがまだ無い
    assert "review-result.json" in capsys.readouterr().err
    assert dev.send("2027-04-27T10:00", date(2027, 4, 27)) == 1  # 別の基準日
    assert "先に handover-check run --as-of 2027-04-27" in capsys.readouterr().err
    monkeypatch.delenv("HANDOVER_TOKEN", raising=False)
    assert dev.cli("serve", "--posts", str(dev.posts_file)) == 1  # トークンが無いと模擬サーバは始めない
    assert "HANDOVER_TOKEN" in capsys.readouterr().err


def test_e2e_run_source_override_and_output_never_prints_text_or_codes(dev, tmp_path, capsys):
    other = tmp_path / "few.json"
    posts = json.loads(dev.posts_file.read_text(encoding="utf-8"))["posts"][:10]
    other.write_text(json.dumps({"posts": posts}, ensure_ascii=False), encoding="utf-8")
    assert dev.cli("run", "--as-of", "2027-04-26", "--source", str(other)) == 0
    assert dev.run_log()["fetch"]["fetched"] == 10
    printed = capsys.readouterr()
    assert "T-0" not in printed.out + printed.err and "在庫" not in printed.out + printed.err


def test_e2e_measure_defaults_and_gate_file_location(dev):
    # --as-of を省くと、正解の表のいちばん新しい基準日。結果は、設定の [paths] measurement(門が読む場所)に書く
    dev.replace('measurement = "out/measurement.json"', 'measurement = "out/gate-numbers.json"')
    assert dev.cli("measure", "--posts", str(dev.posts_file), "--truth", str(dev.dir / "truth.csv"), "--source", "own") == 0
    obj = json.loads((dev.dir / "out" / "gate-numbers.json").read_text(encoding="utf-8"))
    assert obj["source"] == "own" and obj["with_review"] is False and obj["history"]["mismatches"] == []
    assert (dev.dir / "out" / "measurement.md").exists()
    assert dev.run() == 0
    m = dev.run_log()["measurement"]
    assert m["matches_config"] is True and m["source"] == "own"
    # 開発用のデータは件数が少ないので、既定の下限(20件)では門は開かない
    assert all("測定の件数が足りない" in " ".join(g["reasons"]) for g in dev.run_log()["gate"].values())
