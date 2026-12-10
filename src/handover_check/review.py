"""下読み(AI)の受け口(§7)。ツールは AI を呼ばない。依頼を書き、結果を検査するだけ。"""

from __future__ import annotations

import json
import re
from datetime import date
from typing import Collection, Sequence

from . import normalize as nz
from .config import Config
from .model import (
    A3_KINDS, A3_NEXT_STEPS, ABSTAIN, ASPECT_CHOICES, KIND_CANCEL, KIND_COMPLAINT, KIND_DEAL,
    Block, DroppedReview, Finding, Report, ReviewRequest, ReviewRequestSet, ReviewResult, sha256_text,
)

# 捨てる理由の語(§7.4 の表のとおり。run-log.json にそのまま出る)
DROP_FILE = "ファイルが読めない"
DROP_SHAPE = "形が違う"
DROP_UNKNOWN = "依頼に無い・古い"
DROP_DUPLICATE = "重複"
DROP_WORD = "決めた語でない"
DROP_NO_QUOTE = "引用が無い"
DROP_QUOTE_MISSING = "引用が原文に無い"
DROP_QUOTE_IN_PROMISE = "引用が約束の欄にもある"

QUOTE_MAX = 200  # §7.4 の検査5
# 結果のファイルは人の手を経て外から来る。読む前に大きさで切る(メモリを食いつぶす入力を解析しない)
MAX_RESULT_CHARS = 5_000_000

_KEYS_CHOICE = frozenset({"request_id", "choice", "quote"})
_KEYS_A3 = frozenset({"request_id", "kind", "next_step", "quote"})
_KEYS_ANY = _KEYS_CHOICE | _KEYS_A3
# 引用が要る語(§7.4 の検査5)。A3 は別に見る
_QUOTE_NEEDED = {"A0": "あり", "A1": "足りない", "A2": "漏れあり"}
# 依頼に無い request_id を記録に残してよい形。AI が本文を request_id に入れてきても、記録に写さないため。
# 形だけでは足りない(空白の無い文は先頭の部分に入る)。先頭が、知っている投稿ID のときだけ写す(_logged_id)
_ID_SHAPE = re.compile(r"(?P<post>[^\s#]{1,64})#\d{1,6}#[0-9a-f]{8}#A[0-3]")


# ---- 依頼の組み立て(§7.1、§7.2) ----------------------------------------------


def _filled(raws: Sequence[str]) -> tuple[str, ...]:
    return tuple(r for r in raws if nz.structural(r).replace("\n", ""))


def _reason_texts(block: Block, cfg: Config) -> tuple[str, ...]:
    """理由つきの欄の、理由の文(元の文字)。見出しの得意先と、引き継ぎの `次回未定(理由:…)` も入る(§3.5、§6.6)。"""
    out: list[str] = []
    if block.customer_raw:
        r = nz.reasoned(block.customer_raw, cfg)
        if r:
            out.append(r.reason)
    for f in block.fields:
        r = nz.reasoned(f.raw, cfg)
        if r:
            out.append(r.reason)
        elif f.name == "引き継ぎ":
            h = nz.parse_handover(f.raw, cfg)
            if h.kind == nz.HANDOVER_UNDECIDED and h.reason:
                out.append(h.reason)
    return tuple(out)


def _sendable(block: Block, cfg: Config) -> bool:
    """AI に本文を渡してよいブロックか。

    取消・読めなかった・参照のブロックは対象外(§7.1、§3.6)。参照の行と、本文に担当コードの形の文字が
    あるブロックも渡さない(§7.2 の「担当コードを入れない」を、本文に書かれた場合にも守るため。
    渡さなければ A0 の結果が無いので、届け先は主任に倒れる §8.3c)。
    """
    if not block.checkable or block.number < 1 or block.get("参照") is not None:
        return False
    # ハイフンを別の字(− ‐ – ー など)で書いた担当コードも、読めばだれか分かるので同じに扱う
    return cfg.format.author_code.search(nz.fold_dashes(nz.structural(block.block_text))) is None


