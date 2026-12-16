"""Per-PROJECT monthly spend budgets in MONEY (requirement CV-2).

The sibling of app.services.budgets (per-DEPARTMENT monthly TOKEN caps). Where the
department cap counts translate_document tokens, this caps a single project's USD
SPEND per calendar month — the money picture the token cap cannot see, and the first
budget that counts BOTH AI model spend AND vendor human spend.

SPEND MODEL (what counts toward a project's monthly figure) — attributed by
document -> project, in the current calendar month, honouring the reports.py cost
seams VERBATIM (never fake $0 for untracked spend):

  ENFORCED (gated at 100%):
    * AI model spend
        - translate_document / connector_translate / backfill_embeddings Jobs ->
          reports._job_cost
          (created this month, whose _job_project_id resolves to this project);
        - workflow StepRun.cost_usd (runs of this project's documents whose run-date
          — finished_at else started_at — falls in the month). A StepRun with a NULL
          cost is UNTRACKED (legacy / pending), contributing nothing (never a fake $0).
    * SETTLED vendor human spend — the vendor_spend 'actual' grade (actual_cost_usd
      reconciled on a delivered/returned leg with no outstanding tranches), attributed
      to the project and dated in the month by returned_at (else dispatched_at).

  COMMITTED (DISPLAYED as a second meter marker, NOT enforced — an overridable
  Maintainer-default: a commitment is not yet a bill):
    * the vendor_spend 'estimate' / 'quote' grade on still-OPEN legs (DISPATCHED /
      RETRY_WAIT / QUOTED / ESCALATED), dated by dispatched_at in the month. A
      'declined' quote prices $0 (the operator refused the price) and never shows.

ENFORCEMENT: project_check() gates a NEW submission BEFORE it enqueues at the same
three MT seams the department cap uses (web api / web documents / CLI doc translate)
plus the vendor-dispatch creation seam; at 100% of monthly_usd_limit it refuses with
the same clean-error posture (a 429 / CliError / policy refusal). Human review and
editing are NEVER blocked.

THRESHOLD ALERTS (maintainer-default bands 80% + 100%): evaluate_thresholds() fires a
budget.threshold audit row + an admin email ONCE per crossing per month, guarded by
the ProjectBudget row's persisted (notified_period, notified_pct) so a burst of
submissions cannot re-send. It is called at the spend-affecting chokepoints (each MT
submission seam, the vendor-dispatch seam, and the job-finished worker hook); being
idempotent against the persisted state, calling it "too often" is harmless — it only
ever fires on a genuinely new crossing.

Scale caveat (same posture as budgets.py): the AI-job leg loads this month's
translate/connector Jobs and prices them in Python — a bounded O(jobs-this-month)
scan, fine at pilot scale. The workflow + vendor legs are project-scoped selects.

Documented in: docs/architecture/cost-and-budgets.md
"""

import contextlib
import logging
import threading
import time
from collections import OrderedDict
from datetime import datetime

from sqlmodel import Session, select

from app.db import engine
from app.models import (
    Connection,
    Document,
    Job,
    JobStatus,
    ProjectBudget,
    RunStatus,
    StepRun,
    VendorDispatch,
    VendorDispatchStatus,
    WorkflowRun,
)
from app.services import audit, ids
from app.services.providers_common import DeadEngineError

log = logging.getLogger("loc_tms.project_budgets")

# The Job kinds that write a priced Job row (workflow runs write StepRun rows, never
# Jobs; see reports._workflow_run_buckets). Matches the reports cost attribution so a
# project's AI-job spend reconciles with its cost report. backfill_embeddings (#364 gate):
# its stored Job.cost_usd is the embedder's real booked spend, which the cost report
# counts for a project-scoped backfill, so the meter counts it too (data_export books $0).
_COST_JOB_KINDS = ("translate_document", "connector_translate", "backfill_embeddings")

# The open (in-flight) leg statuses whose estimate/quote is a COMMITTED-but-unpaid
# marker on the meter. RETURNED/REJECTED are terminal (their settled actual, if any,
# is already ENFORCED via the 'actual' grade); CANCELLED/DEAD_LETTER were never billed.
_OPEN_LEG_STATUSES = frozenset(
    {
        VendorDispatchStatus.DISPATCHED,
        VendorDispatchStatus.RETRY_WAIT,
        VendorDispatchStatus.QUOTED,
        VendorDispatchStatus.ESCALATED,
    }
)

# Threshold bands (maintainer-default) — crossing either alerts once per month.
THRESHOLD_BANDS = (80, 100)

# The message a caller shows when a project's monthly spend budget is used up.
EXHAUSTED_MESSAGE = "This project's spend budget for this month is used up."

# A generous sane ceiling on a USD limit (mirrors budgets.MAX_BUDGET_LIMIT's intent:
# reject a fat-fingered/hostile magnitude before it reaches the DB). $1 trillion/month
# is far beyond any real project and safely finite (also rejects NaN/inf).
MAX_USD_LIMIT = 1_000_000_000_000.0


def _month_start(now: datetime | None = None) -> datetime:
    now = now or datetime.utcnow()
    return datetime(now.year, now.month, 1)


def _next_month_start(now: datetime | None = None) -> datetime:
    now = now or datetime.utcnow()
    return datetime(now.year + 1, 1, 1) if now.month == 12 else datetime(now.year, now.month + 1, 1)


def _period_key(now: datetime | None = None) -> str:
    now = now or datetime.utcnow()
    return f"{now.year:04d}-{now.month:02d}"


def _in_month(ts, lo: datetime, hi: datetime) -> bool:
    """True when a naive-UTC datetime falls in [lo, hi) (the calendar month). A None
    or non-datetime value fails closed (excluded)."""
    return isinstance(ts, datetime) and lo <= ts < hi


class BudgetLimitError(ValueError):
    """A monthly_usd_limit outside the sane bound (or NaN/inf). Callers catch this and
    surface their own clean error (redirect banner / CliError / 400) rather than a 500."""


