"""通しの試験の作業場。開発用の架空のデータ(sample-data/dev)とひな形を一時フォルダに写して使う。

同梱のファイルは書き換えない。設定を変える試験は、写しの config.toml を書き換える(プログラムは変えない)。
"""

from __future__ import annotations

import csv
import hashlib
import json
import re
import shutil
from datetime import date
from pathlib import Path

from handover_check import cli
from handover_check.config import load_config
from handover_check.fetch import read_posts_file
from handover_check.state import State

ROOT = Path(__file__).resolve().parent.parent
DEV = ROOT / "sample-data" / "dev"
FIXTURES = ROOT / "tests" / "fixtures"
TOKEN = "test-token-not-real"  # 架空の値
A1, A2, A3 = date(2027, 4, 14), date(2027, 4, 19), date(2027, 4, 26)
AUTHOR_CODE = re.compile(r"T-[0-9]{2}")
RULES = ("M02", "M03", "M04", "M05", "M06", "M07")


def read_csv(path: Path) -> list[dict]:
    with Path(path).open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def tree_hash(folder: Path, skip: tuple[str, ...] = ()) -> dict[str, str]:
    """フォルダの中の全ファイルの SHA-256(相対パス → ハッシュ)。skip は先頭のフォルダ名。"""
    out: dict[str, str] = {}
    for path in sorted(Path(folder).rglob("*")):
        rel = path.relative_to(folder).as_posix()
        if path.is_file() and rel.split("/")[0] not in skip:
            out[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return out


class DevWorkspace:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.dir = self.root / "sample-data" / "dev"
        self.dir.parent.mkdir(parents=True)
        shutil.copytree(DEV, self.dir, ignore=shutil.ignore_patterns("out", "state"))
        shutil.copytree(ROOT / "templates", self.root / "templates")
        self.config = self.dir / "config.toml"
        self.posts_file = self.dir / "posts.json"

    # ---- 設定を変える(写しだけ)
    def set(self, key: str, literal: str) -> None:
        """`key = …` の行の値を替える(行末のコメントは残す)。"""
        text = self.config.read_text(encoding="utf-8")
        new, n = re.subn(rf"(?m)^{re.escape(key)} = [^#\n]*", f"{key} = {literal} ", text, count=1)
        assert n == 1, key
        self.config.write_text(new, encoding="utf-8")

    def replace(self, old: str, new: str) -> None:
        text = self.config.read_text(encoding="utf-8")
        assert old in text, old
        self.config.write_text(text.replace(old, new), encoding="utf-8")

    def cfg(self):
        return load_config(self.config)

    def relaxed(self) -> None:
        """古い日報も本人あての候補に残す(開発用のデータは 04-05〜04-23。既定の 3 営業日では、ほとんどが主任あてになる)。"""
        self.set("max_report_age_bizdays", "30")

    def open_gate(self, source: str = "own", **change) -> Path:
        """門が開く測定の結果を置く(§8.2 の 2〜6 を満たす数字)。change で1か所だけ崩せる。"""
        cfg = self.cfg()
        rule = {"returned": 60, "wrong_no_gap": 0, "wrong_circumstance": 0, "missed": 0, "unreadable": 0}
        rule.update({k: v for k, v in change.items() if k in rule})
        obj = {
            "config_hash": change.get("config_hash", cfg.config_hash), "source": source, "with_review": True,
            "rules": {r: dict(rule) for r in RULES}, "groups": change.get("groups", []),
            "review_checked": 20, "review_wrong": 1, "review_dropped": 0, "review_abstained": 0,
        }
        cfg.paths.measurement.parent.mkdir(parents=True, exist_ok=True)
        cfg.paths.measurement.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
        return cfg.paths.measurement

    def use_http(self, monkeypatch, chat) -> None:
        """取得と送信を、待ち受け無しの模擬サーバ(MockChat)に向ける。"""
        self.replace('kind = "file"', 'kind = "http"')
        monkeypatch.setenv("HANDOVER_TOKEN", TOKEN)
        monkeypatch.setattr(cli, "HTTP_CLIENT", chat)
        monkeypatch.setattr(cli, "SLEEP", lambda seconds: None)

    # ---- コマンド
    def cli(self, command: str, *argv: str) -> int:
        return cli.main([command, "--config", str(self.config), *argv])

    def run(self, as_of: date = A3) -> int:
        return self.cli("run", "--as-of", as_of.isoformat())

    def import_review(self, as_of: date = A3, result: Path | None = None) -> int:
        extra = ["--result", str(result)] if result is not None else []
        return self.cli("import-review", "--as-of", as_of.isoformat(), *extra)

    def send(self, now: str, as_of: date = A3) -> int:
        return self.cli("send", "--as-of", as_of.isoformat(), "--now", now)

    def unlock(self) -> int:
        return self.cli("unlock")

    # ---- 出力と状態を読む
    def out(self, as_of: date = A3) -> Path:
        return self.dir / "out" / as_of.isoformat()

    def run_log(self, as_of: date = A3) -> dict:
        return json.loads((self.out(as_of) / "run-log.json").read_text(encoding="utf-8"))

    def morning(self, as_of: date = A3) -> list[dict]:
        return read_csv(self.out(as_of) / "morning.csv")

    def morning_md(self, as_of: date = A3) -> str:
        return (self.out(as_of) / "morning.md").read_text(encoding="utf-8")

    def requests(self, as_of: date = A3) -> list[dict]:
        return json.loads((self.out(as_of) / "review-request.json").read_text(encoding="utf-8"))["requests"]

    def state(self) -> State:
        return State(self.cfg().paths.state)

    def records(self, status: str | None = None):
        with self.state() as st:
            return st.records(status)

    def posts(self):
        return read_posts_file(self.posts_file)

    def truth(self) -> list[dict]:
        return read_csv(self.dir / "truth.csv")

    def expected(self) -> dict:
        return json.loads((self.dir / "expected.json").read_text(encoding="utf-8"))

    def plain_review(self, as_of: date = A3, a0: str = "なし") -> Path:
        """全部「問題なし」と答えた下読みの結果を、決まった置き場に書く(AI は呼ばない)。"""
        results = []
        for r in self.requests(as_of):
            if r["aspect"] == "A0":
                results.append({"request_id": r["request_id"], "choice": a0, "quote": ""})
            elif r["aspect"] == "A1":
                results.append({"request_id": r["request_id"], "choice": "続けられる", "quote": ""})
            elif r["aspect"] == "A2":
                results.append({"request_id": r["request_id"], "choice": "漏れなし", "quote": ""})
            else:
                results.append({"request_id": r["request_id"], "kind": "判断できない", "next_step": "判断できない", "quote": ""})
        path = self.out(as_of) / "review-result.json"
        path.write_text(json.dumps({"request_set": "", "results": results}, ensure_ascii=False), encoding="utf-8")
        return path
