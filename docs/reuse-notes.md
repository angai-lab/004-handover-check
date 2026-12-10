# 再利用の覚え書き: このツールから、ほかの業務に持っていける部品

訪問日報の引き継ぎ点検(handover-check 0.1.0)の中で、日報という題材から切り離して使えそうな部品をまとめました。
ファイルと関数の名前は、コードを読んで確かめたものだけを書いています。データはすべて架空です。

共通ライブラリには、していません。使うときは、ファイルを写して直す前提です。
「そのままでは使えない所」は、部品ごとに書きました。ほかの業務で実際に使って確かめたものは、まだありません。

役割の分け方は、どの部品も同じ前提で作ってあります。**機械が点検し、AI は下読みだけをし、人が決める。** ツールの中から AI を呼びません。

## 一覧

| 部品 | ファイル | 主な名前 |
|---|---|---|
| 1. AI の結果を、決めた形で受けて検査する | `src/handover_check/review.py` | `build_requests`、`validate_results`、`_check_one` |
| 2. AI の結果を、安全側にだけ使う届け先の決め方 | `src/handover_check/routing.py` | `gate`、`decide`、`_review_reasons` |
| 3. 差分の取得 | `src/handover_check/fetch.py`、`state.py` | `fetch_posts`、`_fetch_http`、`State.get_cursor`、`State.set_cursor`、`State.upsert_posts` |
| 4. 二重送信の防止 | `src/handover_check/send.py`、`state.py` | `send`、`_delivery_unknown`、`State.record_sent`、`State.record_uncertain`、`State.sync_findings` |
| 5. 一時ファイルに書いてから名前を変える書き出し | `src/handover_check/writers.py` | `write_bytes_atomic`、`write_text_atomic`、`write_csv_atomic`、`write_json_atomic`、`safe_text` |
| 6. 仕込みの表から、入力と正解の両方を作る | `tools/make_dev_data.py` | `Plant`、`plant`、`build`、`write_all` |
| 7. 作り手が見ていないデータで、1回だけ確かめる手順 | `docs/blind-protocol.md`、`src/handover_check/measure.py` | `read_truth`、`measure`、`write_measurement` |

## 1. AI の結果を、決めた形で受けて検査する(`review.py`)

ツールは「依頼」の JSON を書き、人が AI(Skill = AI に渡す手順書)を動かして「結果」の JSON を作り、ツールがそれを1件ずつ検査して取り込みます。入力は信用しません。

`validate_results(request, raw_json_text, known_post_ids)` は、(通った結果, 捨てた理由の一覧) を返します。落ちたら、その1件だけを捨てます。例外を外に出しません。検査の中身は `_check_one` にあります。

| 検査 | 何を見るか | 捨てる理由の語(定数) |
|---|---|---|
| ファイル全体 | 読めない、`results` が配列でない、大きすぎる(`MAX_RESULT_CHARS`)、同じキーが2回ある(`_pairs`)、NaN など(`_reject_constant`) | `DROP_FILE`、`DROP_SHAPE` |
| 形 | 決めたキーのほかに、AI が足したキーや、文字列でない値が無いか(`_KEYS_CHOICE`、`_KEYS_A3`) | `DROP_SHAPE` |
| 依頼との対応 | いまの依頼にある ID か。本文が変わると ID の中のハッシュが変わるので、古い結果はここで落ちる | `DROP_UNKNOWN` |
| 重複 | 同じ依頼への2件め。1件めが後の検査で落ちても、2件めは採らない | `DROP_DUPLICATE` |
| 決めた語 | 答えが、決めた語の中にあるか(`ASPECT_CHOICES` ほか。`model.py`) | `DROP_WORD` |
| 引用の有無 | 引用が要る答えなのに、引用が空か、長すぎる(`QUOTE_MAX`) | `DROP_NO_QUOTE` |
| 引用の実在 | 引用が、原文(`ReviewRequest.quote_sources`)に一字一句あるか。改行入りは落とす | `DROP_QUOTE_MISSING` |
| 引用の除外 | 「漏れあり」の引用が、漏れていないはずの欄(`exclude_sources`)にもある | `DROP_QUOTE_IN_PROMISE` |

- 棄権(「判断できない」。`model.py` の `ABSTAIN`)は、通った結果に入れます。使う側が「下読み無し」と同じに扱います。
- 依頼の ID は `<投稿ID>#<ブロック番号>#<本文のハッシュの先頭8桁>#<観点>` です(`build_requests`)。
- 捨てた記録に残す ID は、ツールが知っている投稿ID で始まるものだけです(`_logged_id`)。結果のファイルに書かれた文字を、記録にそのまま写さないためです。

