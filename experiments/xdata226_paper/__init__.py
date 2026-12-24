"""XDATA-226 (tight_decay) paper-trading strategy package.

PAPER ONLY: this package never talks to a live brokerage account. Pure
decision logic lives in :mod:`strategy`, whole-share sizing in :mod:`sizing`
and JSON pair state in :mod:`state`; network clients arrive in part 2.
"""
