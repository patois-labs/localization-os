"""Security run 4, ops group: CPU bounds, CLI output, backups, storage and job queue gaps.

Offline only. #1230 onward (the run-4 ops group). Each test fails on the
code before its fix and passes after.
"""

import os
import sys
import time
import traceback

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_ROOT)
sys.path.insert(0, _ROOT)
from tests._bootstrap import init_env

init_env("loctms_sec_locos4_ops_")

from app.db import init_db

_RAN: list[str] = []


def _timed(fn, *args, **kwargs):
    t0 = time.perf_counter()
    out = fn(*args, **kwargs)
    return out, time.perf_counter() - t0


# --------------------------------------------------------------------------- #1234 qa URL mask


def test_1234_mask_non_prose_is_linear_on_tag_swallowed_url_runs():
    from app.services import qa

    # Each unit is a tag or token that swallows the start of a URL whose tail runs to
    # the end of the blank-free text. The old scan took about 3 s per call here.
    for unit in ("<ahttp://x>", "<a(x.co/>", "{www.a}", "{//a}"):
        text = unit * 8000
        out, dt = _timed(qa.mask_non_prose, text)
        assert len(out) == len(text), unit
        assert dt < 1.0, f"{unit}: took {dt:.2f}s"
    # Ordinary masking is unchanged.
    out = qa.mask_non_prose("Visit https://ex.com/a/1 or www.ex.com/2 and help.test/2026/02 at 5")
    assert "1" not in out and "2026" not in out and out.rstrip().endswith("5"), out
    assert qa.mask_non_prose("<b>3</b> http://a.b/9 x") == "   3" + " " * 18 + "x"


# --------------------------------------------------------------------------- #1248 eval word diff


# --------------------------------------------------------------------------- #1251 tag_damage


def test_1251_tag_damage_sentinel_check_is_linear():
    from app.services import ai_tagging, native, quality_common

    # 10,000 identical sentinels against a 100,000-character source: about 4-6 s per call
    # before (native and Python alike). Both the reference and the bound function are timed.
    src, tgt = "a" * 100_000 + "TAGaaaaaa_", "TAGaaaaaa_" * 10_000
    for fn in (quality_common.tag_damage_py, quality_common.tag_damage):
        out, dt = _timed(fn, src, tgt)
        assert out == "", out
        assert dt < 0.5, f"{fn}: took {dt:.2f}s"
    # Every sentinel present in the source (distinct, worst case for a per-match search).
    sents = "".join(f"TAG{i:06x}_" for i in range(9000))
    out, dt = _timed(ai_tagging.has_residual_sentinel, sents, sents)
    assert out is False and dt < 0.5, (out, dt)
    # Verdicts are unchanged: a sentinel the source lacks is still residual, a longer hex
    # run is a different fragment, and a sentinel only inside a longer source match is not
    # excused by its suffix.
    assert ai_tagging.has_residual_sentinel("x TAGabcdef_ y", "BUILD_TAGabcdef_rc1") is False
    assert ai_tagging.has_residual_sentinel("x TAGabcdef_ y", "no sentinel") is True
    assert ai_tagging.has_residual_sentinel("TAGabcdef_", "TAGabcdef1_") is True
    assert ai_tagging.has_residual_sentinel("TAGbcdef1_", "TAGabcdef1_") is True
    assert ai_tagging.has_residual_sentinel("plain", None) is False
    print(f"  tag_damage bound to: {native._BOUND.get('tag_damage')}")


# --------------------------------------------------------------------------- #1300 Jev refusal


def test_1300_jev_fixer_refusal_regex_is_linear():
    from app.services import qe_jev_loop

    # The old pattern took about 1.3 s at 5,000 spaces and 22 s at 20,000.
    reply = "sorry" + " " * 8000 + "x"
    out, dt = _timed(qe_jev_loop._reply, {"text": reply}, "source")
    assert out == reply.strip() and dt < 0.2, dt
    for refusal in ("Sorry, but I cannot do that", "I am sorry. I cannot", "As an AI model"):
        try:
            qe_jev_loop._reply({"text": refusal}, "source")
            raise AssertionError(f"{refusal!r} was accepted")
        except ValueError as exc:
            assert "refusal" in str(exc), exc
    assert (
        qe_jev_loop._reply({"text": "Lo siento por la demora."}, "x") == "Lo siento por la demora."
    )


# --------------------------------------------------------------------------- #1301 Jev punct


