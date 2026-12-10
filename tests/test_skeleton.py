"""骨組みの約束: 共通の型、コマンドの引数、出力に担当コードを置かないこと。"""

import dataclasses
import importlib
import inspect
from datetime import date, datetime
from pathlib import Path

import pytest

from handover_check import cli, model
from handover_check.measure import TRUTH_HEADER
from handover_check.report import MORNING_HEADER, OPEN_ITEMS_HEADER

MODULES = [
    "bizdays", "cli", "config", "fetch", "history", "ledgers", "measure", "mockserver", "model", "normalize",
    "parse", "readers", "report", "review", "routing", "rules", "send", "state", "writers",
]


@pytest.mark.parametrize("name", MODULES)
def test_modules_import(name):
    importlib.import_module(f"handover_check.{name}")


def test_only_allowed_third_party_imports():
    # 依存は openpyxl と defusedxml だけ。ほかは標準ライブラリ(外部の AI も呼ばない)
    import sys

    src = Path(model.__file__).parent
    allowed = set(sys.stdlib_module_names) | {"openpyxl", "defusedxml", "handover_check"}
    for path in src.glob("*.py"):
        for line in path.read_text(encoding="utf-8").splitlines():
            parts = line.strip().split()
            if len(parts) >= 2 and parts[0] in ("import", "from") and not parts[1].startswith("."):
                assert parts[1].split(".")[0] in allowed, f"{path.name}: {line}"


def test_all_model_dataclasses_are_frozen():
    for _, cls in inspect.getmembers(model, inspect.isclass):
        if dataclasses.is_dataclass(cls):
            assert cls.__dataclass_params__.frozen, cls.__name__


@pytest.mark.parametrize("cls", [model.Finding, model.HFinding, model.Note, model.OpenItem, model.FindingRecord,
                                 model.Dispute, model.ReviewResult, model.RouteDecision])
def test_supervisor_side_types_do_not_carry_author_or_time(cls):
    # 担当コード・投稿者・投稿の時刻を、出力に流れる型に持たせない(§7.2、§9.1、§11、§12)
    names = {f.name for f in dataclasses.fields(cls)}
    assert not names & {"author", "posted_at", "to", "recipient"}


def test_output_headers_have_no_author_or_time_columns():
    for header in (MORNING_HEADER, OPEN_ITEMS_HEADER, TRUTH_HEADER):
        for column in header:
            assert not any(w in column for w in ("担当", "投稿者", "時刻", "author", "posted_at"))
    assert MORNING_HEADER == ["節", "得意先", "日報の日付", "ブロック", "規則", "欄", "内容", "何日目", "出どころ"]
    assert OPEN_ITEMS_HEADER == ["得意先", "種類", "始まった日", "次回予定・期日", "何日目", "主任の扱い", "理由"]
    assert TRUTH_HEADER == ["post_id", "block", "rule", "field", "outcome", "circumstance", "style", "reason_kind", "customer", "as_of"]


def test_finding_key_and_candidate():
    f = model.Finding("p0012", 2, "M04", "金額", "C-014", date(2027, 4, 12), model.OUTCOME_GAP, "単位が無い")
    assert f.key == ("p0012", 2, "M04", "金額")
    assert f.ident == ("p0012", 2, "M04", "金額", "gap")
    assert f.author_candidate
    assert not dataclasses.replace(f, outcome=model.OUTCOME_UNREADABLE).author_candidate
    assert not dataclasses.replace(f, rule="M01").author_candidate


def test_required_fields_table():
    # §3.4
    assert model.REQUIRED_FIELDS["商談"] == ("種別", "状態", "内容", "品目", "金額", "約束", "引き継ぎ")
    assert model.REQUIRED_FIELDS["中止"] == ("種別",)
    assert model.REQUIRED_FIELDS[None] == model.REQUIRED_FIELDS["定例"] == model.REQUIRED_FIELDS["苦情"]


def test_review_request_json_has_only_spec_items():
    # §7.2: 依頼に出るのは決まった項目だけ
    block = model.Block(2, 2, "C-014", "C-014", (), "■2 得意先:C-014\n種別:商談")
    rid = f"p0012#2#{block.text_hash8}#A1"
    r = model.ReviewRequest(rid, "A1", "p0012", 2, block.block_text, quote_sources=("x",))
    assert r.to_dict() == {"request_id": rid, "aspect": "A1", "block_text": block.block_text,
                           "choices": ["続けられる", "足りない", "判断できない"]}
    a3 = model.ReviewRequest(rid[:-2] + "A3", "A3", "p0012", 2, block.block_text).to_dict()
    assert "choices" not in a3 and a3["kinds"][0] == "先方の不在" and a3["next_steps"][-1] == "判断できない"
    s = model.ReviewRequestSet(date(2027, 4, 13), "abc", (r,))
    assert set(s.to_dict()) == {"as_of", "request_set", "requests"}
    assert s.get(rid) is r and s.get("nope") is None
    assert len(block.text_hash8) == 8


