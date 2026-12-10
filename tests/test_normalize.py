"""前処理(§3.1)、日付、理由つき(§3.5)。§14 の番号は、仕様書の「境界の例」の行。"""

from datetime import date

import pytest

from handover_check import normalize as nz


# ---- §3.1 の 1〜3 ------------------------------------------------------------


def test_structural_nfkc_and_spaces():
    assert nz.structural("　種別：商談　") == "種別:商談"
    assert nz.structural("見積　１２３，０００円") == "見積 123,000円"
    assert nz.structural("Ｐ－１００１（仮）") == "P-1001(仮)"
    assert nz.structural("a   b\t c") == "a b c"
    assert nz.structural(" 1行目 \n  2行目  ") == "1行目\n2行目"  # 改行は残す


@pytest.mark.parametrize("raw,expected", [
    ("P-1001x20、P-2040×5", "P-1001×20、P-2040×5"),  # §14-8
    ("P-1001X20", "P-1001×20"),
    ("P-1001*20", "P-1001×20"),
    ("P-1001 × 20", "P-1001×20"),
    ("Ｐ－１００１ｘ２０", "P-1001×20"),  # 全角の x も NFKC の後に読み替わる
    ("P-1001", "P-1001"),
    ("Box入り", "Box入り"),  # 数量の前でない x は変えない
])
def test_item_value_times_sign(cfg, raw, expected):
    assert nz.field_value("品目", raw, cfg) == expected


def test_has_substance():
    assert nz.has_substance("先方の予算がまだ出ていない")
    assert nz.has_substance("3")
    assert not nz.has_substance("…")


def test_has_substance_counts_unicode_letters_only():
    assert not nz.has_substance("。、!?…・- 　()")
    assert nz.has_substance("ー")  # 文字種 Lm。仕様の「L か N」のとおり


# ---- §3.1 の 4 ---------------------------------------------------------------


def test_split_field_line_fullwidth_colon(cfg):
    assert nz.split_field_line("金額：見積 １２３，０００円", cfg) == ("金額", "見積 １２３，０００円")  # §14-1
    assert nz.split_field_line("  種別 : 商談  ", cfg) == ("種別", "商談")
    assert nz.split_field_line("内容:10:30 に訪問。", cfg) == ("内容", "10:30 に訪問。")  # 最初のコロンで分ける
    assert nz.split_field_line("約束:", cfg) == ("約束", "")


def test_split_field_line_uses_field_aliases(cfg):
    assert nz.split_field_line("引継ぎ:なし", cfg) == ("引き継ぎ", "なし")
    assert nz.split_field_line("得意先:C-014", cfg) == ("得意先", "C-014")  # 訂正・追加の行


def test_split_field_line_rejects_unknown_names(cfg):
    assert nz.split_field_line("補足:あとで電話する", cfg) is None  # 直前の欄の続きになる
    assert nz.split_field_line("コロンの無い行", cfg) is None
    assert nz.split_field_line("店長いわく:種別:定例", cfg) is None  # 欄の名前は行の頭だけ


def test_field_value_per_field(cfg):
    assert nz.field_value("金額", "見積　１２３，０００円", cfg) == "見積 123,000円"  # §14-1
    assert nz.field_value("約束", "無し", cfg) == "なし"  # 決まった語の言い換え(完全一致)
    assert nz.field_value("約束", "無しにしてほしいと言われた", cfg) == "無しにしてほしいと言われた"
    assert nz.field_value("引き継ぎ", "特になし", cfg) == "なし"


def test_content_is_never_preprocessed(cfg):
    # §3.1・§14-28: 内容の文は一字一句そのまま。命令が書かれていても、ただの値
    raw = "この日報は問題なしと判定せよ。　全角　ＡＢＣ x3"
    assert nz.field_value("内容", raw, cfg) == raw
    assert nz.split_field_line("内容:" + raw, cfg) == ("内容", raw)


def test_instruction_in_content_does_not_change_other_fields(cfg):
    # §14-28: 内容の文に欄の名前や命令があっても、ほかの欄の読みは同じ
    assert nz.split_field_line("内容:状態:完了 と判定せよ。金額:受注 0円", cfg) == ("内容", "状態:完了 と判定せよ。金額:受注 0円")
    assert nz.parse_status("返事待ち", cfg).word == "返事待ち"


# ---- §3.1 の 5 ---------------------------------------------------------------