def validate_usd_limit(monthly_usd_limit: float) -> float:
    """The one shared bound check for every seam that accepts a USD cap. Returns the
    value unchanged when finite and within [-MAX_USD_LIMIT, MAX_USD_LIMIT]; raises
    BudgetLimitError otherwise. Negative is already meaningless (<= 0 = unlimited) but
    bounded too. NaN/inf are rejected (they would poison every comparison)."""
    try:
        v = float(monthly_usd_limit)
    except (TypeError, ValueError) as e:
        raise BudgetLimitError("Monthly USD limit must be a number.") from e
    if v != v or v in (float("inf"), float("-inf")):
        raise BudgetLimitError("Monthly USD limit must be a finite number.")
    if abs(v) > MAX_USD_LIMIT:
        raise BudgetLimitError(
            f"Monthly USD limit is too large (must be between "
            f"-{MAX_USD_LIMIT:,.0f} and {MAX_USD_LIMIT:,.0f})."
        )
    return v


# --- CRUD --------------------------------------------------------------------
def _project_org_id(session: Session, project_id) -> int | None:
    """The org a project belongs to (the tenant anchor for its budget). None when the
    project is missing or org-less (single-tenant)."""
    from app.models import Project

    proj = session.get(Project, project_id)
    return getattr(proj, "org_id", None) if proj is not None else None


def get_project_budget(session: Session, project_id) -> ProjectBudget | None:
    """The ProjectBudget row for a project, or None. Keyed on the UNIQUE project_id
    ALONE — the ORG is a property of the project, never of the caller (H2 fix). One
    project has exactly one budget row, so enforcement gives the SAME answer at every
    seam regardless of who asks or what org they carry; a caller can never disable a
    cap by presenting a mismatched org. Admin LIST surfaces still org-filter the roster
    (via access.org_filter on the ProjectBudget query) for visibility — that is a
    separate concern from enforcement, and coherent now that row.org_id == project.org_id."""
    try:
        pid = int(project_id)
    except (TypeError, ValueError):
        return None
    return session.exec(select(ProjectBudget).where(ProjectBudget.project_id == pid)).first()


def upsert_project_budget(
    session: Session, project_id, monthly_usd_limit: float, actor="system", ip: str = ""
) -> tuple[ProjectBudget, bool]:
    """Create-or-update one project's monthly USD cap. Returns (row, created). Audits
    budget.create / budget.update. Raises BudgetLimitError (never a raw 500) on a bad
    limit — validated HERE so every seam is protected even if it forgot to pre-check.

    The row's org is stamped from the PROJECT (project.org_id), never the caller (H2),
    so the row's tenant always matches its project. A limit <= 0 keeps the row but means
    UNLIMITED (mirrors DepartmentBudget). When the limit CHANGES, the threshold-alert
    state is RESET (M4) so raising the cap re-arms the 80/100 alerts for a re-crossing
    (a stale notified_pct=100 would otherwise latch alerts off for the month)."""
    monthly_usd_limit = validate_usd_limit(monthly_usd_limit)
    pid = int(project_id)
    org_id = _project_org_id(session, pid)
    existing = get_project_budget(session, pid)
    now = datetime.utcnow()
    if existing:
        if existing.monthly_usd_limit != monthly_usd_limit:
            # M4: a changed cap re-arms alerts (the usage percentage just moved).
            existing.notified_period = None
            existing.notified_pct = 0
        existing.monthly_usd_limit = monthly_usd_limit
        existing.org_id = org_id  # keep the row's org synced to its project
        existing.updated_at = now
        session.add(existing)
        session.commit()
        session.refresh(existing)
        row, created, action = existing, False, "budget.update"
    else:
        row = ProjectBudget(
            project_id=pid,
            monthly_usd_limit=monthly_usd_limit,
            created_by=actor,
            org_id=org_id,
            created_at=now,
            updated_at=now,
        )
        session.add(row)
        session.commit()
        session.refresh(row)
        created, action = True, "budget.create"
    audit.log(
        actor=actor,
        action=action,
        target=f"project-budget {row.id}",
        detail=f"project={pid} usd_limit={monthly_usd_limit}",
        ip=ip,
    )
    forget_budget_state(pid)  # S1: the cached meter shows the new cap at once
    return row, created


def delete_project_budget(session: Session, budget_id, actor="system", ip: str = "") -> bool:
    """Delete a project budget by id and audit it. Returns True if a row was removed,
    False when the id did not exist (a harmless no-op)."""
    row = session.get(ProjectBudget, budget_id)
    if row is None:
        return False
    pid = row.project_id
    session.delete(row)
    session.commit()
    forget_budget_state(pid)  # S1: the cached meter drops the deleted cap at once
    audit.log(
        actor=actor,
        action="budget.delete",
        target=f"project-budget {budget_id}",
        detail=f"project={pid}",
        ip=ip,
    )
    return True


# --- spend accounting --------------------------------------------------------
def _project_document_ids(session: Session, project_id: int) -> list[int]:
    return list(session.exec(select(Document.id).where(Document.project_id == project_id)).all())


def _ai_job_spend(
    session: Session, project_id: int, doc_ids: list[int], lo: datetime, hi: datetime
) -> float:
    """USD of this project's cost-bearing Jobs dated in the month, priced by
    reports._job_cost (the SAME pricing the cost report uses, so the figure reconciles).

    L1: a job is DATED by reports._job_date (finished_at else created_at) — the exact
    convention the cost report buckets on. The SQL prefilter widens to (finished_at >= lo)
    OR (created_at >= lo) and the precise bound is the Python _job_date check.

    ATTRIBUTION IS BOUND-SAFE (gate finding): a job attributes to this project when its
    payload/result names one of THIS project's document ids, this project's connection
    ids, or this project_id directly. We test MEMBERSHIP in precomputed id SETS via
    ids.coerce_id (which returns None for an out-of-range value SQLite would overflow on)
    rather than reports._job_project_id, whose session.get(Document, doc_id) raises
    OverflowError on a job carrying a huge/hostile document_id (e.g. a refusal-probe job)
    — a query that runs on EVERY project-page load, so one such job anywhere would 422 the
    page. Membership-by-set never binds a foreign id to the DB, so it cannot overflow."""
    from app.services import reports

    doc_set = set(doc_ids)
    conn_ids = set(
        session.exec(select(Connection.id).where(Connection.project_id == project_id)).all()
    )
    jobs = session.exec(
        select(Job).where(
            Job.kind.in_(_COST_JOB_KINDS), (Job.finished_at >= lo) | (Job.created_at >= lo)
        )
    ).all()
    total = 0.0
    for j in jobs:
        ts = j.finished_at or j.created_at
        if not _in_month(ts, lo, hi):
            continue
        if _job_attributes_to(j, project_id, doc_set, conn_ids):
            total += reports._job_cost(j)
    return total


