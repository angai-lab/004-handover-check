"""状態(§9)。SQLite のファイル1つ。指摘の履歴に担当コードを持たない。"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import date, timedelta
from pathlib import Path
from typing import Iterator, Mapping, NamedTuple, Sequence

from .bizdays import Calendar
from .model import (
    AUTHOR_RULES,
    DEST_AUTHOR,
    DEST_HOLD,
    DEST_SUPERVISOR,
    ST_PENDING,
    ST_RESOLVED,
    ST_SENT,
    ST_SUPERVISOR,
    ST_VOID,
    Dispute,
    FetchResult,
    Finding,
    FindingId,
    FindingRecord,
    InputError,
    Message,
    Post,
    Report,
    RouteDecision,
)
from .writers import PRIVATE_FILE, make_private_dirs

# 主任あてに固定した訳。固定した行は、届け先が本人に戻っても pending に戻さない(二度と送らない §8.5、§8.6)
PIN_DISPUTE, PIN_CAP = "dispute", "cap"
# 届いたか分からない送信の失敗(応答が切れた・5xx)と、送った後にいちど消えてまた出た指摘。どちらも、もう送らない
PIN_UNCERTAIN, PIN_REAPPEARED = "uncertain", "reappeared"

_SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE posts (
    id TEXT PRIMARY KEY, author TEXT NOT NULL, posted_at TEXT NOT NULL, text TEXT NOT NULL,
    attachments INTEGER NOT NULL, reply_to TEXT, text_hash TEXT NOT NULL
);
CREATE TABLE findings (
    post_id TEXT NOT NULL, block INTEGER NOT NULL, rule TEXT NOT NULL, field TEXT NOT NULL, outcome TEXT NOT NULL,
    customer TEXT NOT NULL, report_date TEXT, status TEXT NOT NULL, first_seen TEXT NOT NULL,
    sent_on TEXT, closed_on TEXT, pin TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (post_id, block, rule, field, outcome)
);
CREATE TABLE recipients (
    post_id TEXT NOT NULL, block INTEGER NOT NULL, rule TEXT NOT NULL, field TEXT NOT NULL, outcome TEXT NOT NULL,
    author TEXT NOT NULL,
    PRIMARY KEY (post_id, block, rule, field, outcome)
);
CREATE TABLE sent_counts (post_id TEXT PRIMARY KEY, count INTEGER NOT NULL);
CREATE TABLE dispute_counts (reply_id TEXT NOT NULL, rule TEXT NOT NULL, PRIMARY KEY (reply_id, rule));
"""
_TABLES = ("meta", "posts", "findings", "recipients", "sent_counts", "dispute_counts")
_KEY = "post_id = ? AND block = ? AND rule = ? AND field = ? AND outcome = ?"
_OPEN = (ST_PENDING, ST_SENT)  # 宛先を持ってよい状態(§9.1)


class StateError(InputError):
    """状態のファイルを開けない・形が違う。処理の前に止める(終了コード 1)。"""


class LastRun(NamedTuple):
    """最後の run の記録(import-review と send が使う)。"""

    as_of: date
    fetch: FetchResult
    request_set: str


class Purged(NamedTuple):
    """purge が消した数。sent は、消した指摘のうち「本人に送った」記録があったものの数。"""

    posts: int
    findings: int
    sent: int = 0
    posts_left: int = 0


class Cursor(NamedTuple):
    """取得の印(§2.1)。next は中身を解釈しない文字列。"""

    next: str | None
    last_posted_at: str
    last_id: str


def _iso(day: date | None) -> str | None:
    return day.isoformat() if day else None


def _day(text: str | None) -> date | None:
    return date.fromisoformat(text) if text else None


