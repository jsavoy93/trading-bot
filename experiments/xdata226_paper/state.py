"""XDATA-226 JSON pair-state store (FROZEN SPEC item 7).

Storage layout: ONE JSON FILE PER PAIR under ``state_dir/pairs/<pair_id>.json``.
Each file holds a single JSON object (a pair record). There is no separate
index file: the directory listing is the index, so there is one source of
truth and nothing to drift out of sync. Loading lists ``*.json`` files in the
pairs directory and parses each one; a file that will not parse is
quarantined and skipped, and loading continues.

Writes are atomic: a temp file in the same directory followed by
``os.replace``. A corrupt JSON file is quarantined (renamed to
``<name>.corrupt-<timestamp>``) and the store keeps working; a bad state
file must never crash the paper runner.

No database of any kind is used here; JSON only. ``DEFAULT_STATE_DIR`` is a
constant path only - tests always pass ``tmp_path``.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Optional

DEFAULT_STATE_DIR = "/root/trading-data/xdata226-paper/"

PAIRS_SUBDIR = "pairs"
CORRUPT_MARKER = ".corrupt-"

STATUS_OPEN = "open"
STATUS_EXIT_MARKED = "exit_marked"
STATUS_CLOSED = "closed"
VALID_STATUSES = (STATUS_OPEN, STATUS_EXIT_MARKED, STATUS_CLOSED)

# Allowed status transitions: open -> exit_marked -> closed (a pair may also
# go straight open -> closed when an exit fills without a mark step).
ALLOWED_TRANSITIONS = {
    STATUS_OPEN: (STATUS_EXIT_MARKED, STATUS_CLOSED),
    STATUS_EXIT_MARKED: (STATUS_CLOSED,),
    STATUS_CLOSED: (),
}


@dataclass
class PairRecord:
    """One XDATA-226 pair. All prices/returns are floats; shares are ints."""

    pair_id: str
    long_symbol: str
    short_symbol: str
    long_shares: int
    short_shares: int
    entry_price_long: float
    entry_price_short: float
    entry_date: str = ""            # ISO date (YYYY-MM-DD)
    initial_gap_long: float = 0.0   # frozen entry gap (negative)
    spread_atr20: float = 0.0
    status: str = STATUS_OPEN
    exit_reason: Optional[str] = None
    exit_date: Optional[str] = None
    exit_price_long: Optional[float] = None
    exit_price_short: Optional[float] = None
    extra: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "PairRecord":
        if not isinstance(data, dict):
            raise ValueError("pair record must be a JSON object")
        known = {f.name for f in cls.__dataclass_fields__.values()}
        payload = {k: v for k, v in data.items() if k in known}
        for required in ("pair_id", "long_symbol", "short_symbol"):
            if not payload.get(required):
                raise ValueError("pair record missing %s" % required)
        # Coerce integer share counts (refuse non-numeric junk).
        for key in ("long_shares", "short_shares"):
            payload[key] = int(payload.get(key, 0) or 0)
        for key in ("entry_price_long", "entry_price_short",
                    "initial_gap_long", "spread_atr20"):
            if payload.get(key) is not None:
                payload[key] = float(payload[key])
        rec = cls(**payload)
        if rec.status not in VALID_STATUSES:
            raise ValueError("unknown pair status %r" % rec.status)
        return rec

    def transition(self, new_status: str, *, exit_reason: Optional[str] = None,
                   exit_date: Optional[str] = None) -> None:
        if new_status not in VALID_STATUSES:
            raise ValueError("unknown pair status %r" % new_status)
        allowed = ALLOWED_TRANSITIONS.get(self.status, ())
        if new_status not in allowed:
            raise ValueError("illegal transition %s -> %s" % (self.status, new_status))
        self.status = new_status
        if exit_reason is not None:
            self.exit_reason = exit_reason
        if exit_date is not None:
            self.exit_date = exit_date


class PairStore:
    """JSON pair-state store: one file per pair under ``state_dir/pairs``."""

    def __init__(self, state_dir: str | os.PathLike, *,
                 clock: Optional[Callable[[], float]] = None):
        self.state_dir = Path(state_dir)
        self.pairs_dir = self.state_dir / PAIRS_SUBDIR
        self._clock = clock or time.time
        # Never raise: state dirs can be missing/unwritable on a fresh host.
        try:
            self.pairs_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass

    # -- paths ---------------------------------------------------------
    def pair_path(self, pair_id: str) -> Path:
        safe = str(pair_id).replace("/", "_").replace("\\", "_")
        return self.pairs_dir / ("%s.json" % safe)

    # -- atomic write --------------------------------------------------
    def _atomic_write_json(self, path: Path, payload: dict) -> None:
        self.pairs_dir.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name("%s.tmp-%d" % (path.name, os.getpid()))
        data = json.dumps(payload, sort_keys=True, default=str)
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)

    # -- quarantine ----------------------------------------------------
    def quarantine_file(self, path: Path) -> Optional[Path]:
        """Rename a corrupt file to <name>.corrupt-<timestamp> and return it."""
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        target = path.with_name("%s%s%s" % (path.name, CORRUPT_MARKER, stamp))
        try:
            os.replace(path, target)
            return target
        except OSError:
            try:
                path.unlink()
            except OSError:
                pass
            return None

    # -- save / load ---------------------------------------------------
    def save(self, record: PairRecord) -> None:
        if record.status not in VALID_STATUSES:
            raise ValueError("unknown pair status %r" % record.status)
        self._atomic_write_json(self.pair_path(record.pair_id), record.to_dict())

    def load(self, pair_id: str) -> Optional[PairRecord]:
        path = self.pair_path(pair_id)
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return PairRecord.from_dict(data)
        except (ValueError, OSError, json.JSONDecodeError):
            self.quarantine_file(path)
            return None

    def delete(self, pair_id: str) -> None:
        path = self.pair_path(pair_id)
        try:
            path.unlink()
        except OSError:
            pass

    def list_ids(self) -> list[str]:
        try:
            names = sorted(os.listdir(self.pairs_dir))
        except OSError:
            return []
        ids = []
        for name in names:
            if not name.endswith(".json"):
                continue
            pid = name[:-len(".json")]
            ids.append(pid)
        return ids

    def load_all(self) -> dict[str, PairRecord]:
        """Load every valid pair; corrupt files are quarantined, never fatal."""
        out: dict[str, PairRecord] = {}
        for pid in self.list_ids():
            rec = self.load(pid)
            if rec is not None:
                out[rec.pair_id] = rec
        return out

    def open_pairs(self) -> dict[str, PairRecord]:
        return {pid: r for pid, r in self.load_all().items() if r.status != STATUS_CLOSED}

    def open_pair_count(self) -> int:
        return len(self.open_pairs())


def new_pair_record(*, pair_id: str, long_symbol: str, short_symbol: str,
                    long_shares: int, short_shares: int,
                    entry_price_long: float, entry_price_short: float,
                    entry_date: str, initial_gap_long: float,
                    spread_atr20: float) -> PairRecord:
    """Build a fresh open pair record (validated)."""
    if int(long_shares) <= 0 or int(short_shares) <= 0:
        raise ValueError("both legs need positive whole-share counts")
    return PairRecord(
        pair_id=pair_id,
        long_symbol=long_symbol,
        short_symbol=short_symbol,
        long_shares=int(long_shares),
        short_shares=int(short_shares),
        entry_price_long=float(entry_price_long),
        entry_price_short=float(entry_price_short),
        entry_date=str(entry_date),
        initial_gap_long=float(initial_gap_long),
        spread_atr20=float(spread_atr20),
        status=STATUS_OPEN,
    )
