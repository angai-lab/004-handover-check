"""セキュリティの確認(docs/security-review.md の A1〜A16)で直した所の試験。

指摘ごとに、まず再現を試験にしてから直した。待ち受けは使わない(応答を並べた差し替えと、見せかけのソケット)。
データはすべて架空。トークンに見える文字列も、試験の中だけの架空の値。
"""

from __future__ import annotations

import io
import json
import os
import stat
import sys
import time
from dataclasses import replace

import pytest

from handover_check import cli, fetch, measure, mockserver, normalize, review, send as send_mod, writers
from handover_check.config import ConfigError, ReadLimits
from handover_check.fetch import ConnectFailed, FetchConfigError, HttpResponse, TransportError, UrllibClient
from handover_check.model import EXIT_INPUT, EXIT_OK, ST_PENDING, DroppedReview, InputError
from handover_check.readers import FileRejected, read_table
from handover_check.send import plan_messages, send
from handover_check.state import State
from test_send import NOON, TOKEN, TUE, FakeClient, files, ledgers, setup

pytest_plugins: list[str] = []


@pytest.fixture
def st(tmp_path):
    with State(tmp_path / "state.sqlite3") as s:
        s.unlock()
        yield s


@pytest.fixture
def out(tmp_path):
    return tmp_path / "out" / "2027-04-13"


class NeverOpen:
    """開いたら試験を落とす差し替え。「つながる前に手元で止めた」ことを確かめるために使う。"""

    def __init__(self):
        self.opened = 0

    def open(self, req, timeout=None):
        self.opened += 1
        raise AssertionError("つながる前に止めるはずの求めが、外に出ようとした")


def urllib_client_that_never_opens():
    client = UrllibClient()
    client._opener = NeverOpen()
    return client


# ---- A1: 送信の前に手元で失敗しただけの通を「届いたか分からない」にしない(§8.5.1) ----------


def test_A1_send_trims_token_the_same_way_as_fetch(cfg, st, out):
    # 取得は前後の空白と改行を落としてから使う。送信も同じにする(末尾の CR だけで通を失わない)
    c, _, _, ms = setup(st, cfg, n_reports=1)
    client = FakeClient()
    r = send(ms, c, st, ledgers(), TUE, NOON, out, client=client, token=f"  {TOKEN}\r\n")
    assert (r.sent, r.failed, r.exit_code) == (1, False, EXIT_OK)
    assert client.calls[0][2]["Authorization"] == f"Bearer {TOKEN}"


@pytest.mark.parametrize("bad", ["abc\rdef", "abc\r\nX-Evil: 1", "abc def", "abcあいう", "abc\x7f"])
def test_A1_send_stops_on_broken_token_before_sending_anything(cfg, st, out, bad):
    c, _, _, ms = setup(st, cfg)
    client = FakeClient()
    with pytest.raises(FetchConfigError, match="HANDOVER_TOKEN") as e:
        send(ms, c, st, ledgers(), TUE, NOON, out, client=client, token=bad)
    assert bad not in str(e.value) and "abc" not in str(e.value)  # 値は文に出さない
    assert client.calls == []
    # 1通も失っていない: 全部 pending のまま、通数にも数えていない
    assert {x.status for x in st.records()} == {ST_PENDING} and {x.pin for x in st.records()} == {""}
    assert st.sent_count("p1") == 0 and st.sent_count("p2") == 0
    assert not (out / "outbox").exists()


@pytest.mark.parametrize("bad", ["日本語のトークン", "abc\rdef"])
def test_A1_fetch_stops_on_broken_token_with_the_same_check(cfg, bad):
    from test_fetch import FakeState, Script

    http = replace(cfg, source=replace(cfg.source, kind="http"))
    client, sleeps = Script(), []
    with pytest.raises(FetchConfigError, match="HANDOVER_TOKEN") as e:
        fetch.fetch_posts(http, FakeState(), client=client, token=bad, sleep=sleeps.append)
    assert bad not in str(e.value) and client.calls == [] and sleeps == []


@pytest.mark.parametrize("url", ["127.0.0.1:8765", "localhost:8765", "ftp://127.0.0.1:8765", "//127.0.0.1:8765"])
def test_A1_send_stops_on_url_without_http_before_sending_anything(cfg, st, out, url):
    c, _, _, ms = setup(st, cfg)
    c = replace(c, source=replace(c.source, url=url))
    client = FakeClient()
    with pytest.raises(InputError, match=r"\[source\] url"):
        send(ms, c, st, ledgers(), TUE, NOON, out, client=client, token=TOKEN)
    assert client.calls == []
    assert {x.status for x in st.records()} == {ST_PENDING} and st.sent_count("p1") == 0


@pytest.mark.parametrize("url", ["127.0.0.1:8765", "localhost:8765", ""])
def test_A1_config_checks_url_for_send_mode_even_when_source_is_file(ws, url):
    ws.basic_ledgers()
    ws.edit_config('mode = "dry_run"', 'mode = "send"')
    ws.load()  # 手元の模擬サーバの url なら通る
    ws.edit_config('url = "http://127.0.0.1:8765"', f'url = "{url}"')
    with pytest.raises(ConfigError, match=r"\[source\] url") as e:
        ws.load()
    assert "http" in str(e.value)


def test_A1_config_does_not_need_url_for_file_source_when_not_sending(ws):
    ws.basic_ledgers()
    ws.edit_config('url = "http://127.0.0.1:8765"', 'url = ""')
    assert ws.load().source.url == ""  # 既定の dry_run では url を使わない(§10.1.1)


