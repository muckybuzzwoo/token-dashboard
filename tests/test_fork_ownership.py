"""Forked history belongs to the original session, whatever the scan order.

A fork (`--fork-session`, `/branch`) copies earlier records into its own
transcript with the same uuids but its own sessionId. messages.uuid is the
primary key, so without reconciliation the copy lands under whichever
transcript was scanned last.
"""
import json
import os
import sqlite3
import tempfile
import time
import unittest
from unittest import mock

from token_dashboard import fork_ownership
from token_dashboard.db import (
    AGENT_LINK_BACKFILL_KEY, FORK_OWNERSHIP_BACKFILL_KEY, clear_scan_data,
    get_setting, init_db, set_setting,
)
from token_dashboard.scanner import scan_dir

ORIG = "aaaa-orig"
FORK = "bbbb-fork"
COPIED = ["u1", "a1", "u2", "a2"]


def _user(uuid, sid, ts, prompt_id, text="hi", cwd="C:\\work"):
    return {"type": "user", "uuid": uuid, "sessionId": sid, "timestamp": ts,
            "promptId": prompt_id, "cwd": cwd, "isSidechain": False,
            "message": {"role": "user", "content": text}}


def _assistant(uuid, sid, ts, msg_id, out=10, tool=None, request_sid=None,
               cwd="C:\\work"):
    content = [{"type": "text", "text": "ok"}]
    if tool:
        content.append({"type": "tool_use", "id": tool, "name": "Read",
                        "input": {"file_path": "x.py"}})
    rec = {"type": "assistant", "uuid": uuid, "sessionId": sid, "timestamp": ts,
           "cwd": cwd, "isSidechain": False,
           "message": {"id": msg_id, "model": "claude-opus-5-5", "content": content,
                       "usage": {"input_tokens": 1, "output_tokens": out}}}
    if request_sid:
        rec["requestSessionId"] = request_sid
    return rec


def _live(kind="queue-operation"):
    """A uuid-less line (api-request, queue-operation, ...)."""
    return {"type": kind, "operation": "enqueue"}


def _original_records(sid=ORIG, interleaved=True):
    recs = [
        _user("u1", sid, "2026-12-01T10:00:00Z", "p1"),
        _live(),
        _assistant("a1", sid, "2026-12-01T10:00:01Z", "m1", out=10, tool="tu1"),
        _live(),
        _user("u2", sid, "2026-12-01T10:01:00Z", "p2"),
        _live(),
        _assistant("a2", sid, "2026-12-01T10:01:01Z", "m2", out=20),
    ]
    if not interleaved:
        recs = [r for r in recs if "uuid" in r]
    return recs


def _fork_records(sid=FORK, orig=ORIG, request=True, keep_sid=False):
    """Copied block first (one contiguous run, collapsed promptId), then the
    fork's own records."""
    rec_sid = orig if keep_sid else sid
    rq = orig if (request and not keep_sid) else None
    return [
        _user("u1", rec_sid, "2026-12-01T10:00:00Z", "pX", cwd="C:\\fork"),
        _assistant("a1", rec_sid, "2026-12-01T10:00:01Z", "m1", out=10, tool="tu1",
                   request_sid=rq, cwd="C:\\fork"),
        _user("u2", rec_sid, "2026-12-01T10:01:00Z", "pX", cwd="C:\\fork"),
        _assistant("a2", rec_sid, "2026-12-01T10:01:01Z", "m2", out=20,
                   request_sid=rq, cwd="C:\\fork"),
        _user("b1", sid, "2026-12-02T09:00:00Z", "p9", cwd="C:\\fork"),
        _live(),
        _assistant("b2", sid, "2026-12-02T09:00:01Z", "m9", out=5, cwd="C:\\fork"),
    ]


def _write(path, records, mode="w"):
    with open(path, mode, encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r) + "\n")
    future = time.time() + 10
    os.utime(path, (future, future))


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = os.path.join(self.tmp, "t.db")
        self.root = os.path.join(self.tmp, "projects")
        self.proj = os.path.join(self.root, "C--work")
        os.makedirs(self.proj)
        init_db(self.db)

    def path(self, sid):
        return os.path.join(self.proj, f"{sid}.jsonl")

    def sessions_of(self, uuids):
        with sqlite3.connect(self.db) as c:
            ph = ",".join("?" * len(uuids))
            return dict(c.execute(
                f"SELECT uuid, session_id FROM messages WHERE uuid IN ({ph})", uuids))

    def assert_owned_by(self, owner, uuids=COPIED):
        self.assertEqual(self.sessions_of(uuids), {u: owner for u in uuids})

    def scan_in_order(self, first, second):
        """first/second: (sid, records). Scans after each write."""
        for sid, recs in (first, second):
            _write(self.path(sid), recs)
            scan_dir(self.root, self.db)


