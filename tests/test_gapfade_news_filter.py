"""GFNEWS-002 — no-overnight-news entry filter (fixtures only; no network).

Covers the frozen window [16:00 ET prior trading day, 09:30 ET session], the
excluded SEC forms, Monday->Friday lookback, analyst down/lower detection with
naive-UTC GradeDates, the successfully-read-but-empty => no-news rule, and the
fail-CLOSED rule for unreadable sources. Also checks the filter runs BEFORE the
daily cap and that the config flag defaults ON.
"""

import random
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from experiments.gapfade_midcap_paper import news_filter  # noqa: E402
from experiments.gapfade_midcap_paper import rules  # noqa: E402
from experiments.gapfade_midcap_paper import runner  # noqa: E402
from experiments.gapfade_midcap_paper.state import StateStore  # noqa: E402

ET = news_filter.ET
# Tue 2026-11-03 is the session day; Mon 11-02 is its prior trading day.
DAYS = ["2026-10-30", "2026-11-02", "2026-11-03", "2026-11-04", "2026-11-05"]
DAY = date(2026, 11, 3)


def et(y, m, d, hh, mm):
    return datetime(y, m, d, hh, mm, tzinfo=ET)


def utc_str(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def recent(*pairs):
    return {"form": [p[0] for p in pairs],
            "acceptanceDateTime": [utc_str(p[1]) for p in pairs]}


# --- window math ---------------------------------------------------------
def test_window_is_prior_trading_day_1600_to_session_day_0930():
    s, e = news_filter.news_window(DAY, DAYS)
    assert s == et(2026, 11, 2, 16, 0)
    assert e == et(2026, 11, 3, 9, 30)


def test_monday_session_looks_back_to_friday():
    monday = date(2026, 11, 2)
    s, e = news_filter.news_window(monday, DAYS)
    assert s == et(2026, 10, 30, 16, 0)      # Friday, not Sunday
    assert s.weekday() == 4
    assert e == et(2026, 11, 2, 9, 30)


# --- (A) SEC -------------------------------------------------------------
def test_sec_filing_inside_window_is_news():
    hit, ev = news_filter.sec_filing_is_news(
        recent(("8-K", et(2026, 11, 2, 16, 30))), DAY, DAYS)
    assert hit is True and ev["form"] == "8-K"


def test_sec_window_endpoints_are_inclusive():
    # exactly 16:00 ET of e-1
    hit, _ = news_filter.sec_filing_is_news(
        recent(("8-K", et(2026, 11, 2, 16, 0))), DAY, DAYS)
    assert hit is True
    # exactly 09:30 ET of e
    hit, _ = news_filter.sec_filing_is_news(
        recent(("10-Q", et(2026, 11, 3, 9, 30))), DAY, DAYS)
    assert hit is True


def test_sec_filing_just_outside_window_is_not_news():
    for ts in (et(2026, 11, 2, 15, 59), et(2026, 11, 3, 9, 31)):
        hit, _ = news_filter.sec_filing_is_news(recent(("8-K", ts)),
                                                DAY, DAYS)
        assert hit is False, ts


@pytest.mark.parametrize("form", sorted(news_filter.EXCLUDED_FORMS))
def test_excluded_forms_in_window_are_not_news(form):
    hit, _ = news_filter.sec_filing_is_news(
        recent((form, et(2026, 11, 2, 18, 0))), DAY, DAYS)
    assert hit is False


def test_unparseable_acceptance_time_is_ignored_not_fatal():
    hit, _ = news_filter.sec_filing_is_news(
        {"form": ["8-K", "8-K"],
         "acceptanceDateTime": ["not-a-date", utc_str(et(2026, 11, 2, 20, 0))]},
        DAY, DAYS)
    assert hit is True     # the good row still counts


# --- (B) analyst ---------------------------------------------------------
def test_analyst_down_in_window_is_news():
    # naive 22:00 on 11-02 => 22:00 UTC => 17:00 ET on e-1 (in window)
    rows = [{"GradeDate": datetime(2026, 11, 2, 22, 0),  # naive => UTC
             "Action": "down", "priceTargetAction": "Lowers"}]
    hit, ev = news_filter.analyst_rows_are_news(rows, DAY, DAYS)
    assert hit is True and ev["action"] == "down"


def test_analyst_lowercaseless_matches():
    # 'LOwers' mixes case (frozen research caught this)
    rows = [{"GradeDate": datetime(2026, 11, 2, 22, 0),
             "Action": "main", "priceTargetAction": "LOwers"}]
    hit, _ = news_filter.analyst_rows_are_news(rows, DAY, DAYS)
    assert hit is True


def test_analyst_same_calendar_day_e_is_news():
    # 20:30 UTC on session day e is 15:30/16:30 ET on e -> date == e
    rows = [{"GradeDate": datetime(2026, 11, 3, 20, 30),
             "Action": "down", "priceTargetAction": ""}]
    hit, _ = news_filter.analyst_rows_are_news(rows, DAY, DAYS)
    assert hit is True


def test_analyst_upgrade_or_raise_is_not_news():
    rows = [{"GradeDate": datetime(2026, 11, 2, 22, 0),
             "Action": "up", "priceTargetAction": "Raises"},
            {"GradeDate": datetime(2026, 11, 2, 23, 0),
             "Action": "main", "priceTargetAction": "Announces"}]
    hit, _ = news_filter.analyst_rows_are_news(rows, DAY, DAYS)
    assert hit is False


def test_naive_grade_date_is_treated_as_utc_then_converted():
    # 23:30 UTC on e-1 = 18:30 ET on e-1 -> inside window
    inside = [{"GradeDate": datetime(2026, 11, 2, 23, 30),
               "Action": "down", "priceTargetAction": ""}]
    assert news_filter.analyst_rows_are_news(inside, DAY, DAYS)[0] is True
    # 12:00 UTC on e-1 = 07:00/08:00 ET on e-1 -> BEFORE 16:00 ET, not news
    outside = [{"GradeDate": datetime(2026, 11, 2, 12, 0),
                "Action": "down", "priceTargetAction": ""}]
    assert news_filter.analyst_rows_are_news(outside, DAY, DAYS)[0] is False


# --- evaluate_symbol / fail-closed --------------------------------------
class FakeSec:
    def __init__(self, rows=None, raise_on=None, map_raise=False):
        self.rows = rows or {}
        self.raise_on = raise_on
        self.map_raise = map_raise

    def cik_map(self):
        if self.map_raise:
            raise news_filter.NewsSourceUnreadable("boom")
        return {"AAA": 1, "BBB": 2, "CCC": 3}

    def filings_recent(self, cik):
        if self.raise_on and cik in self.raise_on:
            raise news_filter.NewsSourceUnreadable("http 500")
        return self.rows.get(cik, {"form": [], "acceptanceDateTime": []})


def _no_analyst(sym):
    return []


def test_sec_news_implies_skip():
    sec = FakeSec({1: recent(("8-K", et(2026, 11, 2, 18, 0)))})
    allowed, skipped = news_filter.filter_candidates(
        ["AAA", "BBB"], DAY, DAYS, sec, analyst_fetch=_no_analyst)
    assert "BBB" in allowed and "AAA" not in allowed
    assert skipped["AAA"].reason == news_filter.REASON_SEC


def test_cik_map_miss_is_no_news_allow():
    sec = FakeSec({})
    v = news_filter.evaluate_symbol("ZZZ", DAY, DAYS, sec,
                                    analyst_fetch=_no_analyst)
    assert v.is_news is False


def test_empty_upgrades_is_no_news_allow():
    sec = FakeSec({1: recent(("8-K", et(2026, 11, 2, 12, 0)))})
    v = news_filter.evaluate_symbol("AAA", DAY, DAYS, sec,
                                    analyst_fetch=lambda s: [])
    assert v.is_news is False


def test_unreadable_sec_fails_closed():
    sec = FakeSec(raise_on={1})
    v = news_filter.evaluate_symbol("AAA", DAY, DAYS, sec,
                                    analyst_fetch=_no_analyst)
    assert v.is_news is True
    assert v.reason == news_filter.REASON_UNREADABLE_SEC


def test_unreadable_analyst_fails_closed():
    sec = FakeSec({1: recent(("3", et(2026, 11, 2, 18, 0)))})

    def boom(sym):
        raise RuntimeError("yfinance down")

    v = news_filter.evaluate_symbol("AAA", DAY, DAYS, sec,
                                    analyst_fetch=boom)
    assert v.is_news is True
    assert v.reason == news_filter.REASON_UNREADABLE_ANALYST


def test_unreadable_cik_map_fails_closed_for_all_needing_names():
    sec = FakeSec(map_raise=True)
    allowed, skipped = news_filter.filter_candidates(
        ["AAA", "BBB", "CCC"], DAY, DAYS, sec, analyst_fetch=_no_analyst)
    assert allowed == []
    assert all(skipped[s].reason == news_filter.REASON_UNREADABLE_CIK
               for s in ("AAA", "BBB", "CCC"))


def test_both_legs_news_reason():
    sec = FakeSec({1: recent(("8-K", et(2026, 11, 2, 18, 0)))})
    rows = [{"GradeDate": datetime(2026, 11, 2, 22, 0),
             "Action": "down", "priceTargetAction": "Lowers"}]
    v = news_filter.evaluate_symbol("AAA", DAY, DAYS, sec,
                                    analyst_fetch=lambda s: rows)
    assert v.reason == news_filter.REASON_BOTH


# --- runner integration --------------------------------------------------
def _inputs(opens=None):
    opens = opens or {"AAA": 90.0, "ZZZ": 89.0, "CCC": 95.5}
    prior = {s: 100.0 for s in opens}
    return runner.MorningInputs(
        day="2026-11-03", trading_days=DAYS, universe=list(opens),
        prior_close=prior, expected_open=dict(opens),
        all_expected_opens=dict(opens),
        earnings=rules.EarningsCalendar({s: {"2026-09-01"} for s in opens}),
        eligible_clean=set(opens), vols={s: 0.02 for s in opens},
        equity=100_000.0, buying_power=100_000.0)


def test_plan_morning_skips_news_and_logs_reason():
    opens = {"AAA": 90.0, "BBB": 92.0, "CCC": 95.5}
    sec = FakeSec({1: recent(("8-K", et(2026, 11, 2, 18, 0)))})   # AAA
    filt = lambda syms, day, td: news_filter.filter_candidates(
        list(syms), day, td, sec, analyst_fetch=_no_analyst)
    plan = runner.plan_morning(StateStore(), _inputs(opens), rng=random.Random(1),
                               news_filter=filt)
    assert "AAA" in plan["skipped"]
    assert plan["skipped"]["AAA"] == news_filter.REASON_SEC
    assert {o.symbol for o in plan["buys"]} >= {"BBB", "CCC"}


def test_plan_morning_without_filter_is_earnings_only():
    opens = {"AAA": 90.0, "BBB": 92.0, "CCC": 95.5}
    plan = runner.plan_morning(StateStore(), _inputs(opens), rng=random.Random(1))
    assert plan["news_filter_on"] is False
    assert "AAA" not in plan["skipped"]


def test_filter_applies_before_daily_cap_slot_is_reassigned():
    # 4 gap names, cap is MAX_NEW_ENTRIES_PER_DAY (3). The MOST negative
    # gap (NEWSY) is news; without the filter it would take a slot and a
    # milder gap would be 'daily_cap'. With the filter the 3 remaining
    # no-news names get the slots.
    opens = {"NEWSY": 80.0, "B1": 85.0, "B2": 87.0, "B3": 88.0}
    sec = FakeSec({1: recent(("8-K", et(2026, 11, 2, 18, 0)))})   # NEWSY = cik 1
    sec.cik_map = lambda: {"NEWSY": 1, "B1": 2, "B2": 3, "B3": 4}
    filt = lambda syms, day, td: news_filter.filter_candidates(
        list(syms), day, td, sec, analyst_fetch=_no_analyst)
    plan = runner.plan_morning(StateStore(), _inputs(opens), rng=random.Random(2),
                               news_filter=filt)
    bought = {o.symbol for o in plan["buys"]}
    assert "NEWSY" not in bought
    assert bought == {"B1", "B2", "B3"}      # all 3 slots to no-news names
    assert plan["skipped"]["NEWSY"] == news_filter.REASON_SEC


def test_flag_default_on_and_env_off(monkeypatch):
    monkeypatch.delenv(runner.SKIP_OVERNIGHT_NEWS_ENV, raising=False)
    assert runner.skip_overnight_news_enabled() is True
    monkeypatch.setenv(runner.SKIP_OVERNIGHT_NEWS_ENV, "0")
    assert runner.skip_overnight_news_enabled() is False
    assert runner.skip_overnight_news_enabled(True) is True


def test_cli_flag_disables_filter(monkeypatch):
    monkeypatch.delenv(runner.SKIP_OVERNIGHT_NEWS_ENV, raising=False)
    args = runner.build_parser().parse_args(["--no-skip-overnight-news"])
    assert runner.skip_overnight_news_enabled(args.skip_overnight_news) is False
    args = runner.build_parser().parse_args([])
    assert args.skip_overnight_news is None
    assert runner.skip_overnight_news_enabled(args.skip_overnight_news) is True


# --- GFNEWS-002 review fixes ---------------------------------------------
# 1) only 4%-gate candidates reach the filter; 2) pass-wide deadline;
# 3) filter raising never crashes plan_morning; 4) neutral missing-verdict
# reason; 5) bounded analyst fetch.
_GAP_PRIOR = 100.0


def _gap_calls(opens, now_et=None, behaviours=None):
    """Filter double that records the symbols it was asked about."""
    seen = []

    def _filt(syms, day, trading_days):
        seen.extend(syms)
        return list(syms), {}

    return _filt, seen


def test_non_gappers_never_reach_the_filter():
    # AAA -10%, BBB -5% (both <= -4% gate), CCC -2%, DDD -1% (no signal)
    opens = {"AAA": 90.0, "BBB": 95.0, "CCC": 98.0, "DDD": 99.0}
    filt, seen = _gap_calls(opens)
    plan = runner.plan_morning(StateStore(), _inputs(opens),
                               rng=random.Random(1), news_filter=filt)
    assert sorted(seen) == ["AAA", "BBB"]        # one filter call, gappers only
    assert "CCC" not in seen and "DDD" not in seen
    # non-gappers are still dropped by ranking, as before
    assert plan["skipped"].get("CCC") == "no_signal"
    assert plan["skipped"].get("DDD") == "no_signal"
    # they pass the filter untouched: candidates kept, not news-skipped
    assert {c.symbol for c in plan["candidates"]} >= {"CCC", "DDD"}


def test_filter_only_called_when_a_gap_exists():
    opens = {"CCC": 98.0, "DDD": 99.0}
    filt, seen = _gap_calls(opens)
    runner.plan_morning(StateStore(), _inputs(opens),
                        rng=random.Random(1), news_filter=filt)
    assert seen == []                             # no gappers -> no call


def test_deadline_reached_skips_remaining_unchecked_candidates():
    # Real filter_candidates + a fake clock: the first symbol is checked at
    # 09:25 ET (allowed), the clock then reaches 09:26 ET and every REMAINING
    # unchecked candidate is deadline-skipped (fail closed).
    opens = {"AAA": 80.0, "BBB": 85.0, "CCC": 87.0}
    calls = {"n": 0}

    def _clock():
        calls["n"] += 1
        # filter_candidates calls clock() once per candidate, BEFORE its
        # check: AAA is checked at 09:25, from BBB on the clock is 09:26.
        return et(2026, 11, 3, 9, 25) if calls["n"] <= 1 \
            else et(2026, 11, 3, 9, 26)

    def filt(syms, day, td, clock=None):
        return news_filter.filter_candidates(
            list(syms), day, td, FakeSec({}), analyst_fetch=_no_analyst,
            clock=_clock)
    plan = runner.plan_morning(StateStore(), _inputs(opens),
                               rng=random.Random(1), news_filter=filt,
                               news_now=et(2026, 11, 3, 9, 25))
    assert {o.symbol for o in plan["buys"]} == {"AAA"}   # checked in time
    for sym in ("BBB", "CCC"):
        assert plan["skipped"][sym] == \
            news_filter.REASON_UNREADABLE_DEADLINE == \
            "news_source_unreadable_deadline"


def test_deadline_already_passed_skips_every_gapper():
    opens = {"AAA": 80.0, "BBB": 85.0}
    filt = lambda syms, day, td, clock=None: news_filter.filter_candidates(
        list(syms), day, td, FakeSec({}), analyst_fetch=_no_analyst,
        clock=clock or (lambda: et(2026, 11, 3, 9, 27)))
    plan = runner.plan_morning(StateStore(), _inputs(opens),
                               rng=random.Random(1), news_filter=filt,
                               news_now=et(2026, 11, 3, 9, 27))
    assert plan["buys"] == []
    assert all(plan["skipped"][s] == "news_source_unreadable_deadline"
               for s in opens)


def test_yf_leg_timeout_is_unreadable():
    def _hang(sym):
        import time
        time.sleep(2)

    v = news_filter.evaluate_symbol("AAA", DAY, DAYS, FakeSec({}),
                                    analyst_fetch=_hang, analyst_timeout_s=0.1)
    assert v.is_news is True                     # fail closed
    assert v.reason == news_filter.REASON_UNREADABLE_ANALYST


def test_news_filter_raising_skips_entries_but_plans_exits():
    opens = {"AAA": 90.0, "BBB": 92.0}
    state = StateStore()
    state.open_position({"symbol": "OLD", "entry_day": "2026-11-02",
                         "entry_price": 95.5, "qty": 10, "stop_price": 90.0,
                         "client_order_id": "gf_mid-OLD-buy-20261102-1"})
    inp = _inputs(opens)
    inp.universe = list(opens) + ["OLD"]
    inp.prior_close["OLD"] = 100.0
    inp.expected_open["OLD"] = 105.0             # profit at the open
    inp.all_expected_opens["OLD"] = 105.0

    def _boom(syms, day, td):
        raise RuntimeError("filter exploded")

    plan = runner.plan_morning(state, inp, rng=random.Random(1),
                               news_filter=_boom)
    assert plan["buys"] == []                    # no new gap-fade entries
    assert [(o.symbol, o.reason) for o in plan["sells"]] == \
        [("OLD", rules.PROFIT)]                  # exits still planned
    for sym in opens:
        assert plan["skipped"][sym] == "news_source_unreadable_error"


def test_filter_raising_without_sell_still_returns_plan():
    opens = {"AAA": 90.0}

    def _boom(syms, day, td):
        raise RuntimeError("filter exploded")

    plan = runner.plan_morning(StateStore(), _inputs(opens),
                               rng=random.Random(1), news_filter=_boom)
    assert plan["buys"] == []
    assert plan["sells"] == []
    assert plan["skipped"]["AAA"] == "news_source_unreadable_error"


def test_missing_verdict_reason_is_neutral():
    opens = {"AAA": 90.0, "BBB": 92.0}

    def _silent(syms, day, td):
        return [], {}                            # no verdicts at all

    plan = runner.plan_morning(StateStore(), _inputs(opens),
                               rng=random.Random(1), news_filter=_silent)
    assert plan["buys"] == []
    assert all(plan["skipped"][s] == runner.NEWS_VERDICT_MISSING_REASON
               for s in opens)
    assert plan["skipped"]["AAA"] != news_filter.REASON_SEC



class _LiveClock:
    """The deadline clock `_run_real` must hand the filter.

    Unpinned: 09:25:00 ET until the first 0.4s of the pass has gone by,
    then 09:27 (past 09:26). Live, each SEC read takes ~1.8s, so the
    deadline fires a name or two in, and every later check re-reads the
    clock. A frozen snapshot cannot do that. Pinned: every read is the pin
    (the injected FIXED clock case).
    """

    WINDOW_S = 0.4

    def __init__(self):
        self.pin = None
        self.t0 = time.monotonic()

    def __call__(self):
        if self.pin is not None:
            return self.pin
        return et(2026, 11, 3, 9, 25) if \
            time.monotonic() - self.t0 < self.WINDOW_S else \
            et(2026, 11, 3, 9, 27)


class _AnnouncingSec(FakeSec):
    """FakeSec with no network, but the FIRST per-CIK read WAITS ~0.5s.

    Live, the SEC leg costs ~1.8s per name; that real passage of time is
    what lets a LIVE deadline clock cross 09:26 mid-pass.
    """

    WAIT_S = 0.5

    def filings_recent(self, cik):
        if not getattr(self, "waited", False):
            self.waited = True
            time.sleep(self.WAIT_S)
        return super().filings_recent(cik)


def _run_real_args(monkeypatch, opens, live):
    class _Client:
        base = "http://paper.invalid"

        def get(self, url, params=None):
            return [{"date": "2026-11-02", "open": "09:30", "close": "16:00"},
                    {"date": "2026-11-03", "open": "09:30", "close": "16:00"}]

        def account(self):
            return {"equity": 100_000.0, "buying_power": 100_000.0}

    def _fake_build(args, state, client, now, session=None):
        mi = _inputs(opens)
        return runner.RealMorningInputs(
            day=mi.day, trading_days=mi.trading_days,
            universe=mi.universe, prior_close=mi.prior_close,
            expected_open=mi.expected_open,
            expected_open_all=mi.all_expected_opens,
            earnings=mi.earnings, eligible_clean=mi.eligible_clean,
            vols=mi.vols, atr14={s: 2.0 for s in mi.universe},
            equity=mi.equity, buying_power=mi.buying_power)

    def _fake_live(state, now):
        def _filt(syms, day, td, clock=None):
            # `clock` is what the runner passed as `news_now`. A live clock
            # advances past 09:26 mid-pass; a frozen timestamp cannot, so
            # the deadline never fires.
            return news_filter.filter_candidates(
                list(syms), day, td, FakeSec({}), analyst_fetch=_no_analyst,
                clock=clock)
        return _filt

    args = runner.build_parser().parse_args(["--day", "2026-11-03"])
    monkeypatch.setattr(runner.broker_mod, "make_client",
                        lambda *a, **k: _Client())
    monkeypatch.setattr(runner, "_market_calendar", lambda client: {
        "2026-11-02": {"open": "09:30", "close": "16:00"},
        "2026-11-03": {"open": "09:30", "close": "16:00"}})
    monkeypatch.setattr(runner, "_build_real_morning", _fake_build)
    real_live = runner._live_news_filter

    def _spy_live(state, now):
        # the REAL filter; only its two source legs are replaced (never the
        # network) and its SEC client keeps the real short pacing delay.
        monkeypatch.setattr(news_filter, "yf_analyst_rows", lambda sym: [])
        monkeypatch.setattr(news_filter, "SecClient",
                            lambda *a, **k: _AnnouncingSec())
        return real_live(StateStore(), now)      # real state dir for the cache

    monkeypatch.setattr(runner, "_live_news_filter", _spy_live)
    monkeypatch.setattr(runner.rules, "etc_now",
                        lambda: et(2026, 11, 3, 9, 20))
    monkeypatch.setattr(runner, "_now",
                        lambda now=None: (now if now is not None
                                          else live()))
    monkeypatch.setattr(runner, "log_event", lambda *a, **k: None)
    monkeypatch.delenv(runner.SKIP_OVERNIGHT_NEWS_ENV, raising=False)
    return args


def test_run_real_news_now_is_a_live_clock(monkeypatch):
    # Wiring: _run_real (now=None) must hand plan_morning a LIVE clock, not
    # a frozen snapshot, so the 09:26 ET deadline fires mid-pass.
    opens = {"AAA": 80.0, "BBB": 85.0, "CCC": 87.0}
    live = _LiveClock()
    args = _run_real_args(monkeypatch, opens, live)
    plans = []
    real_plan = runner.plan_morning

    def _capture(*a, **k):
        plans.append(real_plan(*a, **k))
        return plans[-1]

    monkeypatch.setattr(runner, "plan_morning", _capture)
    rc = runner._run_real(args, "morning", StateStore(), None, execute=False)
    assert rc == 0 and plans, "real-run path did not plan"
    plan = plans[0]
    assert "AAA" in {o.symbol for o in plan["buys"]}, plan["skipped"]
    for sym in ("BBB", "CCC"):
        assert plan["skipped"].get(sym) == \
            news_filter.REASON_UNREADABLE_DEADLINE, plan["skipped"]

    # the injected FIXED clock still works: pinned at 09:25 -> no deadline.
    live.pin = et(2026, 11, 3, 9, 25)
    live.t0 = time.monotonic()
    frozen = runner.plan_morning(
        StateStore(), _inputs(opens), rng=random.Random(1),
        news_filter=runner._live_news_filter(None, None), news_now=live.pin)
    assert {o.symbol for o in frozen["buys"]} == {"AAA", "BBB", "CCC"}