@pytest.mark.parametrize("url,headers", [
    ("127.0.0.1:8765/direct/T-01", {"Authorization": "Bearer x"}),            # スキームなし
    ("localhost:8765/direct/T-01", {"Authorization": "Bearer x"}),
    ("http://127.0.0.1:8765/direct/T-01", {"Authorization": "Bearer abc\r"}),  # CR つきのトークン
    ("http://127.0.0.1:8765/direct/T-01", {"Authorization": "Bearer abc\r\nX-Evil: 1"}),
    ("http://127.0.0.1:8765/direct/T-01", {"Authorization": "Bearer 日本語"}),  # ヘッダにできない字
    ("http://127.0.0.1:8765/dir ect", {"Authorization": "Bearer x"}),          # 求めの行にできない字
    ("http://127.0.0.1:8765/日本語", {"Authorization": "Bearer x"}),
    ("http://127.0.0.1:8765/dir\nect", {"Authorization": "Bearer x"}),         # urlsplit が黙って落とす字
    ("http://127.0.0.1:8765/dir\tect", {"Authorization": "Bearer x"}),
    ("http:///direct/T-01", {"Authorization": "Bearer x"}),                    # 相手の名前が無い
])
def test_A1_urllib_client_reports_local_failures_as_not_connected(url, headers):
    client = urllib_client_that_never_opens()
    with pytest.raises(ConnectFailed) as e:
        client.request("POST", url, headers, b"{}", 1)
    assert client._opener.opened == 0
    assert "abc" not in str(e.value) and "127.0.0.1" not in str(e.value)  # 文に値と url を入れない


def test_A1_urllib_client_lets_ordinary_requests_through():
    # 手元の検査が、ふつうの求め(取得のページ送り、本人あての送信)を止めないこと
    class Recorder:
        def __init__(self):
            self.seen = []

        def open(self, req, timeout=None):
            self.seen.append((req.get_method(), req.full_url, dict(req.header_items())))
            raise TimeoutError("ここから先は試さない")

    client = UrllibClient()
    client._opener = rec = Recorder()
    calls = [
        ("GET", "http://127.0.0.1:8765/channels/daily-report/posts?after=c%201&limit=50",
         {"Authorization": f"Bearer {TOKEN}", "Accept": "application/json"}, None),
        ("POST", "https://chat.example.invalid:8443/api/direct/T-01",
         {"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json; charset=utf-8"}, b"{}"),
        ("POST", "http://[::1]:8765/channels/%E6%97%A5%E5%A0%B1/posts", {"Authorization": f"Bearer {TOKEN}"}, b"{}"),
    ]
    for method, url, headers, body in calls:
        with pytest.raises(TransportError) as e:
            client.request(method, url, headers, body, 1)
        assert not isinstance(e.value, ConnectFailed)  # 開いた後の失敗は、これまでどおり「届いたか分からない」の側
    assert [(m, u) for m, u, _ in rec.seen] == [(m, u) for m, u, _, _ in calls]
    assert rec.seen[0][2]["Authorization"] == f"Bearer {TOKEN}"


@pytest.mark.parametrize("token", ["abc\r", "abc\r\nX-Evil: 1", "日本語"])
def test_A1_local_failure_of_one_message_is_not_delivered_rather_than_unknown(cfg, st, token):
    # 部品を直接呼ぶ形(確認のときの再現と同じ)。つながる前の失敗は「届いていない」(§8.5.1 の表の下の行)
    c, _, _, ms = setup(st, cfg, n_reports=1)
    status = send_mod._post_message(ms[0], c, urllib_client_that_never_opens(), token)
    assert status == send_mod.NOT_CONNECTED


def test_A1_client_side_local_failure_keeps_the_message_pending(cfg, st, out):
    # 差し替えの部品が「つながる前の失敗」を上げたら、その通は pending のまま。通数に数えず、主任あてに固定しない
    c, _, _, ms = setup(st, cfg, n_reports=1)

    class Local:
        def request(self, *a, **k):
            raise ConnectFailed("手元で止めた")

    r = send(ms, c, st, ledgers(), TUE, NOON, out, client=Local(), token=TOKEN)
    assert (r.sent, r.failed) == (0, True)
    (rec,) = st.records()
    assert (rec.status, rec.pin) == (ST_PENDING, "") and st.sent_count("p1") == 0


# ---- A2: 小さな xlsx でメモリを使い切らない(列の幅とセルの総数に上限) ---------------------


def _xlsx_bytes(tmp_path, fill):
    from openpyxl import Workbook

    wb = Workbook()
    sheet = wb.active
    sheet.append(["得意先コード", "名称", "状態"])
    for i in range(1, 201):
        sheet.append([f"C-{i:03d}", f"サンプル店{i}(架空)", "取引中"])
    fill(sheet)
    path = tmp_path / "wide.xlsx"
    wb.save(path)
    return path, path.read_bytes()


def _far_right_every_row(sheet):
    for row in range(1, 202):
        sheet.cell(row=row, column=16384, value="x")  # いちばん右の列(XFD)


def _one_stray_cell(sheet):
    sheet.cell(row=1, column=16384, value="x")  # 離れた所に1個だけ。表の範囲がそこまで広がる


@pytest.mark.parametrize("fill", [_far_right_every_row, _one_stray_cell])
def test_A2_xlsx_rows_are_not_padded_to_the_far_right_column(tmp_path, fill):
    path, data = _xlsx_bytes(tmp_path, fill)
    limits = ReadLimits()
    header, body = read_table(path, data, limits)
    widest = max(len(header), max(len(values) for _, values in body))
    assert widest <= limits.max_cols < 16384  # 直す前は 16,384 個ずつ(201 行で約 330 万個)
    assert header[:3] == ["得意先コード", "名称", "状態"]
    assert len(body) == 200 and body[0] == (2, ["C-001", "サンプル店1(架空)", "取引中"])
    assert body[-1][0] == 201  # 行の番号は変わらない


