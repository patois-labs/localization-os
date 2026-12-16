"""Background jobs: history page + status polling endpoint.

Jobs are scoped like projects: privileged roles (admin/manager/linguist — or
auth/scoping off) see every job; everyone else sees only jobs they created.
status_dict includes the result payload, so leaking it cross-user would leak
other projects' filenames and translation stats.

MULTI-ORG (the sacred gate): a Job carries no org_id and no project link — its
org is inferred from its `created_by` user's org (jobs.job_org_id). With the gate
ON that inference org-scopes BOTH the list (leak vector 4) and the status endpoint
(leak vector 5) so a see-all admin never counts / reads another org's jobs; a
foreign job looks identical to a missing one (404). A strict no-op while the gate
is OFF, so single-tenant behavior is byte-identical.

Documented in: docs/architecture/jobs-and-scheduler.md
"""

from fastapi import APIRouter, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from sqlmodel import Session

from app.db import engine
from app.kernel import access, job_history, jobs, leverage, security
from app.kernel import spend as _spend
from app.web.deps import optional_id_param, templates

router = APIRouter()

_PAGE_SIZE = 50


def _owner_filter(request: Request) -> str | None:
    """None = the caller may see every job; else the created_by email a job
    must carry to be visible to this caller.

    R2-3: a CUSTOMER-BOUND user is see-all only WITHIN its customer's projects, but
    a Job carries no project/customer link (only created_by), so we cannot cheaply
    confine the list to the customer's jobs here. Fall back to OWNER filtering for a
    bound user (they see only jobs THEY created) — the SAFE direction (never a
    cross-customer job), matching the org-scoping precedent that under-shows rather
    than leaks. A bound user is thus never treated as see-all for the jobs list."""
    me = security.session_user(request)
    if access.is_customer_bound(me):
        return getattr(me, "email", "") or ""
    if access.can_see_all(me):
        return None
    return getattr(me, "email", "") or ""


def _job_in_org(request: Request, job) -> bool:
    """Isolation for a single Job: False when the job names a project or document the
    caller cannot view (as on /api/jobs/{id}), or when the gate is ON and the job belongs to
    another org. Always True with auth off."""
    me = security.session_user(request)
    # The project/document ring /api/jobs/{id} applies (_job_readable): a job never grants a
    # read of a project the caller cannot view (a no-op with auth off).
    with Session(engine) as session:
        if not access.can_view_job_projects(session, me, job):
            return False
    if not access.multi_org_active():
        return True
    return access.same_org(me, jobs.job_org_id(job))


# --- unified execution history (jobs + workflow runs) ---
@router.get("/jobs")
def jobs_index(
    request: Request,
    type: str = "all",
    status: str = "",
    kind: str = "",
    actor: str = "",
    page: str = "1",
    document: str = "",
    workflow: str = "",
):
    """Chronological, newest-first history of BOTH background Jobs and workflow runs,
    scoped, filtered and paginated. Scope + filter + pagination all live in the
    shared job_history service (web+CLI+api parity); this route only reads query
    params and renders. Scope is applied BEFORE pagination so a page/count can never
    leak across scopes.

    `document`/`workflow` are additive id filters (parity with `job list
    --document/--workflow` + /api/jobs). Scoped-existence: an out-of-scope id is
    confined out by `me`, so it yields an empty list — never an existence oracle."""
    me = security.session_user(request)
    # #603: the pager and the filter form send blank `document=` / `workflow=` / `page=`;
    # a blank or malformed value means "no filter" / page 1, never a raw 422.
    try:
        page = optional_id_param("page", page) or 1
    except RequestValidationError:
        page = 1  # unchanged contract: a malformed page number is page 1, never a 422
    offset = (page - 1) * _PAGE_SIZE
    doc_f = optional_id_param("document", document)
    wf_f = optional_id_param("workflow", workflow)
    with Session(engine) as session:
        rows, total = job_history.unified_history(
            session,
            me,
            type=type,
            status=status,
            kind=kind,
            actor=actor,
            limit=_PAGE_SIZE,
            offset=offset,
            document_id=doc_f,
            workflow_id=wf_f,
        )
    blocked, _, cap = _spend.would_block()
    has_older = offset + _PAGE_SIZE < total
    return templates.TemplateResponse(
        request,
        "jobs.html",
        {
            "request": request,
            "rows": rows,
            "total": total,
            "page": page,
            "page_size": _PAGE_SIZE,
            "has_older": has_older,
            "has_newer": page > 1,
            "f": {
                "type": type or "all",
                "status": status or "",
                "kind": kind or "",
                "actor": actor or "",
                "document": doc_f or "",
                "workflow": wf_f or "",
            },
            "job_kinds": job_history.JOB_KINDS,
            # Install-wide AI spend is manager-and-above data (ADR 0042): other roles get no
            # figures at all (the template renders the line only when this is set).
            "spend": (
                {
                    "spent": _spend.spent_this_period(),
                    "cap": cap,
                    "tripped": blocked,
                    "on": _spend.cap_enabled(),
                }
                if security.can_manage(security.session_user(request))
                and not access.multi_org_active()  # #1141: install-wide, a host read
                else None
            ),
        },
    )


