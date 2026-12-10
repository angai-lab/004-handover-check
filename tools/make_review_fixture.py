#!/usr/bin/env python3
"""下読みの結果の見本 tests/fixtures/review-result.json を作る(AI は呼ばない)。

答えは、開発用のデータの正解(sample-data/dev/review-key.csv。仕込みの表から作ったもの)から機械的に決める。
ツールから借りるのは、依頼の一覧(request_id と block_text)だけ。
当たり・外れ・壊れたものを、決まった相手(仕込みの pid)に混ぜる。どれを混ぜたかは review-result.notes.json に書く。

使い方: .venv/bin/python tools/make_review_fixture.py
"""

from __future__ import annotations

import csv
import json
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from handover_check import fetch, parse, review, rules  # noqa: E402
from handover_check.config import load_config  # noqa: E402
from handover_check.ledgers import load_ledgers  # noqa: E402

AS_OF = date(2027, 4, 26)
NEXT_STEP = {"価格や条件が未定": "価格の確認", "先方の不在": "再訪の日程", "担当者の交代": "担当者の確認", "その他": "なし"}


def content_head(block_text: str) -> str:
    """ブロックの本文から、内容の欄の先頭の数文字(原文のまま)。"""
    for line in block_text.split("\n"):
        if line.startswith("内容:") and len(line) > 5:
            return line[3:].rstrip("。")[:8]
    return ""


def build(dev: Path) -> tuple[dict, dict]:
    cfg = load_config(dev / "config.toml")
    posts = fetch.read_posts_file(dev / "posts.json")
    reports = parse.build_reports(posts, cfg).reports
    findings = rules.check_reports(reports, load_ledgers(cfg), cfg, AS_OF).findings
    requests = review.build_requests(reports, findings, cfg, AS_OF)
    with (dev / "review-key.csv").open(encoding="utf-8-sig", newline="") as f:
        key = {(r["post_id"], int(r["block"])): r for r in csv.DictReader(f)}
    pid_at = {(r["post_id"], int(r["block"])): r["pid"] for r in key.values()}

    results: list = []
    notes: dict = {"as_of": AS_OF.isoformat(), "roles": {}, "expected_dropped": [], "a0": {}}

    def role(name: str, request_id: str, dropped: str = "") -> None:
        notes["roles"][name] = request_id
        if dropped:
            notes["expected_dropped"].append({"request_id": request_id, "reason": dropped})

    for req in requests.requests:
        k = key.get((req.post_id, req.block))
        pid = pid_at.get((req.post_id, req.block), "")
        rid = req.request_id
        if req.aspect == "A0":
            circ = bool(k and k["circumstance"] == "1")
            item = {"request_id": rid, "choice": "あり" if circ else "なし", "quote": k["quote"] if circ else ""}
            answer = item["choice"]  # 検査を通った後に、届け先が見る答え("" は結果なし)
            if pid == "free-change":  # 外れ: 事情があるのに「なし」
                item.update(choice="なし", quote="")
                answer = "なし"
                role("wrong_miss", rid)
            elif pid == "m03-status":  # 外れ: 事情が無いのに「あり」(引用は原文にある)
                item.update(choice="あり", quote=content_head(req.block_text))
                answer = "あり"
                role("wrong_false", rid)
            elif pid == "word-closed":  # 壊れ: 引用が原文に無い
                item.update(choice="あり", quote="先方の都合で延期になった")
                answer = ""
                role("quote_not_in_text", rid, "引用が原文に無い")
            elif pid == "word-absent":  # 壊れ: 引用が要るのに空
                item.update(choice="あり", quote="")
                answer = ""
                role("quote_empty", rid, "引用が無い")
            elif pid == "m04-unit":  # 壊れ: 古いハッシュ(ブロックの本文が変わる前の依頼)
                parts = rid.split("#")
                stale = "#".join([parts[0], parts[1], "00000000", parts[3]])
                item["request_id"] = stale
                answer = ""
                role("stale_hash", stale, "依頼に無い・古い")
            elif pid == "m05-qty":  # 壊れ: 決めた語でない
                item["choice"] = "たぶんなし"
                answer = ""
                role("bad_choice", rid, "決めた語でない")
            elif pid == "m07-nodue":  # 壊れ: 知らない項目がある
                item["comment"] = "念のため"
                answer = ""
                role("bad_shape", rid, "形が違う")
            elif pid == "m06-none":  # 棄権
                item.update(choice="判断できない", quote="")
                answer = "判断できない"
                role("abstain", rid)
            elif pid == "m03-promise":  # 結果が無い(書き忘れ)
                notes["roles"]["missing"] = rid
                notes["a0"][rid] = ""
                continue
            results.append(item)
            if pid == "m06-wait":  # 壊れ: 同じ request_id の2件め
                results.append({"request_id": rid, "choice": "あり", "quote": content_head(req.block_text)})
                role("duplicate", rid, "重複")
            notes["a0"][rid] = answer
        elif req.aspect == "A1":
            if pid == "m04-nonum":
                results.append({"request_id": rid, "choice": "足りない", "quote": content_head(req.block_text)})
                role("a1_short", rid)
            else:
                results.append({"request_id": rid, "choice": "続けられる", "quote": ""})
        elif req.aspect == "A2":
            if pid == "m07-two":  # 壊れ: 引用が約束の欄にもある(漏れではない)
                results.append({"request_id": rid, "choice": "漏れあり", "quote": "納品日"})
                role("quote_in_promise", rid, "引用が約束の欄にもある")
            elif pid == "m03-status-unread":
                results.append({"request_id": rid, "choice": "漏れあり", "quote": "結論は次回"})
                role("a2_leak", rid)
            else:
                results.append({"request_id": rid, "choice": "漏れなし", "quote": ""})
        else:  # A3
            if k and k["reasoned"] == "1" and k["quote"]:
                results.append({"request_id": rid, "kind": k["reason_kind"], "next_step": NEXT_STEP[k["reason_kind"]],
                                "quote": k["quote"]})
            else:
                results.append({"request_id": rid, "kind": "判断できない", "next_step": "判断できない", "quote": ""})
    # 壊れ: 依頼に無い ID、オブジェクトでない結果
    results.append({"request_id": "p9999#1#deadbeef#A0", "choice": "なし", "quote": ""})
    role("unknown_id", "p9999#1#deadbeef#A0")
    # 依頼にも状態にも無い投稿ID の request_id は、記録に写らない(理由の語だけが残る。仕様 §7.4.1)
    notes["expected_dropped"].append({"request_id": "", "reason": "依頼に無い・古い"})
    results.append("なし")
    notes["expected_dropped"].append({"request_id": "", "reason": "形が違う"})
    notes["expected_dropped"].sort(key=lambda d: (d["request_id"], d["reason"]))
    notes["requests"] = len(requests.requests)
    notes["results"] = len(results)
    return {"request_set": requests.request_set, "results": results}, notes


def main() -> int:
    out = ROOT / "tests" / "fixtures"
    out.mkdir(parents=True, exist_ok=True)
    result, notes = build(ROOT / "sample-data" / "dev")
    (out / "review-result.json").write_text(json.dumps(result, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    (out / "review-result.notes.json").write_text(
        json.dumps(notes, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print(f"下読みの見本を書きました: 依頼 {notes['requests']} 件に、結果 {notes['results']} 件"
          f"(捨てられるはずのもの {len(notes['expected_dropped'])} 件)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