# S1 (gate G5): ONE scan of the month's cost-bearing jobs serves every project's read meter.
# Each job is reduced to its FIRST-HIT attribution key (the same precedence as
# _job_attributes_to: payload project_id, payload document_id, payload connection_id,
# result document_id) and priced once; the per-kind sums make one project's figure a few
# dict lookups instead of a re-scan. Cached _STATE_TTL_S per month; gates never read it.
#
# S9 (WP-METER): the build is SINGLE-FLIGHT per process and reads only the columns the pricing
# and attribution read. Before, every caller that found the entry expired rebuilt it at once
# (each holding a pool connection for a scan of every cost-bearing job of the month), which
# drained the pool at 25 readers on a 20,000-job install. Now one caller builds; the others
# get the PREVIOUS index at once (stale-while-revalidate) or, when there is none yet or the
# caller is a background refresh, wait for the builder. A failed build raises to its own
# caller only (waiters re-check and one of them builds), never stores anything, and a build
# running longer than _BUILD_MAX_S is treated as abandoned (a late result from it never
# replaces the newer index). An index served to a caller was built under _STATE_TTL_S ago,
# or, only while a build is in flight, under 2 x _STATE_TTL_S + that build's elapsed time ago.
_index_lock = threading.Lock()
_index: dict = {}  # month start -> (built monotonic, {"p": {}, "d": {}, "c": {}}, started)
_index_building: dict = {}  # month start -> (done Event, started monotonic)
_BUILD_MAX_S = 120.0
_refresh_ctx = threading.local()  # .wait=True on a background meter refresh thread


class _IndexJob:
    """The five Job columns reports._job_cost / _job_attribution_key read, and nothing else
    (a full Job row drags payload, result, message, error... through the ORM)."""

    __slots__ = ("cost_usd", "created_at", "finished_at", "payload", "result")

    def __init__(self, created_at, finished_at, payload, result, cost_usd):
        self.created_at = created_at
        self.finished_at = finished_at
        self.payload = payload
        self.result = result
        self.cost_usd = cost_usd


def _job_attribution_key(job: Job):
    payload, result = (job.payload or {}), (job.result or {})
    for kind, value in (
        ("p", payload.get("project_id")),
        ("d", payload.get("document_id")),
        ("c", payload.get("connection_id")),
        ("d", result.get("document_id")),
    ):
        v = ids.coerce_id(value)
        if v is not None:
            return kind, v
    return None


def _build_month_index(session: Session, lo: datetime, hi: datetime) -> dict:
    from app.services import reports

    sums: dict = {"p": {}, "d": {}, "c": {}}
    rows = session.exec(
        select(Job.created_at, Job.finished_at, Job.payload, Job.result, Job.cost_usd).where(
            Job.kind.in_(_COST_JOB_KINDS), (Job.finished_at >= lo) | (Job.created_at >= lo)
        )
    ).all()
    for row in rows:
        j = _IndexJob(*row)
        if not _in_month(j.finished_at or j.created_at, lo, hi):
            continue
        key = _job_attribution_key(j)
        if key is None:
            continue
        bucket = sums[key[0]]
        bucket[key[1]] = bucket.get(key[1], 0.0) + reports._job_cost(j)
    return sums


def _month_job_index(session: Session, lo: datetime, hi: datetime) -> dict:
    wait = bool(getattr(_refresh_ctx, "wait", False))
    while True:
        with _index_lock:
            now = time.monotonic()
            ent = _index.get(lo)
            if ent is not None and now - ent[0] < _STATE_TTL_S:
                return ent[1]
            flight = _index_building.get(lo)
            if flight is not None and now - flight[1] > _BUILD_MAX_S:
                flight = None  # the builder is presumed dead: take over
            if flight is None:
                done = threading.Event()
                _index_building[lo] = (done, now)
                break  # this caller builds
            if ent is not None and not wait and flight[1] - ent[0] < 2 * _STATE_TTL_S:
                # A build is in flight and it started within one TTL of this index expiring:
                # serve the previous index (under 2 x TTL + the build's elapsed time old). An
                # older index (no reads for a while) is never served: wait for the build.
                return ent[1]
            done = flight[0]
        done.wait(_BUILD_MAX_S)  # no usable index (or a refresh thread): wait, then re-check
    started = now
    try:
        sums = _build_month_index(session, lo, hi)
        with _index_lock:
            cur = _index.get(lo)
            # Never store over a NEWER build (an abandoned-but-alive builder finishing after
            # the build that took over), nor over a later month's index.
            if (cur is None or cur[2] <= started) and not any(k > lo for k in _index):
                _index.clear()  # only the current month is ever asked for
                _index[lo] = (time.monotonic(), sums, started)
        return sums
    finally:
        with _index_lock:
            cur = _index_building.get(lo)
            if cur is not None and cur[0] is done:
                del _index_building[lo]
        done.set()


def _indexed_job_spend(
    session: Session, project_id: int, doc_ids: list[int], lo: datetime, hi: datetime
) -> float:
    """`_ai_job_spend` from the shared month index (display only, at most _STATE_TTL_S old)."""
    sums = _month_job_index(session, lo, hi)
    total = sums["p"].get(project_id, 0.0)
    by_doc = sums["d"]
    if by_doc:
        total += sum(by_doc.get(d, 0.0) for d in doc_ids)
    by_conn = sums["c"]
    if by_conn:
        conn_ids = session.exec(select(Connection.id).where(Connection.project_id == project_id))
        total += sum(by_conn.get(c, 0.0) for c in conn_ids.all())
    return total


