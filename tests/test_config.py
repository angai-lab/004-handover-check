"""設定の読み込みと検査(§8.1、§8.5、§10)。"""

import hashlib
from datetime import date, time

import pytest

from handover_check.config import ConfigError, date_format_pattern, load_config
from handover_check.model import InputError


def test_sample_config_matches_spec_numbers(cfg):
    # 仕様の「見本」の数字(§6.9〜§6.12、§8.2、§8.4、§8.5、§9.2、§9.4)
    assert (cfg.rules.h01_grace_bizdays, cfg.rules.h02_open_days) == (1, 21)
    assert (cfg.rules.h03_window_days, cfg.rules.h03_count, cfg.rules.h04_grace_bizdays) == (60, 3, 0)
    g = cfg.gate
    assert (g.min_returned, g.max_wrong_rate, g.group_min_returned, g.group_max_wrong_rate, g.max_disputes) == (20, 0.05, 5, 0.10, 5)
    dv = cfg.delivery
    assert (dv.max_findings_per_report, dv.max_report_age_bizdays) == (4, 3)
    assert (dv.max_messages_per_report, dv.max_messages_per_run, dv.unanswered_bizdays) == (2, 50, 2)
    assert cfg.retention_days == 120
    assert cfg.messages.forbidden_words == ("不備", "違反", "不合格", "再提出", "至急", "期限", "までに", "厳守", "指導")
    assert cfg.format.date_formats == ("YYYY/M/D",)
    assert cfg.format.author_code.fullmatch("T-07") and cfg.format.customer_code.fullmatch("C-014")
    assert cfg.format.item_code.fullmatch("P-1001")


def test_sample_defaults_are_the_safe_side(cfg):
    # 既定はすべて主任あて・試し実行・本人にだけ見える経路・下読みが要る
    assert cfg.delivery.to_author == ()
    assert cfg.delivery.mode == "dry_run"
    assert cfg.delivery.channel == "direct"
    assert cfg.delivery.require_review is True
    assert (cfg.delivery.window_start, cfg.delivery.window_end) == (time(9, 0), time(17, 0))
    assert cfg.delivery.enabled_since["M03"] == date(2027, 4, 1)


def test_delivery_defaults_when_keys_are_omitted(ws):
    for line in ('to_author = []', 'mode = "dry_run"', 'channel = "direct"', "require_review = true"):
        text = ws.config.read_text(encoding="utf-8")
        start = text.index(line)
        ws.config.write_text(text[:start] + text[text.index("\n", start) + 1:], encoding="utf-8")
    c = ws.load()
    assert (c.delivery.to_author, c.delivery.mode, c.delivery.channel, c.delivery.require_review) == ((), "dry_run", "direct", True)


def test_template_is_split_and_has_no_forbidden_words(cfg):
    assert "{date}" in cfg.template.head
    assert "{block}" in cfg.template.item and "{field}" in cfg.template.item and "{quote}" in cfg.template.item
    assert "訂正 ■" in cfg.template.tail and "誤り ■" in cfg.template.tail
    whole = cfg.template.head + cfg.template.item + cfg.template.tail + "".join(cfg.messages.rules.values())
    assert not [w for w in cfg.messages.forbidden_words if w in whole]


def test_paths_are_relative_to_config_file(ws):
    c = ws.load()
    assert c.paths.customers == ws.data.resolve() / "ledgers" / "customers.xlsx"
    assert c.paths.template.resolve() == ws.template.resolve()
    assert c.source.file == ws.data.resolve() / "posts.json"


def test_optional_paths_may_be_omitted(ws):
    for key in ("opening_state", "supervisor_actions", "holidays"):
        text = ws.config.read_text(encoding="utf-8")
        start = text.index(f"{key} = ")
        ws.config.write_text(text[:start] + text[text.index("\n", start) + 1:], encoding="utf-8")
    c = ws.load()
    assert (c.paths.opening_state, c.paths.supervisor_actions, c.paths.holidays) == (None, None, None)


# ---- §8.1: 処理の前に止める ---------------------------------------------------


@pytest.mark.parametrize("rule", ["M01", "H01", "H04", "A0", "M99"])
def test_to_author_rejects_rules_outside_m02_m07(ws, rule):
    ws.edit_config("to_author = []", f'to_author = ["{rule}"]')
    with pytest.raises(ConfigError) as e:
        ws.load()
    assert rule in str(e.value) and "M02〜M07" in str(e.value)