同梱の開発用のデータと、テスト用の見本の結果で動かすと、次の出力になります(この覚え書きを書くときに実行しました)。

```sh
.venv/bin/python -m handover_check run --config sample-data/dev/config.toml --as-of 2027-04-26
.venv/bin/python -m handover_check import-review --config sample-data/dev/config.toml --as-of 2027-04-26 --result tests/fixtures/review-result.json
```

```
下読みの結果: 取り込んだ 440 件、捨てた 9 件(依頼に無い・古い 2 件、引用が原文に無い 1 件、引用が無い 1 件、引用が約束の欄にもある 1 件、形が違う 2 件、決めた語でない 1 件、重複 1 件)
```

別の業務に使うときに変える所

- 観点と、決めた語(`model.py` の `ASPECTS`、`ASPECT_CHOICES`、`A3_KINDS`、`A3_NEXT_STEPS`)。
- 引用が要る答え(`review.py` の `_QUOTE_NEEDED`)。
- 依頼を出す対象の選び方(`_sendable`、`_block_requests`)。ここは日報のブロックと欄に強く結び付いています。書き直しになります。
- AI に渡す手順書(`skill/handover-review/SKILL.md`)。語と形を、上と同じにそろえます。

そのままでは使えない所

- 型が日報用です(`Block`、`Report`、`Finding`)。写すなら、`validate_results` と `_check_one` の検査の順を残し、型を自分の業務のものに替えます。
- 引用の検査は「原文に同じ文字の並びがあるか」だけです。引用が答えの根拠として正しいかは、見ていません。
- AI が要約や言い換えを返す使い方には向きません。答えを「決めた語」と「原文からの引用」に絞れる仕事のための部品です。

## 2. AI の結果を、安全側にだけ使う届け先の決め方(`routing.py`)

届け先の既定は、すべて人(主任)です。自動で本人に返せるのは、条件を全部通ったものだけです。AI の結果は、どの設定でも「人に見せる側に倒す」ためにしか使いません。

- `gate(cfg, measurement, disputes, dry_run)`: 規則ごとの門。設定で許可していない、測定の結果が無い、測定の後で設定が変わった(`config_hash` が違う)、件数が足りない、誤りの割合が上限を超えた(全体と、組ごとの最悪の値)、見本の記録での測定なのに試し実行でない、本人からの「誤り」の申し出が上限に達した、などで閉じます。閉じた理由を全部返します。止めません。
- `_review_reasons`: AI の答えが「なし」のときだけ通します。「あり」・棄権・結果が無い・取り込んでいない・同じ依頼に捨てた結果がある、はすべて人の側に倒します(`REASON_REVIEW_YES`、`REASON_REVIEW_ABSTAIN`、`REASON_REVIEW_MISSING`、`REASON_NO_REVIEW`、`REASON_REVIEW_DROPPED`)。
- `decide`: 指摘1件ずつの届け先と、倒した理由を返します。

別の業務に使うときに変える所

- 「自動で返してよい種類」の一覧(`model.py` の `AUTHOR_RULES`)と、門のしきい値(設定の `gate` の節)。
- 人の側に倒す条件のうち、日報に固有のもの(`_block_reasons`、`_looks_reasoned`)。

そのままでは使えない所

- 門が読む測定の数字は、自分の業務の正解つきの記録で測り直す必要があります。同梱の数字は、架空の日報のものです。
- 門のしきい値(誤りの割合の上限、件数の下限)は、このツールで置いた値です。ほかの業務で妥当かは、確かめていません。

## 3. 差分の取得(`fetch.py`、`state.py`)

前回の続きだけを、ページ送りで取ります。

- 取得の印(`state.py` の `Cursor`)を、ページごとに保存します(`State.set_cursor`)。次のページで落ちても、取れた分は残ります。
- 投稿は、本文のハッシュで「新しい」「本文が変わった」を見分けて写します(`State.upsert_posts`)。
- 終わらない取得先への備えがあります(`_fetch_http`)。印が進まない、前の印に戻る、空のページが続く(`MAX_EMPTY_PAGES`)、ページが多すぎる(`MAX_PAGES`)。どれも例外にせず、「途中まで」(`FetchResult.partial`)として返します。
- 通信の部品は差し替えられます(`HttpClient`。標準は `UrllibClient`)。テストでは、応答を並べたものを渡します。リダイレクトは追いません(`_NoRedirect`)。
- トークンは環境変数からだけ読み、整えてから使います(`clean_token`)。