def test_A2_xlsx_reading_keeps_memory_small(tmp_path):
    import tracemalloc

    path, data = _xlsx_bytes(tmp_path, _far_right_every_row)
    tracemalloc.start()
    try:
        read_table(path, data, ReadLimits())
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 20 * 1024 * 1024  # 直す前は 50MB を超える(約 12KB のファイルで)


def test_A2_ledger_with_a_stray_far_cell_still_loads(ws):
    from handover_check.ledgers import load_ledgers

    ws.basic_ledgers()
    path, _ = _xlsx_bytes(ws.root, _one_stray_cell)
    path.replace(ws.data / "ledgers" / "customers.xlsx")
    led = load_ledgers(ws.load())
    assert len(led.customers) == 200 and led.customers["C-200"].active


def test_A2_empty_rows_between_data_are_not_stored_as_wide_rows(tmp_path):
    from openpyxl import Workbook

    wb = Workbook()
    sheet = wb.active
    sheet.append(["品番", "名称"])
    sheet.cell(row=3000, column=1, value="P-1001")
    sheet.cell(row=3000, column=2, value="洗剤(架空)")
    sheet.cell(row=1, column=200, value="x")
    path = tmp_path / "gaps.xlsx"
    wb.save(path)
    header, body = read_table(path, path.read_bytes(), ReadLimits())
    assert body == [(3000, ["P-1001", "洗剤(架空)"])]  # 空の行は残らず、行の番号は元のまま


def test_A2_total_cells_have_a_limit_with_a_fix_in_the_message(tmp_path):
    path, data = _xlsx_bytes(tmp_path, lambda sheet: None)
    with pytest.raises(FileRejected, match="セル") as e:
        read_table(path, data, ReadLimits(max_cells=300))
    assert "上限" in str(e.value)
    csv_path = tmp_path / "wide.csv"
    csv_path.write_text("a,b,c\n" + ("1,2,3\n" * 200), encoding="utf-8")
    with pytest.raises(FileRejected, match="セル"):
        read_table(csv_path, csv_path.read_bytes(), ReadLimits(max_cells=300))
    assert len(read_table(csv_path, csv_path.read_bytes(), ReadLimits())[1]) == 200


# ---- A3: 依頼に無い request_id の文字を、run-log.json に写さない(§15) ----------------------


def _one_request(cfg):
    from test_review import AS_OF, DEAL, block, gap, report

    b = block(cfg, 1, "■1 得意先:C-001", DEAL)
    return review.build_requests([report("p0001", b)], [gap("p0001", 1)], cfg, AS_OF)


LEAK = "店長が来週の会議にかけると言った"  # 本文の切れ端(架空)。空白が無いので、id の形の先頭に入る


@pytest.mark.parametrize("item,reason", [
    ({"request_id": f"{LEAK}#1#0123abcd#A0", "choice": "なし"}, "依頼に無い・古い"),
    ({"request_id": f"{LEAK}#1#0123abcd#A0", "choice": "なし", "memo": "x"}, "形が違う"),  # 形が違う側の道
    ({"request_id": f"{LEAK}#1#0123abcd#A0", "choice": 1}, "形が違う"),
    ({"request_id": "T-01#1#0123abcd#A0", "choice": "なし"}, "依頼に無い・古い"),  # 担当コードの形も写さない
])
def test_A3_unknown_request_id_text_is_not_copied_to_the_dropped_record(cfg, item, reason):
    rs = _one_request(cfg)
    passed, dropped = review.validate_results(rs, json.dumps({"results": [item]}, ensure_ascii=False))
    assert passed == () and dropped == (DroppedReview("", reason),)


def test_A3_stale_id_of_a_known_post_is_still_recorded(cfg):
    rs = _one_request(cfg)
    stale = "p0001#1#00000000#A0"  # 本文が変わる前の依頼(投稿ID はいまの依頼にある)
    older = "p0777#2#00000000#A1"  # いまの依頼には無いが、状態に写しのある投稿
    raw = json.dumps({"results": [{"request_id": stale, "choice": "なし"}, {"request_id": older, "choice": "なし"}]})
    _, dropped = review.validate_results(rs, raw)
    assert dropped == (DroppedReview(stale, "依頼に無い・古い"), DroppedReview("", "依頼に無い・古い"))
    _, dropped = review.validate_results(rs, raw, known_post_ids={"p0777"})
    assert dropped == (DroppedReview(stale, "依頼に無い・古い"), DroppedReview(older, "依頼に無い・古い"))


def test_A3_run_log_never_contains_text_from_an_unknown_request_id(ws, monkeypatch, capsys):
    from test_e2e import Scenario
    from test_fix_safety import D13, report_post

    s = Scenario(ws, monkeypatch)
    s.publish(report_post())
    assert s.cli("run", "--as-of", D13) == 0
    (request,) = [r for r in s.log(D13)["review"].get("dropped_items", [])] or [None]
    assert request is None
    results = [
        {"request_id": f"{LEAK}#1#0123abcd#A0", "choice": "なし", "quote": ""},
        {"request_id": f"{LEAK}#2#0123abcd#A1", "choice": "なし", "extra": "x"},
        {"request_id": "r1#1#00000000#A0", "choice": "なし", "quote": ""},  # 状態にある投稿の、古い依頼
    ]
    (s.out(D13) / "review-result.json").write_text(json.dumps({"results": results}, ensure_ascii=False), encoding="utf-8")
    assert s.cli("import-review", "--as-of", D13) == 0
    raw = (s.out(D13) / "run-log.json").read_text(encoding="utf-8")
    assert LEAK not in raw and LEAK[:6] not in raw
    review_log = s.log(D13)["review"]
    assert review_log["dropped_by_reason"] == {"依頼に無い・古い": 2, "形が違う": 1}  # 理由の語と件数は残る
    assert sorted(d["request_id"] for d in review_log["dropped_items"]) == ["", "", "r1#1#00000000#A0"]
    printed = capsys.readouterr()
    assert LEAK not in printed.out + printed.err


