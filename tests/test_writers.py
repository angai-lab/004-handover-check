"""安全な書き出し(§11)。"""

import csv
import json

import pytest

from handover_check import writers


@pytest.mark.parametrize("value,expected", [
    ("=SUM(A1)", "'=SUM(A1)"), ("+81", "'+81"), ("-5", "'-5"), ("@cmd", "'@cmd"), ("\tx", "'\tx"),
    ("C-014", "C-014"), ("見積 123,000円", "見積 123,000円"), ("", ""), (None, ""), (3, "3"), (-3, "'-3"),
])
def test_safe_text(value, expected):
    assert writers.safe_text(value) == expected


def test_csv_has_bom_and_escapes_formulas(tmp_path):
    path = tmp_path / "out" / "2027-04-13" / "morning.csv"
    writers.write_csv_atomic(path, ["節", "内容"], [["書き漏れ", "=HYPERLINK(\"http://example.invalid\")"], ["理由つき", None]])
    raw = path.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")
    with path.open(encoding="utf-8-sig", newline="") as f:
        rows = list(csv.reader(f))
    assert rows == [["節", "内容"], ["書き漏れ", "'=HYPERLINK(\"http://example.invalid\")"], ["理由つき", ""]]


def test_atomic_write_replaces_and_leaves_no_temp(tmp_path):
    path = tmp_path / "a" / "morning.md"
    writers.write_text_atomic(path, "1回目\n")
    writers.write_text_atomic(path, "2回目\n")
    assert path.read_text(encoding="utf-8") == "2回目\n"
    assert [p.name for p in path.parent.iterdir()] == ["morning.md"]


def test_failed_write_keeps_previous_file(tmp_path, monkeypatch):
    path = tmp_path / "run-log.json"
    writers.write_text_atomic(path, "前回\n")

    def boom(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(writers.os, "replace", boom)
    with pytest.raises(OSError):
        writers.write_text_atomic(path, "今回\n")
    assert path.read_text(encoding="utf-8") == "前回\n"
    assert [p.name for p in tmp_path.iterdir()] == ["run-log.json"]


def test_json_is_stable(tmp_path):
    a, b = tmp_path / "a.json", tmp_path / "b.json"
    writers.write_json_atomic(a, {"b": 1, "a": ["得意先", 2]})
    writers.write_json_atomic(b, {"a": ["得意先", 2], "b": 1})
    assert a.read_bytes() == b.read_bytes()
    assert json.loads(a.read_text(encoding="utf-8")) == {"a": ["得意先", 2], "b": 1}
    assert "得意先" in a.read_text(encoding="utf-8")  # \u の形にしない