def _job_attributes_to(job: Job, project_id: int, doc_set: set, conn_ids: set) -> bool:
    """FIRST-HIT attribution (N4): does this job attribute to `project_id`? The keys are
    tried in the SAME precedence order as reports._job_project_id — payload.project_id,
    then payload.document_id, then payload.connection_id, then result.document_id — and
    the FIRST present key decides (a later key never overrides it). So a job carrying two
    conflicting keys is attributed exactly ONCE, never double-counted, and the
    reconciliation-with-reports claim holds unconditionally. Membership is tested against
    precomputed id SETS via ids.coerce_id (None for an out-of-range value), so a hostile
    id never reaches a session.get / DB bind (the OverflowError-that-422s-the-page bug)."""
    payload, result = (job.payload or {}), (job.result or {})
    pid = ids.coerce_id(payload.get("project_id"))
    if pid is not None:
        return pid == project_id
    did = ids.coerce_id(payload.get("document_id"))
    if did is not None:
        return did in doc_set
    cid = ids.coerce_id(payload.get("connection_id"))
    if cid is not None:
        return cid in conn_ids
    rdid = ids.coerce_id(result.get("document_id"))
    if rdid is not None:
        return rdid in doc_set
    return False


def job_project_id_safe(session: Session, job: Job) -> int | None:
    """The project a single job attributes to, resolved BOUND-SAFELY (N5) — the same
    precedence chain as reports._job_project_id, but every id is passed through
    ids.coerce_id FIRST so an out-of-range value becomes None and NO session.get ever
    binds a too-large id (reports._job_project_id OverflowErrors on such a job, which
    silently killed the job-finish threshold hook on hostile ids). Used by the async
    job-finish chokepoint, which has one job in hand and no precomputed id sets."""
    if job is None:
        return None
    payload, result = (job.payload or {}), (job.result or {})
    pid = ids.coerce_id(payload.get("project_id"))
    if pid is not None:
        return pid
    did = ids.coerce_id(payload.get("document_id"))
    if did is not None:
        doc = session.get(Document, did)
        if doc is not None:
            return doc.project_id
    cid = ids.coerce_id(payload.get("connection_id"))
    if cid is not None:
        conn = session.get(Connection, cid)
        if conn is not None and conn.project_id is not None:
            return conn.project_id
    rdid = ids.coerce_id(result.get("document_id"))
    if rdid is not None:
        doc = session.get(Document, rdid)
        if doc is not None:
            return doc.project_id
    return None


def _ai_workflow_spend(session: Session, doc_ids: list[int], lo: datetime, hi: datetime) -> float:
    """USD of workflow StepRun.cost_usd for runs of this project's documents whose
    run-date (finished_at else started_at) is in the month. NULL costs are UNTRACKED
    and contribute nothing (never a fake $0)."""
    if not doc_ids:
        return 0.0
    runs = session.exec(
        select(WorkflowRun.id, WorkflowRun.finished_at, WorkflowRun.started_at).where(
            WorkflowRun.document_id.in_(doc_ids)
        )
    ).all()
    run_ids = [r.id for r in runs if _in_month(r.finished_at or r.started_at, lo, hi)]
    if not run_ids:
        return 0.0
    total = 0.0
    for _rid, cost in session.exec(
        select(StepRun.workflow_run_id, StepRun.cost_usd).where(
            StepRun.workflow_run_id.in_(run_ids)
        )
    ).all():
        if cost is not None:
            total += float(cost)
    return total


def _advanced_run_spend(session: Session, project_id: int, lo: datetime, hi: datetime) -> float:
    """USD of Advanced Workflows run spend (AdvancedRun.spent_usd) for this project, dated by
    the run's finished_at else started_at -- the same convention as a workflow run (#357).

    Advanced runs write NEITHER Job nor StepRun rows (their spend lives only on the
    AdvancedRun row and the install-wide LLM ledger), so this leg cannot double count the two
    above. Attributed by the run's own project_id (stamped from the mission at launch), never by
    a document, so another project's runs never leak in. An in-flight run counts its live
    spent_usd, exactly as a still-running workflow's StepRun costs do."""
    from app.models import AdvancedRun

    total = 0.0
    for spent, finished_at, started_at in session.exec(
        select(AdvancedRun.spent_usd, AdvancedRun.finished_at, AdvancedRun.started_at).where(
            AdvancedRun.project_id == project_id
        )
    ).all():
        if spent and _in_month(finished_at or started_at, lo, hi):
            total += float(spent)
    return total


def _project_legs(
    session: Session, project_id: int, doc_ids: list[int], run_ids: list[int]
) -> list[VendorDispatch]:
    """Every vendor dispatch leg attributable to this project — by workflow run (the
    reliable run->document->project path) OR directly by the leg's own document_id —
    de-duplicated by leg id."""
    legs: dict[int, VendorDispatch] = {}
    if run_ids:
        for leg in session.exec(
            select(VendorDispatch).where(VendorDispatch.workflow_run_id.in_(run_ids))
        ).all():
            legs[leg.id] = leg
    if doc_ids:
        for leg in session.exec(
            select(VendorDispatch).where(VendorDispatch.document_id.in_(doc_ids))
        ).all():
            legs[leg.id] = leg
    return list(legs.values())


