"""Unit tests for the XDATA-226 JSON pair-state store."""

import json
import os
from pathlib import Path

import pytest

from experiments.xdata226_paper import state as T


def _record(**over):
    kw = dict(pair_id="p1", long_symbol="LONG", short_symbol="SHORT",
              long_shares=100, short_shares=120,
              entry_price_long=96.5, entry_price_short=41.2,
              entry_date="2026-12-22", initial_gap_long=-0.035,
              spread_atr20=0.021)
    kw.update(over)
    return T.new_pair_record(**kw)


def test_default_state_dir_constant_only():
    assert T.DEFAULT_STATE_DIR == "/root/trading-data/xdata226-paper/"
    # tests must not touch it: constructing a store with tmp_path only
    assert Path(T.DEFAULT_STATE_DIR).as_posix() == "/root/trading-data/xdata226-paper"


def test_save_load_round_trip(tmp_path):
    store = T.PairStore(tmp_path)
    rec = _record()
    store.save(rec)
    got = store.load("p1")
    assert got is not None
    assert got.pair_id == "p1"
    assert got.long_symbol == "LONG" and got.short_symbol == "SHORT"
    assert isinstance(got.long_shares, int) and isinstance(got.short_shares, int)
    assert got.long_shares == 100 and got.short_shares == 120
    assert got.entry_price_long == pytest.approx(96.5)
    assert got.entry_price_short == pytest.approx(41.2)
    assert got.entry_date == "2026-12-22"
    assert got.initial_gap_long == pytest.approx(-0.035)
    assert got.spread_atr20 == pytest.approx(0.021)
    assert got.status == T.STATUS_OPEN
    assert got.exit_reason is None and got.exit_date is None


def test_no_temp_file_left_after_successful_save(tmp_path):
    store = T.PairStore(tmp_path)
    store.save(_record())
    files = sorted(os.listdir(store.pairs_dir))
    assert files == ["p1.json"], files
    assert not any(".tmp" in f for f in files)
    # and the saved file is valid JSON for the declared record
    payload = json.loads((store.pairs_dir / "p1.json").read_text())
    assert payload["pair_id"] == "p1" and payload["status"] == "open"


def test_open_exit_marked_closed_transitions(tmp_path):
    store = T.PairStore(tmp_path)
    rec = _record()
    store.save(rec)
    assert store.load("p1").status == T.STATUS_OPEN

    rec.transition(T.STATUS_EXIT_MARKED, exit_reason="stop", exit_date="2026-12-24")
    store.save(rec)
    mid = store.load("p1")
    assert mid.status == T.STATUS_EXIT_MARKED
    assert mid.exit_reason == "stop" and mid.exit_date == "2026-12-24"
    assert store.open_pair_count() == 1   # exit_marked is still open

    mid.transition(T.STATUS_CLOSED)
    store.save(mid)
    done = store.load("p1")
    assert done.status == T.STATUS_CLOSED
    assert store.open_pair_count() == 0
    assert "p1" in store.load_all()        # closed records remain readable


def test_illegal_transitions_raise():
    rec = _record()
    rec.transition(T.STATUS_CLOSED)
    with pytest.raises(ValueError):
        rec.transition(T.STATUS_OPEN)
    rec2 = _record()
    with pytest.raises(ValueError):
        rec2.transition("bogus")


def test_corrupt_file_is_quarantined_and_store_keeps_working(tmp_path):
    store = T.PairStore(tmp_path)
    store.save(_record(pair_id="good"))
    bad_path = store.pair_path("bad")
    bad_path.write_text("{not valid json", encoding="utf-8")

    loaded = store.load_all()
    assert set(loaded) == {"good"}                   # bad one skipped, no crash
    all_files = sorted(os.listdir(store.pairs_dir))
    corrupt = [f for f in all_files if T.CORRUPT_MARKER in f]
    assert len(corrupt) == 1, all_files
    assert corrupt[0].startswith("bad.json" + T.CORRUPT_MARKER)
    assert not bad_path.exists()
    # store still writes and reads new pairs after quarantine
    store.save(_record(pair_id="new"))
    assert store.load("new") is not None
    assert "new" in store.load_all()


def test_load_of_missing_pair_returns_none(tmp_path):
    store = T.PairStore(tmp_path)
    assert store.load("nope") is None
    assert store.load_all() == {}


def test_record_with_missing_required_field_is_quarantined(tmp_path):
    store = T.PairStore(tmp_path)
    path = store.pair_path("broken")
    path.write_text(json.dumps({"pair_id": "broken"}), encoding="utf-8")
    assert store.load("broken") is None
    assert any(T.CORRUPT_MARKER in f for f in os.listdir(store.pairs_dir))


def test_new_pair_record_requires_positive_whole_shares():
    with pytest.raises(ValueError):
        _record(long_shares=0)
    with pytest.raises(ValueError):
        _record(short_shares=0)


def test_open_pairs_excludes_closed(tmp_path):
    store = T.PairStore(tmp_path)
    store.save(_record(pair_id="a"))
    closed = _record(pair_id="b")
    closed.transition(T.STATUS_CLOSED)
    store.save(closed)
    open_pairs = store.open_pairs()
    assert list(open_pairs) == ["a"]
    assert store.open_pair_count() == 1