class OwnershipRuleTests(_Base):
    def test_new_style_fork_original_first(self):
        self.scan_in_order((ORIG, _original_records()), (FORK, _fork_records()))
        self.assert_owned_by(ORIG)
        self.assertEqual(self.sessions_of(["b1", "b2"]), {"b1": FORK, "b2": FORK})

    def test_new_style_fork_fork_first(self):
        self.scan_in_order((FORK, _fork_records()), (ORIG, _original_records()))
        self.assert_owned_by(ORIG)

    def test_old_fork_without_request_session_original_first(self):
        self.scan_in_order((ORIG, _original_records()),
                           (FORK, _fork_records(request=False)))
        self.assert_owned_by(ORIG)

    def test_old_fork_without_request_session_fork_first(self):
        self.scan_in_order((FORK, _fork_records(request=False)),
                           (ORIG, _original_records()))
        self.assert_owned_by(ORIG)

    def test_original_deleted_after_scan_fork_names_it(self):
        _write(self.path(ORIG), _original_records())
        scan_dir(self.root, self.db)
        os.remove(self.path(ORIG))
        _write(self.path(FORK), _fork_records())
        scan_dir(self.root, self.db)
        self.assert_owned_by(ORIG)

    def test_byte_copy_keeps_original_session(self):
        self.scan_in_order((ORIG, _original_records()),
                           (FORK, _fork_records(keep_sid=True)))
        self.assert_owned_by(ORIG)
        with sqlite3.connect(self.db) as c:
            n = c.execute(
                "SELECT COUNT(DISTINCT uuid) FROM message_sources GROUP BY uuid "
                "HAVING COUNT(DISTINCT record_session) > 1").fetchall()
        self.assertEqual(n, [], "a byte copy is not a conflict")

    def test_tie_goes_to_lowest_session_id_and_is_stable(self):
        # Neither file has uuid-less lines inside the block, no requestSessionId.
        # The "original" gets the higher id so the fallback is visible.
        orig = "zzzz-orig"
        self.scan_in_order((FORK, _fork_records(orig=orig, request=False)),
                           (orig, _original_records(sid=orig, interleaved=False)))
        low = min(orig, FORK)
        self.assertEqual(low, FORK)
        self.assert_owned_by(low)
        with sqlite3.connect(self.db) as c:
            fork_ownership.reconcile(c)
            c.commit()
        self.assert_owned_by(low)

    def test_tie_never_picks_a_byte_copy_file(self):
        # "0000-copy" sorts lowest but its records say they belong to ORIG.
        rows = [
            ("u1", ORIG, ORIG, None, 0), ("a1", ORIG, ORIG, None, 0),
            ("u1", FORK, FORK, None, 0), ("a1", FORK, FORK, None, 0),
            ("u1", "0000-copy", ORIG, None, 0), ("a1", "0000-copy", ORIG, None, 0),
        ]
        self.assertEqual(fork_ownership._owner(rows), min(ORIG, FORK))

    def test_clear_scan_data_clears_message_sources(self):
        _write(self.path(ORIG), _original_records())
        scan_dir(self.root, self.db)
        clear_scan_data(self.db)
        with sqlite3.connect(self.db) as c:
            n = c.execute("SELECT COUNT(*) FROM message_sources").fetchone()[0]
        self.assertEqual(n, 0)

    def test_tool_calls_prompt_cwd_and_summaries_follow_the_owner(self):
        self.scan_in_order((ORIG, _original_records()), (FORK, _fork_records()))
        with sqlite3.connect(self.db) as c:
            tool_sid = c.execute(
                "SELECT session_id FROM tool_calls WHERE tool_use_id='tu1' "
                "AND tool_name='Read'").fetchone()[0]
            prompt, cwd = c.execute(
                "SELECT prompt_id, cwd FROM messages WHERE uuid='u1'").fetchone()
            out = dict(c.execute(
                "SELECT session_id, output_tokens FROM summary_sessions"))
        self.assertEqual(tool_sid, ORIG)
        self.assertEqual((prompt, cwd), ("p1", "C:\\work"))
        self.assertEqual(out, {ORIG: 30, FORK: 5})

    def test_appending_to_the_fork_does_not_flip_ownership(self):
        self.scan_in_order((ORIG, _original_records()), (FORK, _fork_records()))
        _write(self.path(FORK), [
            _user("b3", FORK, "2026-12-02T09:05:00Z", "p10"),
            _assistant("b4", FORK, "2026-12-02T09:05:01Z", "m10", out=7),
        ], mode="a")
        scan_dir(self.root, self.db)
        self.assert_owned_by(ORIG)
        self.assertEqual(self.sessions_of(["b3", "b4"]), {"b3": FORK, "b4": FORK})