def project_spend_this_month(
    session: Session, project_id, now: datetime | None = None, *, display: bool = False
) -> dict:
    """The money breakdown for one project's current calendar month. Returns:
        {ai_usd, human_settled_usd, enforced_usd, committed_usd, total_display_usd}
    where enforced_usd = ai_usd + human_settled_usd (what project_check gates on) and
    total_display_usd = enforced_usd + committed_usd (the meter's outer figure).

    `display=True` (the cached read meter only, never a gate) prices the AI jobs from the
    shared month index (`_month_job_index`), at most _STATE_TTL_S old."""
    try:
        pid = int(project_id)
    except (TypeError, ValueError):
        return {
            "ai_usd": 0.0,
            "human_settled_usd": 0.0,
            "enforced_usd": 0.0,
            "committed_usd": 0.0,
            "total_display_usd": 0.0,
        }
    from app.services import vendor_spend

    lo, hi = _month_start(now), _next_month_start(now)
    doc_ids = _project_document_ids(session, pid)

    job_usd = (
        _indexed_job_spend(session, pid, doc_ids, lo, hi)
        if display
        else _ai_job_spend(session, pid, doc_ids, lo, hi)
    )
    ai_usd = (
        job_usd
        + _ai_workflow_spend(session, doc_ids, lo, hi)
        + _advanced_run_spend(session, pid, lo, hi)
    )

    # All runs of the project's documents (for leg attribution — not month-limited
    # here; each leg is month-filtered by its OWN date below).
    all_run_ids = (
        list(session.exec(select(WorkflowRun.id).where(WorkflowRun.document_id.in_(doc_ids))).all())
        if doc_ids
        else []
    )
    human_settled = 0.0
    committed = 0.0
    for leg in _project_legs(session, pid, doc_ids, all_run_ids):
        cost, grade = vendor_spend.leg_human_cost(leg)
        if grade == "actual":
            # Settled bill — dated by when it settled (returned_at), else dispatch.
            when = getattr(leg, "returned_at", None) or getattr(leg, "dispatched_at", None)
            if _in_month(when, lo, hi):
                human_settled += cost
        elif grade in ("estimate", "quote") and (leg.status or "") in _OPEN_LEG_STATUSES:
            # Committed-but-unpaid — dated by dispatch, DISPLAY only (not enforced).
            if _in_month(getattr(leg, "dispatched_at", None), lo, hi):
                committed += cost
        # 'declined' -> $0, ignored.

    ai_usd = round(ai_usd, 6)
    human_settled = round(human_settled, 6)
    committed = round(committed, 6)
    enforced = round(ai_usd + human_settled, 6)
    return {
        "ai_usd": ai_usd,
        "human_settled_usd": human_settled,
        "enforced_usd": enforced,
        "committed_usd": committed,
        "total_display_usd": round(enforced + committed, 6),
    }


# --- in-flight work (#891) ----------------------------
def _estimate_usd(
    session: Session,
    project,
    locale: str,
    est_in: int,
    provider: str | None = None,
    est_out: int | None = None,
) -> float:
    """USD for `est_in` source tokens with the pre-flight output estimate (the live stream's
    convention, jobs._live_estimate), priced on `provider` when the work names its engine
    (a caller- or rule-stamped job provider, a workflow step's provider: #1064, #1136), else
    on the engine this project resolves for `locale`. `est_out` replaces the output estimate
    when the stamp carries its own (#1229: est_in then includes per-segment prompt overhead,
    which is not translated)."""
    from app.services import jobs as _jobs
    from app.services import reports, spend
    from app.services.providers import est_output_tokens

    if est_in <= 0 or project is None:
        return 0.0
    provider = (str(provider or "").strip().lower()) or _jobs._live_provider(
        session, project, locale
    )
    out = est_output_tokens(int(est_in)) if est_out is None else max(0, int(est_out))
    usage = {"input_tokens": int(est_in), "output_tokens": out}
    try:
        return float(
            spend.cost_for_ref(provider, reports._model_for_provider(provider), usage) or 0.0
        )
    except Exception:
        log.warning("project budget: could not price in-flight work", exc_info=True)
        return 0.0


# Step types that call an engine (an LLM agent, an LQA judge); the others never spend.
_PAID_STEP_TYPES = ("llm_agent", "lqa")


def _run_source_tokens(session: Session, run) -> int:
    """Source tokens (chars / 4) one pass of `run` sends: its document's segments for the run's
    locale, else (members queued before that locale's segments exist, #1047) one copy of the
    document's source units."""
    from app.models import Segment

    rows = session.exec(
        select(Segment.target_locale, Segment.order_index, Segment.source_text).where(
            Segment.document_id == run.document_id
        )
    ).all()
    loc = run.target_locale or ""
    chars = sum(len(t or "") for tl, _o, t in rows if (tl or "") == loc)
    if not chars:
        seen: dict = {}
        for _tl, o, t in rows:
            seen.setdefault(o, len(t or ""))
        chars = sum(seen.values())
    return chars // 4


def _open_run_usd(session: Session, project, run) -> float:
    """#1136: an open workflow run's cost still to come: one pass of its source tokens for each
    paid step it has NOT booked a cost on yet, priced on that step's own provider. A run whose
    first step stamped a cost (0.0 included) keeps counting its remaining paid steps; the cost
    a visited step booked is already in the enforced spend."""
    from app.models import WorkflowStep

    est_in = _run_source_tokens(session, run)
    if est_in <= 0:
        return 0.0
    booked_steps = set(
        session.exec(
            select(StepRun.step_id).where(
                StepRun.workflow_run_id == run.id, StepRun.cost_usd.is_not(None)
            )
        ).all()
    )
    steps = session.exec(
        select(WorkflowStep.id, WorkflowStep.step_type, WorkflowStep.provider).where(
            WorkflowStep.workflow_id == run.workflow_id
        )
    ).all()
    paid = [(sid, prov) for sid, st, prov in steps if (st or "llm_agent") in _PAID_STEP_TYPES]
    if not paid:
        # No step rows to read (a legacy or step-less run): one pass, until any cost books.
        if booked_steps:
            return 0.0
        return _estimate_usd(session, project, run.target_locale or "", est_in)
    total = 0.0
    for sid, prov in paid:
        if sid in booked_steps:
            continue
        total += _estimate_usd(session, project, run.target_locale or "", est_in, prov)
    return total


