import csv
import shutil
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SAMPLE_CONFIG = ROOT / "sample-data" / "config.toml"
TEMPLATE = ROOT / "templates" / "author_message.txt"

CUSTOMER_HEADER = ["得意先コード", "名称", "状態"]
ITEM_HEADER = ["品番", "名称"]
VISIT_HEADER = ["日付", "担当コード", "得意先コード"]
OPENING_HEADER = ["得意先コード", "種類", "始まった日", "次回予定・期日", "メモ"]
ACTION_HEADER = ["得意先", "対象", "扱い", "期限", "理由", "記入日"]
HOLIDAY_HEADER = ["日付", "名称"]


class Workspace:
    """テストごとの作業場。同梱の設定とひな形を写し、台帳は各テストが置く(すべて架空のデータ)。

    置き場は同梱と同じ形: <root>/sample-data/config.toml と <root>/templates/author_message.txt。
    """

    def __init__(self, root: Path):
        self.root = root
        self.data = root / "sample-data"
        (self.data / "ledgers").mkdir(parents=True)
        (root / "templates").mkdir()
        self.config = self.data / "config.toml"
        self.template = root / "templates" / "author_message.txt"
        shutil.copy(SAMPLE_CONFIG, self.config)
        shutil.copy(TEMPLATE, self.template)

    def edit_config(self, old: str, new: str) -> None:
        text = self.config.read_text(encoding="utf-8")
        assert old in text, old
        self.config.write_text(text.replace(old, new), encoding="utf-8")

    def append_config(self, text: str) -> None:
        with self.config.open("a", encoding="utf-8") as f:
            f.write("\n" + text + "\n")

    def load(self):
        from handover_check.config import load_config

        return load_config(self.config)

    def csv(self, name: str, header: list, rows: list, encoding: str = "utf-8-sig") -> Path:
        path = self.data / "ledgers" / name
        with path.open("w", encoding=encoding, newline="") as f:
            w = csv.writer(f)
            w.writerow(header)
            w.writerows(rows)
        return path

    def xlsx(self, name: str, header: list, rows: list) -> Path:
        from openpyxl import Workbook

        path = self.data / "ledgers" / name
        wb = Workbook()
        ws = wb.active
        ws.append(header)
        for row in rows:
            ws.append(list(row))
        wb.save(path)
        return path

    def basic_ledgers(self) -> None:
        """設定の [paths] どおりの場所に、小さな台帳一式を置く。"""
        self.xlsx("customers.xlsx", CUSTOMER_HEADER, [
            ["C-001", "サンプル食堂(架空)", "取引中"],
            ["C-002", "サンプル喫茶(架空)", "取引中"],
            ["C-003", "サンプル旅館(架空)", "休止"],
        ])
        self.xlsx("items.xlsx", ITEM_HEADER, [["P-1001", "洗剤(架空)"], ["P-2040", "手袋(架空)"]])
        self.csv("visit-plan.csv", VISIT_HEADER, [
            ["2027-04-12", "T-01", "C-001"], ["2027-04-12", "T-02", "C-002"], ["2027-04-13", "T-01", "C-002"],
        ])
        self.csv("opening-state.csv", OPENING_HEADER, [
            ["C-001", "未決", "2027-03-20", "2027-04-05", ""],
            ["C-002", "過去の苦情", "2027-03-01", "", "納品の遅れ"],
            ["C-002", "約束", "", "2027-04-09", "カタログを届ける"],
        ])
        self.csv("supervisor-actions.csv", ACTION_HEADER, [
            ["C-001", "持ち越し", "保留", "2027-04-20", "先方の改装が終わるまで待つ", "2027-04-12"],
            ["C-002", "約束", "解決", "", "電話で済ませた", "2027-04-12"],
        ])
        self.csv("holidays.csv", HOLIDAY_HEADER, [["2027-04-29", "休業日"], ["2027/5/3", "休業日"]])


@pytest.fixture
def ws(tmp_path) -> Workspace:
    return Workspace(tmp_path)


@pytest.fixture(scope="session")
def cfg():
    """同梱の見本の設定(読むだけ)。"""
    from handover_check.config import load_config

    return load_config(SAMPLE_CONFIG)


@pytest.fixture
def d():
    """日付を短く書くための関数。d("2027-04-12")。"""
    return date.fromisoformat


@pytest.fixture
def dev(tmp_path):
    """開発用の架空のデータ(sample-data/dev)を写した作業場。通しの試験と受入条件の試験が使う。"""
    from devdata import DevWorkspace

    return DevWorkspace(tmp_path)
