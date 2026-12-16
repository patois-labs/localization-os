"""Issue #544 item 2: plain `db backup` output is private (0600), offline.

A plain backup (SQLite copy or pg_dump file) holds password and key hashes, encrypted
connector tokens and all tenant content; the `--full` archive was fixed in #397 but the
plain one was written with default permissions. The backup now runs under a 0077 umask
and is chmod 0600 afterwards. Windows has no POSIX modes, so the checks observe the
umask in force while the file is written and the chmod call (and the real mode on POSIX).

Items 1 and 3 of #544 are done by another queue.
"""

import os
import sys
import tempfile

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(_ROOT)
sys.path.insert(0, _ROOT)
from tests._bootstrap import init_env

init_env("loctms_bk544_")

from app.db import init_db
from tests._cli_runner import run_cli

init_db()


_U = {"cur": 0o022}  # the umask last set (Windows keeps only the write bit of the real one)
_REAL_UMASK = os.umask


def _spy_umask(mask):
    # Record the mask and really apply it: since #1252 (security run 4) the backup checks the
    # new file is private on POSIX before it moves it into place.
    prev = _U["cur"]
    _U["cur"] = mask
    _REAL_UMASK(mask)
    return prev


os.umask = _spy_umask


def _tmp_dst():
    d = tempfile.mkdtemp(prefix="loctms_bk544_")
    return d, os.path.join(d, "plain.db")


def _is_backup_tmp(path, dst) -> bool:
    """#1252: the copy is written to <dir of dst>/.loc-backup-*/backup.db, then moved onto dst."""
    path = str(path)
    parent = os.path.dirname(path)
    return os.path.dirname(parent) == os.path.dirname(dst) and os.path.basename(parent).startswith(
        ".loc-backup-"
    )


def test_sqlite_backup_private():
    import sqlite3

    _d, dst = _tmp_dst()
    umasks = []
    direct = []
    real_connect = sqlite3.connect

    def spy_connect(path, *a, **kw):
        if str(path) == dst:
            direct.append(path)
        if _is_backup_tmp(path, dst):
            umasks.append(_U["cur"])
        return real_connect(path, *a, **kw)

    sqlite3.connect = spy_connect
    try:
        code, out, err = run_cli(["db", "backup", dst])
    finally:
        sqlite3.connect = real_connect
    assert code == 0, (code, out, err)
    assert umasks == [0o077], f"backup file created under umask {umasks}"
    assert not direct, "the backup must be written to a new file, never straight into dst"
    assert os.path.isfile(dst), dst
    if os.name == "posix":
        assert os.stat(dst).st_mode & 0o077 == 0, oct(os.stat(dst).st_mode)
    print("  sqlite plain backup: private umask + 0600 OK")


def test_force_overwrite_narrows_existing_file_before_writing():
    """#1252 (security run 4): --force never writes into the existing destination inode (it
    may be another account's file or a symlink); a new private file replaces it."""
    import sqlite3

    _d, dst = _tmp_dst()
    open(dst, "wb").close()  # an empty file is a valid (empty) SQLite database
    old_ino = os.stat(dst).st_ino
    direct = []
    real_connect = sqlite3.connect

    def spy_connect(path, *a, **kw):
        if str(path) == dst:
            direct.append(path)
        return real_connect(path, *a, **kw)

    sqlite3.connect = spy_connect
    try:
        code, out, err = run_cli(["db", "backup", dst, "--force"])
    finally:
        sqlite3.connect = real_connect
    assert code == 0, (code, out, err)
    assert not direct, "--force wrote into the existing destination file"
    assert os.path.getsize(dst) > 0, "the backup did not replace the destination"
    if os.name == "posix":
        assert os.stat(dst).st_ino != old_ino, "--force reused the existing inode"
        assert os.stat(dst).st_mode & 0o077 == 0, oct(os.stat(dst).st_mode)
    print("  --force: the existing file is replaced by a new private file, never written OK")


def test_postgres_backup_private():
    from app.cli import backup_archive as bk
    from app.cli import cmd_db_db_init_schema as cmd

    _d, dst = _tmp_dst()
    seen = []

    def fake_dump(path):
        seen.append(_U["cur"])
        with open(path, "wb") as f:
            f.write(b"PGDMP")
        return None

    chmods = []
    real_chmod = os.chmod

    def spy_chmod(path, mode, *a, **kw):
        chmods.append((str(path), mode))
        return real_chmod(path, mode, *a, **kw)

    old = (cmd._is_sqlite, bk._dump_postgres)
    cmd._is_sqlite = lambda: False
    bk._dump_postgres = fake_dump
    os.chmod = spy_chmod
    try:
        code, out, err = run_cli(["db", "backup", dst])
    finally:
        cmd._is_sqlite, bk._dump_postgres = old
        os.chmod = real_chmod
    assert code == 0, (code, out, err)
    assert seen == [0o077], f"pg dump written under umask {seen}"
    assert (dst, 0o600) in chmods, chmods
    print("  postgres plain backup: private umask + 0600 OK")


def test_umask_restored_after_failure():
    from app.cli import backup_archive as bk
    from app.cli import cmd_db_db_init_schema as cmd

    _d, dst = _tmp_dst()
    before = _U["cur"]

    def boom(path):
        raise bk.BackupError("pg_dump failed")

    old = (cmd._is_sqlite, bk._dump_postgres)
    cmd._is_sqlite = lambda: False
    bk._dump_postgres = boom
    try:
        code, _, _ = run_cli(["db", "backup", dst])
    finally:
        cmd._is_sqlite, bk._dump_postgres = old
    after = _U["cur"]
    assert code == 1 and after == before, (code, oct(before), oct(after))
    print("  umask restored after a failed dump OK")


if __name__ == "__main__":
    test_sqlite_backup_private()
    test_force_overwrite_narrows_existing_file_before_writing()
    test_postgres_backup_private()
    test_umask_restored_after_failure()
    print("BK544 OK")