class State:
    """状態の入口。with で開いて閉じる。書き込みは操作ごとに1つのトランザクションにする。

    指摘の履歴に持つのは M02〜M07 だけ(M01 と H は毎回計算し直す §6.14)。主キーは FindingId の5つ組。
    宛先(担当コード)は別の表に持ち、指摘が pending・sent のあいだだけ置く(§9.1)。
    """

    def __init__(self, path: Path):
        """ファイルが無ければ作り、鍵をかける(§9.3)。created に、新しく作ったかを入れる。"""
        self.path = Path(path)
        self.created = False
        db = None
        try:
            make_private_dirs(self.path.parent)
            if not self.path.exists():
                # 先に、持ち主だけが読める権限で空のファイルを作る(SQLite に作らせると umask まかせで、ほかの利用者から
                # 読める。状態には全部の投稿の本文と投稿者が入る)。空のファイルは、下で「新しく作った」として扱う
                try:
                    os.close(os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, PRIVATE_FILE))
                except FileExistsError:
                    pass
            # isolation_level=None: トランザクションの始めと終わりを自分で書く(操作ごとに1つにするため)
            db = self._db = sqlite3.connect(str(self.path), isolation_level=None)
            # 消した行の中身を、ファイルの中に残さない(空いた場所をゼロで埋める)。保持の期限で消した投稿の本文と
            # 担当コードが、ファイルを文字として読むと取り出せる、ということを防ぐ(§9.4)。接続ごとの設定なので毎回入れる
            db.execute("PRAGMA secure_delete = ON")
            have = {r[0] for r in self._db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        except (OSError, sqlite3.Error):
            if db is not None:
                db.close()
            raise StateError(
                f"状態のファイル {self.path} を開けません。設定の [paths] state の場所と、ファイルがこわれていないかを確かめてください。"
                "消して実行し直すと、取得し直して組み立て直します(鍵がかかるので、送信の前に unlock が要ります)。"
            ) from None
        if not have:
            # 空のファイルも「新しく作った」に入れる。履歴が無いまま送ると二重に届きうるので、鍵をかける(§9.3)
            with self._tx():
                # executescript は自分で COMMIT してしまうので、1文ずつ流す
                for statement in _SCHEMA.split(";"):
                    if statement.strip():
                        self._db.execute(statement)
                self._db.execute("INSERT INTO meta (key, value) VALUES ('locked', '1')")
            self.created = True
        elif not set(_TABLES) <= have:
            self._db.close()
            raise StateError(
                f"状態のファイル {self.path} の形が、このツールのものと違います。[paths] state の場所を確かめてください。"
                "別のツールのファイルでなければ、消して実行し直すと組み立て直します。"
            )

    def __enter__(self) -> "State":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        self._db.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield self._db
        except BaseException:
            self._db.execute("ROLLBACK")
            raise
        else:
            self._db.execute("COMMIT")

    def _meta(self, key: str) -> str | None:
        row = self._db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def _set_meta(self, key: str, value: str | None) -> None:
        self._db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value))

    # ---- 投稿の写しと取得の印 ----
    def upsert_posts(self, posts: Sequence[Post]) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """投稿を写す。(新しい id, 本文が変わった id) を返す(§2.2、§4.5。Post.text_hash で比べる)。"""
        new: list[str] = []
        edited: list[str] = []
        with self._tx() as db:
            for p in posts:
                row = db.execute("SELECT text_hash FROM posts WHERE id = ?", (p.id,)).fetchone()
                values = (p.author, p.posted_at, p.text, int(p.attachments), p.reply_to, p.text_hash, p.id)
                if row is None:
                    db.execute(
                        "INSERT INTO posts (author, posted_at, text, attachments, reply_to, text_hash, id)"
                        " VALUES (?, ?, ?, ?, ?, ?, ?)", values,
                    )
                    new.append(p.id)
                elif row[0] != p.text_hash:
                    db.execute(
                        "UPDATE posts SET author = ?, posted_at = ?, text = ?, attachments = ?, reply_to = ?,"
                        " text_hash = ? WHERE id = ?", values,
                    )
                    if p.id not in new and p.id not in edited:
                        edited.append(p.id)
        return tuple(new), tuple(edited)

    def all_posts(self) -> list[Post]:
        """持っている投稿を (posted_at, id) の昇順で返す。"""
        rows = self._db.execute(
            "SELECT id, author, posted_at, text, attachments, reply_to FROM posts ORDER BY posted_at, id"
        )
        return [Post(*r) for r in rows]

    def get_cursor(self) -> Cursor | None:
        posted_at = self._meta("cursor_posted_at")
        if posted_at is None:
            return None
        return Cursor(self._meta("cursor_next"), posted_at, self._meta("cursor_id") or "")

    def set_cursor(self, cursor: Cursor) -> None:
        with self._tx():
            self._set_meta("cursor_next", cursor.next)
            self._set_meta("cursor_posted_at", cursor.last_posted_at)
            self._set_meta("cursor_id", cursor.last_id)

    # ---- 指摘の履歴(§9.2) ----
    def sync_findings(
        self,
        findings: Sequence[Finding],
        decisions: Mapping[FindingId, RouteDecision],
        reports: Sequence[Report],
        as_of: date,
    ) -> tuple[FindingRecord, ...]:
        """点検の結果を履歴に反映し、遷移の表(§9.2)どおりに状態を変える。反映の後の全行を返す。

        - M02〜M07 の指摘だけを見る。DEST_AUTHOR → pending(宛先は reports から引いた担当)、
          DEST_SUPERVISOR → supervisor、DEST_HOLD → いまの状態のまま(無ければ行を作らない)。
        - sent は、届け先が変わっても sent のまま。出なくなったら resolved、ブロックが取消・日報が無ければ void。
        - 閉じた(supervisor・resolved・void)行の宛先を消す。
        - 届け先で主任に落ちただけの supervisor は、届け先が本人に戻れば pending に戻す(下読みを取り込む前の
          実行で主任に落ちたものを、取り込みの後で送れるように)。「誤り」の申し出と通数の上限で主任に移した行は戻さない。
        """
        by_post = {r.post_id: r for r in reports}
        current = {f.ident: f for f in findings if f.rule in AUTHOR_RULES}
        today = as_of.isoformat()
        with self._tx() as db:
            rows = {
                tuple(r[:5]): (r[5], r[6], r[7])
                for r in db.execute("SELECT post_id, block, rule, field, outcome, status, pin, sent_on FROM findings")
            }
            for ident, f in current.items():
                decision = decisions.get(ident)
                # 届け先が決まっていない指摘は主任に見せる(安全側)
                dest = decision.dest if decision else DEST_SUPERVISOR
                report = by_post.get(f.post_id)
                if dest == DEST_AUTHOR and report is None:
                    dest = DEST_SUPERVISOR  # 宛先を引けない
                old = rows.get(ident)
                if dest == DEST_HOLD:
                    continue  # 取得が途中。いまの状態のまま(§8.4d)
                if old is None:
                    status = ST_PENDING if dest == DEST_AUTHOR else ST_SUPERVISOR
                    db.execute(
                        "INSERT INTO findings (post_id, block, rule, field, outcome, customer, report_date, status,"
                        " first_seen, closed_on) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (*ident, f.customer, _iso(f.report_date), status, today,
                         today if status == ST_SUPERVISOR else None),
                    )
                else:
                    old_status, pin, sent_on = old
                    if old_status == ST_SENT:
                        status = ST_SENT  # 送った事実は消さない(§9.2)
                    elif sent_on is not None and not pin:
                        # いちど送った鍵が、消えた後でまた出た。§9.2 の表は「届け先に従う」だが、§8.5 の
                        # 「同じ鍵の指摘は二度と送らない」と食い違う。決まるまで送らない側に倒し、主任あてに固定する
                        status, pin = ST_SUPERVISOR, PIN_REAPPEARED
                        db.execute(f"UPDATE findings SET pin = ? WHERE {_KEY}", (pin, *ident))
                    elif dest == DEST_AUTHOR and not pin:
                        status = ST_PENDING
                    else:
                        status = ST_SUPERVISOR
                    if status != old_status:
                        db.execute(
                            f"UPDATE findings SET status = ?, closed_on = ? WHERE {_KEY}",
                            (status, today if status == ST_SUPERVISOR else None, *ident),
                        )
                    db.execute(
                        f"UPDATE findings SET customer = ?, report_date = ? WHERE {_KEY}",
                        (f.customer, _iso(f.report_date), *ident),
                    )
                if status == ST_PENDING:
                    db.execute(
                        "INSERT OR REPLACE INTO recipients (post_id, block, rule, field, outcome, author)"
                        " VALUES (?, ?, ?, ?, ?, ?)", (*ident, report.author),
                    )
            for ident, (old_status, _pin, _sent_on) in rows.items():
                if ident in current or old_status == ST_VOID:
                    continue
                report = by_post.get(ident[0])
                block = None
                if report is not None:
                    block = next((b for b in report.blocks if b.number == ident[1] and not b.unreadable), None)
                gone = block is None or block.voided
                status = ST_VOID if gone else ST_RESOLVED
                if status != old_status:
                    db.execute(
                        f"UPDATE findings SET status = ?, closed_on = ? WHERE {_KEY}", (status, today, *ident)
                    )
            self._drop_closed_recipients(db)
        return self.records()

    @staticmethod
    def _drop_closed_recipients(db: sqlite3.Connection) -> None:
        """閉じた指摘の宛先を消す(§9.1)。担当コードを要る間だけ持つため。"""
        db.execute(
            "DELETE FROM recipients WHERE NOT EXISTS (SELECT 1 FROM findings f WHERE f.post_id = recipients.post_id"
            " AND f.block = recipients.block AND f.rule = recipients.rule AND f.field = recipients.field"
            " AND f.outcome = recipients.outcome AND f.status IN (?, ?))", _OPEN,
        )

    def records(self, status: str | None = None) -> tuple[FindingRecord, ...]:
        sql = (
            "SELECT post_id, block, rule, field, outcome, customer, report_date, status, first_seen, sent_on,"
            " closed_on, pin FROM findings"
        )
        args: tuple = ()
        if status is not None:
            sql += " WHERE status = ?"
            args = (status,)
        sql += " ORDER BY post_id, block, rule, field, outcome"
        return tuple(
            FindingRecord(
                tuple(r[:5]), r[5], _day(r[6]), r[7], date.fromisoformat(r[8]), _day(r[9]), _day(r[10]), r[11] or "",
            )
            for r in self._db.execute(sql, args)
        )

    def recipient(self, ident: FindingId) -> str | None:
        """宛先の担当コード。pending・sent のあいだだけ返る。"""
        row = self._db.execute(f"SELECT author FROM recipients WHERE {_KEY}", tuple(ident)).fetchone()
        return row[0] if row else None

    def unanswered(self, as_of: date, calendar: Calendar, bizdays: int) -> tuple[FindingId, ...]:
        """sent のまま、送った日から bizdays 営業日を過ぎても出ている指摘(主任の一覧の「未対応」)。"""
        return tuple(
            r.ident for r in self.records(ST_SENT)
            if r.sent_on is not None and calendar.bizdays_since(r.sent_on, as_of) > bizdays
        )

    # ---- 送信の記録(§8.5) ----
    def sent_count(self, post_id: str) -> int:
        """その日報に、これまで送った通数。"""
        row = self._db.execute("SELECT count FROM sent_counts WHERE post_id = ?", (post_id,)).fetchone()
        return row[0] if row else 0

    def record_sent(self, message: Message, sent_on: date) -> int:
        """1通を送れた、と記録する(指摘を sent に、通数を +1)。その日報の通し番号を返す。"""
        with self._tx() as db:
            for ident in message.idents:
                db.execute(
                    f"UPDATE findings SET status = ?, sent_on = ?, closed_on = NULL WHERE {_KEY} AND status = ?",
                    (ST_SENT, sent_on.isoformat(), *ident, ST_PENDING),
                )
            db.execute(
                "INSERT INTO sent_counts (post_id, count) VALUES (?, 1)"
                " ON CONFLICT(post_id) DO UPDATE SET count = count + 1", (message.post_id,),
            )
            return db.execute("SELECT count FROM sent_counts WHERE post_id = ?", (message.post_id,)).fetchone()[0]

    def record_uncertain(self, message: Message, as_of: date) -> None:
        """届いたか分からない1通(応答が切れた・5xx)。指摘を主任あてに固定し、通数には数える。

        pending に残すと、次の実行で同じ文面がもう一度届きうる(§8.5「二度と送らない」)。sent にもしない
        (届いたと言えないので、「本人に確認中」には載せない)。通数は、届いたかもしれないので数える(送りすぎない側)。
        """
        with self._tx() as db:
            for ident in message.idents:
                db.execute(
                    f"UPDATE findings SET status = ?, closed_on = ?, pin = ? WHERE {_KEY} AND status = ?",
                    (ST_SUPERVISOR, as_of.isoformat(), PIN_UNCERTAIN, *ident, ST_PENDING),
                )
            db.execute(
                "INSERT INTO sent_counts (post_id, count) VALUES (?, 1)"
                " ON CONFLICT(post_id) DO UPDATE SET count = count + 1", (message.post_id,),
            )
            self._drop_closed_recipients(db)

    def to_supervisor(self, idents: Sequence[FindingId], as_of: date) -> None:
        """pending を supervisor に移す(生涯の通数の上限を超えたとき)。"""
        with self._tx() as db:
            for ident in idents:
                db.execute(
                    f"UPDATE findings SET status = ?, closed_on = ?, pin = ? WHERE {_KEY} AND status = ?",
                    (ST_SUPERVISOR, as_of.isoformat(), PIN_CAP, *ident, ST_PENDING),
                )
            self._drop_closed_recipients(db)

    # ---- 「誤り」の返信(§8.6) ----
    def apply_disputes(self, disputes: Sequence[Dispute], as_of: date) -> tuple[Dispute, ...]:
        """sent の指摘を supervisor に移し、規則ごとの件数を数える。同じ返信(reply_id)は1回だけ数える。

        送った指摘が無かった申し出を返す(呼ぶ側が Note(reply_rejected) にする)。
        数え済みの返信は、もう一度渡されても数えず、返しもしない(実行のたびに同じ返信が渡されるため)。
        """
        unmatched: list[Dispute] = []
        with self._tx() as db:
            for dp in disputes:
                if db.execute("SELECT 1 FROM dispute_counts WHERE reply_id = ?", (dp.reply_id,)).fetchone():
                    continue
                rules = [
                    r[0] for r in db.execute(
                        "SELECT DISTINCT rule FROM findings WHERE post_id = ? AND block = ? AND field = ? AND status = ?",
                        (dp.post_id, dp.block, dp.field, ST_SENT),
                    )
                ]
                if not rules:
                    unmatched.append(dp)
                    continue
                db.execute(
                    "UPDATE findings SET status = ?, closed_on = ?, pin = ?"
                    " WHERE post_id = ? AND block = ? AND field = ? AND status = ?",
                    (ST_SUPERVISOR, as_of.isoformat(), PIN_DISPUTE, dp.post_id, dp.block, dp.field, ST_SENT),
                )
                for rule in rules:
                    db.execute("INSERT INTO dispute_counts (reply_id, rule) VALUES (?, ?)", (dp.reply_id, rule))
            self._drop_closed_recipients(db)
        return tuple(unmatched)

    def dispute_counts(self) -> dict[str, int]:
        """規則ごとの「誤り」の件数(担当ごとには数えない)。"""
        return dict(self._db.execute("SELECT rule, COUNT(*) FROM dispute_counts GROUP BY rule ORDER BY rule"))

    # ---- 鍵(§9.3)、下読み、保持(§9.4) ----
    def is_locked(self) -> bool:
        # 印が読めないときも「かかっている」にする(送らない側)
        return self._meta("locked") != "0"

    def unlock(self) -> None:
        with self._tx():
            self._set_meta("locked", "0")

    def lock(self) -> None:
        """鍵をかけ直す。送った記録が消えたときなど、履歴を人が確かめるまで送らせないため(§9.3)。"""
        with self._tx():
            self._set_meta("locked", "1")

    def clear_cursor(self) -> None:
        """取得の印を消す。投稿の写しを消した後、次の取得で最初から取り直すため(§9.4)。"""
        with self._tx() as db:
            db.execute("DELETE FROM meta WHERE key IN ('cursor_next', 'cursor_posted_at', 'cursor_id')")

    def set_last_run(self, as_of: date, fetch: FetchResult, request_set: str) -> None:
        """最後の run の基準日・取得の結果・依頼のハッシュを残す(本文は入れない。投稿ID と件数だけ)。

        import-review と send は取得をしないので、「取得が途中だったか」「どの基準日の点検か」をここから知る。
        """
        payload = json.dumps({
            "as_of": as_of.isoformat(), "fetched": fetch.fetched, "partial": fetch.partial, "reason": fetch.reason,
            "new_ids": list(fetch.new_ids), "edited_ids": list(fetch.edited_ids), "request_set": request_set,
        }, ensure_ascii=False, sort_keys=True)
        with self._tx():
            self._set_meta("last_run", payload)

    def last_run(self) -> LastRun | None:
        """最後の run の記録。無い・読めないなら None(呼ぶ側が「先に run を」と止める)。"""
        text = self._meta("last_run")
        if not text:
            return None
        try:
            d = json.loads(text)
            fetch = FetchResult(
                fetched=int(d["fetched"]), partial=bool(d["partial"]), reason=str(d["reason"]),
                new_ids=tuple(d["new_ids"]), edited_ids=tuple(d["edited_ids"]),
            )
            return LastRun(date.fromisoformat(d["as_of"]), fetch, str(d["request_set"]))
        except (ValueError, KeyError, TypeError):
            return None

    def imported_request_set(self) -> str | None:
        """最後に下読みを取り込んだ依頼のハッシュ。"""
        return self._meta("imported_request_set")

    def set_imported_request_set(self, request_set: str) -> None:
        with self._tx():
            self._set_meta("imported_request_set", request_set)

    def purge(self, as_of: date, retention_days: int) -> Purged:
        """保持の日数より古い投稿の写しと指摘の履歴を消す。消した数を Purged で返す(先頭の2つは 投稿・指摘 の数)。

        投稿は posted_at の日付、指摘は日報の日付(無ければ最初に見た基準日)で比べる。ちょうど保持の日数の日は残す。
        「誤り」の件数は消さない(消すと門が黙って開き直るため。担当コードも本文も入っていない)。
        """
        cutoff = (as_of - timedelta(days=retention_days)).isoformat()
        with self._tx() as db:
            posts = db.execute("DELETE FROM posts WHERE substr(posted_at, 1, 10) < ?", (cutoff,)).rowcount
            sent = db.execute(
                "SELECT COUNT(*) FROM findings WHERE COALESCE(report_date, first_seen) < ? AND sent_on IS NOT NULL",
                (cutoff,),
            ).fetchone()[0]
            found = db.execute(
                "DELETE FROM findings WHERE COALESCE(report_date, first_seen) < ?", (cutoff,)
            ).rowcount
            db.execute(
                "DELETE FROM recipients WHERE NOT EXISTS (SELECT 1 FROM findings f WHERE f.post_id = recipients.post_id"
                " AND f.block = recipients.block AND f.rule = recipients.rule AND f.field = recipients.field"
                " AND f.outcome = recipients.outcome)"
            )
            # 通数は、日報の写しも指摘も無くなったら要らない
            db.execute(
                "DELETE FROM sent_counts WHERE post_id NOT IN (SELECT id FROM posts)"
                " AND post_id NOT IN (SELECT post_id FROM findings)"
            )
            left = db.execute("SELECT COUNT(*) FROM posts").fetchone()[0]
        return Purged(posts, found, sent, left)
