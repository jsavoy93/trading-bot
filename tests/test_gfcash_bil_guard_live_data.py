"""GFCASH-BIL-LOGFIX: guard that a BIL state write from tests hits tmp, not live.

Moved here from ``tests/conftest.py``, where ``pytest`` never collected it
(``python_files = test_*.py``). Only the BIL hand-off file itself is
guarded: the live gap-fade runner legitimately rewrites ``events.log*``,
``state.json`` and ``cache/`` while a test runs, so those are ignored.
"""
import os

LIVE_DATA_ROOT = "/root/trading-data"
BIL_STATE_REL = "gapfade-midcap-paper/bil_sleeve_state.json"


def _bil_state_stat():
    path = os.path.join(LIVE_DATA_ROOT, BIL_STATE_REL)
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_size, st.st_mtime_ns)


def test_gfcash_bil_guard_live_data_untouched(monkeypatch, tmp_path):
    """Guard: a BIL state write during a gapfade test lands in tmp, not live."""
    from experiments.gapfade_midcap_paper import bil as bil_mod
    state_dir = tmp_path / "gapfade-state"
    state_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("GAPFADE_SLEEVE_BIL_STATE",
                       str(state_dir / "bil_sleeve_state.json"))
    monkeypatch.setenv("GAPFADE_MIDCAP_STATE_DIR", str(state_dir))
    before = _bil_state_stat()
    target = bil_mod.sleeve_state_path()
    assert not str(target).startswith(LIVE_DATA_ROOT), target
    assert bil_mod.write_sleeve_state(3) is True
    assert target.exists() and str(target).startswith(str(tmp_path))
    assert not os.path.exists(os.path.join(LIVE_DATA_ROOT, BIL_STATE_REL))
    assert _bil_state_stat() == before