def _block_requests(report: Report, block: Block, has_gap: bool, cfg: Config) -> list[ReviewRequest]:
    def make(aspect: str, sources: tuple[str, ...], exclude: tuple[str, ...] = ()) -> ReviewRequest:
        rid = f"{report.post_id}#{block.number}#{block.text_hash8}#{aspect}"
        return ReviewRequest(rid, aspect, report.post_id, block.number, block.block_text, sources, exclude)

    out: list[ReviewRequest] = []
    if has_gap:
        out.append(make("A0", (block.block_text,)))
    contents = _filled([f.raw for f in block.all("内容")])
    # 種別が2回書かれた欄は「読めなかった」(§3.3)。種別が分からないので A1 の対象にしない
    kind_entry = block.get("種別")
    kind = nz.parse_kind(kind_entry.raw if kind_entry else None, cfg)
    kind_word = kind.word if kind.state == nz.READ_OK and "種別" not in block.duplicated else None
    if contents:
        if kind_word in (KIND_DEAL, KIND_COMPLAINT):
            out.append(make("A1", contents))
        if kind_word != KIND_CANCEL:
            exclude = _filled([f.raw for f in block.fields if f.name in ("約束", "引き継ぎ")])
            out.append(make("A2", contents, exclude))
    reasons = _reason_texts(block, cfg)
    if reasons:
        out.append(make("A3", reasons))
    return out