def test_1301_jev_structural_trailing_punct_is_linear():
    from app.services import qe_jev_structural

    # The old "[...]+$" regex took about 1.3 s on a 10,000-character run.
    _, dt = _timed(qe_jev_structural.findings, "一" + "、" * 20_000 + "x", "hola", "zh", "es")
    assert dt < 0.2, f"took {dt:.2f}s"
    assert qe_jev_structural._single_token("保存。") is True
    assert qe_jev_structural._single_token("保存、。！") is True
    assert qe_jev_structural._single_token("一" + "、" * 50 + "x") is False


# --------------------------------------------------------------------------- #1254 export stdout

_CTRL = "a\x1b]52;c;ZWNobyBo\x07b\x9b2Jc"


def test_1254_exports_to_a_terminal_escape_controls_and_stay_exact_when_piped():
    import io
    from contextlib import redirect_stdout
    from unittest.mock import patch

    from app.cli import _common
    from app.kernel import audit
    from tests._cli_runner import run_cli

    # The shared writer: escaped on a terminal, byte-exact when piped.
    out = io.StringIO()
    with patch.object(_common, "_stdout_is_tty", return_value=True), redirect_stdout(out):
        _common.write_data_stdout(_CTRL + "\r\n")
        _common.write_data_stdout((_CTRL + "\n").encode("utf-8"))
    for ch in ("\x1b", "\x07", "\x9b", "\r"):
        assert ch not in out.getvalue(), repr(out.getvalue())
    assert out.getvalue().count("\\x1b") == 2 and out.getvalue().count("\\x9b") == 2
    out = io.StringIO()
    with redirect_stdout(out):
        _common.write_data_stdout(_CTRL + "\r\n")
    assert out.getvalue() == _CTRL + "\r\n"

    # A real verb: the audit export keeps C1 (json.dumps ensure_ascii=False).
    audit.log(actor="ops@example.test", action="sec4.ctrl", detail=_CTRL)
    with patch.object(_common, "_stdout_is_tty", return_value=True):
        code, out, err = run_cli(["admin", "audit", "export", "--action", "sec4.ctrl"])
    assert code == 0, (out, err)
    assert "sec4.ctrl" in out and "\x9b" not in out and "\\x9b" in out, repr(out)
    code, out, err = run_cli(["admin", "audit", "export", "--action", "sec4.ctrl"])
    assert code == 0 and "\x9b" in out, repr(out)


# --------------------------------------------------------------------------- #1252 db backup


def test_1252_sqlite_backup_force_never_writes_into_an_existing_inode():
    import tempfile

    from tests._cli_runner import run_cli

    d = tempfile.mkdtemp(prefix="locos4_1252_")
    foreign = os.path.join(d, "someone-elses.db")
    dst = os.path.join(d, "loc.db")
    with open(foreign, "wb"):
        pass
    os.link(foreign, dst)  # dst shares the other account's inode
    code, out, err = run_cli(["db", "backup", dst, "--force"])
    assert code == 0, (out, err)
    assert os.path.getsize(foreign) == 0, "the backup was written into the existing inode"
    with open(dst, "rb") as fh:
        assert fh.read(16) == b"SQLite format 3\x00"
    assert not [n for n in os.listdir(d) if n.startswith(".loc-backup-")], os.listdir(d)
    if hasattr(os, "getuid"):
        assert os.stat(dst).st_mode & 0o777 == 0o600


# --------------------------------------------------------------------------- #1347 convert output