別の業務に使うときに変える所

- 取得先の URL の組み立て(`_page_url`)と、1件の読み取り(`post_from_dict`)。取得先の形に合わせます。
- 保存する表(`state.py` の `_SCHEMA`)。

そのままでは使えない所

- 取得先の形は、同梱の模擬サーバ(`mockserver.py`)に合わせた見本です。実在のチャットの API には、つないでいません。
- 実際の待ち受けを使った確認の一部は、していません(`docs/security-review.md` の「確かめられなかった所」)。

## 4. 二重送信の防止(`send.py`、`state.py`)

「同じ指摘は二度と送らない」を、状態の記録で守ります。

- 送る前に、いま送ってよい状態のものだけに絞ります(`send` の中。`State.records` と `State.recipient` で照らす)。
- 1通ごとに、先に状態へ記録してから、控えのファイルを書きます(`State.record_sent`)。
- 失敗を2つに分けます(`_delivery_unknown`)。届いていないと言える失敗(接続の前の失敗、4xx など)は、次の実行で送ります。届いたか分からない失敗(応答が切れた、5xx)は、送り直さず、人の側に固定します(`State.record_uncertain`)。
- 一度送った指摘が、消えた後にもう一度出たときも、送らずに人の側に固定します(`State.sync_findings`、`PIN_REAPPEARED`)。
- 1回の通数が上限を超えるときは、1通も出しません。設定か点検の誤りのしるしと見るためです。
- 手元で分かる誤り(URL の形、トークンの字)は、1通も出す前に止めます(`clean_token`、`fetch.py` の `_check_before_connect`)。

別の業務に使うときに変える所

- 送る単位と、同じ指摘かを見分ける組(`state.py` の `_KEY`。いまは 投稿ID・ブロック・規則・欄・判定。仕様書は、この組を指摘の「鍵」と呼びます。送信を止めておく鍵とは別のものです)。
- 送ってよい時間帯・営業日・相手の条件(`send` の中)。
- 文面のひな形(`templates/author_message.txt`、`plan_messages`)。

そのままでは使えない所

- 状態は SQLite のファイル1つです。何人かで同時に動かす使い方は、想定していません。
- 「届いたか分からない」を人の側に固定する判断は、送りすぎない側に倒したものです。送り漏れのほうが困る業務では、逆の判断が要ります。
- 「いちど本人に送った指摘が、また出たとき」と「届いたか分からない送信」の扱いは、実装が先に決め、仕様書には後から追記したふるまいです(`docs/spec.md` の §8.5.2、§8.5.1)。追記した条文を、人が読んで認めたという記録はありません。

## 5. 一時ファイルに書いてから名前を変える書き出し(`writers.py`)

この部品は、題材に結び付いていません。ファイルごと写して使えます。

- `write_bytes_atomic(path, data)`: 同じフォルダの一時ファイルに書き、`os.replace` で置き換えます。途中で落ちても、読みかけのファイルを残しません。
- `write_text_atomic`、`write_csv_atomic`、`write_json_atomic`: 上を通して書きます。JSON はキーの順を固定します(2回実行しても同じバイトにするため)。CSV は BOM つきの UTF-8 です。
- `safe_text`: 表計算ソフトが数式として実行しないよう、危ない先頭文字の前に `'` を置きます。
- `make_private_dirs`: 無いフォルダを、持ち主だけが入れる権限で作ります。ファイルは持ち主だけが読める権限です(`PRIVATE_FILE`、`PRIVATE_DIR`)。

そのままでは使えない所

- 権限は、Windows では効きません。Windows での動作は、確かめていません。
- 作ったファイルをほかの人に渡す業務では、権限を持ち主だけにする動きが合いません。人が写す運用にするか、権限の値を変えます。

表の読み込み(`readers.py` の `read_table`)は、先に公開した別のツールから写したものです。上限の持ち方だけを変えています(`config.py` の `ReadLimits`。列の数とセルの総数の上限を含む)。

## 6. 仕込みの表から、入力と正解の両方を作る(`tools/make_dev_data.py`)

部品というより、作り方です。