# ---- A4: 測定の「組」の名前に担当コードを書いても、担当ごとの集計を作らない(§12.2) ----------


def _truth_with_groups(dev, column, value_of):
    """開発用の正解の表の写しで、組の列を書き換える(同梱のファイルは変えない)。"""
    import csv

    authors = {p.id: p.author for p in dev.posts()}
    rows = dev.truth()
    for row in rows:
        if row["post_id"]:
            row[column] = value_of(authors[row["post_id"]])
    path = dev.root / "truth-by-author.csv"
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=measure.TRUTH_HEADER)
        w.writeheader()
        w.writerows(rows)
    return path


@pytest.mark.parametrize("column,value_of", [
    ("style", lambda author: author),                       # 担当コードそのもの
    ("style", lambda author: f"{author}の組"),              # 担当コードの形を含む
    ("style", lambda author: author.replace("-", "‐")),     # ハイフンに似た字
    ("style", lambda author: author.replace("T", "T")),    # 全角
    ("reason_kind", lambda author: author),                 # 事情の種類の列も、組の名前として出る
])
def test_A4_measure_stops_when_group_names_look_like_author_codes(dev, capsys, column, value_of):
    from devdata import AUTHOR_CODE

    truth = _truth_with_groups(dev, column, value_of)
    out = dev.root / "measured"
    code = dev.cli("measure", "--posts", str(dev.posts_file), "--truth", str(truth), "--out", str(out))
    assert code == EXIT_INPUT
    assert not out.exists()  # 担当ごとの集計を1つも書かない
    err = capsys.readouterr().err
    assert "組" in err and column in err and "担当" in err
    assert not AUTHOR_CODE.search(err)  # 誤りの文に担当コードを出さない


def test_A4_measure_stops_when_a_group_name_is_an_author_value_of_another_shape(cfg):
    from handover_check.model import Post
    from test_send import ledgers as empty_ledgers

    posts = [Post("p1", "sato.t", "2027-04-12T17:30:00", "訪問日報 2027-04-12 担当:T-01\n", 0, None)]
    truth = [measure.TruthRow("p1", 1, "M03", "状態", "gap", False, "sato.t", "", "", None)]
    with pytest.raises(InputError, match="組") as e:
        measure.measure(posts, empty_ledgers(), cfg, truth, TUE)
    assert "sato" not in str(e.value)


def test_A4_bundled_truth_still_measures(dev):
    assert dev.cli("measure", "--posts", str(dev.posts_file), "--truth", str(dev.dir / "truth.csv")) == EXIT_OK


# ---- A5: 保持の期限で消した投稿の本文と担当コードを、状態のファイルの中に残さない(§9.4) ------


def test_A5_purged_posts_leave_no_text_in_the_state_file(tmp_path):
    from datetime import date

    from handover_check.model import Post

    path = tmp_path / "state" / "handover.sqlite3"
    marker = "消えるはずの見出し(架空)"
    posts = [
        Post(f"old{i:03d}", "T-77", "2027-01-05T17:30:00", f"訪問日報 2027-01-05 担当:T-77\n{marker}{i}\n" + "内容" * 400, 0, None)
        for i in range(60)
    ]
    with State(path) as st:
        st.upsert_posts(posts)
    before = path.read_bytes()
    assert marker.encode("utf-8") in before and b"T-77" in before
    with State(path) as st:  # 開き直しても、消した跡を埋める設定が効いていること
        purged = st.purge(date(2027, 12, 1), 120)
        assert purged.posts == 60 and purged.posts_left == 0
    after = path.read_bytes()
    assert marker.encode("utf-8") not in after  # 直す前は、空いた場所に本文がそのまま残る
    assert b"T-77" not in after and "内容内容".encode("utf-8") not in after
    assert not list(path.parent.glob("*-journal")) and not list(path.parent.glob("*-wal"))


def test_A5_closed_finding_recipient_leaves_no_author_code_in_the_state_file(cfg, tmp_path):
    from datetime import date

    from handover_check.model import DEST_AUTHOR, RouteDecision
    from test_routing import mk_finding, mk_report

    path = tmp_path / "state.sqlite3"
    reports = [mk_report(f"q{i}", author="T-88") for i in range(40)]
    findings = [mk_finding(post_id=r.post_id) for r in reports]
    with State(path) as st:
        st.sync_findings(findings, {f.ident: RouteDecision(f.ident, DEST_AUTHOR) for f in findings}, reports, TUE)
        assert st.recipient(findings[0].ident) == "T-88"
    assert b"T-88" in path.read_bytes()
    with State(path) as st:
        st.purge(date(2028, 6, 1), 120)
        assert st.records() == ()
    assert b"T-88" not in path.read_bytes()


# ---- A16: 状態と出力を、ほかの利用者から読めない権限で作る ---------------------------------