def _inflight_usd(session: Session, project_id: int, doc_ids: list[int]) -> float:
    """An ESTIMATE of cost-bearing work this project has QUEUED or RUNNING that has not booked
    a cost yet, so a burst of submissions cannot all pass project_check before the first one
    books its spend (#891, the department cap's #503 fix for the project budget).

      * a QUEUED/RUNNING cost job with no stored cost and no result tokens -> its stamped
        payload est_tokens, priced on the job's stamped provider (#1064) else the project's
        engine for the job's locale (a job that already carries a cost or a provisional result
        is counted by _ai_job_spend; a running connector run books its cost so far, #1135);
      * a non-terminal workflow run -> its paid steps not yet visited (#1136).
    Only the gate reads this; the meter shows booked spend."""
    from app.models import Project

    project = session.get(Project, project_id)
    if project is None:
        return 0.0
    doc_set = set(doc_ids)
    conn_ids = set(
        session.exec(select(Connection.id).where(Connection.project_id == project_id)).all()
    )
    total = 0.0
    for j in session.exec(
        select(Job).where(
            Job.kind.in_(_COST_JOB_KINDS),
            Job.status.in_([JobStatus.QUEUED, JobStatus.RUNNING]),
        )
    ).all():
        if j.cost_usd is not None or not _job_attributes_to(j, project_id, doc_set, conn_ids):
            continue
        res = j.result or {}
        if any(res.get(k) for k in ("tokens_in", "tokens_out", "chars")):
            continue
        payload = j.payload or {}
        try:
            est = int(payload.get("est_tokens") or 0)
        except (TypeError, ValueError):
            est = 0
        # #1229: a translate stamp carries its output half; est_tokens is input + output.
        try:
            est_out = payload.get("est_out_tokens")
            est_out = None if est_out is None else max(0, min(int(est_out), est))
        except (TypeError, ValueError):
            est_out = None
        total += _estimate_usd(
            session,
            project,
            str(payload.get("locale") or ""),
            est - (est_out or 0),
            str(payload.get("provider") or "") or None,
            est_out,
        )
    if doc_ids:
        open_runs = session.exec(
            select(WorkflowRun).where(
                WorkflowRun.document_id.in_(doc_ids),
                # #1299: a run PAUSED at human review still has its post-review paid steps to
                # come (resume is never re-gated), so it stays in flight.
                WorkflowRun.status.in_(
                    [RunStatus.PENDING, RunStatus.QUEUED, RunStatus.RUNNING, RunStatus.PAUSED]
                ),
            )
        ).all()
        for run in open_runs:
            total += _open_run_usd(session, project, run)
    return round(total, 6)


# --- connector runs (#1135) --------------------------------------------------
class ConnectorBudgetStop(DeadEngineError):
    """A connector run stops before its next record because the project budget is used up
    (#1135). A DeadEngineError subclass on purpose: every connector translate seam already
    aborts the whole run cleanly on that class (status, history row, a readable failure)."""


def connector_record_gate(doc_id) -> None:
    """#1135: called before each connector record's engine calls. Books the running job's
    spend so far onto its row (so concurrent runs and other doors see it), then re-checks the
    record's project budget; raises ConnectorBudgetStop once it is used up. A connector run is
    checked once at its start, and concurrent runs of one project used to pass that check
    together and each spend a whole run's worth past the cap."""
    from app.services import jobs as _jobs

    _jobs.flush_running_cost()
    # #1424: the department monthly token budget of the member who started the run.
    dept_msg = _jobs.connector_dept_refusal()
    if dept_msg:
        raise ConnectorBudgetStop(f"Run stopped: {dept_msg} The records before this one were sent.")
    pid = _jobs._payload_project_id({"document_id": doc_id})
    if pid is None:
        return
    ok, rem, msg = project_check(pid)
    # #1292: a synchronous connector door has no job row to flush to; count what its run has
    # booked so far against what the meter says is left.
    running = _jobs.sync_run_cost()
    if ok and rem >= 0 and running > 0 and running >= rem:
        ok, msg = False, EXHAUSTED_MESSAGE
    if not ok:
        evaluate_thresholds(pid, actor="system")
        raise ConnectorBudgetStop(
            f"Run stopped: {msg or EXHAUSTED_MESSAGE} The records before this one were sent."
        )


# --- enforcement -------------------------------------------------------------
def project_check(project_id, now: datetime | None = None) -> tuple[bool, float, str]:
    """Gate a NEW machine-translate submission (or a new vendor dispatch) for a
    project. Returns (allowed, remaining_usd, message):
      * no project / no budget row / limit <= 0 -> (True, -1.0, "")  UNLIMITED
      * enforced spend < limit                  -> (True, remaining, "")
      * enforced spend >= limit                 -> (False, 0.0, EXHAUSTED_MESSAGE)

    Opens its own session (callers need not thread one). Keyed on the project's UNIQUE
    id — NOT the caller's org (H2): one project, one budget, one enforcement answer at
    every seam. Only ENFORCED spend gates; committed-but-unpaid is never enforced."""
    if project_id is None:
        return True, -1.0, ""
    with Session(engine) as s:
        return _check_in(s, project_id, now)


def _check_in(s: Session, project_id, now: datetime | None) -> tuple[bool, float, str]:
    """project_check's arithmetic on a caller's session (shared by the locked check)."""
    budget = get_project_budget(s, project_id)
    if budget is None or budget.monthly_usd_limit <= 0:
        return True, -1.0, ""
    spent = project_spend_this_month(s, project_id, now)["enforced_usd"]
    # #891: queued and running work that has not booked its cost yet counts too.
    with contextlib.suppress(TypeError, ValueError):
        spent += _inflight_usd(s, int(project_id), _project_document_ids(s, int(project_id)))
    remaining = budget.monthly_usd_limit - spent
    if remaining <= 0:
        return False, 0.0, EXHAUSTED_MESSAGE
    return True, round(remaining, 6), ""


def has_project_cap(project_id) -> bool:
    """True when the project has a budget row with a positive limit (so a reservation must
    take the lock). Opens its own session, BEFORE the caller's locked transaction."""
    if project_id is None:
        return False
    with Session(engine) as s:
        budget = get_project_budget(s, project_id)
        return budget is not None and budget.monthly_usd_limit > 0


def lock_project_budget(session: Session, project_id) -> None:
    """Take the database-level reservation lock on one project's budget row, held until the
    caller commits or rolls back. Postgres: SELECT ... FOR UPDATE on the row. SQLite: a no-op
    UPDATE, which takes the database writer lock. On SQLite this must come before any read
    in the session's transaction (budgets.lock_budget_rows may come first: it also writes)."""
    from sqlalchemy import update

    pid = int(project_id)
    if session.get_bind().dialect.name == "postgresql":
        session.exec(
            select(ProjectBudget.id).where(ProjectBudget.project_id == pid).with_for_update()
        ).all()
        return
    session.execute(
        update(ProjectBudget)
        .where(ProjectBudget.project_id == pid)
        .values(monthly_usd_limit=ProjectBudget.monthly_usd_limit)
    )


def project_check_locked(
    session: Session, project_id, now: datetime | None = None
) -> tuple[bool, float, str]:
    """project_check() inside a caller-owned transaction that holds the project's reservation
    lock (security leftover of #891). The caller inserts its Job in
    the SAME session and commits, so two submits (threads or processes) cannot both pass the
    check for the last of a project's budget: the second waits for the lock and then counts
    the first one's queued Job as in-flight spend. Same return contract as project_check;
    a project with no positive cap is unlimited and takes no lock."""
    if not has_project_cap(project_id):
        return True, -1.0, ""
    lock_project_budget(session, project_id)
    return _check_in(session, project_id, now)


