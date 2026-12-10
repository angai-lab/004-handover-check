"""コマンドの入口(§13)。部品をつなぐだけで、判定は部品がする。

決まり:
- 画面に出すのは件数と場所だけ。日報の本文・担当コード・トークンを出さない(§15)。
- 日数の計算に現在時刻を使わない。現在を引くのは、--as-of と --now を省いたときの1回だけ。
- import-review と send は取得をしない。最後の run が状態に残した記録(基準日・取得が途中か)を見る。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import traceback
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path

from . import (
    __version__, fetch, history, ledgers as ledgers_mod, measure, mockserver, normalize, parse, report, review, routing,
    rules,
)
from . import send as send_mod
from .config import Config, load_config
from .model import (
    DEST_AUTHOR, EXIT_INPUT, EXIT_OK, EXIT_PARTIAL, NOTE_REPLY_REJECTED, ST_PENDING,
    FetchResult, InputError, Note, RunResult,
)
from .state import State

COMMANDS = ("run", "import-review", "send", "measure", "serve", "unlock")

# 試験が差し替える所。None なら実際の通信(fetch.UrllibClient)と実際の待ち(time.sleep)
HTTP_CLIENT = None
SLEEP = time.sleep

WHY_NO_SENT = "誤りの申し出に当たる、本人に送った指摘が無い"  # §8.6
RESULT_NAME = "review-result.json"

# 基準日が、最後の run の基準日・いちばん新しい投稿の日付から、この日数を超えて先なら、消す前に止める。
# 年の打ちまちがいなどで、保持の期間を過ぎたことになった履歴(送った記録を含む)を黙って消さないため(§9.4、§8.5)
MAX_DATE_JUMP_DAYS = 14
DATE_JUMP_FLAG = "--allow-date-jump"


def check_day(day: date, what: str) -> date:
    """日付が扱える範囲(normalize.MIN_YEAR〜MAX_YEAR 年)かを確かめる。外れていれば InputError。

    範囲の外の日付は、日数の計算の途中で date の上限・下限を越えて落ちる。処理の前に、直し方つきで止める(§13)。
    """
    if not normalize.MIN_YEAR <= day.year <= normalize.MAX_YEAR:
        raise InputError(
            f"{what} {day.isoformat()} は扱える範囲の外です。{normalize.MIN_YEAR} 年から {normalize.MAX_YEAR} 年の"
            "日付にしてください(年の打ちまちがいが無いかを確かめてください)。"
        )
    return day


def _date(text: str) -> date:
    try:
        day = date.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"日付 {text} を読めません。YYYY-MM-DD で書いてください(例: 2027-04-13)。") from None
    try:
        return check_day(day, "日付")
    except InputError as e:
        raise argparse.ArgumentTypeError(str(e)) from None


def _moment(text: str) -> datetime:
    try:
        moment = datetime.strptime(text, "%Y-%m-%dT%H:%M")
    except ValueError:
        raise argparse.ArgumentTypeError(f"時刻 {text} を読めません。YYYY-MM-DDTHH:MM で書いてください(例: 2027-04-13T09:30)。") from None
    try:
        check_day(moment.date(), "時刻の日付")
    except InputError as e:
        raise argparse.ArgumentTypeError(str(e)) from None
    return moment


class _Parser(argparse.ArgumentParser):
    def error(self, message: str):
        # argparse の既定は終了コード 2。このツールの 2 は「取得か送信が途中」(§13)なので、引数の誤りは 1 にする
        self.print_usage(sys.stderr)
        self.exit(EXIT_INPUT, f"エラー: 引数を読めません({message})。handover-check --help で書き方を確かめてください。\n")


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="handover-check", description="訪問日報の引き継ぎ点検")
    parser.add_argument("--version", action="version", version=f"handover-check {__version__}")
    sub = parser.add_subparsers(dest="command", required=True, metavar="{" + ",".join(COMMANDS) + "}")

    def add(name: str, help_text: str, as_of: bool = True) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help_text)
        p.add_argument("--config", required=True, type=Path, help="設定ファイル(TOML)")
        if as_of:
            # 省略時は実行日(§1)。None のまま渡し、本体が date.today() を1回だけ引く
            p.add_argument("--as-of", type=_date, default=None, metavar="YYYY-MM-DD", help="基準日(省略時は実行日)")
        return p

    p = add("run", "取得 → 点検 → 下読みの依頼と朝の一覧を書く")
    p.add_argument("--source", type=Path, default=None, metavar="POSTS.json",
                   help="投稿の JSON を直接読む(設定の [source] を、この実行だけファイルからの取得に替える)")
    p.add_argument(DATE_JUMP_FLAG, action="store_true",
                   help=f"基準日が、最後の run といちばん新しい投稿の日付から {MAX_DATE_JUMP_DAYS} 日を超えて先でも実行する"
                        "(保持の期間を過ぎた履歴が消える。送った記録が消えたら、状態に鍵がかかる)")

    p = add("import-review", "下読みの結果を検査して取り込み、届け先を決め直して朝の一覧を書き直す")
    p.add_argument("--result", type=Path, default=None, help="下読みの結果(省略時は <出力>/<基準日>/review-result.json)")

    p = add("send", "本人あての文面を出す(動作は設定の [delivery] mode)")
    p.add_argument("--now", type=_moment, default=None, metavar="YYYY-MM-DDTHH:MM", help="届ける時刻の判定に使う時刻(省略時は現在)")

    p = add("measure", "正解の表と比べて、ツールの誤りを数える")
    p.add_argument("--posts", required=True, type=Path, help="投稿の JSON({\"posts\": [...]})")
    p.add_argument("--truth", required=True, type=Path, help="正解の表(truth.csv)")
    p.add_argument("--review-result", "--review", dest="review_result", type=Path, default=None,
                   help="下読みの結果(渡すと、あり・なしの2通りを出す)")
    p.add_argument("--source", "--source-kind", dest="source", choices=("sample", "own"), default="sample",
                   help="記録の出どころ(既定は sample。実際の送信には own が要る)")
    p.add_argument("--out", type=Path, default=None, help="結果を書くフォルダ(省略時は設定の [paths] measurement のフォルダ)")

    p = add("serve", "手元の模擬サーバを動かす(トークンは環境変数 HANDOVER_TOKEN)", as_of=False)
    p.add_argument("--posts", required=True, type=Path, help="返す投稿の JSON")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8765)

    add("unlock", "状態の鍵を外す(組み立て直した後、送信を始める前に人が実行する)", as_of=False)
    return parser


# ---- 部品をつなぐ --------------------------------------------------------------


def _is_dry_run(cfg: Config, state: State) -> bool:
    """試し実行か(§8.2 の 6)。動作が send でない、または状態に鍵がかかっている。"""
    return cfg.delivery.mode != send_mod.MODE_SEND or state.is_locked()


def _result_set_matches(review_text: str, request_set: str) -> bool | None:
    """結果のファイルの request_set が、いまの依頼と同じか。読めなければ None(検査は review がする)。"""
    try:
        data = json.loads(review_text.lstrip("﻿"))
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("request_set"), str):
        return None
    return data["request_set"] == request_set


def assemble(
    cfg: Config, led: ledgers_mod.Ledgers, state: State, as_of: date, fetched: FetchResult, review_text: str | None
) -> RunResult:
    """状態にある投稿から、いまの日報 → 点検 → 下読みの依頼 → 届け先 → 状態の同期 までを行う。

    review_text が None なら、下読みを取り込んでいない実行(require_review が既定なら、本人あては1件も出ない §8.3c)。
    """
    posts = state.all_posts()
    parsed = parse.build_reports(posts, cfg, edited_ids=fetched.edited_ids)
    checked = rules.check_reports(parsed.reports, led, cfg, as_of)
    hist = history.check_history(parsed.reports, led, cfg, as_of, fetch_partial=fetched.partial)
    requests = review.build_requests(parsed.reports, checked.findings, cfg, as_of)

    reviews, dropped, matches = None, (), None
    if review_text is not None:
        # 捨てた記録に写してよい request_id は、先頭が状態にある投稿ID のものだけ(本文の切れ端を run-log.json に残さない)
        reviews, dropped = review.validate_results(requests, review_text, known_post_ids={p.id for p in posts})
        matches = _result_set_matches(review_text, requests.request_set)
        state.set_imported_request_set(requests.request_set)

    # 「誤り」の申し出は、届け先を決める前に状態へ入れる(門の 7 と、主任あてへの固定が、この実行から効くように)
    report_by_id = {r.post_id: r for r in parsed.reports}
    notes = list(parsed.notes) + list(checked.notes) + list(hist.notes)
    for dp in state.apply_disputes(parsed.disputes, as_of):
        block = report_by_id[dp.post_id].block(dp.block) if dp.post_id in report_by_id else None
        customer = rules.customer_code(block, cfg) if block is not None else ""
        notes.append(Note(NOTE_REPLY_REJECTED, dp.post_id, dp.block, customer, dp.report_date, WHY_NO_SENT))

    measurement = measure.load_measurement(cfg.paths.measurement)
    gate = routing.gate(cfg, measurement, state.dispute_counts(), _is_dry_run(cfg, state))
    decisions = routing.decide(
        checked.findings, parsed.reports, reviews, gate, cfg, as_of, fetched.partial, calendar=led.calendar,
        dropped=dropped,
    )
    records = state.sync_findings(checked.findings, decisions, parsed.reports, as_of)
    unanswered = state.unanswered(as_of, led.calendar, cfg.delivery.unanswered_bizdays)
    return RunResult(
        as_of=as_of, fetch=fetched, parse=parsed, findings=tuple(checked.findings), hfindings=tuple(hist.findings),
        open_items=tuple(hist.open_items), notes=tuple(notes), request_set=requests, reviews=reviews,
        dropped_reviews=tuple(dropped), gate=gate, decisions=decisions, records=records, unanswered=unanswered,
        measurement=measurement, review_set_matches=matches,
    )


def _summary(run: RunResult, out_dir: Path) -> None:
    """画面には件数だけ(本文・担当コードを出さない §15)。"""
    pending = sum(1 for r in run.records if r.status == ST_PENDING)
    print(f"基準日 {run.as_of.isoformat()}: 日報 {len(run.parse.reports)} 本、機械の指摘 {len(run.findings)} 件、"
          f"履歴の指摘 {len(run.hfindings)} 件、下読みの依頼 {len(run.request_set.requests)} 件、本人あての候補 {pending} 件")
    print(f"出力: {out_dir}")


def _no_run(as_of: date, command: str, have: str) -> InputError:
    return InputError(
        f"基準日 {as_of.isoformat()} の run がまだありません{have}。"
        f"先に handover-check run --as-of {as_of.isoformat()} を実行してから、{command} をやり直してください。"
    )


def _require_state(cfg, as_of: date, command: str) -> None:
    """run より前の import-review・send で、空の状態のファイルを作らない。

    作ってしまうと、その後の unlock が通り、最初の run のときには「新しく作った」に当たらないので、
    履歴が空のまま鍵が外れた状態で送れてしまう(§9.3 の鍵の意味が無くなる)。
    """
    if not cfg.paths.state.exists():
        raise _no_run(as_of, command, "(run の記録がありません)")


def _last_run(state: State, as_of: date, command: str):
    last = state.last_run()
    if last is None or last.as_of != as_of:
        have = f"(最後の run は基準日 {last.as_of.isoformat()})" if last else "(run の記録がありません)"
        raise _no_run(as_of, command, have)
    return last


def _write(what: str, where: Path, write):
    """出力を書く。書けなければ、場所と直し方つきで止める(スタックを出さない §13)。"""
    try:
        return write()
    except OSError as e:
        raise InputError(
            f"{what} {where} に書けません({type(e).__name__})。設定の [paths] output(測定は --out か [paths] measurement)が、"
            "書き込めるフォルダを指しているかを確かめてください(同じ名前のファイルがあると、フォルダを作れません)。"
        ) from None


def _check_date_jump(state: State, as_of: date, allowed: bool) -> bool:
    """基準日が先に飛びすぎていないかを、消す前に確かめる。飛んでいて、引数で通された実行なら True。

    比べる相手は、最後の run の基準日。まだ run の記録が無い(初回)ときは、消えて困る履歴が無いので通す
    (初回は鍵もかかっている §9.3)。
    """
    last = state.last_run()
    if last is None or as_of <= last.as_of + timedelta(days=MAX_DATE_JUMP_DAYS):
        return False
    if not allowed:
        raise InputError(
            f"基準日 {as_of.isoformat()} が、最後の run の基準日({last.as_of.isoformat()})より "
            f"{MAX_DATE_JUMP_DAYS} 日を超えて先です。このまま進めると、保持の期間を過ぎた投稿の写しと指摘の履歴"
            "(本人に送った記録を含む)が消えます。--as-of の日付(年・月)を確かめてください。"
            f"この日付で合っているなら、{DATE_JUMP_FLAG} を付けて実行し直してください。"
        )
    return True


# ---- コマンド ------------------------------------------------------------------


def cmd_run(args: argparse.Namespace) -> int:
    """取得(fetch)→ parse → rules → history → review.build_requests → routing → state.sync → report。終了コードは §13。"""
    cfg = load_config(args.config)
    if getattr(args, "source", None) is not None:
        cfg = replace(cfg, source=replace(cfg.source, kind="file", file=Path(args.source).resolve()))
    as_of = check_day(args.as_of or date.today(), "基準日")
    led = ledgers_mod.load_ledgers(cfg)
    with State(cfg.paths.state) as state:
        if state.created:
            print("状態を新しく作りました。鍵がかかっています(送信の前に handover-check unlock が要ります)。")
        elif state.last_run() is None:
            # ファイルはあるが、run が一度も終わっていない(途中で止まった run の残りなど)。履歴は空なので、
            # 新しく作ったときと同じに扱い、鍵をかけ直す(§9.3。先に鍵だけ外されていても、ここで戻す)
            state.lock()
            print("状態に run の記録がありません。新しく作ったときと同じに扱い、鍵をかけました(送信の前に handover-check unlock が要ります)。")
        # 取得の前に確かめる(打ちまちがいの実行で、取得も消去もしない)
        jumped = _check_date_jump(state, as_of, getattr(args, "allow_date_jump", False))
        fetched = fetch.fetch_posts(cfg, state, client=HTTP_CLIENT, sleep=SLEEP)
        purged = state.purge(as_of, cfg.retention_days)
        if purged.posts and (jumped or not purged.posts_left):
            # 印が残ると、消えた投稿を取り直せない(§9.4)。基準日が飛んだ実行と、写しが空になった実行では、
            # 印を消して次の取得で最初から取り直す(同じ id は写しで見分けるので、二重にはならない)
            state.clear_cursor()
        if jumped and (purged.sent or (purged.posts and not purged.posts_left)):
            # 送った記録か、投稿の写しの全部が消えた。「消えた後の組み立て直し」と同じに扱い、鍵をかける(§9.3)
            state.lock()
            print("基準日が大きく先に進み、保持の期間を過ぎた履歴(本人に送った記録・投稿の写し)が消えました。"
                  "状態に鍵をかけました。朝の一覧と試し実行の文面を確かめてから handover-check unlock で外してください。")
        run = assemble(cfg, led, state, as_of, fetched, None)
        state.set_last_run(as_of, fetched, run.request_set.request_set)
    out_dir = _write("出力先", cfg.paths.output, lambda: report.write_outputs(run, cfg))
    _summary(run, out_dir)
    if fetched.partial:
        print("取得が途中です。一覧は取れた所までで作りました(M01 と H は未確定)。本人あての送信はしません。", file=sys.stderr)
        return EXIT_PARTIAL
    return EXIT_OK


def cmd_import_review(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    as_of = check_day(args.as_of or date.today(), "基準日")
    path = args.result or (cfg.paths.output / as_of.isoformat() / RESULT_NAME)
    try:
        review_text = Path(path).read_bytes().decode("utf-8", errors="replace")
    except OSError:
        raise InputError(
            f"下読みの結果 {path} を開けません。--result で場所を渡すか、<出力>/<基準日>/{RESULT_NAME} に置いてください。"
        ) from None
    led = ledgers_mod.load_ledgers(cfg)
    _require_state(cfg, as_of, "import-review")
    with State(cfg.paths.state) as state:
        last = _last_run(state, as_of, "import-review")
        # 取得はしない。最後の run の取得の結果(途中だったか、編集された投稿)をそのまま使う
        run = assemble(cfg, led, state, as_of, last.fetch, review_text)
    out_dir = _write("出力先", cfg.paths.output, lambda: report.write_outputs(run, cfg))
    by_reason: dict[str, int] = {}
    for d in run.dropped_reviews:
        by_reason[d.reason] = by_reason.get(d.reason, 0) + 1
    dropped = "、".join(f"{k} {v} 件" for k, v in sorted(by_reason.items())) or "なし"
    print(f"下読みの結果: 取り込んだ {len(run.reviews or ())} 件、捨てた {len(run.dropped_reviews)} 件({dropped})")
    if run.review_set_matches is False:
        print("結果の request_set が、いまの依頼と違います。ブロックの本文が変わった分の結果は、1件ずつ捨てています(理由は run-log.json)。")
    _summary(run, out_dir)
    return EXIT_PARTIAL if last.fetch.partial else EXIT_OK


def cmd_send(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    now = args.now or datetime.now().replace(second=0, microsecond=0)
    as_of = check_day(args.as_of or now.date(), "基準日")
    if now.date() != as_of:
        # 届け先は run・import-review のときの点検で決めている。日が変わっていれば、その間に本人が出した訂正を
        # まだ見ていない。古い点検のまま送らない(仕様に無い場合。送らない側に倒す)
        raise InputError(
            f"送る時刻の日付({now.date().isoformat()})が、基準日({as_of.isoformat()})と違います。"
            "基準日の点検の後に出た訂正を見ないまま送ることになるので、止めました。"
            f"handover-check run --as-of {now.date().isoformat()} と import-review をやり直してから、同じ日付で send してください。"
        )
    led = ledgers_mod.load_ledgers(cfg)
    out_dir = cfg.paths.output / as_of.isoformat()
    _require_state(cfg, as_of, "send")
    with State(cfg.paths.state) as state:
        last = _last_run(state, as_of, "send")
        if last.fetch.partial:
            # 取れていない訂正や取消があるかもしれない。前の実行で候補になっていた分も、この回は出さない(§8.4d)
            print("最後の取得が途中だったので、送信しません。run をやり直して、取得が最後まで終わってから送ってください。", file=sys.stderr)
            return EXIT_PARTIAL
        parsed = parse.build_reports(state.all_posts(), cfg)
        findings = rules.check_reports(parsed.reports, led, cfg, as_of).findings
        pending = {r.ident for r in state.records(ST_PENDING)}
        dry = _is_dry_run(cfg, state)
        # 門は送る時点の設定でもう一度見る(試し実行のあいだに候補になった分を、動作を send に変えただけで出さない §8.2 の 6)
        gate = routing.gate(cfg, measure.load_measurement(cfg.paths.measurement), state.dispute_counts(), dry)
        # 届け先のうち、設定と本文だけで決まる所(§8.3a・b、§8.4a〜c)も、いまの設定でもう一度かける。
        # import-review の後で設定を厳しくしたのに、前の点検の候補がそのまま出る、ということを防ぐ。
        # 下読み(§8.3c)は取り込みのときに見たので、ここでは見ない(下読みの結果は状態に持っていない)
        recheck = replace(cfg, delivery=replace(cfg.delivery, require_review=False))
        decisions = routing.decide(findings, parsed.reports, None, gate, recheck, as_of, False, calendar=led.calendar)
        todo = [f for f in findings if f.ident in pending and decisions[f.ident].dest == DEST_AUTHOR]
        skipped = sum(1 for f in findings if f.ident in pending) - len(todo)
        if skipped:
            print(f"いまの設定では主任あてになる指摘 {skipped} 件は、送りません(次の run で主任の一覧に移ります)。")
        messages = send_mod.plan_messages(todo, parsed.reports, cfg)
        if state.is_locked() or cfg.delivery.mode == send_mod.MODE_DRY_RUN:
            # 前の実行の文面が残っていると、いまは出さない文面を主任が読んでしまう。この基準日の試しの置き場を空にする
            for old in sorted((out_dir / "dryrun").glob("*.txt")):
                old.unlink()
        result = send_mod.send(messages, cfg, state, led, as_of, now, out_dir, client=HTTP_CLIENT)
    print(f"動作 {result.mode}: 送った {result.sent} 通、試しの文面 {result.written} 通、保留 {result.held} 通、"
          f"通数の上限で主任あてに回した指摘 {result.to_supervisor} 件")
    if result.exit_code == send_mod.EXIT_LOCKED:
        print("状態に鍵がかかっているので、試し実行にしました。履歴を確かめてから handover-check unlock で外してください。", file=sys.stderr)
    elif result.exit_code == send_mod.EXIT_LIMIT:
        print("1回の実行で出す通数の上限を超えるので、1通も送っていません。設定の max_messages_per_run と点検の結果を確かめてください。", file=sys.stderr)
    elif result.exit_code == send_mod.EXIT_HELD:
        print("時間帯・休業日・訪問予定表の条件に合わない分を保留しました。次の実行で送ります。", file=sys.stderr)
    elif result.exit_code == EXIT_PARTIAL:
        print("送信の途中で失敗しました。送れた分は記録しました。次の実行で残りだけ送ります。", file=sys.stderr)
    return result.exit_code


def cmd_measure(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    posts = fetch.read_posts_file(args.posts)
    truth = measure.read_truth(args.truth)
    review_text = None
    if args.review_result is not None:
        try:
            review_text = Path(args.review_result).read_bytes().decode("utf-8", errors="replace")
        except OSError:
            raise InputError(f"下読みの結果 {args.review_result} を開けません。--review-result のパスを確かめてください。") from None
    as_of = args.as_of
    if as_of is None:
        # 測定は実行日に左右させない。正解の表のいちばん新しい基準日、無ければ投稿のいちばん新しい日付を使う
        days = [t.as_of for t in truth if t.as_of is not None] or [date.fromisoformat(p.posted_at[:10]) for p in posts]
        if not days:
            raise InputError("基準日を決められません。--as-of YYYY-MM-DD を付けてください。")
        as_of = max(days)
    check_day(as_of, "基準日")
    led = ledgers_mod.load_ledgers(cfg)
    result = measure.measure(posts, led, cfg, truth, as_of, review_text, args.source)
    if args.out is not None:
        path = _write("測定の結果の置き場", args.out, lambda: measure.write_measurement(result, args.out))
    else:
        path = _write(
            "測定の結果の置き場", cfg.paths.measurement.parent,
            lambda: measure.write_measurement(result, cfg.paths.measurement.parent, cfg.paths.measurement.name),
        )
    main = result.with_review or result.without_review
    returned = sum(m.returned for m in main.rules.values())
    wrong = sum(m.wrong for m in main.rules.values())
    print(f"測定(基準日 {as_of.isoformat()}、出どころ {args.source}、下読み {'あり' if main.with_review else 'なし'}): "
          f"本人あてに返した {returned} 件、うち誤り {wrong} 件。H と M01 の一致 {result.history_matched} 件、"
          f"不一致 {len(result.history_mismatches)} 件")
    print(f"出力: {path}")
    return EXIT_OK


def cmd_serve(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    posts = fetch.read_posts_file(args.posts)
    return mockserver.serve(posts, os.environ.get(fetch.TOKEN_ENV, ""), cfg.source.channel, args.host, args.port)


def cmd_unlock(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    if not cfg.paths.state.exists():
        # 無い状態を作って鍵を外すと、履歴が空のまま送れてしまう(§9.3 の鍵の意味が無くなる)
        raise InputError(
            f"状態のファイル {cfg.paths.state} がありません。先に handover-check run を実行し、朝の一覧と試し実行の文面を確かめてから unlock してください。"
        )
    with State(cfg.paths.state) as state:
        if state.last_run() is None:
            # run が一度も終わっていない状態の鍵を外すと、最初の run の後に、何も確かめないまま送れてしまう(§9.3)
            raise InputError(
                "状態に run の記録がありません。先に handover-check run を実行し、朝の一覧と試し実行の文面を確かめてから unlock してください。"
            )
        state.unlock()
    print("状態の鍵を外しました。")
    return EXIT_OK


_DISPATCH = {
    "run": "cmd_run", "import-review": "cmd_import_review", "send": "cmd_send",
    "measure": "cmd_measure", "serve": "cmd_serve", "unlock": "cmd_unlock",
}


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        # 名前で引く: 試験が cmd_* を差し替えられるように
        return globals()[_DISPATCH[args.command]](args)
    except InputError as e:
        # 設定か入力の誤り。直し方つきの文だけを出す(スタックや本文を出さない)
        print(f"エラー: {e}", file=sys.stderr)
        return EXIT_INPUT
    except Exception as e:  # noqa: BLE001
        # 最後の受け皿。想定していない誤りでも、スタックと例外の文(日報の本文やパスが入りうる)を出さない(§15)。
        # 出すのは、例外の種類と、ツールの中の場所だけ。終了コードは 1(§13 に「想定外」の番号は無い)
        print(
            f"エラー: 想定していない誤りで止まりました(種類 {type(e).__name__}、場所 {_where(e)})。"
            "入力(投稿・台帳・設定)に、極端に長い数字や壊れた文字が無いかを確かめてください。"
            "直らないときは、この1行を添えて、ツールを作った人に知らせてください。",
            file=sys.stderr,
        )
        return EXIT_INPUT


def _where(e: BaseException) -> str:
    """例外が起きた、ツールの中のいちばん深い場所(ファイル名と行)。本文やフォルダの名前は出さない。"""
    here = Path(__file__).resolve().parent
    frames = [f for f in traceback.extract_tb(e.__traceback__) if Path(f.filename).resolve().parent == here]
    if not frames:
        return "ツールの外"
    return f"{Path(frames[-1].filename).name}:{frames[-1].lineno}"
