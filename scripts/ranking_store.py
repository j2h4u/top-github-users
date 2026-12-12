"""Private durable observations and complete report snapshots."""

import fcntl
import json
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

from ranking_types import ApiUser, ObservedUser, Period, Profile, RankingUser, SnapshotMetadata, UnavailableUser

DATABASE = Path("data/rankings.sqlite3")
_write_lock = threading.Lock()

ObservationRow = tuple[int, str, float, int, int, str]
SnapshotObservationRow = tuple[int, int, str, str, str]
MemberRow = tuple[str, str, str, int | None, int | None, str | None, float | None]


def connect() -> sqlite3.Connection:
    DATABASE.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not DATABASE.exists():
        DATABASE.touch(mode=0o600, exist_ok=True)
    DATABASE.chmod(0o600)
    connection = sqlite3.connect(DATABASE, timeout=30)
    connection.execute("PRAGMA foreign_keys=ON")
    connection.execute("PRAGMA journal_mode=WAL")
    connection.executescript("""
        CREATE TABLE IF NOT EXISTS responses (
            key TEXT PRIMARY KEY, fetched_at REAL NOT NULL, data TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS observations (
            id INTEGER PRIMARY KEY, scope TEXT NOT NULL, user_id TEXT NOT NULL, login TEXT NOT NULL,
            period_from TEXT NOT NULL, period_to TEXT NOT NULL, fetched_at REAL NOT NULL,
            total INTEGER NOT NULL CHECK(total >= 0),
            restricted INTEGER NOT NULL CHECK(restricted BETWEEN 0 AND total));
        CREATE INDEX IF NOT EXISTS observation_lookup
            ON observations(scope, period_from, period_to, user_id, fetched_at DESC);
        CREATE TABLE IF NOT EXISTS snapshots (
            id INTEGER PRIMARY KEY, period_from TEXT NOT NULL, period_to TEXT NOT NULL,
            generated_at TEXT NOT NULL, metadata TEXT NOT NULL,
            UNIQUE(period_from, period_to));
        CREATE TABLE IF NOT EXISTS members (
            snapshot_id INTEGER NOT NULL REFERENCES snapshots(id) ON DELETE CASCADE,
            position INTEGER NOT NULL, login TEXT NOT NULL COLLATE NOCASE,
            profile TEXT NOT NULL, observation_id INTEGER REFERENCES observations(id),
            status TEXT NOT NULL CHECK(status IN ('ok', 'unavailable')),
            PRIMARY KEY(snapshot_id, login), UNIQUE(snapshot_id, position),
            CHECK((status = 'ok') = (observation_id IS NOT NULL)));
    """)
    return connection


def _period_closed_at(period_to: str) -> float:
    parsed = datetime.fromisoformat(period_to)
    utc_value = parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    return (utc_value.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)).timestamp()


def validate_counts(total: int, restricted: int) -> None:
    if type(total) is not int or type(restricted) is not int or not 0 <= restricted <= total:
        raise ValueError("Inconsistent contribution counts")