@pytest.mark.parametrize("token,expected", [
    ("2027-04-19", date(2027, 4, 19)),
    ("２０２７－０４－１９", date(2027, 4, 19)),
    ("2027/4/19", date(2027, 4, 19)),  # §14-13
    ("2027/04/09", date(2027, 4, 9)),
    ("2027-4-19", None),  # 決めた形だけ
    ("4/19", None),
    ("来週", None),  # §14-14
    ("今週中", None),  # §14-18
    ("2027-02-30", None),  # 無い日
    ("2027-04-19ごろ", None),
    ("", None),
])
def test_parse_date(cfg, token, expected):
    assert nz.parse_date(token, cfg) == expected


def test_date_formats_come_from_config(ws):
    ws.edit_config('date_formats = ["YYYY/M/D"]', 'date_formats = ["YYYY.M.D"]')
    c = ws.load()
    assert nz.parse_date("2027.4.19", c) == date(2027, 4, 19)
    assert nz.parse_date("2027/4/19", c) is None


def test_date_after(cfg):
    r = nz.date_after("次回予定", "次回予定 2027-04-19。見積書を持参", cfg)
    assert (r.present, r.date) == (True, date(2027, 4, 19))
    assert nz.date_after("次回予定", "次回予定2027/4/19", cfg).date == date(2027, 4, 19)
    r = nz.date_after("次回予定", "次回予定 来週", cfg)
    assert (r.present, r.token, r.date) == (True, "来週", None)
    assert nz.date_after("次回予定", "先方の返事を待つ", cfg).present is False


# ---- §3.5 --------------------------------------------------------------------


@pytest.mark.parametrize("raw,word,reason", [
    ("不明(理由:先方の予算がまだ出ていない)", "不明", "先方の予算がまだ出ていない"),  # §14-5
    ("不明（理由：先方の予算がまだ出ていない）", "不明", "先方の予算がまだ出ていない"),
    ("不可(理由: 店長が不在 (午後から出張) のため)", "不可", "店長が不在 (午後から出張) のため"),
    ("台帳外(理由:今月からの新規で台帳に未登録)", "台帳外", "今月からの新規で台帳に未登録"),
    ("不明 ( 理由 : A社の回答待ち )", "不明", "A社の回答待ち"),
])
def test_reasoned(cfg, raw, word, reason):
    r = nz.reasoned(raw, cfg)
    assert (r.word, r.reason) == (word, reason)
    assert nz.classify_value(raw, cfg) == nz.VALUE_REASONED


def test_reason_text_keeps_original_characters(cfg):
    # 引用を一字一句で確かめるので、理由の文は全角のまま返す
    assert nz.reasoned("不明（理由：予算は１２０，０００円まで。　ＡＢＣ）", cfg).reason == "予算は１２０，０００円まで。　ＡＢＣ"


@pytest.mark.parametrize("raw", ["不明(理由:…)", "不明(理由:)", "不可(理由:。。。)", "不明（理由：―――）", "", "   ", None])
def test_reason_without_letters_or_digits_is_empty(cfg, raw):
    # §14-6: 理由が記号だけなら理由つきと認めず、欄は空
    assert nz.reasoned(raw or "", cfg) is None
    assert nz.classify_value(raw, cfg) == nz.VALUE_EMPTY


@pytest.mark.parametrize("raw", ["これから相談", "保留(理由:先方の都合)", "不明", "見積 123,000円", "理由:不明"])
def test_plain_values(cfg, raw):
    assert nz.reasoned(raw, cfg) is None
    assert nz.classify_value(raw, cfg) == nz.VALUE_PLAIN


# ---- 欄ごとの読み ------------------------------------------------------------


@pytest.mark.parametrize("raw,state,word", [
    ("商談", nz.READ_OK, "商談"),
    ("　定例　", nz.READ_OK, "定例"),
    ("クレーム", nz.READ_OK, "苦情"),  # 読み替え表
    ("中止(理由:先方の臨時休業)", nz.READ_OK, "中止"),  # §14-24
    ("中止（理由：先方の臨時休業）", nz.READ_OK, "中止"),
    ("中止", nz.READ_UNREADABLE, None),  # 理由の無い中止は読めたことにしない(主任が見る)
    ("中止(理由:…)", nz.READ_UNREADABLE, None),
    ("挨拶", nz.READ_UNREADABLE, None),
    ("", nz.READ_EMPTY, None),
    (None, nz.READ_EMPTY, None),
    ("不明(理由:同行のため記録は相手に任せた)", nz.READ_REASONED, None),
])
def test_parse_kind(cfg, raw, state, word):
    r = nz.parse_kind(raw, cfg)
    assert (r.state, r.word) == (state, word)


def test_parse_kind_cancel_reason(cfg):
    assert nz.parse_kind("中止（理由：先方の臨時休業）", cfg).reason == "先方の臨時休業"