def _api_task_status(request: Request, job, out: dict) -> dict | None:
    """#1173: the /api/jobs/{id} rules for a kept /api answer (kind api_task) on the web
    twin. Only its creator or a manager sees the row at all (None -> 404), and the kept
    response goes only to the creator while the call's projects are still visible to them
    (a web session carries no key grants to compare, so a manager sees the status only)."""
    from app.web import background_calls

    if getattr(job, "kind", None) != background_calls.KIND or not security.auth_required():
        return out
    me = security.session_user(request)
    creator = access.owns_job(me, job)
    if not (creator or security.can_manage(me)):
        return None
    # #1332: and only while the creator's role has not dropped since the call (#1169).
    if (
        creator
        and not background_calls._project_hidden({"user": me}, job)
        and not background_calls._role_dropped({"user": me}, job)
    ):
        return out
    if isinstance(out.get("result"), dict):
        res = {k: v for k, v in out["result"].items() if k not in ("response", "response_text")}
        res["response_withheld"] = "only the account that made the call can read its answer"
        out["result"] = res
    return out


@router.get("/jobs/{jid}/status")
def job_status(jid: int, request: Request):
    job = jobs.get(jid)
    owner = _owner_filter(request)
    if (
        not job
        or (owner is not None and not access.owns_job(security.session_user(request), job))
        or not _job_in_org(request, job)
    ):
        # 404 (not 403) so ids cannot be enumerated for existence
        return JSONResponse({"error": "not found"}, status_code=404)
    out = _api_task_status(request, job, jobs.status_dict_for(job, security.session_user(request)))
    if out is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    return JSONResponse(out)


def _leverage_job_or_404(jid: int, request: Request):
    """The job a leverage page may show, or a 404 response (the /jobs/{id}/status rule: a foreign,
    unowned or missing job is the same 404)."""
    job = jobs.get(jid)
    owner = _owner_filter(request)
    if (
        not job
        or (owner is not None and not access.owns_job(security.session_user(request), job))
        or not _job_in_org(request, job)
    ):
        return None, JSONResponse({"error": "not found"}, status_code=404)
    return job, None


def _job_leverage_report(session, request: Request, job):
    """(report, document, error response): a job without documents is a 400."""
    from app.web.deps import _visibility_block

    try:
        scope = leverage.job_scope(session, job)
    except leverage.LeverageError as exc:
        return None, None, JSONResponse({"error": str(exc)}, status_code=exc.status)
    blocked = _visibility_block(request, session, scope["project_id"])
    if blocked:
        return None, None, blocked
    report = leverage.analyze(session, scope["project_id"], job_id=job.id)
    from app.models import Document

    return report, session.get(Document, scope["document_ids"][0]), None


@router.get("/jobs/{jid}/leverage")
def job_leverage_page(jid: int, request: Request):
    """The leverage report for the document and language one job covered (web twin of
    GET /api/jobs/{id}/leverage and `job leverage`)."""
    job, err = _leverage_job_or_404(jid, request)
    if err:
        return err
    with Session(engine) as session:
        report, document, err = _job_leverage_report(session, request, job)
        if err:
            return err
        return templates.TemplateResponse(
            request,
            "job_leverage.html",
            {"request": request, "job": job, "report": report, "document": document},
        )


@router.get("/jobs/{jid}/leverage.csv")
def job_leverage_csv(jid: int, request: Request):
    """The job's leverage report as a CSV for quoting."""
    job, err = _leverage_job_or_404(jid, request)
    if err:
        return err
    with Session(engine) as session:
        report, _document, err = _job_leverage_report(session, request, job)
        if err:
            return err
    return Response(
        leverage.to_csv(report),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="leverage-job-{jid}.csv"'},
    )