def save_observations(scope: str, period: Period, users: list[ApiUser]) -> dict[str, int]:
    saved: dict[str, int] = {}
    with _write_lock, closing(connect()) as connection, connection:
        for user in users:
            counts = user["contributionsCollection"]
            total = counts["contributionCalendar"]["totalContributions"]
            restricted = counts["restrictedContributionsCount"]
            validate_counts(total, restricted)
            cursor = connection.execute(
                """INSERT INTO observations
                (scope, user_id, login, period_from, period_to, fetched_at, total, restricted)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (scope, user["id"], user["login"], period["from"], period["to"], time.time(), total, restricted),
            )
            if cursor.lastrowid is None:
                raise RuntimeError("SQLite did not return the saved observation ID")
            saved[user["id"]] = cursor.lastrowid
    return saved


def read_response_cache(key: str, ttl: float | None, *, now: float | None = None) -> dict[str, object] | None:
    current_time = time.time() if now is None else now
    with _write_lock, closing(connect()) as connection:
        row = cast(
            tuple[float, str] | None,
            connection.execute("SELECT fetched_at, data FROM responses WHERE key = ?", (key,)).fetchone(),
        )
    if row is not None and (ttl is None or 0 <= current_time - row[0] < ttl):
        return {**cast(dict[str, object], json.loads(row[1])), "_fetchedAt": row[0]}
    return None


def write_response_cache(
    entries: dict[str, dict[str, object]], *, now: float | None = None, retention_seconds: float = 86400
) -> None:
    current_time = time.time() if now is None else now
    with _write_lock, closing(connect()) as connection, connection:
        connection.execute("DELETE FROM responses WHERE fetched_at < ?", (current_time - retention_seconds,))
        connection.executemany(
            "INSERT OR REPLACE INTO responses VALUES (?, ?, ?)",
            [(key, current_time, json.dumps(data, separators=(",", ":"))) for key, data in entries.items()],
        )


@contextmanager
def exclusive_lock() -> Iterator[None]:
    with closing(connect()):
        pass
    with DATABASE.open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def cached_observations(
    scope: str,
    profiles: list[Profile],
    period: Period,
    ttl: float | None,
    *,
    reuse_snapshot: bool = False,
) -> dict[str, ObservedUser]:
    identifiers = [profile["id"] for profile in profiles]
    rows: list[ObservationRow] = []
    snapshot_filter = "AND id IN (SELECT observation_id FROM members)" if reuse_snapshot else ""
    with closing(connect()) as connection:
        batch_size = connection.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER) - 3
        for start in range(0, len(identifiers), batch_size):
            batch = identifiers[start : start + batch_size]
            placeholders = ",".join("?" for _ in batch)
            batch_rows = connection.execute(
                f"""SELECT id, user_id, fetched_at, total, restricted, login
                FROM observations WHERE scope=? AND period_from=? AND period_to=?
                AND user_id IN ({placeholders}) {snapshot_filter} ORDER BY fetched_at, id""",
                (scope, period["from"], period["to"], *batch),
            ).fetchall()
            rows.extend(cast(list[ObservationRow], batch_rows))
    closed_at = _period_closed_at(period["to"])
    now = time.time()
    by_id = {
        user_id: (identifier, total, restricted, login, fetched)
        for identifier, user_id, fetched, total, restricted, login in rows
        if reuse_snapshot or (now >= fetched and (fetched >= closed_at if ttl is None else now - fetched < ttl))
    }
    return {
        profile["login"].lower(): cast(
            ObservedUser,
            {
                **profile,
                "login": by_id[profile["id"]][3]
                if by_id[profile["id"]][4] > profile.get("_profileFetchedAt", now)
                else profile["login"],
                "_observation": by_id[profile["id"]][0],
                "totalContributions": by_id[profile["id"]][1],
                "restrictedContributionsCount": by_id[profile["id"]][2],
            },
        )
        for profile in profiles
        if profile["id"] in by_id
    }


def save_snapshot(metadata: SnapshotMetadata) -> None:
    users = metadata["users"]
    extra = {
        key: value
        for key, value in metadata.items()
        if key not in ("from", "to", "generatedAt", "users", "missingUsers", "unavailableUsers")
    }
    with _write_lock, closing(connect()) as connection, connection:
        cursor = connection.execute(
            """INSERT INTO snapshots (period_from, period_to, generated_at, metadata)
            VALUES (?, ?, ?, ?) ON CONFLICT(period_from, period_to) DO UPDATE SET
            generated_at=excluded.generated_at, metadata=excluded.metadata RETURNING id""",
            (metadata["from"], metadata["to"], metadata["generatedAt"], json.dumps(extra, ensure_ascii=False)),
        )
        snapshot_row = cast(tuple[int] | None, cursor.fetchone())
        if snapshot_row is None:
            raise RuntimeError("SQLite did not return the saved snapshot ID")
        snapshot = snapshot_row[0]
        connection.execute("DELETE FROM members WHERE snapshot_id=?", (snapshot,))
        for position, user in enumerate(users):
            if "_observation" not in user:
                raise ValueError("Snapshot user is missing its saved observation ID")
            observation = cast(
                SnapshotObservationRow | None,
                connection.execute(
                    """SELECT total, restricted, period_from, period_to, user_id
                    FROM observations WHERE id=?""",
                    (user["_observation"],),
                ).fetchone(),
            )
            if observation is None or observation[:4] != (
                user["totalContributions"],
                user["restrictedContributionsCount"],
                metadata["from"],
                metadata["to"],
            ):
                raise ValueError("Snapshot does not match its saved observation")
            if user["id"] != observation[4]:
                raise ValueError("Snapshot identity does not match its saved observation")
            profile = {
                key: value
                for key, value in user.items()
                if key
                not in (
                    "_observation",
                    "_profileFetchedAt",
                    "totalContributions",
                    "restrictedContributionsCount",
                    "login",
                    "id",
                )
            }
            connection.execute(
                "INSERT INTO members VALUES (?, ?, ?, ?, ?, ?)",
                (
                    snapshot,
                    position,
                    user["login"],
                    json.dumps(profile, ensure_ascii=False),
                    user["_observation"],
                    "ok",
                ),
            )
        unavailable = metadata.get("unavailableUsers", [])
        for position, user in enumerate(unavailable, len(users)):
            profile = {key: value for key, value in user.items() if key not in ("login", "_profileFetchedAt")}
            connection.execute(
                "INSERT INTO members VALUES (?, ?, ?, ?, NULL, ?)",
                (snapshot, position, user["login"], json.dumps(profile, ensure_ascii=False), "unavailable"),
            )
        connection.execute("""DELETE FROM observations WHERE id NOT IN (
            SELECT MAX(id) FROM observations GROUP BY scope, user_id, period_from, period_to
            UNION SELECT observation_id FROM members WHERE observation_id IS NOT NULL)""")


def load_snapshots(period: Period | None = None) -> list[SnapshotMetadata]:
    # One read transaction keeps metadata and members from the same committed generation.
    with _write_lock, closing(connect()) as connection, connection:
        connection.execute("BEGIN")
        result: list[SnapshotMetadata] = []
        query, parameters = "SELECT * FROM snapshots", ()
        if period is not None:
            query += " WHERE period_from=? AND period_to=?"
            parameters = (period["from"], period["to"])
        query += " ORDER BY period_from, period_to"
        snapshots = cast(list[tuple[int, str, str, str, str]], connection.execute(query, parameters).fetchall())
        for identifier, start, end, generated, extra in snapshots:
            users: list[RankingUser] = []
            missing: list[str] = []
            unavailable: list[UnavailableUser] = []
            provisional = False
            closed_at = _period_closed_at(end)
            member_rows = cast(
                list[MemberRow],
                connection.execute(
                    """
                SELECT m.login, m.profile, m.status, o.total, o.restricted, o.user_id, o.fetched_at
                FROM members m LEFT JOIN observations o ON o.id=m.observation_id
                WHERE m.snapshot_id=? ORDER BY m.position""",
                    (identifier,),
                ).fetchall(),
            )
            for login, profile_json, status, total, restricted, user_id, fetched_at in member_rows:
                profile = cast(dict[str, object], json.loads(profile_json))
                if status == "unavailable":
                    missing.append(login)
                    unavailable.append(cast(UnavailableUser, {"login": login, **profile}))
                else:
                    if total is None or restricted is None or user_id is None or fetched_at is None:
                        raise ValueError("Saved member is missing its observation")
                    provisional |= fetched_at < closed_at
                    users.append(
                        cast(
                            RankingUser,
                            {
                                "login": login,
                                "id": user_id,
                                **profile,
                                "totalContributions": total,
                                "restrictedContributionsCount": restricted,
                            },
                        )
                    )
            metadata = cast(
                SnapshotMetadata,
                {
                    **cast(dict[str, object], json.loads(extra)),
                    "from": start,
                    "to": end,
                    "generatedAt": generated,
                    "users": users,
                    "countsProvisional": provisional,
                },
            )
            if missing:
                metadata["missingUsers"] = missing
            if unavailable:
                metadata["unavailableUsers"] = unavailable
            result.append(metadata)
        return result