def test_review_result_abstain():
    assert model.ReviewResult("r", "A0", "p", 1, choice="判断できない").abstained
    assert not model.ReviewResult("r", "A0", "p", 1, choice="なし").abstained
    assert model.ReviewResult("r", "A3", "p", 1, kind="その他", next_step="判断できない").abstained


def test_block_helpers():
    f1 = model.FieldEntry("約束", "なし", "なし", ("約束:なし",))
    f2 = model.FieldEntry("約束", "済 x", "済 x", ("約束:済 x",))
    b = model.Block(1, 1, "C-001", "C-001", (f1, f2), "■1 得意先:C-001")
    assert b.get("約束") is f1 and b.all("約束") == (f1, f2) and b.get("金額") is None
    assert b.checkable
    assert not dataclasses.replace(b, voided=True).checkable
    assert not dataclasses.replace(b, unreadable="番号の重複").checkable
    assert not dataclasses.replace(b, reference=model.Reference("T-03", 2)).checkable
    r = model.Report("p1", date(2027, 4, 12), "T-01", "2027-04-12T18:00:00", (b,))
    assert r.block(1) is b and r.block(2) is None


def test_post_hash_and_order():
    p = model.Post("p1", "T-01", "2027-04-12T18:00:00", "訪問日報 2027-04-12 担当:T-01")
    assert len(p.text_hash) == 64 and p.order == ("2027-04-12T18:00:00", "p1")
    assert dataclasses.replace(p, text=p.text + " ").text_hash != p.text_hash


def test_exit_codes():
    # §13
    assert (model.EXIT_OK, model.EXIT_INPUT, model.EXIT_PARTIAL, model.EXIT_HELD, model.EXIT_LIMIT, model.EXIT_LOCKED) == (0, 1, 2, 3, 4, 5)


# ---- コマンドの引数 ----------------------------------------------------------


def test_cli_subcommands_and_arguments():
    p = cli.build_parser()
    a = p.parse_args(["run", "--config", "c.toml", "--as-of", "2027-04-13"])
    assert (a.command, a.config, a.as_of) == ("run", Path("c.toml"), date(2027, 4, 13))
    assert p.parse_args(["run", "--config", "c.toml"]).as_of is None
    a = p.parse_args(["import-review", "--config", "c.toml", "--result", "r.json"])
    assert (a.command, a.result) == ("import-review", Path("r.json"))
    a = p.parse_args(["send", "--config", "c.toml", "--now", "2027-04-13T09:30"])
    assert a.now == datetime(2027, 4, 13, 9, 30)
    a = p.parse_args(["measure", "--config", "c.toml", "--posts", "p.json", "--truth", "t.csv"])
    assert (a.source, a.review_result, a.out) == ("sample", None, None)
    a = p.parse_args(["serve", "--config", "c.toml", "--posts", "p.json"])
    assert (a.host, a.port) == ("127.0.0.1", 8765)
    assert p.parse_args(["unlock", "--config", "c.toml"]).command == "unlock"


@pytest.mark.parametrize("argv", [
    ["run"], ["run", "--config", "c.toml", "--as-of", "4/13"], ["send", "--config", "c.toml", "--now", "9:30"],
    ["measure", "--config", "c.toml", "--posts", "p.json", "--truth", "t.csv", "--source", "other"], ["report"], [],
])
def test_cli_argument_errors_exit_with_1_not_2(argv, capsys):
    # 終了コード 2 は「取得か送信が途中」(§13)。引数の誤りは 1
    with pytest.raises(SystemExit) as e:
        cli.main(argv)
    assert e.value.code == 1
    assert "エラー" in capsys.readouterr().err


def test_cli_turns_input_errors_into_exit_code_1(monkeypatch, capsys):
    def fail(args):
        raise model.InputError("設定 config.toml の [rules] に h03_count がありません。整数で書いてください。")

    monkeypatch.setattr(cli, "cmd_run", fail)
    assert cli.main(["run", "--config", "c.toml"]) == 1
    err = capsys.readouterr().err
    assert "h03_count" in err and "Traceback" not in err


def test_cli_dispatches_each_command(monkeypatch):
    seen = []
    for name in ("cmd_run", "cmd_import_review", "cmd_send", "cmd_measure", "cmd_serve", "cmd_unlock"):
        monkeypatch.setattr(cli, name, lambda args, n=name: seen.append(n) or 0)
    for argv in (["run"], ["import-review"], ["send"], ["unlock"]):
        assert cli.main(argv + ["--config", "c.toml"]) == 0
    assert cli.main(["measure", "--config", "c.toml", "--posts", "p", "--truth", "t"]) == 0
    assert cli.main(["serve", "--config", "c.toml", "--posts", "p"]) == 0
    assert seen == ["cmd_run", "cmd_import_review", "cmd_send", "cmd_unlock", "cmd_measure", "cmd_serve"]