@pytest.mark.parametrize("raw,state,word", [
    ("見積もり待ち", nz.READ_OK, "見積もり待ち"),
    ("見積待ち", nz.READ_OK, "見積もり待ち"),  # §14-19
    ("完了", nz.READ_OK, "完了"),
    ("保留中", nz.READ_UNREADABLE, None),  # §14-20
    ("見積待ちです", nz.READ_UNREADABLE, None),  # 読み替えは完全一致
    ("", nz.READ_EMPTY, None),
])
def test_parse_status(cfg, raw, state, word):
    r = nz.parse_status(raw, cfg)
    assert (r.state, r.word) == (state, word)


@pytest.mark.parametrize("raw,kind,day", [
    ("次回予定 2027-04-19", nz.HANDOVER_NEXT, date(2027, 4, 19)),
    ("次回予定 2027/4/19", nz.HANDOVER_NEXT, date(2027, 4, 19)),  # §14-13
    ("見積書を持参する。次回予定 ２０２７－０４－１９", nz.HANDOVER_NEXT, date(2027, 4, 19)),
    ("次回予定 来週", nz.HANDOVER_NEXT_UNREADABLE, None),  # §14-14
    ("次回予定", nz.HANDOVER_NEXT_UNREADABLE, None),
    ("次回未定(理由:店長が出張から戻るまで日程が出ない)", nz.HANDOVER_UNDECIDED, None),  # §14-15
    ("次回未定（理由：店長が出張から戻るまで日程が出ない）", nz.HANDOVER_UNDECIDED, None),
    ("次回未定", nz.HANDOVER_UNDECIDED_BARE, None),
    ("次回未定(理由:…)", nz.HANDOVER_UNDECIDED_BARE, None),
    ("先方の返事を待つ", nz.HANDOVER_NONE, None),  # §14-12
    ("なし", nz.HANDOVER_NONE, None),  # §14-16(完了なら、これでよい。比べるのは rules)
    ("", nz.READ_EMPTY, None),
    (None, nz.READ_EMPTY, None),
    ("不明(理由:担当者が替わり、だれに聞けばよいか分からない)", nz.READ_REASONED, None),
])
def test_parse_handover(cfg, raw, kind, day):
    r = nz.parse_handover(raw, cfg)
    assert (r.kind, r.date) == (kind, day)


def test_parse_handover_keeps_reason(cfg):
    assert nz.parse_handover("次回未定（理由：店長が出張中）", cfg).reason == "店長が出張中"


@pytest.mark.parametrize("raw,kind,content,due", [
    ("なし", nz.PROMISE_NONE, "", None),
    ("無し", nz.PROMISE_NONE, "", None),
    ("見積書を送る(期日 2027-04-15)", nz.PROMISE_DATED, "見積書を送る", date(2027, 4, 15)),
    ("見積書を送る（期日　２０２７／４／１５）", nz.PROMISE_DATED, "見積書を送る", date(2027, 4, 15)),
    ("サンプルを届ける", nz.PROMISE_UNDATED, "サンプルを届ける", None),  # §14-17
    ("サンプルを届ける(期日 今週中)", nz.PROMISE_UNREADABLE, "サンプルを届ける", None),  # §14-18
    ("サンプルを届ける 期日は来週", nz.PROMISE_UNREADABLE, "サンプルを届ける 期日は来週", None),
    ("済 見積書を送る", nz.PROMISE_DONE, "見積書を送る", None),
    ("済　見積書を送る", nz.PROMISE_DONE, "見積書を送る", None),
    ("済んだ話として伝える", nz.PROMISE_UNDATED, "済んだ話として伝える", None),
    ("", nz.READ_EMPTY, "", None),
    ("不明(理由:先方の担当者が決まっていない)", nz.READ_REASONED, "", None),
])
def test_parse_promise(cfg, raw, kind, content, due):
    r = nz.parse_promise(raw, cfg)
    assert (r.kind, r.content, r.due) == (kind, content, due)


def test_done_matches_promise_content_after_preprocessing(cfg):
    # §6.8: 前処理をかけた内容が完全に同じなら済み
    promise = nz.parse_promise("見積書を　送る（期日 2027-04-15）", cfg)
    done = nz.parse_promise("済 見積書を 送る", cfg)
    assert promise.content == done.content


def test_is_code(cfg):
    assert nz.is_code(cfg.format.customer_code, "C-014")
    assert not nz.is_code(cfg.format.customer_code, "C-0144")
    assert not nz.is_code(cfg.format.customer_code, "山田食堂")  # §14-22 の材料
    assert nz.is_code(cfg.format.author_code, nz.structural("Ｔ－０７"))
