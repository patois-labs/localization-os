"""Per-run switches a project automation sets around a connector run.

Two things the shared flow engine (flow.py) needs to know that are not part of a connector's
own configuration:

* FULL PULL: ignore the stored content hashes for this run, so every (record, locale) pair is
  translated (a 100% TM hit is free) and written again. A scheduled or manual "full" run of a
  project automation sets it. The review gate, the draft/live posture, parking of hand-edited
  copies and the write ceiling are NOT touched: a full pull only changes which pairs are
  considered "unchanged".
* CLAIM: when one connection feeds several projects, the run asks a claim object whether it
  may take an item (`claim.take(item_id)`); an item another project already owns is skipped and
  reported, never written over. The object is supplied by app/services/project_automation.py.

Both live in ContextVars so a run that sets nothing behaves byte-identically to before: the
defaults are "delta" and "no claim".

Documented in: docs/architecture/project-automation.md
"""

from __future__ import annotations

import contextlib
import contextvars

_FULL: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "loc_connector_full_pull", default=False
)
_CLAIM: contextvars.ContextVar = contextvars.ContextVar("loc_connector_claim", default=None)


def full_pull() -> bool:
    """True while a full-pull run is active (stored content hashes do not suppress a pair)."""
    return bool(_FULL.get())


def claim():
    """The active claim object (has `take(item_id, locale) -> bool`), or None."""
    return _CLAIM.get()


_DONE: contextvars.ContextVar = contextvars.ContextVar("loc_connector_full_done", default=None)


def full_done_has(item_id) -> bool:
    """True when this FULL run already finished `item_id` earlier in the same full cycle (the
    cursor that lets a scope larger than the write ceiling be walked over several runs)."""
    done = _DONE.get()
    return done is not None and str(item_id) in done


def mark_done(item_id) -> None:
    """Record that every pair of `item_id` was written in this full run."""
    done = _DONE.get()
    if done is not None:
        done.add(str(item_id))


_PIN: contextvars.ContextVar = contextvars.ContextVar("loc_connector_pin", default=None)


def _identity(row) -> tuple:
    return (getattr(row, "org_id", None), getattr(row, "created_at", None), row.kind)


@contextlib.contextmanager
def pinned(conn):
    """Pin one connector run to the Connection row it started with (id plus org, creation
    time and kind). SQLite hands a deleted connection's id to the next one created (another
    org's too), so a run that outlives its connection must never read or write the row that
    reuses the id (security, #1216, #1275). Inside the pin,
    store.get(cid) reads such a row as missing and the status, history and config writers
    leave it alone. A pin already set for the same id (a nested run) is kept."""
    cur = _PIN.get()
    if conn is None or getattr(conn, "id", None) is None or (cur and cur[0] == conn.id):
        yield
        return
    token = _PIN.set((conn.id, _identity(conn)))
    try:
        yield
    finally:
        _PIN.reset(token)


def pin_active(cid) -> bool:
    """True while the current run is pinned to connection `cid`."""
    cur = _PIN.get()
    return cur is not None and cur[0] == cid


def pin_refuses(cid, row) -> bool:
    """True when the current run is pinned to `cid` and `row` (the Connection now holding that
    id, or None) is not the row the run started with."""
    cur = _PIN.get()
    if cur is None or cur[0] != cid:
        return False
    return row is None or _identity(row) != cur[1]


@contextlib.contextmanager
def scope(*, full: bool = False, claim_obj=None, full_done=None):
    """Set the per-run switches for the duration of one connector run. `full_done` is a mutable
    set of item ids finished in the current full cycle (read to skip them, added to as items
    complete)."""
    t_full = _FULL.set(bool(full))
    t_claim = _CLAIM.set(claim_obj)
    t_done = _DONE.set(full_done if full else None)
    try:
        yield
    finally:
        _DONE.reset(t_done)
        _CLAIM.reset(t_claim)
        _FULL.reset(t_full)