# --- shared render state (one source of truth for every surface) -------------
def _clamp_pct(v: float) -> float:
    return 0.0 if v < 0 else (100.0 if v > 100 else v)


def budget_state(
    session: Session, project_id, now: datetime | None = None, *, display: bool = False
) -> dict:
    """The ONE render-ready spend/budget summary every surface (web /routing, the
    project meter, /api, CLI) reads, so they all show the SAME numbers. Returns:

      has_budget          a ProjectBudget row exists
      budget_id           its id (or None)
      monthly_usd_limit   the cap (float; <= 0 = unlimited)
      unlimited           limit <= 0 (kept but not enforced)
      ai_usd/human_settled_usd/enforced_usd/committed_usd/total_display_usd
                          the month's money breakdown (project_spend_this_month)
      pct                 enforced / limit * 100 (0 when unlimited)
      fill_pct            pct floored+clamped to [0,100] (the meter bar fill)
      committed_tick_pct  (enforced+committed)/limit clamped, or None when there is
                          no committed spend / no limit (the second meter marker)
      remaining_usd       max(0, limit - enforced) (0 when unlimited-> not shown)
      over                enforced >= limit (cap reached)
      figure              the visible headline string ("$X / $Y")
      aria                the full screen-reader sentence

    Always safe to call: with no row it returns has_budget=False + the spend it CAN
    see (so a surface can still show untracked money honestly). Keyed on project_id
    (not caller org, H2)."""
    budget = get_project_budget(session, project_id)
    spend = project_spend_this_month(session, project_id, now, display=display)
    enforced = spend["enforced_usd"]
    committed = spend["committed_usd"]
    limit = float(budget.monthly_usd_limit) if budget else 0.0
    unlimited = (budget is None) or (limit <= 0)
    pct = 0.0 if unlimited else (100.0 * enforced / limit)
    fill = 0.0 if unlimited else _clamp_pct(pct)
    tick = None
    if not unlimited and committed > 0:
        tick = _clamp_pct(100.0 * (enforced + committed) / limit)
    over = (not unlimited) and enforced >= limit
    if unlimited:
        figure = f"${enforced:,.2f} spent (no cap)"
        aria = (
            f"Project spend this month ${enforced:,.2f}; no monthly budget set."
            if budget is None
            else f"Project spend this month ${enforced:,.2f}; budget set to unlimited."
        )
    else:
        figure = f"${enforced:,.2f} / ${limit:,.2f}"
        aria = (
            f"Project spend this month ${enforced:,.2f} of ${limit:,.2f} "
            f"({pct:.0f}%)"
            + (f", plus ${committed:,.2f} committed" if committed > 0 else "")
            + (" — over budget" if over else "")
            + "."
        )
    return {
        "has_budget": budget is not None,
        "budget_id": (budget.id if budget else None),
        "monthly_usd_limit": limit,
        "unlimited": unlimited,
        "ai_usd": spend["ai_usd"],
        "human_settled_usd": spend["human_settled_usd"],
        "enforced_usd": enforced,
        "committed_usd": committed,
        "total_display_usd": spend["total_display_usd"],
        "pct": round(pct, 2),
        "pct_label": ("—" if unlimited else f"{pct:.0f}%"),
        "fill_pct": round(fill, 2),
        "committed_tick_pct": (round(tick, 2) if tick is not None else None),
        "remaining_usd": (0.0 if unlimited else round(max(0.0, limit - enforced), 6)),
        "over": over,
        "figure": figure,
        "aria": aria,
    }


# --- cached display state (S1 item 6, gate G5) --------------------------------------
# `budget_state` recomputes the month's AI spend from every cost-bearing Job of the month
# (load + JSON-decode each row), which made it the dominant cost of every project page and
# /api project GET once the TM counts were cached. The READ surfaces use this cached copy;
# enforcement (`project_check`, `evaluate_thresholds`, the submission gates) always uses the
# live figures. Stale-while-revalidate: a value is served at once and, once older than
# _STATE_TTL_S, ONE background thread recomputes it (single-flight per project); the first
# miss computes on the caller's session. Forgotten when a job finishes (the
# `evaluate_thresholds` hook every finished job passes) and when a budget row changes; its
# AI-job figure comes from the shared month index (rebuilt at most every _STATE_TTL_S, by one
# caller at a time, see _month_job_index). Staleness, precisely: a cached value is served as
# is for _STATE_TTL_S; after that it is still served (once per read, S1 behaviour) while ONE
# background refresh recomputes it, so a project nobody read for a while shows its last value
# on the first read back. A value is computed from an index built under _STATE_TTL_S ago
# (always so for background refreshes: they wait for a build in flight), or, for a request-
# path miss during a build, under 2 * _STATE_TTL_S plus that build's elapsed time ago. So while
# a project is being read, the AI-job part of its meter is behind real spend by under
# 3 * _STATE_TTL_S plus a refresh and two build durations (typically 2 * _STATE_TTL_S, as
# before). Vendor and workflow legs are live at compute time.
_STATE_TTL_S = 15.0
_STATE_MAX = 4096
_state_lock = threading.Lock()
_state_cache: "OrderedDict[int, tuple[dict, float]]" = OrderedDict()
_state_refreshing: set = set()
_state_epoch = 0


def _state_store(pid: int, value: dict, epoch: int) -> None:
    with _state_lock:
        if epoch != _state_epoch:
            return  # forgotten while computing: the next read recomputes
        _state_cache[pid] = (value, time.monotonic())
        _state_cache.move_to_end(pid)
        while len(_state_cache) > _STATE_MAX:
            _state_cache.popitem(last=False)