posix_only = pytest.mark.skipif(os.name != "posix", reason="権限のビットは POSIX だけ")


def _mode(path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


@pytest.fixture
def umask022():
    old = os.umask(0o022)
    yield
    os.umask(old)


@posix_only
def test_A16_state_file_and_new_folders_are_private(tmp_path, umask022):
    path = tmp_path / "deep" / "state" / "handover.sqlite3"
    with State(path) as st:
        assert st.created and st.is_locked()
        st.unlock()
        assert _mode(path) == 0o600
    assert _mode(path) == 0o600
    assert _mode(path.parent) == 0o700 and _mode(path.parent.parent) == 0o700
    assert _mode(tmp_path) & 0o700 == 0o700  # もとからあるフォルダの権限は変えない
    with State(path) as st:
        assert not st.created and not st.is_locked()  # 作り直しになっていない


@posix_only
def test_A16_outputs_and_new_folders_are_private(tmp_path, umask022):
    shared = tmp_path / "shared"
    shared.mkdir(mode=0o755)
    target = shared / "out" / "2027-04-13" / "morning.md"
    writers.write_text_atomic(target, "朝の一覧\n")
    writers.write_csv_atomic(target.with_name("morning.csv"), ["節"], [["書き漏れ"]])
    writers.write_json_atomic(target.with_name("run-log.json"), {"a": 1})
    for name in ("morning.md", "morning.csv", "run-log.json"):
        assert _mode(target.with_name(name)) == 0o600
    assert _mode(target.parent) == 0o700 and _mode(shared / "out") == 0o700
    assert _mode(shared) == 0o755  # 人が作ったフォルダの権限は変えない
    writers.write_text_atomic(target, "書き直し\n")  # 置き換えても同じ
    assert _mode(target) == 0o600 and target.read_text(encoding="utf-8") == "書き直し\n"
    assert not [p for p in target.parent.iterdir() if ".tmp" in p.name]


@posix_only
def test_A16_whole_run_leaves_nothing_readable_by_others(ws, monkeypatch, umask022):
    from test_e2e import Scenario
    from test_fix_safety import D13, report_post, run_with

    s = Scenario(ws, monkeypatch)
    s.publish(report_post())
    run_with(s, D13)
    assert s.cli("unlock") == 0
    assert s.cli("send", "--as-of", D13, "--now", f"{D13}T10:00") == 0
    state = s.cfg.paths.state
    made = [state, state.parent, s.out(D13), *s.out(D13).rglob("*")]
    assert (s.out(D13) / "outbox").is_dir() and len(made) > 6
    # review-result.json はツールが書くファイルではない(人が Skill を動かして置く。ここでは試験が書いた)
    loose = [p.name for p in made if _mode(p) & 0o077 and p.name != "review-result.json"]
    assert loose == []


# ---- A6: 公開するファイルに、内部の文書のファイル名を残さない --------------------------------

ROOT = __import__("pathlib").Path(__file__).resolve().parent.parent
# 探す名前は、この試験のファイル自身が検索に当たらないよう、つないで作る
INTERNAL_NAMES = ("require" + "ments.md", "PL" + "AN.md", "evi" + "dence.md", "process" + "-log.md")


def _hits(path):
    text = path.read_text(encoding="utf-8")
    return [name for name in INTERNAL_NAMES if name in text]


def test_A6_tests_and_protocol_do_not_name_internal_documents():
    public = [ROOT / "docs" / "blind-protocol.md", ROOT / "docs" / "spec.md", ROOT / "README.md",
              ROOT / "docs" / "security-review.md"]
    public += sorted((ROOT / "tests").glob("*.py")) + sorted((ROOT / "src" / "handover_check").glob("*.py"))
    public += sorted((ROOT / "tools").glob("*.py")) + sorted((ROOT / "skill").rglob("*.md"))
    assert {p.name: _hits(p) for p in public if _hits(p)} == {}


def test_A6_claude_md_does_not_name_internal_documents():
    assert _hits(ROOT / "CLAUDE.md") == []


# ---- A8: このフォルダの .gitignore だけで、作業で出来るものが外れる ----------------------------


def test_A8_gitignore_covers_what_the_readme_steps_create():
    lines = {line.strip() for line in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()}
    wanted = {".venv/", "__pycache__/", ".pytest_cache/", "*.egg-info/", "build/", "dist/", ".env", ".env.*", ".DS_Store"}
    assert wanted - lines == set()
    assert {"sample-data/*/out/", "sample-data/*/state/"} <= lines  # もとの行は残す


# ---- A9: 手元でない相手への http://(暗号なし)を、設定の検査で止める ------------------------


@pytest.mark.parametrize("kind,mode", [("http", "dry_run"), ("file", "send"), ("file", "dry_run")])
@pytest.mark.parametrize("url", ["http://chat.example.invalid", "http://192.0.2.10:8765", "http://chat.example.invalid:8765/api"])
def test_A9_plain_http_to_a_remote_host_is_a_config_error(ws, kind, mode, url):
    ws.basic_ledgers()
    ws.edit_config('kind = "file"', f'kind = "{kind}"')
    ws.edit_config('mode = "dry_run"', f'mode = "{mode}"')
    ws.edit_config('url = "http://127.0.0.1:8765"', f'url = "{url}"')
    with pytest.raises(ConfigError, match="https://") as e:
        ws.load()
    assert "[source] url" in str(e.value) and "example.invalid" not in str(e.value) and "192.0.2.10" not in str(e.value)


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:8765", "http://localhost:8765", "http://[::1]:8765", "http://127.0.0.2:9000",
    "https://chat.example.invalid", "https://chat.example.invalid:8443/api",
])
def test_A9_local_http_and_any_https_are_accepted(ws, url):
    ws.basic_ledgers()
    ws.edit_config('kind = "file"', 'kind = "http"')
    ws.edit_config('mode = "dry_run"', 'mode = "send"')
    ws.edit_config('url = "http://127.0.0.1:8765"', f'url = "{url}"')
    assert ws.load().source.url == url