def build_requests(
    reports: Sequence[Report], findings: Sequence[Finding], cfg: Config, as_of: date
) -> ReviewRequestSet:
    """下読みの依頼を組み立てる(§7.1、§7.2)。review-request.json には ReviewRequestSet.to_dict() を書く。

    - 対象のブロックは §7.1 の表。A0 は、M02〜M07 の書き漏れ(Finding.author_candidate)が1件でもあるブロック。
    - request_id は `<投稿ID>#<ブロック番号>#<Block.text_hash8>#<観点>`。並びは request_id の昇順。
    - quote_sources / exclude_sources に、検査6・7 で引用を探す原文を入れる(JSON には出ない)。
    - 担当コード・投稿者・投稿の時刻・台帳の中身を入れない。
    - request_set の作り方は ReviewRequestSet の docstring。
    """
    gaps = {(f.post_id, f.block) for f in findings if f.author_candidate}
    by_id: dict[str, ReviewRequest] = {}
    for report in reports:
        for block in report.blocks:
            if not _sendable(block, cfg):
                continue
            for req in _block_requests(report, block, (report.post_id, block.number) in gaps, cfg):
                by_id.setdefault(req.request_id, req)  # 同じ id は最初の1件だけ(結果との対応を1対1に保つ)
    requests = tuple(by_id[k] for k in sorted(by_id))
    payload = json.dumps([r.to_dict() for r in requests], sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return ReviewRequestSet(as_of, sha256_text(payload), requests)


# ---- 結果の検査(§7.4) --------------------------------------------------------


class _DuplicateKeys:
    """同じキーが2回あるオブジェクトの印。json は後の値で黙って上書きするので、形が違うものとして落とす。"""


def _pairs(pairs: list) -> object:
    keys = [k for k, _ in pairs]
    return _DuplicateKeys() if len(set(keys)) != len(keys) else dict(pairs)


def _reject_constant(_: str) -> None:
    raise ValueError("NaN などは JSON の値として認めない")


def _logged_id(value: object, known_posts: Collection[str]) -> str:
    """捨てた記録に残す request_id。依頼の id の形で、先頭が知っている投稿ID のものだけを写す。ほかは空にする。

    結果のファイルは外から来る。request_id に本文の切れ端や担当コードが書かれていても、run-log.json には
    理由の語と件数だけが残る(§15「件数と鍵だけ」)。知っている投稿ID は、ツールが自分で持っている鍵なので写してよい。
    """
    if not isinstance(value, str):
        return ""
    m = _ID_SHAPE.fullmatch(value)
    return value if m and m.group("post") in known_posts else ""


def _check_one(item: object, by_id: dict, seen: set, known_posts: Collection[str]) -> ReviewResult | DroppedReview:
    # 検査1: 形。観点ごとの項目は、依頼を引いた後(検査3の後)にもう一度見る
    if not isinstance(item, dict):
        return DroppedReview("", DROP_SHAPE)
    rid = item.get("request_id")
    if not isinstance(rid, str):
        return DroppedReview("", DROP_SHAPE)
    if not set(item) <= _KEYS_ANY or not all(isinstance(v, str) for v in item.values()):
        if rid in by_id:
            # 形で落ちた1件めの後に、同じ依頼の2件めを採らない(どちらが正しいかツールは決めない)
            seen.add(rid)
            return DroppedReview(rid, DROP_SHAPE)
        return DroppedReview(_logged_id(rid, known_posts), DROP_SHAPE)
    # 検査2: いまの依頼にあるか。本文が変われば id のハッシュが変わるので、古い結果はここで落ちる
    req = by_id.get(rid)
    if req is None:
        return DroppedReview(_logged_id(rid, known_posts), DROP_UNKNOWN)
    # 検査3: 2件め以降。1件めが後の検査で落ちても、2件めは採らない(どちらが正しいかツールは決めない)
    if rid in seen:
        return DroppedReview(rid, DROP_DUPLICATE)
    seen.add(rid)
    is_a3 = req.aspect == "A3"
    keys = set(item)
    if not keys <= (_KEYS_A3 if is_a3 else _KEYS_CHOICE):
        return DroppedReview(rid, DROP_SHAPE)
    if not ({"kind", "next_step"} if is_a3 else {"choice"}) <= keys:
        return DroppedReview(rid, DROP_SHAPE)
    quote = item.get("quote", "")
    # 検査4
    if is_a3:
        if item["kind"] not in A3_KINDS or item["next_step"] not in A3_NEXT_STEPS:
            return DroppedReview(rid, DROP_WORD)
        needs_quote = ABSTAIN not in (item["kind"], item["next_step"])
    else:
        if item["choice"] not in ASPECT_CHOICES[req.aspect]:
            return DroppedReview(rid, DROP_WORD)
        needs_quote = item["choice"] == _QUOTE_NEEDED[req.aspect]
    # 検査5
    if needs_quote and (not quote.strip() or len(quote) > QUOTE_MAX):
        return DroppedReview(rid, DROP_NO_QUOTE)
    # 検査6: 要らない場合でも、書いてある引用は確かめる(原文に無い引用を主任の一覧に載せない)
    if quote:
        if "\n" in quote or "\r" in quote or len(quote) > QUOTE_MAX:
            return DroppedReview(rid, DROP_QUOTE_MISSING)
        if not any(quote in src for src in req.quote_sources):
            return DroppedReview(rid, DROP_QUOTE_MISSING)
    # 検査7: 約束・引き継ぎの欄に同じ文字があるなら、漏れていない
    if req.aspect == "A2" and needs_quote and any(quote in src for src in req.exclude_sources):
        return DroppedReview(rid, DROP_QUOTE_IN_PROMISE)
    if is_a3:
        return ReviewResult(rid, req.aspect, req.post_id, req.block, kind=item["kind"],
                            next_step=item["next_step"], quote=quote)
    return ReviewResult(rid, req.aspect, req.post_id, req.block, choice=item["choice"], quote=quote)


def validate_results(
    request: ReviewRequestSet, raw_json_text: str, known_post_ids: Collection[str] = ()
) -> tuple[tuple[ReviewResult, ...], tuple[DroppedReview, ...]]:
    """結果の JSON を1件ずつ検査し、(通った結果, 捨てた理由の一覧) を返す(§7.4)。

    - 検査の順と理由の語は §7.4 の表のとおり。落ちたらその1件だけ捨てる。
    - ファイル全体が読めない・results が配列でない → ((), (DroppedReview("", "ファイルが読めない"),))。
    - request_set が違っても取り込む(古いものは検査2で落ちる)。
    - `判断できない` は通った結果に入れる(ReviewResult.abstained が True。使う側が「下読み無し」と同じに扱う)。
    - 入力は信用しない。例外を外に出さない。引用や本文をログに出さない。
    - 依頼に無い request_id は、先頭の投稿ID が、いまの依頼か known_post_ids(状態に写しのある投稿)にあるときだけ
      記録に写す。ほかは空にして、理由の語だけを残す。
    """
    whole = ((), (DroppedReview("", DROP_FILE),))
    if not isinstance(raw_json_text, str) or len(raw_json_text) > MAX_RESULT_CHARS:
        return whole
    try:
        data = json.loads(raw_json_text.lstrip("﻿"), object_pairs_hook=_pairs, parse_constant=_reject_constant)
    except (ValueError, RecursionError, MemoryError):  # 壊れた JSON、深すぎる入れ子
        return whole
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        return whole
    by_id = {r.request_id: r for r in request.requests}
    known_posts = {r.post_id for r in request.requests} | set(known_post_ids)
    seen: set[str] = set()
    passed: list[ReviewResult] = []
    dropped: list[DroppedReview] = []
    for item in data["results"]:
        try:
            checked = _check_one(item, by_id, seen, known_posts)
        except Exception:  # 1件の検査の失敗で全体を止めない。中身は記録に出さない
            checked = DroppedReview("", DROP_SHAPE)
        (passed if isinstance(checked, ReviewResult) else dropped).append(checked)
    return tuple(passed), tuple(dropped)