def test_to_author_accepts_m02_to_m07(ws):
    ws.edit_config("to_author = []", 'to_author = ["M02", "M03", "M04", "M05", "M06", "M07"]')
    assert ws.load().delivery.to_author == ("M02", "M03", "M04", "M05", "M06", "M07")


def test_to_author_needs_enabled_since(ws):
    ws.edit_config("to_author = []", 'to_author = ["M03"]')
    ws.edit_config("M03 = 2027-04-01\n", "")
    with pytest.raises(ConfigError, match="enabled_since"):
        ws.load()


def test_to_author_needs_rule_description(ws):
    ws.edit_config("to_author = []", 'to_author = ["M03"]')
    ws.edit_config('M03 = "この欄が見当たりません"\n', "")
    with pytest.raises(ConfigError, match="短い説明"):
        ws.load()


def test_unknown_key_and_section_are_errors(ws):
    ws.edit_config("h03_count = 3", "h03_count = 3\nh05_something = 1")
    with pytest.raises(ConfigError, match="h05_something"):
        ws.load()


def test_unknown_section_is_error(ws):
    ws.append_config("[extra]\nfoo = 1")
    with pytest.raises(ConfigError, match="extra"):
        ws.load()


def test_token_cannot_be_written_in_config(ws):
    # トークンを設定に書かせない(§2.2)。知らないキーとして止まる
    ws.edit_config('channel = "daily-report"', 'channel = "daily-report"\ntoken = "dummy"')
    with pytest.raises(ConfigError, match="token"):
        ws.load()


def test_wrong_type_is_error(ws):
    ws.edit_config("h02_open_days = 21", 'h02_open_days = "21"')
    with pytest.raises(ConfigError, match="h02_open_days"):
        ws.load()


def test_bool_is_not_accepted_as_integer(ws):
    ws.edit_config("h03_count = 3", "h03_count = true")
    with pytest.raises(ConfigError, match="h03_count"):
        ws.load()


@pytest.mark.parametrize("line", ["h01_grace_bizdays = 1", "min_returned = 20", "max_messages_per_run = 50", "days = 120"])
def test_missing_threshold_is_error(ws, line):
    text = ws.config.read_text(encoding="utf-8")
    start = text.index(line)
    ws.config.write_text(text[:start] + text[text.index("\n", start) + 1:], encoding="utf-8")
    with pytest.raises(ConfigError, match=line.split(" = ")[0]):
        ws.load()


@pytest.mark.parametrize("snippet", [
    '[delivery.enabled_since]\nT-07 = 2027-04-01',  # 規則の表に担当コード
    '[aliases.words]\n"T-07" = "なし"',  # 読み替え表のキー
    '[aliases.words]\n"Ｔ－０７" = "なし"',  # 全角で書いても同じ
])
def test_author_code_as_key_is_error(ws, snippet):
    head = snippet.split("\n")[0]
    ws.edit_config(head, snippet)
    with pytest.raises(ConfigError, match="担当コードをキー"):
        ws.load()


@pytest.mark.parametrize("old,new,word", [
    ("days = 120", "days = 20", "h02_open_days"),
    ("days = 120", "days = 59", "h03_window_days"),
])
def test_retention_shorter_than_history_rules_is_error(ws, old, new, word):
    ws.edit_config(old, new)
    with pytest.raises(ConfigError, match=word):
        ws.load()


def test_retention_equal_to_longest_rule_is_allowed(ws):
    ws.edit_config("days = 120", "days = 60")
    assert ws.load().retention_days == 60


@pytest.mark.parametrize("word", ["不備", "至急", "期限", "までに", "指導"])
def test_forbidden_word_in_template_is_error(ws, word):
    with ws.template.open("a", encoding="utf-8") as f:
        f.write(f"{word}のためお願いします。\n")
    with pytest.raises(ConfigError, match=word):
        ws.load()


def test_forbidden_word_in_rule_description_is_error(ws):
    ws.edit_config('M07 = "約束の期日が見当たりません"', 'M07 = "約束の期日を至急書いてください"')
    with pytest.raises(ConfigError, match="至急"):
        ws.load()


def test_forbidden_words_are_configurable(ws):
    # 設定だけで結果が変わる(プログラムは変えない)
    ws.edit_config('forbidden_words = ["不備",', 'forbidden_words = ["分かりにくい", "不備",')
    with pytest.raises(ConfigError, match="分かりにくい"):
        ws.load()