# ---- A11: 大文字と小文字だけが違う投稿ID で、文面と控えが上書きされない ----------------------


def _two_reports(st, cfg, ids, **delivery):
    from handover_check.model import DEST_AUTHOR, RouteDecision
    from test_routing import mk_cfg, mk_finding, mk_report

    c = mk_cfg(cfg, **delivery)
    reports = [mk_report(pid, author=f"T-{i:02d}") for i, pid in enumerate(ids, start=1)]
    findings = [mk_finding(post_id=r.post_id) for r in reports]
    st.sync_findings(findings, {f.ident: RouteDecision(f.ident, DEST_AUTHOR) for f in findings}, reports, TUE)
    return c, plan_messages(findings, reports, c)


def test_A11_ids_differing_only_in_case_get_separate_files(cfg, st, out):
    c, ms = _two_reports(st, cfg, ["Post-A1", "post-a1", "POST-A1"], mode="dry_run")
    r = send(ms, c, st, ledgers(), TUE, NOON, out, client=FakeClient(), token=TOKEN)
    names = files(out / "dryrun")
    assert r.written == 3 and len(names) == 3
    assert len({n.lower() for n in names}) == 3  # 大文字小文字を区別しない置き場でも、別のファイル
    texts = {(out / "dryrun" / n).read_text(encoding="utf-8") for n in names}
    assert texts == {m.text for m in ms}

    c, ms = _two_reports(st, cfg, ["Post-A1", "post-a1", "POST-A1"], mode="send")
    assert send(ms, c, st, ledgers(), TUE, NOON, out, client=FakeClient(), token=TOKEN).sent == 3
    kept = files(out / "outbox")
    assert len(kept) == 3 and len({n.lower() for n in kept}) == 3


def test_A11_plain_lowercase_ids_keep_the_name_in_the_spec(cfg, st, out):
    # §11 の `dryrun/<投稿ID>.txt` `outbox/<投稿ID>-<通し番号>.txt`。ふつうの ID の名前は変えない
    assert send_mod._file_stem("p0001") == "p0001" and send_mod._file_stem("r1") == "r1"
    assert send_mod._file_stem("2027-04-12_001.a") == "2027-04-12_001.a"


@pytest.mark.parametrize("a,b", [
    ("Ab", "ab"), ("AB", "Ab"), ("a/b", "a_b"), ("a b", "a_b"), ("x" * 300, "x" * 301), ("con", "CON"),
])
def test_A11_file_stems_never_collide_even_ignoring_case(a, b):
    sa, sb = send_mod._file_stem(a), send_mod._file_stem(b)
    assert sa.lower() != sb.lower()


def test_A11_a_plain_id_cannot_imitate_the_hashed_name_of_another_id():
    hashed = send_mod._file_stem("Report-1")  # 大文字があるので、ハッシュつきの名前になる
    assert hashed != "Report-1"
    assert send_mod._file_stem(hashed.lower()).lower() != hashed.lower()


# ---- A12: 長い投稿ID 1件で send が止まらない -------------------------------------------------


@pytest.mark.parametrize("long_id", ["a" * 300, "Z" * 300, "p" + "0" * 5000, "日報" * 200])
def test_A12_long_post_id_does_not_stop_dry_run_or_send(cfg, st, out, long_id):
    c, ms = _two_reports(st, cfg, [long_id, "p2"], mode="dry_run")
    r = send(ms, c, st, ledgers(), TUE, NOON, out, client=FakeClient(), token=TOKEN)
    assert r.written == 2 and len(files(out / "dryrun")) == 2  # ほかの日報の文面も出る
    assert all(len(n.encode("utf-8")) <= 120 for n in files(out / "dryrun"))

    c, ms = _two_reports(st, cfg, [long_id, "p2"], mode="send")
    r = send(ms, c, st, ledgers(), TUE, NOON, out, client=FakeClient(), token=TOKEN)
    assert (r.sent, r.failed, r.exit_code) == (2, False, EXIT_OK)
    assert len(files(out / "outbox")) == 2  # 控えも残る


def test_A12_windows_device_names_are_not_used_as_file_names():
    for name in ("con", "nul", "aux", "prn", "com1", "lpt9"):
        assert send_mod._file_stem(name) != name


# ---- A13: 引き継ぎの欄の形で、点検の時間が字数の2乗で伸びない --------------------------------


def test_A13_unclosed_undecided_reason_is_read_in_linear_time(cfg):
    raw = "次回未定(理由:" * 30_000  # 閉じかっこが無い。直す前は 20 万字あまりで数十秒
    started = time.perf_counter()
    h = normalize.parse_handover(raw, cfg)
    elapsed = time.perf_counter() - started
    assert h.kind == normalize.HANDOVER_UNDECIDED_BARE
    assert elapsed < 2.0, f"{elapsed:.1f} 秒かかった"


def test_A13_unclosed_repeats_after_an_early_close_are_also_fast(cfg):
    raw = "先方の都合)" + "次回未定(理由:" * 30_000
    started = time.perf_counter()
    h = normalize.parse_handover(raw, cfg)
    assert h.kind == normalize.HANDOVER_UNDECIDED_BARE and time.perf_counter() - started < 2.0


