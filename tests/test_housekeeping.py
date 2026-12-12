import sqlite3
import time

from opencode_voice_console import housekeeping


def _db(path):
    db = sqlite3.connect(path)
    db.execute(
        'CREATE TABLE turns (id TEXT, session TEXT, text TEXT, route TEXT, state TEXT, '
        'message TEXT, result TEXT, result_id TEXT, created_at TEXT)')
    return db


def test_prune_turns_keeps_unresolved_work_and_unknown_age(tmp_path, monkeypatch):
    monkeypatch.setattr(housekeeping, 'STATE', tmp_path)
    path = tmp_path / 'web-plan-c.sqlite3'
    old = str(time.time() - 90 * 86400)
    with _db(path) as db:
        rows = [
            ('old-done', 'done', old),
            ('old-error', 'error', old),
            ('old-running', 'running', old),
            ('old-uncertain', 'uncertain', old),
            ('old-zero', 'done', '0'),
            ('new-done', 'done', str(time.time())),
        ]
        db.executemany(
            "INSERT INTO turns (id,session,text,route,state,message,result,result_id,created_at) "
            "VALUES (?, 'A', 'x', 'action', ?, '', '', '', ?)",
            [(rid, state, created) for rid, state, created in rows])
        db.commit()

    housekeeping._prune_turns()

    with sqlite3.connect(path) as db:
        kept = {row[0] for row in db.execute('SELECT id FROM turns')}
    assert kept == {'old-running', 'old-uncertain', 'old-zero', 'new-done'}


def test_prune_turns_ignores_unrelated_or_broken_databases(tmp_path, monkeypatch):
    monkeypatch.setattr(housekeeping, 'STATE', tmp_path)
    unrelated = tmp_path / 'weekend-project.sqlite3'
    with _db(unrelated) as db:
        db.execute(
            "INSERT INTO turns (id,session,text,route,state,message,result,result_id,created_at) "
            "VALUES ('other', 'A', 'x', 'action', 'done', '', '', '', ?)",
            (str(time.time() - 90 * 86400),))
    broken = tmp_path / 'broken.sqlite3'
    broken.write_text('not a database')

    housekeeping._prune_turns()  # must not raise or delete rows

    with sqlite3.connect(unrelated) as db:
        assert db.execute('SELECT COUNT(*) FROM turns').fetchone()[0] == 1