def test_template_needs_markers_and_known_placeholders(ws):
    good = ws.template.read_text(encoding="utf-8")
    ws.template.write_text(good.replace("---結び---\n", ""), encoding="utf-8")
    with pytest.raises(ConfigError, match="区切りの行"):
        ws.load()
    ws.template.write_text(good.replace("{quote}", "{author}"), encoding="utf-8")
    with pytest.raises(ConfigError, match="author"):
        ws.load()
    ws.template.write_text(good.replace("{quote}", "{quote"), encoding="utf-8")
    with pytest.raises(ConfigError, match="波かっこ"):
        ws.load()


def test_missing_template_is_error(ws):
    ws.template.unlink()
    with pytest.raises(ConfigError, match="ひな形"):
        ws.load()


@pytest.mark.parametrize("old,new,word", [
    ('mode = "dry_run"', 'mode = "live"', "mode"),
    ('channel = "direct"', 'channel = "public"', "channel"),
    ('window_start = "09:00"', 'window_start = "9時"', "window_start"),
    ('window_end = "17:00"', 'window_end = "08:00"', "window_start"),
    ('kind = "file"', 'kind = "ftp"', "kind"),
    ("max_wrong_rate = 0.05", "max_wrong_rate = 5", "max_wrong_rate"),
    ('customer_code = "C-[0-9]{3}"', 'customer_code = "C-[0-9"', "customer_code"),
    ('date_formats = ["YYYY/M/D"]', 'date_formats = ["M/D"]', "date_formats"),
    ("h03_count = 3", "h03_count = 0", "h03_count"),
    ("page_limit = 50", "page_limit = 500", "page_limit"),
    ('"見積待ち" = "見積もり待ち"', '"見積待ち" = "見積中"', "見積中"),
])
def test_invalid_values_are_errors(ws, old, new, word):
    ws.edit_config(old, new)
    with pytest.raises(ConfigError, match=word):
        ws.load()


def test_errors_are_input_errors_with_a_fix(ws, tmp_path):
    with pytest.raises(InputError, match="--config"):
        load_config(tmp_path / "no-such.toml")
    ws.config.write_text("[source\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="TOML"):
        ws.load()


# ---- §10.2: 点検のハッシュ ----------------------------------------------------


def test_config_hash_ignores_delivery_and_gate(ws):
    before = ws.load().config_hash
    assert len(before) == 64
    ws.edit_config('window_end = "17:00"', 'window_end = "18:00"')
    ws.edit_config("to_author = []", 'to_author = ["M03"]')
    ws.edit_config("min_returned = 20", "min_returned = 10")
    ws.edit_config("days = 120", "days = 200")
    assert ws.load().config_hash == before


@pytest.mark.parametrize("old,new", [
    ("h02_open_days = 21", "h02_open_days = 14"),
    ('"無し" = "なし"', '"無し" = "なし"\n"ナシ" = "なし"'),
    ('words = ["不在",', 'words = ["留守", "不在",'),
    ('date_formats = ["YYYY/M/D"]', 'date_formats = ["YYYY/M/D", "YYYY.M.D"]'),
])
def test_config_hash_changes_with_inspection_settings(ws, old, new):
    before = ws.load().config_hash
    ws.edit_config(old, new)
    assert ws.load().config_hash != before


def test_config_hash_does_not_depend_on_key_order(ws):
    before = ws.load().config_hash
    ws.edit_config("h01_grace_bizdays = 1     # H01: 次回予定の日から、この営業日を超えたら「宙に浮いた持ち越し」\n", "")
    ws.edit_config("h03_count = 3", "h03_count = 3\nh01_grace_bizdays = 1")
    assert ws.load().config_hash == before


def test_loading_does_not_modify_inputs(ws):
    digest = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()
    before = (digest(ws.config), digest(ws.template))
    ws.load()
    assert (digest(ws.config), digest(ws.template)) == before


def test_date_format_pattern():
    m = date_format_pattern("YYYY/M/D").fullmatch("2027/4/19")
    assert (m.group("y"), m.group("m"), m.group("d")) == ("2027", "4", "19")
    assert date_format_pattern("YYYY.MM.DD").fullmatch("2027.04.19")
    assert not date_format_pattern("YYYY.MM.DD").fullmatch("2027.4.19")
    with pytest.raises(ValueError):
        date_format_pattern("YYYY/M")