@pytest.mark.parametrize("raw,kind,reason", [
    ("次回未定(理由:先方の改装が終わるまで)", "undecided", "先方の改装が終わるまで"),
    ("次回未定(理由:先方の改装が終わるまで)", "undecided", "先方の改装が終わるまで"),
    ("先方の返事を待つ。次回未定 ( 理由 : 店長が不在 ) 追って連絡", "undecided", "店長が不在"),
    ("次回未定(理由:担当(店長)が不在)", "undecided", "担当(店長"),          # 理由の中のかっこ。読みは直す前と同じ
    ("次回未定(理由:)次回未定(理由:予算の会議の後)", "bare", ""),             # 最初の形の理由が空。直す前と同じ
    ("次回未定(理由:先方の都合", "bare", ""),
    ("次回未定", "bare", ""),
    ("次回未定)(理由:あとで", "bare", ""),
])
def test_A13_reading_of_undecided_reason_is_unchanged(cfg, raw, kind, reason):
    h = normalize.parse_handover(raw, cfg)
    expected = normalize.HANDOVER_UNDECIDED if kind == "undecided" else normalize.HANDOVER_UNDECIDED_BARE
    assert (h.kind, h.reason) == (expected, reason)


# ---- A14: 401・404 などの誤りの文に、設定の url をパスごと出さない ---------------------------

SECRET_PATH = "hooks/KEY-not-real-123456"  # 架空の値


@pytest.mark.parametrize("answer", [
    HttpResponse(401, {}, b"{}"), HttpResponse(404, {}, b"{}"),
    HttpResponse(200, {}, b"<html>login</html>"), HttpResponse(200, {}, b'{"items": []}'),
    HttpResponse(200, {}, b'{"posts": [], "next": 5}'),
])
def test_A14_fetch_errors_show_only_scheme_and_host(ws, answer):
    from test_fetch import FakeState, Script

    ws.edit_config('kind = "file"', 'kind = "http"')
    ws.edit_config('url = "http://127.0.0.1:8765"', f'url = "http://127.0.0.1:8765/{SECRET_PATH}?key=QUERY-not-real"')
    with pytest.raises(FetchConfigError) as e:
        fetch.fetch_posts(ws.load(), FakeState(), client=Script(answer), token=TOKEN, sleep=lambda s: None)
    text = str(e.value)
    assert "KEY-not-real" not in text and "hooks" not in text and "QUERY-not-real" not in text
    assert "http://127.0.0.1:8765" in text and "[source] url" in text  # どの取得先かは分かる


def test_A14_run_does_not_print_the_url_path(ws, monkeypatch, capsys):
    from test_fetch import Script

    ws.basic_ledgers()
    ws.edit_config('kind = "file"', 'kind = "http"')
    ws.edit_config('url = "http://127.0.0.1:8765"', f'url = "http://127.0.0.1:8765/{SECRET_PATH}"')
    monkeypatch.setenv("HANDOVER_TOKEN", TOKEN)
    monkeypatch.setattr(cli, "HTTP_CLIENT", Script(HttpResponse(401, {}, b"{}")))
    assert cli.main(["run", "--config", str(ws.config), "--as-of", "2027-04-13"]) == EXIT_INPUT
    printed = capsys.readouterr()
    assert "KEY-not-real" not in printed.out + printed.err and "401" in printed.err


# ---- A15: 模擬サーバが、数字に見える字の Content-Length で例外を出さない ----------------------


class _FakeSocket:
    """見せかけのソケット。待ち受けはしない。求めのバイト列を渡し、応答をためる。"""

    def __init__(self, request: bytes):
        self._in = io.BytesIO(request)
        self.sent = b""

    def makefile(self, mode, *args, **kwargs):
        return self._in

    def sendall(self, data):
        self.sent += bytes(data)

    def settimeout(self, value):
        pass


def _serve_once(request: bytes, posts=()) -> bytes:
    from types import SimpleNamespace

    chat = mockserver.MockChat(token=TOKEN, channel="daily-report", posts=list(posts))
    sock = _FakeSocket(request)
    mockserver._Handler(sock, ("127.0.0.1", 0), SimpleNamespace(chat=chat))
    return sock.sent


@pytest.mark.parametrize("length", ["²", "³¹", "1²", "12", "+5", "-1", "1e3", " 7"])
def test_A15_mock_server_answers_odd_content_length_without_raising(length, capsys):
    request = (
        # ヘッダは latin-1 として読まれる。「²」は latin-1 の1バイト(0xB2)で、str.isdigit() が真になる字
        f"POST /direct/T-01 HTTP/1.0\r\nAuthorization: Bearer {TOKEN}\r\nContent-Length: {length}\r\n\r\n".encode("latin-1")
    )
    answer = _serve_once(request)  # 直す前は「²」で ValueError(応答は0バイト、標準エラーにスタック)
    status = int(answer.split(b" ", 2)[1])
    assert status in (400, 413)
    assert b"Traceback" not in answer and "Traceback" not in capsys.readouterr().err


def test_A15_mock_server_still_serves_a_normal_request():
    body = json.dumps({"text": "x"}).encode("utf-8")
    request = (
        f"POST /direct/T-01 HTTP/1.0\r\nAuthorization: Bearer {TOKEN}\r\nContent-Length: {len(body)}\r\n\r\n".encode("utf-8") + body
    )
    assert _serve_once(request).split(b" ", 2)[1] == b"201"


