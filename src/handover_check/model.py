"""部品のあいだで受け渡す型。ここが食い違いを防ぐ唯一の置き場(条文は docs/spec.md)。

決まり:
- 型はすべて frozen。組み立て直すときは dataclasses.replace を使う。
- 出力と AI への依頼に担当コード・投稿者・投稿の時刻を出さない(§7.2、§11、§12)。
  担当コードを持つ型は Post / Report / Reference / Visit / Message だけ。Finding・HFinding・Note・OpenItem には持たせない。
- Finding.lines と Block には日報の本文が入る。ログと run-log.json には出さない(§15)。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import date
from typing import Mapping

# ---- 決まった語(§3.4) -------------------------------------------------------

FIELD_NAMES = ("種別", "状態", "内容", "品目", "金額", "約束", "引き継ぎ", "参照")
FIELD_CUSTOMER = "得意先"  # 見出しの中、または 訂正・追加 の返信の行に出る(§4)
MULTI_FIELDS = frozenset({"約束"})  # 何行あってもよい欄(§3.3)
FREE_TEXT_FIELDS = frozenset({"内容"})  # 前処理をかけない欄(§3.1)

KIND_ROUTINE, KIND_DEAL, KIND_COMPLAINT, KIND_CANCEL = "定例", "商談", "苦情", "中止"
KINDS = (KIND_ROUTINE, KIND_DEAL, KIND_COMPLAINT, KIND_CANCEL)
STATUS_DONE = "完了"
STATUSES = (STATUS_DONE, "返事待ち", "見積もり待ち", "社内確認中", "次回未定")
REASON_WORDS = ("不可", "不明", "台帳外")  # 理由つきの書き出し(§3.5)
WORD_NONE = "なし"

_COMMON = ("種別", "状態", "内容", "約束", "引き継ぎ")
# 種別ごとの必須の欄(§3.4)。None は「種別が無い・読めない」
REQUIRED_FIELDS: Mapping[str | None, tuple[str, ...]] = {
    KIND_ROUTINE: _COMMON,
    KIND_DEAL: ("種別", "状態", "内容", "品目", "金額", "約束", "引き継ぎ"),
    KIND_COMPLAINT: _COMMON,
    KIND_CANCEL: ("種別",),
    None: _COMMON,
}

# ---- 規則・観点 --------------------------------------------------------------

RULES_M = ("M01", "M02", "M03", "M04", "M05", "M06", "M07")
RULES_H = ("H01", "H02", "H03", "H04")
AUTHOR_RULES = ("M02", "M03", "M04", "M05", "M06", "M07")  # 本人あてにできる規則(§8)
ASPECTS = ("A0", "A1", "A2", "A3")
ABSTAIN = "判断できない"
ASPECT_CHOICES: Mapping[str, tuple[str, ...]] = {
    "A0": ("あり", "なし", ABSTAIN),
    "A1": ("続けられる", "足りない", ABSTAIN),
    "A2": ("漏れなし", "漏れあり", ABSTAIN),
}
A3_KINDS = ("先方の不在", "担当者の交代", "価格や条件が未定", "その他", ABSTAIN)
A3_NEXT_STEPS = ("再訪の日程", "担当者の確認", "価格の確認", "台帳の更新", "なし", ABSTAIN)

# 判定(§5、§12.1 の outcome と同じ語)
OUTCOME_GAP, OUTCOME_UNREADABLE, OUTCOME_LEDGER, OUTCOME_REASONED = "gap", "unreadable", "ledger", "reasoned"
OUTCOMES = (OUTCOME_GAP, OUTCOME_UNREADABLE, OUTCOME_LEDGER, OUTCOME_REASONED)

# 届け先(§8)。hold は「保留」(取得が途中の実行。主任あてにも落とさない §8.4d)
DEST_AUTHOR, DEST_SUPERVISOR, DEST_HOLD = "author", "supervisor", "hold"

# 指摘の状態(§9.2)
ST_PENDING, ST_SENT, ST_SUPERVISOR, ST_RESOLVED, ST_VOID = "pending", "sent", "supervisor", "resolved", "void"

# 終了コード(§13)
EXIT_OK, EXIT_INPUT, EXIT_PARTIAL, EXIT_HELD, EXIT_LIMIT, EXIT_LOCKED = 0, 1, 2, 3, 4, 5

# Note.kind(指摘ではない、主任の一覧の行)
NOTE_OFF_PLAN = "off_plan"  # 予定表外(§6.1)
NOTE_REPLY_REJECTED = "reply_rejected"  # 反映できなかった返信(§4.3、§8.6)
NOTE_UNREADABLE_REPORT = "unreadable_report"  # 読めなかった日報(§3.2)
NOTE_UNREADABLE_BLOCK = "unreadable_block"  # 読めなかったブロック(§3.3、§3.6)
NOTE_DONE_UNMATCHED = "done_unmatched"  # 済の相手が見つからない(§6.8)
NOTE_EDITED = "edited"  # 元の投稿が編集された(§4.5)
NOTE_KINDS = (
    NOTE_OFF_PLAN, NOTE_REPLY_REJECTED, NOTE_UNREADABLE_REPORT,
    NOTE_UNREADABLE_BLOCK, NOTE_DONE_UNMATCHED, NOTE_EDITED,
)

# 未決の一覧の「種類」(§11)と、主任の処理の「対象」(§6.13)は同じ語を使う
ITEM_CARRYOVER, ITEM_COMPLAINT, ITEM_PROMISE = "持ち越し", "苦情", "約束"
ACTION_RESOLVE, ACTION_HOLD = "解決", "保留"


class InputError(Exception):
    """設定か入力の誤り。処理の前に止め、終了コード 1(§13)。文は日本語で「何が・どこで・どう直すか」。"""


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---- 投稿と日報 --------------------------------------------------------------


@dataclass(frozen=True)
class Post:
    """取得した投稿そのもの(§2)。"""

    id: str
    author: str
    posted_at: str  # YYYY-MM-DDTHH:MM:SS(時刻帯なし)。文字列のまま比べる
    text: str
    attachments: int = 0
    reply_to: str | None = None

    @property
    def text_hash(self) -> str:
        """本文の SHA-256(§4.5 の版の判定)。"""
        return sha256_text(self.text)

    @property
    def order(self) -> tuple[str, str]:
        """反映と並びの順(§4.1)。"""
        return (self.posted_at, self.id)


@dataclass(frozen=True)
class FieldEntry:
    """ブロックの中の欄1つ(約束は1行が1つ)。

    raw   … コロンの後の元の文字(両端の空白だけ除く。続きの行は改行でつなぐ)。引用の確かめに使う
    value … normalize.field_value をかけた値。内容の欄は raw と同じ
    lines … 元の行そのまま(本人あての文面に引用する)
    """

    name: str
    raw: str
    value: str
    lines: tuple[str, ...] = ()


@dataclass(frozen=True)
class Reference:
    """`参照:T-03 ■2`(§3.6)。"""

    author: str
    number: int


@dataclass(frozen=True)
class Block:
    """いまの日報のブロック1つ(出し直しを反映した後 §4.4)。

    number     … ■の番号。見出しが読めないブロックは 0
    ordinal    … 日報の中で何番目か(1から。number が 0 のときの見分けに使う)
    customer   … 見出しの得意先の値(前処理の後)。`得意先:` が無ければ None、値が空なら ""。
                 理由つき(`台帳外(理由:…)`)もそのまま入る。形と台帳の判定は rules(M02)がする
    customer_raw … 同じ値の元の文字
    fields     … 欄を出た順に。同じ欄が2回出た分も入れ、その名前を duplicated に入れる(約束は除く)
    block_text … 見出しを含む元の文字(前処理をかけない)。訂正の後は「元の見出しの行+訂正の2行目以降」
                 (訂正に `得意先:` の行があれば、見出しの行はその値で組み直す)、
                 追加は「`■n 得意先:<値>` の行+2行目以降」。AI への依頼とハッシュに使う(§7.2)
    voided     … 取消済み(§4)。規則をかけない
    reference  … 参照の行が読めたとき。unreadable が "" なら有効な参照で、ほかの規則をかけない(§3.6)
    unreadable … 読めなかったブロックの理由("見出しが読めない" "番号の重複" "参照先が無い"
                 "参照とほかの欄が混ざっている"。語の正本は parse.WHY_*)。"" なら読めた。
                 理由の語で分岐しない(空かどうかだけを見る)
    """

    number: int
    ordinal: int
    customer: str | None
    customer_raw: str | None
    fields: tuple[FieldEntry, ...]
    block_text: str
    duplicated: frozenset[str] = frozenset()
    voided: bool = False
    void_reason: str = ""
    reference: Reference | None = None
    unreadable: str = ""

    def get(self, name: str) -> FieldEntry | None:
        """その欄の最初の1つ。無ければ None。"""
        for f in self.fields:
            if f.name == name:
                return f
        return None

    def all(self, name: str) -> tuple[FieldEntry, ...]:
        return tuple(f for f in self.fields if f.name == name)

    @property
    def text_hash8(self) -> str:
        """request_id に入れる、ブロックの本文の SHA-256 の先頭8桁(§7.2)。"""
        return sha256_text(self.block_text)[:8]

    @property
    def checkable(self) -> bool:
        """M02〜M07 をかけてよいブロックか(取消・参照・読めなかった を除く)。"""
        return not self.voided and not self.unreadable and self.reference is None


@dataclass(frozen=True)
class Report:
    """いまの日報(§4.4)。読めた日報だけがこの型になる。読めなかった日報は Note。"""

    post_id: str
    date: date
    author: str
    posted_at: str
    blocks: tuple[Block, ...]

    def block(self, number: int) -> Block | None:
        for b in self.blocks:
            if b.number == number and not b.unreadable:
                return b
        return None


@dataclass(frozen=True)
class Note:
    """指摘ではない、主任の一覧の行。担当コードを reason に書かない。"""

    kind: str  # NOTE_*
    post_id: str = ""  # 日報の投稿ID(返信の Note でも親の日報のID)
    block: int | None = None
    customer: str = ""
    report_date: date | None = None
    reason: str = ""


@dataclass(frozen=True)
class Dispute:
    """`誤り ■n <欄の名前>` の申し出(§4、§8.6)。送った指摘があるかは state が決める。"""

    post_id: str  # 日報の投稿ID
    block: int
    field: str  # 読み替え後の欄の名前
    reply_id: str
    report_date: date | None = None


@dataclass(frozen=True)
class ParseResult:
    reports: tuple[Report, ...]
    notes: tuple[Note, ...]
    skipped_posts: int  # 日報でない雑談(§3.2)
    skipped_replies: int  # 元の投稿者以外・決まった書き出しでない返信(§4.2)
    disputes: tuple[Dispute, ...]


# ---- 指摘 --------------------------------------------------------------------

# (post_id, block, rule, field, outcome)。状態・届け先・測定はこの5つ組で1件を見分ける。
# M01 は post_id と block が空なので、同じ予定の日の別の得意先が同じ5つ組になる。M01 は必ず主任あてで、状態にも
# 持たないので、5つ組で引く所(届け先・状態)では困らない。M01 を見分ける所(測定・一覧)は (field, customer) を使う
# 条文の鍵は先頭の4つ(§1)。M05 は1つの欄から判定の種類ごとに1件ずつ出る(§6.5)ので outcome を足して一意にした
FindingId = tuple[str, int, str, str, str]


@dataclass(frozen=True)
class Finding:
    """機械の点検(M01〜M07)が出す1件。

    M02〜M07: post_id と block は日報のもの。field は欄の名前(M02 は "得意先")。
              M07 は、同じブロックの同じ判定の約束の行を1件にまとめ、lines に行を並べる。
    M01:      post_id は ""、block は 0、field は予定の日付(YYYY-MM-DD)、customer は得意先。
              「日報が無い」は customer を "" にし、detail に予定の得意先を並べる(担当コードは書かない)。
    lines は該当の元の行(行が無ければ空)。本人あての文面の引用に使う。ログに出さない。
    """

    post_id: str
    block: int
    rule: str
    field: str
    customer: str
    report_date: date | None
    outcome: str  # OUTCOME_*
    detail: str
    lines: tuple[str, ...] = ()

    @property
    def key(self) -> tuple[str, int, str, str]:
        return (self.post_id, self.block, self.rule, self.field)

    @property
    def ident(self) -> FindingId:
        return (self.post_id, self.block, self.rule, self.field, self.outcome)

    @property
    def author_candidate(self) -> bool:
        """本人あての候補になりうるのは、M02〜M07 の書き漏れだけ(§8)。"""
        return self.rule in AUTHOR_RULES and self.outcome == OUTCOME_GAP


@dataclass(frozen=True)
class RulesResult:
    findings: tuple[Finding, ...]
    notes: tuple[Note, ...]  # 予定表外


@dataclass(frozen=True)
class HFinding:
    """得意先ごとの履歴の指摘(H01〜H04)。

    first_date … 最初に出るはずの日(§6.14。計算で求め、状態に持たない)
    is_new     … 新しく出たもの。False なら続いているもの
    day_count  … 何日目(first_date から基準日までの暦日+1)。新しく出たものも同じ式で入れる
    started    … H01・H02 は始まった日、H03 は期間の最初の苦情の日、H04 は None
    due        … H01 は次回予定、H04 は期日、ほかは None
    subject    … H04 は約束の内容(前処理の後)。ほかは ""
    uncertain  … 取得が途中の実行(§6.15)。新しい・続きの区別が未確定
    """

    rule: str
    customer: str
    first_date: date
    day_count: int
    is_new: bool
    detail: str
    started: date | None = None
    due: date | None = None
    subject: str = ""
    uncertain: bool = False


@dataclass(frozen=True)
class OpenItem:
    """未決の一覧 open-items.csv の1行(§11)。主任が閉じたものも理由つきで残す(§6.13)。"""

    customer: str
    kind: str  # ITEM_*
    started: date | None
    next_or_due: date | None
    day_count: int | None
    handling: str = ""  # ""/解決/保留
    reason: str = ""


@dataclass(frozen=True)
class HistoryResult:
    findings: tuple[HFinding, ...]
    open_items: tuple[OpenItem, ...]
    notes: tuple[Note, ...]  # 済の相手が見つからない


# ---- 下読み(§7) -------------------------------------------------------------


@dataclass(frozen=True)
class ReviewRequest:
    """依頼1件。to_dict に出るのは §7.2 の項目だけ(担当・投稿者・時刻を入れない)。

    quote_sources … 引用を探す原文(検査6)。A0 はブロックの本文、A1・A2 は内容の欄の raw、A3 は理由の文
    exclude_sources … A2 だけ。約束と引き継ぎの欄の raw(検査7)
    """

    request_id: str  # <投稿ID>#<ブロック番号>#<本文のハッシュ8桁>#<観点>
    aspect: str
    post_id: str
    block: int
    block_text: str
    quote_sources: tuple[str, ...] = ()
    exclude_sources: tuple[str, ...] = ()

    def to_dict(self) -> dict:
        d: dict = {"request_id": self.request_id, "aspect": self.aspect, "block_text": self.block_text}
        if self.aspect == "A3":
            d["kinds"] = list(A3_KINDS)
            d["next_steps"] = list(A3_NEXT_STEPS)
        else:
            d["choices"] = list(ASPECT_CHOICES[self.aspect])
        return d


@dataclass(frozen=True)
class ReviewRequestSet:
    """review-request.json の中身。requests は request_id の昇順。

    request_set は、requests を to_dict にした配列を、キーの順に並べた JSON
    (ensure_ascii=False, separators=(",", ":"))にした SHA-256。as_of は入れない(同じ日報なら日をまたいでも同じ)。
    """

    as_of: date
    request_set: str
    requests: tuple[ReviewRequest, ...]

    def to_dict(self) -> dict:
        return {
            "as_of": self.as_of.isoformat(),
            "request_set": self.request_set,
            "requests": [r.to_dict() for r in self.requests],
        }

    def get(self, request_id: str) -> ReviewRequest | None:
        for r in self.requests:
            if r.request_id == request_id:
                return r
        return None


@dataclass(frozen=True)
class ReviewResult:
    """検査を通った結果1件(§7.4)。A3 は kind と next_step、ほかは choice。"""

    request_id: str
    aspect: str
    post_id: str
    block: int
    choice: str = ""
    kind: str = ""
    next_step: str = ""
    quote: str = ""

    @property
    def abstained(self) -> bool:
        """`判断できない`。検査を通っても「下読み無し」と同じに扱う(§7.4)。A3 はどちらかが棄権なら棄権。"""
        if self.aspect == "A3":
            return ABSTAIN in (self.kind, self.next_step)
        return self.choice == ABSTAIN


@dataclass(frozen=True)
class DroppedReview:
    """捨てた結果1件。reason は §7.4 の表の語。ファイル全体を捨てたときは request_id を "" にする。"""

    request_id: str
    reason: str


# ---- 届け先(§8) -------------------------------------------------------------


@dataclass(frozen=True)
class GateDecision:
    """規則ごとの門(§8.2)。open が False なら reasons に閉じた理由を全部入れる。"""

    rule: str
    open: bool
    reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class RouteDecision:
    ident: FindingId
    dest: str  # DEST_*
    reasons: tuple[str, ...] = ()  # 主任・保留に倒した理由(当たったものを全部)


@dataclass(frozen=True)
class RuleMeasure:
    returned: int = 0
    wrong_no_gap: int = 0
    wrong_circumstance: int = 0
    missed: int = 0
    unreadable: int = 0

    @property
    def wrong(self) -> int:
        return self.wrong_no_gap + self.wrong_circumstance


@dataclass(frozen=True)
class GroupMeasure:
    """文体の組ごと・事情の種類ごとの内訳(§8.2 の 5、§12.2)。"""

    rule: str
    group: str  # "style" / "reason_kind"
    name: str
    returned: int = 0
    wrong: int = 0


@dataclass(frozen=True)
class Measurement:
    """measurement.json を読んだもの(§12.3)。門が見る。"""

    config_hash: str
    source: str  # "sample" / "own"
    with_review: bool
    rules: Mapping[str, RuleMeasure] = field(default_factory=dict)
    groups: tuple[GroupMeasure, ...] = ()
    review_checked: int = 0  # AI の節の頭に出す「n 件中」(§11)
    review_wrong: int = 0  # 同「m 件が正解と違いました」
    review_dropped: int = 0
    review_abstained: int = 0


# ---- 取得・送信・状態 --------------------------------------------------------


@dataclass(frozen=True)
class FetchResult:
    """取得の結果。partial なら「取得が途中」(§2.2、§6.15、§8.4d)。"""

    fetched: int
    partial: bool = False
    reason: str = ""  # 途中になった理由(本文・トークンを入れない)
    new_ids: tuple[str, ...] = ()
    edited_ids: tuple[str, ...] = ()  # 同じ id で本文が変わった投稿(§4.5)


@dataclass(frozen=True)
class FindingRecord:
    """状態に持つ指摘の履歴1行(§9.1)。担当コードを持たない。"""

    ident: FindingId
    customer: str
    report_date: date | None
    status: str  # ST_*
    first_seen: date
    sent_on: date | None = None
    closed_on: date | None = None
    pin: str = ""  # 主任あてに固定した訳("dispute" = 本人から誤りの申し出 / "cap" = 通数の上限)。朝の一覧の理由に使う


@dataclass(frozen=True)
class Message:
    """本人あての1通(日報1本につき1回の実行で1通 §8.5)。author は宛先。出力の表には出さない。"""

    post_id: str
    author: str
    report_date: date
    text: str
    idents: tuple[FindingId, ...]


@dataclass(frozen=True)
class SendResult:
    mode: str  # 実際に動いた動作(鍵がかかっていれば dry_run)
    sent: int = 0
    written: int = 0  # 試し実行で書いた文面の数
    held: int = 0  # 保留(時間帯・休業日・相手が予定表に無い)
    to_supervisor: int = 0  # 生涯の上限を超えて主任あてに回した指摘の数
    failed: bool = False
    exit_code: int = EXIT_OK


@dataclass(frozen=True)
class RunResult:
    """1回の実行でそろえた材料。report.write_outputs がこれだけを見て出力を書く(§11)。

    reviews が None なら、下読みを取り込んでいない実行(AI の節は「下読み無し」)。
    """

    as_of: date
    fetch: FetchResult
    parse: ParseResult
    findings: tuple[Finding, ...]
    hfindings: tuple[HFinding, ...]
    open_items: tuple[OpenItem, ...]
    notes: tuple[Note, ...]  # parse・rules・history の Note を合わせたもの
    request_set: ReviewRequestSet
    reviews: tuple[ReviewResult, ...] | None
    dropped_reviews: tuple[DroppedReview, ...]
    gate: Mapping[str, GateDecision]
    decisions: Mapping[FindingId, RouteDecision]
    records: tuple[FindingRecord, ...] = ()  # 状態の同期の後の履歴(本人に確認中・未対応の節に使う)
    unanswered: tuple[FindingId, ...] = ()  # 送ってから決めた営業日を過ぎても出ている(§9.2)
    measurement: Measurement | None = None
    # 取り込んだ結果の request_set が、いまの依頼と同じだったか(§7.4)。取り込んでいない・読めなかったときは None
    review_set_matches: bool | None = None
