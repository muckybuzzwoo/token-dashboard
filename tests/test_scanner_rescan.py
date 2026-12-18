"""Re-scanning a JSONL file must not duplicate or lose rows.

When Claude Code writes the same `.jsonl` in place (log compaction, crash
recovery, or simply a touched mtime with the same content), the scanner
falls through to a full rescan from offset 0. Messages use INSERT OR REPLACE
on uuid so those rows stay correct, but tool_calls has no unique key and
INSERTs blindly — so every rescan inflates tool counts.
"""
import json
import os
import sqlite3
import tempfile
import time
import unittest

from token_dashboard.db import (
    AGENT_LINK_BACKFILL_KEY, get_setting, init_db, set_setting,
)
from token_dashboard.scanner import scan_dir, rescan_agent_targets


def _assistant_with_tool_use(uuid: str, msg_id: str, ts: str, output_tokens: int) -> dict:
    return {
        "type": "assistant",
        "uuid": uuid,
        "parentUuid": "u1",
        "sessionId": "s1",
        "timestamp": ts,
        "isSidechain": False,
        "message": {
            "id": msg_id,
            "model": "claude-opus-4-7",
            "content": [
                {"type": "tool_use", "id": "tu1", "name": "Read",
                 "input": {"file_path": "foo.py"}},
            ],
            "usage": {"input_tokens": 10, "output_tokens": output_tokens},
        },
    }


def _user_record() -> dict:
    return {
        "type": "user", "uuid": "u1", "sessionId": "s1",
        "timestamp": "2026-04-10T00:00:00Z", "isSidechain": False,
        "message": {"role": "user", "content": "hi"},
    }


def _write_jsonl(path: str, records) -> None:
    with open(path, "w", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r) + "\n")


class RescanIdempotencyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = os.path.join(self.tmp, "t.db")
        self.proj_root = os.path.join(self.tmp, "projects")
        self.proj_dir = os.path.join(self.proj_root, "C--work-sample")
        os.makedirs(self.proj_dir)
        init_db(self.db)

    def _jsonl_path(self) -> str:
        return os.path.join(self.proj_dir, "s1.jsonl")

    def _count_tools(self) -> int:
        with sqlite3.connect(self.db) as c:
            return c.execute(
                "SELECT COUNT(*) FROM tool_calls WHERE tool_name='Read'"
            ).fetchone()[0]

    def test_partial_line_at_eof_is_not_skipped_on_next_scan(self):
        """A record mid-flush (no trailing newline yet) must be picked up
        on the next scan once the line completes — we cannot advance the
        byte offset past a line we haven't successfully parsed."""
        path = self._jsonl_path()

        # Scan 1: complete record A, then a partial line for record B with no
        # trailing newline (simulating Claude Code mid-flush).
        rec_a = _assistant_with_tool_use("a1", "msg_A", "2026-04-10T00:00:01Z", 10)
        partial_b = json.dumps(
            _assistant_with_tool_use("a2", "msg_B", "2026-04-10T00:00:02Z", 20)
        )
        half = len(partial_b) // 2
        with open(path, "w", encoding="utf-8") as f:
            f.write(json.dumps(_user_record()) + "\n")
            f.write(json.dumps(rec_a) + "\n")
            f.write(partial_b[:half])  # truncated, no "\n"

        scan_dir(self.proj_root, self.db)

        with sqlite3.connect(self.db) as c:
            uuids_after_scan1 = sorted(
                r[0] for r in c.execute("SELECT uuid FROM messages")
            )
        self.assertEqual(
            uuids_after_scan1, ["a1", "u1"],
            "partial line must be skipped on first scan (JSON decode fails)",
        )

        # Scan 2: complete record B's line + append a brand-new record C.
        rec_c = _assistant_with_tool_use("a3", "msg_C", "2026-04-10T00:00:03Z", 30)
        with open(path, "a", encoding="utf-8") as f:
            f.write(partial_b[half:] + "\n")
            f.write(json.dumps(rec_c) + "\n")
        future = time.time() + 10
        os.utime(path, (future, future))

        scan_dir(self.proj_root, self.db)

        with sqlite3.connect(self.db) as c:
            uuids_after_scan2 = sorted(
                r[0] for r in c.execute("SELECT uuid FROM messages")
            )
        self.assertEqual(
            uuids_after_scan2, ["a1", "a2", "a3", "u1"],
            "record whose line was partial on scan 1 must be loaded on scan 2",
        )

    def test_rescan_with_same_content_does_not_duplicate_tool_calls(self):
        """Full rescan (mtime changed, content unchanged) must not grow tool_calls."""
        _write_jsonl(self._jsonl_path(), [
            _user_record(),
            _assistant_with_tool_use("a1", "msg_X", "2026-04-10T00:00:01Z", 42),
        ])

        scan_dir(self.proj_root, self.db)
        self.assertEqual(self._count_tools(), 1, "first scan inserts one tool_call")

        # Force mtime to move forward without changing content — triggers a
        # full rescan from offset 0 (the scan_dir "else" branch).
        future = time.time() + 10
        os.utime(self._jsonl_path(), (future, future))

        n2 = scan_dir(self.proj_root, self.db)
        self.assertEqual(
            n2["messages"], 0,
            "mtime-only changes with the same byte size should not reparse the file",
        )
        self.assertEqual(
            self._count_tools(), 1,
            "rescan must not duplicate tool_calls — INSERT needs to clear per-message first",
        )


class RescanAgentTargetsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = os.path.join(self.tmp, "t.db")
        self.proj_root = os.path.join(self.tmp, "projects")
        os.makedirs(self.proj_root)
        init_db(self.db)

    def test_links_session_to_file_regardless_of_path_separator(self):
        # rescan_agent_targets links a session to its JSONL by filename. files.path
        # is stored OS-native, so on Windows it carries "\" separators; the old
        # "%/{sid}.jsonl" LIKE never matched a backslash path, so the file was
        # silently not reset. Store a Windows-style path so this is deterministic
        # on any OS.
        sid = "sess-abc"
        win_path = f"C:\\proj\\{sid}.jsonl"
        with sqlite3.connect(self.db) as c:
            c.execute(
                "INSERT INTO files (path, mtime, bytes_read, scanned_at) VALUES (?, 1, 500, 1)",
                (win_path,),
            )
            c.execute(
                "INSERT INTO tool_calls (message_uuid, session_id, project_slug, tool_name, target, timestamp) "
                "VALUES ('m1', ?, 'p', 'Agent', NULL, '2026-04-10T00:00:00Z')",
                (sid,),
            )
            c.commit()

        result = rescan_agent_targets(self.db, self.proj_root)

        self.assertEqual(result["files_reset"], 1)
        with sqlite3.connect(self.db) as c:
            self.assertEqual(
                c.execute("SELECT bytes_read FROM files WHERE path=?", (win_path,)).fetchone()[0],
                0,
            )

    def _seed_agent_call(self, sid, linked_agent_id):
        path = os.path.join(self.proj_root, f"{sid}.jsonl")
        with sqlite3.connect(self.db) as c:
            c.execute(
                "INSERT INTO files (path, mtime, bytes_read, scanned_at) VALUES (?, 1, 500, 1)",
                (path,),
            )
            c.execute(
                "INSERT INTO tool_calls (message_uuid, session_id, project_slug, tool_name, "
                "target, timestamp, tool_use_id) "
                "VALUES ('m1', ?, 'p', 'Agent', 'worker', '2026-12-09T00:00:00Z', 'tu-' || ?)",
                (sid, sid),
            )
            c.execute(
                "INSERT INTO tool_calls (message_uuid, session_id, project_slug, tool_name, "
                "target, timestamp, tool_use_id, agent_id) "
                "VALUES ('r1', ?, 'p', '_tool_result', 'tu-' || ?, '2026-12-09T00:00:01Z', "
                "'tu-' || ?, ?)",
                (sid, sid, sid, linked_agent_id),
            )
            c.commit()
        return path

    def test_resets_session_whose_agent_call_lacks_the_exact_link(self):
        path = self._seed_agent_call("sess-unlinked", None)
        set_setting(self.db, AGENT_LINK_BACKFILL_KEY, "pending")
        result = rescan_agent_targets(self.db, self.proj_root)
        self.assertEqual(result["files_reset"], 1)
        with sqlite3.connect(self.db) as c:
            self.assertEqual(
                c.execute("SELECT bytes_read FROM files WHERE path=?", (path,)).fetchone()[0], 0,
            )

    def test_skips_session_whose_agent_call_is_linked(self):
        self._seed_agent_call("sess-linked", "agent-1")
        set_setting(self.db, AGENT_LINK_BACKFILL_KEY, "pending")
        result = rescan_agent_targets(self.db, self.proj_root)
        self.assertEqual(result["files_reset"], 0)

    def test_link_backfill_runs_once(self):
        """Transcripts from before ~June 2026 never carry the link. They must not
        be re-read on every run: the backfill clears its pending flag."""
        self._seed_agent_call("sess-old", None)
        set_setting(self.db, AGENT_LINK_BACKFILL_KEY, "pending")
        self.assertEqual(rescan_agent_targets(self.db, self.proj_root)["files_reset"], 1)
        self.assertIsNone(get_setting(self.db, AGENT_LINK_BACKFILL_KEY))
        self.assertEqual(rescan_agent_targets(self.db, self.proj_root)["files_reset"], 0)

    def test_no_link_backfill_without_pending_flag(self):
        """A DB that had the column from the start was scanned with the link,
        so an unlinked call there just has no link to find."""
        self._seed_agent_call("sess-fresh", None)
        self.assertEqual(rescan_agent_targets(self.db, self.proj_root)["files_reset"], 0)

    def test_resets_the_sessions_subagent_files_too(self):
        """Nested dispatches live in <session>/subagents/agent-<id>.jsonl, so
        resetting only <session>.jsonl would never link them."""
        main = self._seed_agent_call("sess-nested", None)
        sub = os.path.join(self.proj_root, "sess-nested", "subagents", "agent-a1.jsonl")
        other = os.path.join(self.proj_root, "sess-other", "subagents", "agent-b2.jsonl")
        with sqlite3.connect(self.db) as c:
            for p in (sub, other):
                c.execute(
                    "INSERT INTO files (path, mtime, bytes_read, scanned_at) VALUES (?, 1, 500, 1)",
                    (p,),
                )
            c.commit()
        set_setting(self.db, AGENT_LINK_BACKFILL_KEY, "pending")
        result = rescan_agent_targets(self.db, self.proj_root)
        self.assertEqual(result["files_reset"], 2)
        with sqlite3.connect(self.db) as c:
            got = dict(c.execute("SELECT path, bytes_read FROM files"))
        self.assertEqual(got[main], 0)
        self.assertEqual(got[sub], 0)
        self.assertEqual(got[other], 500)

    def test_target_backfill_does_not_reset_subagent_files(self):
        """Agent rows without a subagent_type are re-read on every run (they
        can stay NULL for good); that must not drag their subagent files in."""
        sid = "sess-notarget"
        main = os.path.join(self.proj_root, f"{sid}.jsonl")
        sub = os.path.join(self.proj_root, sid, "subagents", "agent-c3.jsonl")
        with sqlite3.connect(self.db) as c:
            for p in (main, sub):
                c.execute(
                    "INSERT INTO files (path, mtime, bytes_read, scanned_at) VALUES (?, 1, 500, 1)",
                    (p,),
                )
            c.execute(
                "INSERT INTO tool_calls (message_uuid, session_id, project_slug, tool_name, "
                "target, timestamp) VALUES ('m1', ?, 'p', 'Agent', NULL, '2026-04-10T00:00:00Z')",
                (sid,),
            )
            c.commit()
        self.assertEqual(rescan_agent_targets(self.db, self.proj_root)["files_reset"], 1)
        with sqlite3.connect(self.db) as c:
            self.assertEqual(
                c.execute("SELECT bytes_read FROM files WHERE path=?", (sub,)).fetchone()[0], 500,
            )

    def test_scan_stores_agent_id_end_to_end(self):
        proj = os.path.join(self.proj_root, "C--work")
        os.makedirs(proj)
        _write_jsonl(os.path.join(proj, "s9.jsonl"), [
            {"type": "assistant", "uuid": "a1", "sessionId": "s9",
             "timestamp": "2026-12-09T00:00:00Z", "isSidechain": False,
             "message": {"id": "m1", "model": "claude-opus-5-5",
                         "usage": {"input_tokens": 1, "output_tokens": 1},
                         "content": [{"type": "tool_use", "id": "tu9", "name": "Agent",
                                      "input": {"subagent_type": "worker"}}]}},
            {"type": "user", "uuid": "u9", "sessionId": "s9",
             "timestamp": "2026-12-09T00:00:01Z", "isSidechain": False,
             "toolUseResult": {"agentId": "agent-9"},
             "message": {"role": "user", "content": [
                 {"type": "tool_result", "tool_use_id": "tu9", "content": "done"}]}},
        ])
        scan_dir(self.proj_root, self.db)
        with sqlite3.connect(self.db) as c:
            row = c.execute(
                "SELECT agent_id FROM tool_calls WHERE tool_name='_tool_result' "
                "AND tool_use_id='tu9'"
            ).fetchone()
        self.assertEqual(row[0], "agent-9")


if __name__ == "__main__":
    unittest.main()