# int() は桁の多い文字列を ValueError で断る(既定で 4300 桁超)。ASCII の数字だけ、の検査は通るので、
# 「²」を直した後も、同じ行で同じ落ち方をした。桁数は int() の上限のすぐ上と、ヘッダ1行(65536 バイト)に収まる長さ
_LONG_DIGITS = sorted({sys.get_int_max_str_digits() + 1, 5000, 60000})


def _a15_posts(n: int):
    from handover_check.model import Post

    return [Post(f"p{i:03d}", "T-01", f"2027-04-12T09:00:{i:02d}", f"訪問日報 {i}") for i in range(n)]


def _status_and_json(answer: bytes) -> tuple[int, dict]:
    head, _, body = answer.partition(b"\r\n\r\n")
    return int(head.split(b" ", 2)[1]), json.loads(body.decode("utf-8"))


@pytest.mark.parametrize("digits", _LONG_DIGITS)
def test_A15_mock_server_answers_a_very_long_content_length_without_raising(digits):
    request = f"POST /direct/T-01 HTTP/1.0\r\nAuthorization: Bearer {TOKEN}\r\nContent-Length: {'9' * digits}\r\n\r\n".encode("ascii")
    status, payload = _status_and_json(_serve_once(request))  # 直す前は ValueError(応答は0バイト)
    assert status == 413 and "error" in payload


@pytest.mark.parametrize("digits", _LONG_DIGITS)
def test_A15_mock_server_reads_a_zero_padded_content_length_as_its_value(digits):
    # 先頭の 0 は値を変えない。「00013」が通るのと同じく、0 が何千個あっても同じ長さとして読む(桁数だけで断らない)
    body = json.dumps({"text": "x"}).encode("utf-8")
    head = f"POST /direct/T-01 HTTP/1.0\r\nAuthorization: Bearer {TOKEN}\r\nContent-Length: {'0' * digits}{len(body)}\r\n\r\n"
    status, payload = _status_and_json(_serve_once(head.encode("ascii") + body))  # 直す前は ValueError
    assert status == 201 and payload == {"id": "D-0001"}


@pytest.mark.parametrize("digits", _LONG_DIGITS)
def test_A15_mock_server_answers_a_very_long_limit_without_raising(digits):
    # limit の検査も同じ形だった。上限(200)を超える値は 200 に切る(§2.1)。桁が多くても同じ扱い
    posts = _a15_posts(3)
    request = f"GET /channels/daily-report/posts?limit={'9' * digits} HTTP/1.0\r\nAuthorization: Bearer {TOKEN}\r\n\r\n".encode("ascii")
    status, payload = _status_and_json(_serve_once(request, posts))  # 直す前は ValueError(応答は0バイト)
    assert status == 200 and [p["id"] for p in payload["posts"]] == ["p000", "p001", "p002"]


@pytest.mark.parametrize(
    "raw, expected",
    [("0" * 5000 + "2", 2), ("0" * 5000, None), ("9" * 5000, 3), ("9" * 4300, 3), ("007", 3), ("2", 2), ("200", 3), ("201", 3)]
    + [(bad, None) for bad in ("0", "000", "", "-1", "+2", "1e3", "²", "1_0", " 2")],
)
def test_A15_mock_chat_limit_reads_the_same_as_before_for_short_values(raw, expected):
    # 差し替えとして直接呼ぶ道(待ち受けも見せかけのソケットも通らない)。None は 400
    chat = mockserver.MockChat(token=TOKEN, channel="daily-report", posts=_a15_posts(3))
    resp = chat.handle("GET", f"/channels/daily-report/posts?limit={raw}", {"Authorization": f"Bearer {TOKEN}"}, None)
    if expected is None:
        assert resp.status == 400 and "limit" in json.loads(resp.body)["error"]
    else:
        assert resp.status == 200 and len(json.loads(resp.body)["posts"]) == expected


def test_A15_bounded_int_agrees_with_int_for_every_short_value():
    # 桁数を先に見る読み方が、もとの「int() してから比べる」と同じ答えになること(上限の前後と、先頭の 0 つき)
    for ceiling in (mockserver.LIMIT_MAX, mockserver.MAX_REQUEST_BYTES):
        near = {0, 1, 2, 9, 10, 99, 100, ceiling - 1, ceiling, ceiling + 1, ceiling * 10, ceiling * 10 + 1, 10 ** 40}
        for value in near:
            for raw in (str(value), "0" + str(value), "0000000000" + str(value)):
                assert mockserver._bounded_int(raw, ceiling) == min(int(raw), ceiling + 1), (raw, ceiling)
    # 全角の数字(\uff11\uff12)とアラビア文字の数字は、int() なら読めてしまう。ASCII の数字だけ、に入らないので読まない
    for raw in ("", " ", "-1", "+5", "1e3", "1_0", "0x10", "²", "³¹", "1²", "١٢", "\uff11\uff12", " 7", "7 "):
        assert mockserver._bounded_int(raw, 200) is None, raw


def test_A13_bounded_search_gives_the_same_result_as_the_plain_search():
    # 直した探し方(最後の閉じかっこまでに限る)が、もとの式をそのまま当てた結果と同じであること。種は固定
    import random

    rng = random.Random(20261210)
    pieces = ["次回未定", "(", "(", ")", ")", "理由", ":", ":", " ", " ", "店長が不在", "\n", "次回予定", "x"]
    for _ in range(3000):
        text = "".join(rng.choice(pieces) for _ in range(rng.randint(0, 14)))
        plain = normalize._UNDECIDED_RAW.search(text)
        bounded = normalize._search_undecided(text)
        assert (plain and (plain.span(), plain.group("reason"))) == (bounded and (bounded.span(), bounded.group("reason"))), text
