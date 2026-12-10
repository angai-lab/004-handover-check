"""営業日の計算(§1、§6.9、§6.14)。2027-04-12 は月曜。"""

import pytest

from handover_check.bizdays import Calendar, calendar_days, day_count


@pytest.fixture
def cal(d):
    return Calendar(frozenset({d("2027-04-29"), d("2027-05-03"), d("2027-05-04"), d("2027-05-05")}))


def test_weekends_and_holidays_are_not_bizdays(cal, d):
    assert d("2027-04-12").weekday() == 0
    assert cal.is_bizday(d("2027-04-12"))
    assert not cal.is_bizday(d("2027-04-17"))  # 土
    assert not cal.is_bizday(d("2027-04-18"))  # 日
    assert not cal.is_bizday(d("2027-04-29"))  # 休業日の表
    assert Calendar().is_bizday(d("2027-04-29"))  # 表が無ければ土日だけ


def test_next_and_prev_bizday_skip_weekend_and_holidays(cal, d):
    assert cal.next_bizday(d("2027-04-16")) == d("2027-04-19")  # 金 → 月
    assert cal.prev_bizday(d("2027-04-19")) == d("2027-04-16")
    assert cal.next_bizday(d("2027-04-28")) == d("2027-04-30")
    assert cal.next_bizday(d("2027-04-30")) == d("2027-05-06")  # 土日+連休
    assert cal.prev_bizday(d("2027-05-06")) == d("2027-04-30")


def test_bizdays_since_counts_next_bizday_as_one(cal, d):
    # §6.9: 次回予定の日の翌営業日を 1 と数える
    start = d("2027-04-15")  # 木
    assert cal.bizdays_since(start, d("2027-04-15")) == 0
    assert cal.bizdays_since(start, d("2027-04-16")) == 1
    assert cal.bizdays_since(start, d("2027-04-18")) == 1  # 土日は増えない
    assert cal.bizdays_since(start, d("2027-04-19")) == 2
    assert cal.bizdays_since(start, d("2027-04-14")) == 0  # 基準日が前
    assert cal.bizdays_since(d("2027-04-28"), d("2027-04-30")) == 1  # 休業日を飛ばす


def test_bizdays_since_from_a_non_bizday(cal, d):
    # 次回予定が土曜でも、翌営業日(月)が 1
    assert cal.bizdays_since(d("2027-04-17"), d("2027-04-18")) == 0
    assert cal.bizdays_since(d("2027-04-17"), d("2027-04-19")) == 1


@pytest.mark.parametrize("grace", [0, 1, 2, 5])
def test_nth_bizday_after_is_the_first_day_the_rule_fires(cal, d, grace):
    # §6.14: 最初に出るはずの日 = 猶予+1 営業日め = 数が初めて猶予を超える日
    start = d("2027-04-28")
    first = cal.nth_bizday_after(start, grace + 1)
    assert cal.bizdays_since(start, first) == grace + 1 > grace
    assert cal.bizdays_since(start, cal.prev_bizday(first)) <= grace
    assert cal.is_bizday(first)


def test_nth_bizday_after_examples(cal, d):
    assert cal.nth_bizday_after(d("2027-04-15"), 1) == d("2027-04-16")
    assert cal.nth_bizday_after(d("2027-04-15"), 2) == d("2027-04-19")  # 見本の H01(猶予 1)
    assert cal.nth_bizday_after(d("2027-04-30"), 1) == d("2027-05-06")
    with pytest.raises(ValueError):
        cal.nth_bizday_after(d("2027-04-15"), 0)


def test_is_new_compares_with_previous_bizday(cal, d):
    # §6.14: 最初の日が「基準日の前の営業日」より後なら新しい
    monday = d("2027-04-19")
    assert cal.is_new(d("2027-04-19"), monday)
    assert cal.is_new(d("2027-04-17"), monday)  # 土曜に出るはずだったもの。金曜の一覧には無かった
    assert not cal.is_new(d("2027-04-16"), monday)  # 金曜の一覧に出ていた
    assert not cal.is_new(d("2027-04-30"), d("2027-05-06"))  # 連休の前の営業日に出ていた
    assert cal.is_new(d("2027-05-01"), d("2027-05-06"))


def test_calendar_days_and_day_count(d):
    assert calendar_days(d("2027-04-12"), d("2027-04-12")) == 0
    assert calendar_days(d("2027-03-22"), d("2027-04-12")) == 21  # 見本の H02 は「21 を超える」なので、まだ出ない
    assert calendar_days(d("2027-03-22"), d("2027-04-13")) == 22
    assert day_count(d("2027-04-16"), d("2027-04-19")) == 4
    assert day_count(d("2027-04-19"), d("2027-04-19")) == 1
