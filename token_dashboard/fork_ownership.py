"""Give forked history back to the session it was copied from.

A fork (``--fork-session``, ``/branch``) copies earlier records into a new
transcript: same uuids, the fork's own ``sessionId``. ``messages.uuid`` is the
primary key, so the scanner keeps only one copy, from whichever file it read
last. ``message_sources`` keeps every copy; ``reconcile`` picks the owner per
group of uuids that share the same set of transcripts and moves the
``messages`` / ``tool_calls`` rows there.

Rule, per group (measured on real transcripts, see
``.claude-bw/plans/fork-session-ownership.md``):

1. The copies name exactly one session through ``requestSessionId``: that
   session owns the group. Works even after the original file is deleted,
   as long as it was scanned once.
2. Else, among files whose records carry the file's own ``sessionId``, the
   one with the most uuid-less lines (``api-request``, ``queue-operation``,
   ...) inside the group's block. The original has live lines between its
   records; the copy is one contiguous block.
3. Else the lowest session id, so the result never depends on scan order.

These markers are observed Claude Code behaviour, not documented.
"""
from __future__ import annotations

from typing import Dict, Iterable, List, Optional, Set, Tuple

_CHUNK = 500

_CONFLICTS = (
    "SELECT uuid FROM message_sources {where} "
    "GROUP BY uuid HAVING COUNT(DISTINCT record_session) > 1"
)


def _temp_set(conn, name: str, values: Iterable[str]) -> None:
    # name is an internal constant, never user input.
    conn.execute(f"CREATE TEMP TABLE IF NOT EXISTS {name} (v TEXT PRIMARY KEY)")
    conn.execute(f"DELETE FROM {name}")
    conn.executemany(f"INSERT OR IGNORE INTO {name} (v) VALUES (?)", ((v,) for v in values))


def _conflicting_uuids(conn, touched: Optional[Iterable[str]]) -> List[str]:
    if touched is None:
        return [r[0] for r in conn.execute(_CONFLICTS.format(where=""))]
    _temp_set(conn, "_fo_touched", touched)
    # Widen to every conflict in the transcripts the touched conflicts live in,
    # so a group is always judged as a whole.
    files = [r[0] for r in conn.execute(
        "SELECT DISTINCT file_session FROM message_sources WHERE uuid IN ("
        + _CONFLICTS.format(where="WHERE uuid IN (SELECT v FROM _fo_touched)") + ")"
    )]
    if not files:
        return []
    _temp_set(conn, "_fo_files", files)
    return [r[0] for r in conn.execute(_CONFLICTS.format(
        where="WHERE uuid IN (SELECT uuid FROM message_sources "
              "WHERE file_session IN (SELECT v FROM _fo_files))"
    ))]


def _owner(rows: List[tuple]) -> str:
    """rows: (uuid, file_session, record_session, request_session, live_before)
    for every copy of every uuid in one group."""
    named = {r[3] for r in rows if r[3]}
    if len(named) == 1:
        return next(iter(named))
    by_file: Dict[str, List[tuple]] = {}
    for r in rows:
        by_file.setdefault(r[1], []).append(r)
    scores = {
        f: max(r[4] for r in rs) - min(r[4] for r in rs)
        for f, rs in by_file.items()
        if all(r[2] == f for r in rs)
    }
    if scores:
        best = max(scores.values())
        winners = [f for f, s in scores.items() if s == best]
        if best > 0 and len(winners) == 1:
            return winners[0]
        # Only a file whose records name it may win the tie; a byte copy
        # (records carry another session's id) never does.
        return min(scores)
    return min(r[2] for r in rows)


def reconcile(conn, touched: Optional[Iterable[str]] = None) -> Tuple[Set[str], Set[str]]:
    """Move forked copies to their owning session.

    ``touched``: uuids written by the current scan, or ``None`` for a full
    pass. Returns ``(sessions, days)`` whose summaries must be rebuilt: the
    old and new owner of every moved row and the days those rows fall on.
    """
    uuids = _conflicting_uuids(conn, touched)
    if not uuids:
        return set(), set()

    sources: Dict[str, List[tuple]] = {}
    for i in range(0, len(uuids), _CHUNK):
        slab = uuids[i:i + _CHUNK]
        ph = ",".join("?" * len(slab))
        for r in conn.execute(
            "SELECT uuid, file_session, record_session, request_session, live_before, "
            f"prompt_id, cwd, project_slug FROM message_sources WHERE uuid IN ({ph})",
            slab,
        ):
            sources.setdefault(r[0], []).append(tuple(r))

    groups: Dict[frozenset, List[str]] = {}
    for u, rows in sources.items():
        groups.setdefault(frozenset(r[1] for r in rows), []).append(u)

    owner_of: Dict[str, str] = {}
    for members in groups.values():
        owner = _owner([r for u in members for r in sources[u]])
        for u in members:
            owner_of[u] = owner

    sessions: Set[str] = set()
    days: Set[str] = set()
    items = sorted(owner_of.items())
    for i in range(0, len(items), _CHUNK):
        slab = items[i:i + _CHUNK]
        ph = ",".join("?" * len(slab))
        current = {r[0]: (r[1], r[2]) for r in conn.execute(
            "SELECT uuid, session_id, substr(timestamp, 1, 10) "
            f"FROM messages WHERE uuid IN ({ph})",
            [u for u, _ in slab],
        )}
        for u, owner in slab:
            if u not in current or current[u][0] == owner:
                continue
            old_session, day = current[u]
            src = next((r for r in sources[u] if r[1] == owner), None)
            if src is not None:
                conn.execute(
                    "UPDATE messages SET session_id = ?, prompt_id = ?, cwd = ?, "
                    "project_slug = ? WHERE uuid = ?",
                    (owner, src[5], src[6], src[7], u),
                )
                conn.execute(
                    "UPDATE tool_calls SET session_id = ?, project_slug = ? "
                    "WHERE message_uuid = ?",
                    (owner, src[7], u),
                )
            else:
                # Owner's transcript was never scanned with message_sources:
                # keep the row's own prompt/cwd/project.
                conn.execute("UPDATE messages SET session_id = ? WHERE uuid = ?", (owner, u))
                conn.execute(
                    "UPDATE tool_calls SET session_id = ? WHERE message_uuid = ?", (owner, u),
                )
            sessions.update((old_session, owner))
            if day:
                days.add(day)
    return sessions, days