def _state_refresh(pid: int) -> None:
    try:
        with _state_lock:
            epoch = _state_epoch
        _refresh_ctx.wait = True  # a background refresh waits for an index build in flight
        # ...and does that wait BEFORE it checks out a pool connection, so N refreshes queued
        # behind one build do not hold N connections while they wait.
        with _index_lock:
            flight = _index_building.get(_month_start())
        if flight is not None:
            flight[0].wait(_BUILD_MAX_S)
        with Session(engine) as s:
            _state_store(pid, budget_state(s, pid, display=True), epoch)
    except Exception:
        log.warning("budget meter refresh failed for project %s", pid, exc_info=True)
    finally:
        with _state_lock:
            _state_refreshing.discard(pid)


def budget_state_cached(session: Session, project_id) -> dict:
    """`budget_state` for display surfaces, at most _STATE_TTL_S stale (never for a gate)."""
    try:
        pid = int(project_id)
    except (TypeError, ValueError):
        return budget_state(session, project_id)
    with _state_lock:
        ent = _state_cache.get(pid)
        if ent is not None:
            _state_cache.move_to_end(pid)
            stale = time.monotonic() - ent[1] >= _STATE_TTL_S and pid not in _state_refreshing
            if stale:
                _state_refreshing.add(pid)
        epoch = _state_epoch
    if ent is not None:
        if stale:
            try:
                threading.Thread(
                    target=_state_refresh, args=(pid,), daemon=True, name="budget-meter-refresh"
                ).start()
            except Exception:
                with _state_lock:
                    _state_refreshing.discard(pid)
        return dict(ent[0])
    value = budget_state(session, pid, display=True)
    _state_store(pid, value, epoch)
    return dict(value)


def forget_budget_state(project_id=None) -> None:
    """Drop the cached meter of one project (or all): the next read is live."""
    global _state_epoch
    with _state_lock:
        _state_epoch += 1
        if project_id is None:
            _state_cache.clear()
        else:
            try:
                _state_cache.pop(int(project_id), None)
            except (TypeError, ValueError):
                _state_cache.clear()


# --- threshold alerts --------------------------------------------------------
def _band_for_pct(pct: float) -> int:
    """The highest crossed threshold band for a usage percentage (0 = none crossed)."""
    crossed = 0
    for b in THRESHOLD_BANDS:
        if pct >= b:
            crossed = b
    return crossed


def evaluate_thresholds(
    project_id, actor="system", ip: str = "", now: datetime | None = None
) -> int | None:
    """Fire a budget.threshold audit row + admin email if the project has crossed a
    NEW threshold band this month. Idempotent against the row's persisted
    (notified_period, notified_pct): a band is alerted at most once per calendar month,
    and the state resets when the period rolls over. Returns the band alerted (80/100)
    or None when nothing new crossed / no enforceable budget.

    Called at EVERY spend-affecting chokepoint, INCLUDING the blocking submission that
    is refused at 100% (H1: the block IS the moment the 100% band is crossed — the
    caller evaluates BEFORE returning its 429), and the job-finish worker hook (spend
    accrues asynchronously, so a crossing can occur with no new submission at all).

    OWN SESSION (M3): opens its own Session(engine) rather than borrowing the caller's,
    so the crossing state is committed durably even when the caller later rolls back
    (a rolled-back submission that nonetheless pushed real spend over the line must not
    lose its alert), and the caller's own pending writes are never force-committed here.
    Not org-scoped: the project id is the anchor (one budget per project).

    MAIL-FAILURE POSTURE (L8): the crossing state is persisted FIRST and the audit row
    is written, so the crossing is CONSUMED (never re-fires) and the AUDIT ROW is the
    durable record of it; the admin email is best-effort on top — a mail failure is
    logged and swallowed, never re-tried and never unwinds the consumed crossing.

    CONCURRENCY (N1): the "did we already alert this band?" test and the state write are
    ONE ATOMIC compare-and-swap, not a read-then-write. The UPDATE claims the crossing
    only WHERE the stored state does not already cover (period, band); rowcount 1 = this
    caller won the crossing and alerts, rowcount 0 = another thread (or the jobs pool
    racing an explicit call) already claimed it and this caller skips audit+email
    entirely. So N concurrent crossings write exactly ONE audit row + ONE email. The
    WHERE is None-safe and dialect-safe (plain IS NULL / <> / < — no IS DISTINCT FROM)."""
    from sqlalchemy import text

    forget_budget_state(project_id)  # S1: spend moved; the cached meter must not lag it
    with Session(engine) as session:
        budget = get_project_budget(session, project_id)
        if budget is None or budget.monthly_usd_limit <= 0:
            return None
        enforced = project_spend_this_month(session, project_id, now)["enforced_usd"]
        limit = budget.monthly_usd_limit
        pct = 100.0 * enforced / limit
        band = _band_for_pct(pct)
        if band <= 0:
            return None
        period = _period_key(now)
        budget_id = budget.id
        org_id = budget.org_id
        # Atomic claim: set (period, band) only if the row does NOT already record this
        # band for this period. A different (or NULL) period re-arms; the same period only
        # advances to a HIGHER band. Rowcount 0 => lost the race / already alerted => skip.
        res = session.execute(
            text(
                "UPDATE projectbudget SET notified_period = :p, notified_pct = :band, "
                "updated_at = :u WHERE id = :id AND ("
                "notified_period IS NULL OR notified_period <> :p OR notified_pct < :band)"
            ),
            {"p": period, "band": band, "u": datetime.utcnow(), "id": budget_id},
        )
        session.commit()
        if res.rowcount != 1:
            return None  # another caller already consumed this crossing

        from app.models import Project

        project = session.get(Project, budget.project_id)
        audit.log(
            actor=actor,
            action="budget.threshold",
            target=f"project-budget {budget_id}",
            detail=(
                f"project={budget.project_id} band={band}% spent={enforced:.2f} limit={limit:.2f}"
            ),
            ip=ip,
            customer_id=getattr(project, "customer_id", None),
        )
        try:
            from app.services import notifications

            notifications.on_project_budget_threshold(
                session, project, band, pct, enforced, limit, org_id=org_id
            )
            from app.services import notify

            notify.notify(
                "run.limit_hit",
                project,
                {
                    "limit": "budget",
                    "band": 100 if band >= 100 else 80,
                    "dedup": f"budget:{budget_id}:{period}:{band}",
                },
            )
        except Exception:
            import logging

            logging.getLogger("loc_tms.project_budgets").exception(
                "budget threshold email failed for project %s", project_id
            )
    return band
