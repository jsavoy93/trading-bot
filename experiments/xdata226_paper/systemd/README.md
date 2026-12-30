# XDATA-226 paper runner — systemd templates (EXAMPLES ONLY)

These are **templates**, not installed units. Nothing here is enabled,
started, or reloaded by the repository or its tests. Copy them to
`/etc/systemd/system/` (or `~/.config/systemd/user/`) yourself, after
reviewing the paths, and only for a PAPER deployment.

| unit | when (America/New_York, weekdays) | runner subcommand |
|---|---|---|
| `xdata226-paper-after-close.timer` | 16:15 | `after-close` |
| `xdata226-paper-open-exits.timer`  | 09:30:15 | `open-exits` |
| `xdata226-paper-premarket-prep.timer`| 08:30:00 | `prep` |
| `xdata226-paper-open-entries.timer`| 09:31:00 | `open-entries` |

Requirements:

* systemd >= 242 (time-zone aware `OnCalendar=… America/New_York`).
* The checkout lives at `/root/strat-xdata226` (see `ExecStart=`).
* Paper credentials are provided by the environment
  (`APCA_API_KEY_ID` / `APCA_API_SECRET_KEY`), e.g. via an
  `EnvironmentFile=` pointing at a root-only file. Never commit keys.
* State and caches live under `/root/trading-data/xdata226-paper`
  (`--state-dir`), which must exist and be writable by the service user.

The runner is PAPER ONLY: it calls
`alpaca_client.check_paper_base_url()` before building a client and refuses
any base URL that is not `https://paper-api.alpaca.markets`.