class BackfillTests(_Base):
    def _simulate_pre_update_db(self):
        """Scan both files, then make the DB look like an older version wrote
        it: no message_sources table, copies owned by the fork."""
        self.scan_in_order((ORIG, _original_records()), (FORK, _fork_records()))
        with sqlite3.connect(self.db) as c:
            c.execute("DROP TABLE message_sources")
            ph = ",".join("?" * len(COPIED))
            c.execute(f"UPDATE messages SET session_id=? WHERE uuid IN ({ph})",
                      [FORK, *COPIED])
            c.execute(f"UPDATE tool_calls SET session_id=? WHERE message_uuid IN ({ph})",
                      [FORK, *COPIED])
            c.execute("DELETE FROM settings")
            c.commit()

    def _counts(self):
        with sqlite3.connect(self.db) as c:
            return tuple(c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                         for t in ("messages", "tool_calls", "files"))

    def test_migration_on_db_with_data_sets_flag_and_keeps_rows(self):
        self._simulate_pre_update_db()
        before = self._counts()
        init_db(self.db)
        self.assertEqual(self._counts(), before)
        self.assertEqual(get_setting(self.db, FORK_OWNERSHIP_BACKFILL_KEY), "pending")
        with sqlite3.connect(self.db) as c:
            self.assertIsNotNone(c.execute(
                "SELECT 1 FROM sqlite_master WHERE name='message_sources'").fetchone())

    def test_fresh_db_gets_no_flag(self):
        self.assertIsNone(get_setting(self.db, FORK_OWNERSHIP_BACKFILL_KEY))

    def test_next_scan_fixes_old_attribution_and_clears_flag(self):
        self._simulate_pre_update_db()
        init_db(self.db)
        self.assert_owned_by(FORK)
        scan_dir(self.root, self.db)
        self.assert_owned_by(ORIG)
        self.assertIsNone(get_setting(self.db, FORK_OWNERSHIP_BACKFILL_KEY))
        with sqlite3.connect(self.db) as c:
            out = dict(c.execute(
                "SELECT session_id, output_tokens FROM summary_sessions"))
        self.assertEqual(out, {ORIG: 30, FORK: 5})

    def test_failed_backfill_keeps_flag(self):
        self._simulate_pre_update_db()
        init_db(self.db)
        with mock.patch.object(fork_ownership, "reconcile",
                               side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                scan_dir(self.root, self.db)
        self.assertEqual(get_setting(self.db, FORK_OWNERSHIP_BACKFILL_KEY), "pending")
        scan_dir(self.root, self.db)
        self.assert_owned_by(ORIG)
        self.assertIsNone(get_setting(self.db, FORK_OWNERSHIP_BACKFILL_KEY))


class AgentLinkBackfillOnScanTests(_Base):
    """The v0.9.1 dispatch-link backfill runs on the next scan by itself."""

    def _seed(self):
        _write(self.path("s9"), [
            _assistant("a9", "s9", "2026-12-09T00:00:00Z", "m9"),
            {"type": "user", "uuid": "u9", "sessionId": "s9",
             "timestamp": "2026-12-09T00:00:01Z", "isSidechain": False,
             "toolUseResult": {"agentId": "agent-9"},
             "message": {"role": "user", "content": [
                 {"type": "tool_result", "tool_use_id": "tu9", "content": "done"}]}},
        ])
        scan_dir(self.root, self.db)
        with sqlite3.connect(self.db) as c:
            # Pretend an older scanner wrote these rows: the dispatch has no link.
            c.execute(
                "INSERT INTO tool_calls (message_uuid, session_id, project_slug, "
                "tool_name, target, timestamp, tool_use_id) VALUES "
                "('a9', 's9', 'C--work', 'Agent', 'worker', '2026-12-09T00:00:00Z', 'tu9')")
            c.execute("UPDATE tool_calls SET agent_id=NULL")
            c.commit()

    def _link(self):
        with sqlite3.connect(self.db) as c:
            return c.execute(
                "SELECT agent_id FROM tool_calls WHERE tool_name='_tool_result' "
                "AND tool_use_id='tu9'").fetchone()[0]

    def test_pending_flag_relinks_on_scan_and_clears(self):
        self._seed()
        set_setting(self.db, AGENT_LINK_BACKFILL_KEY, "pending")
        scan_dir(self.root, self.db)
        self.assertEqual(self._link(), "agent-9")
        self.assertIsNone(get_setting(self.db, AGENT_LINK_BACKFILL_KEY))

    def test_no_flag_no_reread(self):
        self._seed()
        scan_dir(self.root, self.db)
        self.assertIsNone(self._link())


if __name__ == "__main__":
    unittest.main()