def test_1347_convert_export_never_lands_in_a_swapped_in_file():
    import sqlite3
    import tempfile

    from scripts import convert_db_encryption as conv

    work = tempfile.mkdtemp(prefix="locos4_1347_")
    plain = os.path.join(work, "plain.db")
    con = sqlite3.connect(plain)
    con.execute("CREATE TABLE t (v TEXT)")
    con.execute("INSERT INTO t VALUES ('secret')")
    con.commit()
    foreign = os.path.join(work, "attacker.db")
    with open(foreign, "wb"):
        pass
    dst = os.path.join(work, "out.db")
    try:
        with conv._private_output(dst) as out:
            # Another account swaps its own file in at dst after the output was made.
            if os.path.exists(dst):
                os.remove(dst)
            os.link(foreign, dst)
            con.execute("ATTACH DATABASE ? AS p", (out or dst,))
            con.execute("CREATE TABLE p.t AS SELECT * FROM main.t")
            con.commit()
            con.execute("DETACH DATABASE p")
    except FileExistsError:
        pass
    else:
        raise AssertionError("the export was published over a swapped-in file")
    assert os.path.getsize(foreign) == 0, "the plaintext export reached the swapped-in file"
    # The ordinary path still writes dst, owner-only, and leaves no temp directory.
    fresh = os.path.join(work, "fresh.db")
    with conv._private_output(fresh) as out:
        con.execute("ATTACH DATABASE ? AS p", (out,))
        con.execute("CREATE TABLE p.t AS SELECT * FROM main.t")
        con.commit()
        con.execute("DETACH DATABASE p")
    con.close()
    check = sqlite3.connect(fresh)
    assert check.execute("SELECT v FROM t").fetchone() == ("secret",)
    check.close()
    assert not [n for n in os.listdir(work) if n.startswith(".loc-convert-")], os.listdir(work)
    if hasattr(os, "getuid"):
        assert os.stat(fresh).st_mode & 0o777 == 0o600


# --------------------------------------------------------------------------- #1348 Vendor Studio


def test_1348_vendor_studio_live_advice_runs_off_the_event_loop():
    """The proof lives in the Vendor Studio pytest suite (its own fixtures); run it here so
    the verify-suite sweep covers it."""
    import subprocess

    r = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "tools/vendor_studio/tests/test_hardening.py",
            "-q",
            "-p",
            "no:cacheprovider",
            "-k",
            "event_loop or advice_batch",
        ],
        cwd=_ROOT,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert r.returncode == 0, r.stdout[-3000:] + r.stderr[-2000:]
    assert " passed" in r.stdout and "failed" not in r.stdout, r.stdout[-2000:]


# --------------------------------------------------------------------------- #1351 job queue


def test_1351_job_whose_worker_keeps_dying_is_failed_not_requeued_forever():
    from datetime import datetime, timedelta
    from unittest.mock import patch

    from sqlmodel import Session, select

    from app.db import engine
    from app.models import Job, JobQueue, JobQueueState, JobStatus
    from app.ports import jobqueue
    from app.services import jobs

    with Session(engine) as s:
        job = Job(kind="sec4_crashy", status=JobStatus.QUEUED, payload={})
        s.add(job)
        s.commit()
        s.refresh(job)
        jid = job.id
        s.add(JobQueue(job_id=jid, kind="sec4_crashy", payload={}, state=JobQueueState.PENDING))
        s.commit()

    def claim_then_die():
        # A worker claimed the job and the process died: running, lease already expired.
        with Session(engine) as s:
            row = s.exec(select(JobQueue).where(JobQueue.job_id == jid)).one()
            row.state = JobQueueState.RUNNING
            row.worker = "gone-host:1:x/loc-job-0"
            row.attempts = (row.attempts or 0) + 1
            row.lease_expires_at = datetime.utcnow() - timedelta(minutes=5)
            j = s.get(Job, jid)
            j.status = JobStatus.RUNNING
            s.add(row)
            s.add(j)
            s.commit()

    q = jobqueue.DbJobQueue()
    with patch.object(jobs, "ensure_workers", lambda *a, **k: None):
        for _ in range(getattr(jobqueue, "MAX_WORKER_LOSSES", 3) - 1):
            claim_then_die()
            assert q.recover(at_boot=False) == 1
            with Session(engine) as s:
                assert s.get(Job, jid).status == JobStatus.QUEUED
        claim_then_die()
        assert q.recover(at_boot=False) == 0
    with Session(engine) as s:
        row = s.exec(select(JobQueue).where(JobQueue.job_id == jid)).one()
        assert row.state == JobQueueState.FAILED, row
        job = s.get(Job, jid)
        assert job.status == JobStatus.FAILED and "lost" in job.error, (job.status, job.error)


if __name__ == "__main__":
    init_db()
    failures = []
    tests = [(n, f) for n, f in list(globals().items()) if n.startswith("test_") and callable(f)]
    for name, fn in tests:
        try:
            fn()
            _RAN.append(name)
            print(f"PASS {name}", flush=True)
        except Exception:
            _RAN.append(name)
            failures.append(name)
            print(f"FAIL {name}", flush=True)
            traceback.print_exc()
    assert not failures, f"failed cases: {failures}"
    missing = {n for n, _ in tests} - set(_RAN)
    assert not missing, f"tests that never ran: {missing}"
    print("SEC LOCOS4 OPS OK")