1. 先に「仕込みの表」を書く。1件が `Plant` です。何を仕込んだか(`what`)、期待の根拠の条文(`clause`)、出るはずの結果(`expect`)を持ちます。`plant(...)` で足します。
2. その表から、入力(`posts.json`、台帳)と正解の表(`truth.csv`)の両方を作る(`build`、`write_all`)。
3. 作るツールは、点検のツールを読み込まない。ツールを動かした結果から、正解を作らない。
4. 乱数の種を固定する(`SEED`)。現在時刻を使わない。何度作っても同じバイトになる。

次のコマンドで、別のフォルダに作り直して、同梱の `posts.json` と `truth.csv` と同じバイトになることを確かめました(`cmp`)。

```sh
.venv/bin/python tools/make_dev_data.py <出力フォルダ>
```

```
開発用のデータを <出力フォルダ> に書きました: 投稿 102 件、読める日報 82 本、ブロック 317 個、仕込み 73 件(指摘が出るもの 51 件)、正解の行 M 56・M01 17・H 18
```

別の業務に使うときに変える所

- 仕込みの表の中身と、本文の組み立て(`body`、`header`、`filler`)。ここは全部、題材のものです。
- 正解の表の列(`measure.py` の `TRUTH_HEADER`)。

そのままでは使えない所

- 写して使えるコードは、ほとんどありません。持っていけるのは、上の4つの決まりと、`Plant` の形(仕込み・条文・期待を1件にまとめる)です。
- 仕込みの表を書くのもツールを作るのも同じ作り手なら、全件一致はツールが正しい証拠になりません。7 と組にして使います。

## 7. 作り手が見ていないデータで、1回だけ確かめる手順(`docs/blind-protocol.md`)

手順の骨組みは、題材に関係なく使えます。

1. 手順書を先に書く。データを作るのは、その後にする。
2. データは、実装を読んでいない別の役に作らせる。読んでよいものを決めておく(書き方の決まり・手順書・台帳)。
3. 2組作る。確認用(開いて読んでよい。何度流してもよい)と、目隠し用(1回だけ流す)。
4. 作り終えたら、中身を開く前にハッシュを取り、変更の記録に入れる。
5. 実行の前の検査は、形だけにする。中身は見ない。
6. 目隠し用を流す前に、決めごとを記録する。ツールの版、下読みをさせるモデルと回数、結果を見た後にツールも正解も直さないこと。
7. 1回だけ流し、数字を直さずに残す(`docs/runs/`)。
8. 正解の誤りが見つかっても、正解の表は書き換えない。件数と条文を記録し、両方の数字を並べて出す。

測定の入口は `measure.py` の `measure` です。`read_truth` で正解の表を読み、`write_measurement` で `measurement.json` と `measurement.md` を書きます。次のコマンドは、開発用のデータで実行して確かめました。

```sh
.venv/bin/python -m handover_check measure --config sample-data/dev/config.toml --posts sample-data/dev/posts.json --truth sample-data/dev/truth.csv --review-result tests/fixtures/review-result.json --source sample
```

```
測定(基準日 2027-04-26、出どころ sample、下読み あり): 本人あてに返した 19 件、うち誤り 1 件。H と M01 の一致 35 件、不一致 0 件
```

別の業務に使うときに変える所

- 手順書の中の、題材の部分(規模、必ず混ぜるもの、正解の表の形、付録の早見表)。
- 測定で数えるもの(`measure.py` の `_count`、`_history_compare`)。

そのままでは使えない所

- 測定は、人ごとには切りません。正解の表に知らない列があると止まり、組の名前に人を見分ける値があっても止まります(`_check_group_names`)。人ごとの集計を足す使い方は、できないようにしてあります。
- この手順でも言えないことがあります。今回は、データを作った役も、下読みをした役も、同じ会社のモデルでした。人が書いた実物の記録ではありません。件数は、門の下限に届きませんでした。
- 今回の実行では、手順書から外れた所が3つありました(`docs/process-log-public.md`)。手順書どおりに1度も外れずに流した実績は、ありません。

## 分かったこと

- 題材から切り離して写せるのは、5(書き出し)だけです。
- 1(結果の検査)と 2(安全側にだけ使う)は、検査の順と倒す向きが部品の中身です。型と語は、業務ごとに書き直しになります。
- 3 と 4 は、取得先と送り先の形が中に入り込んでいます。2つめの業務で実際に使ってから、共通にする形を決めるほうがよい、と考えています。
- 6 と 7 は、コードではなく決まりです。次のツールでも、同じ決まりで始められます。
