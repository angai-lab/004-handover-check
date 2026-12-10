"""営業日の計算(§1、§6.9、§6.14)。現在時刻は使わない。日付は引数だけから決まる。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

_ONE = timedelta(days=1)


@dataclass(frozen=True)
class Calendar:
    """会社の休業日の表。営業日は、土日とこの表の日を除いた日。"""

    holidays: frozenset[date] = frozenset()

    def is_bizday(self, day: date) -> bool:
        return day.weekday() < 5 and day not in self.holidays

    def next_bizday(self, day: date) -> date:
        """day より後の、最初の営業日。"""
        day += _ONE
        while not self.is_bizday(day):
            day += _ONE
        return day

    def prev_bizday(self, day: date) -> date:
        """day より前の、最後の営業日。"""
        day -= _ONE
        while not self.is_bizday(day):
            day -= _ONE
        return day

    def bizdays_since(self, start: date, as_of: date) -> int:
        """start から as_of までの営業日の数。start の翌営業日を 1 と数える(§6.9)。

        つまり start < d <= as_of の営業日 d の数。as_of が start 以前なら 0。
        """
        days = (as_of - start).days
        if days <= 0:
            return 0
        # 1日ずつ数えない。日付の差が大きくても(読み違えた遠い日付でも)すぐ終わり、date の上限も越えない
        weeks, rest = divmod(days, 7)
        count = weeks * 5 + sum(1 for i in range(1, rest + 1) if (start + timedelta(days=i)).weekday() < 5)
        # 平日に当たる休業日を引く(土日の休業日は、もともと数えていない)
        return count - sum(1 for h in self.holidays if start < h <= as_of and h.weekday() < 5)

    def nth_bizday_after(self, start: date, n: int) -> date:
        """start から数えて n 営業日めの日(start の翌営業日が 1)。n は 1 以上。

        bizdays_since(start, d) が初めて n になる日 d。H01・H04 の「最初に出るはずの日」は n = 猶予 + 1(§6.14)。
        """
        if n < 1:
            raise ValueError("n は 1 以上")
        day = start
        for _ in range(n):
            day = self.next_bizday(day)
        return day

    def is_new(self, first_date: date, as_of: date) -> bool:
        """最初に出るはずの日が、基準日の前の営業日より後なら「新しく出たもの」(§6.14)。"""
        return first_date > self.prev_bizday(as_of)


def calendar_days(start: date, as_of: date) -> int:
    """start から as_of までの暦日の数(同じ日なら 0)。H02・H03 に使う。"""
    return (as_of - start).days


def day_count(first_date: date, as_of: date) -> int:
    """何日目(最初の日から基準日までの暦日の数 + 1 §6.14)。"""
    return calendar_days(first_date, as_of) + 1
