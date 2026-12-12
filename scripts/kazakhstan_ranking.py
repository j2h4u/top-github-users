"""Contribution rankings for inclusive UTC calendar dates; standard library only."""

import argparse
import concurrent.futures
import datetime
import hashlib
import http.client
import json
import math
import os
import tempfile
import threading
import time
import urllib.error
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, fields, replace
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import cast

import ranking_store as store
from ranking_types import (
    ApiUser,
    CliArguments,
    Config,
    GraphQLError,
    GraphQLResponse,
    LocationConfig,
    MaximumSearchData,
    ObservedUser,
    Period,
    Profile,
    RankingUser,
    SearchData,
    SnapshotMetadata,
    UnavailableUser,
)

FIELDS = """id login
contributionsCollection(from: $from, to: $to) {
  contributionCalendar { totalContributions }
  restrictedContributionsCount
}"""
refresh_cache = False
API_ATTEMPTS = 5
HTTP_OK_MIN = 200
HTTP_OK_MAX = 299
HTTP_FORBIDDEN = 403
HTTP_TOO_MANY_REQUESTS = 429
SEARCH_RESULT_LIMIT = 1000
CONTRIBUTION_BATCH_SIZE = 25
LOW_RATE_LIMIT_THRESHOLD = 100
FEBRUARY = 2
LEAP_DAY = 29

_thread_local = threading.local()
_connections_lock = threading.Lock()
_open_connections: list[http.client.HTTPSConnection] = []


@dataclass(frozen=True)
class LimiterState:
    limit: int
    in_flight: int = 0
    success_streak: int = 0
    cooldown_until: float = 0.0

    @property
    def mode(self) -> str:
        if self.cooldown_until > 0:
            return "cooling_down"
        if self.in_flight >= self.limit:
            return "saturated"
        return "ready"


def can_acquire(state: LimiterState, now: float) -> tuple[bool, float]:
    if state.in_flight < state.limit and now >= state.cooldown_until:
        return True, 0.0
    return False, max(0.0, state.cooldown_until - now)


def limiter_on_acquire(state: LimiterState) -> LimiterState:
    return replace(state, in_flight=state.in_flight + 1)


def limiter_on_release(state: LimiterState) -> LimiterState:
    return replace(state, in_flight=max(0, state.in_flight - 1))


@dataclass(frozen=True)
class LimiterConfig:
    min_concurrency: int = 1
    max_concurrency: int = 3
    ramp_up_after: int = 10


def limiter_on_success(
    state: LimiterState,
    *,
    remaining: int | None,
    reset_delay: float,
    now: float,
    config: LimiterConfig,
) -> tuple[LimiterState, bool]:
    if remaining == 0:
        return (
            replace(
                state,
                limit=config.min_concurrency,
                success_streak=0,
                cooldown_until=max(state.cooldown_until, now + reset_delay),
            ),
            False,
        )
    if remaining is not None and remaining < LOW_RATE_LIMIT_THRESHOLD:
        return replace(state, success_streak=0), False
    if state.limit >= config.max_concurrency:
        return replace(state, success_streak=0), False
    streak = state.success_streak + 1
    if streak >= config.ramp_up_after and state.limit < config.max_concurrency:
        return replace(state, limit=state.limit + 1, success_streak=0), True
    return replace(state, success_streak=streak), False


def limiter_on_throttle(
    state: LimiterState, *, delay: float, limited: bool, now: float, min_concurrency: int
) -> LimiterState:
    limit = max(min_concurrency, state.limit // 2) if limited else state.limit
    streak = 0 if limited else state.success_streak
    return replace(state, limit=limit, success_streak=streak, cooldown_until=max(state.cooldown_until, now + delay))


class AdaptiveLimiter:
    """Thread-safe AIMD concurrency limiter driven by GitHub rate-limit headers."""

    def __init__(
        self,
        min_concurrency: int = 1,
        max_concurrency: int = 3,
        initial_concurrency: int = 2,
        ramp_up_after: int = 10,
    ) -> None:
        if not 1 <= min_concurrency <= initial_concurrency <= max_concurrency:
            raise ValueError("Invalid concurrency bounds")
        self.min_concurrency = min_concurrency
        self.max_concurrency = max_concurrency
        self.ramp_up_after = ramp_up_after
        self._config = LimiterConfig(min_concurrency, max_concurrency, ramp_up_after)
        self._state = LimiterState(limit=initial_concurrency)
        self._logged_wait_until = 0.0
        self._condition = threading.Condition()

    @property
    def limit(self) -> int:
        with self._condition:
            return self._state.limit

    @property
    def cooldown_until(self) -> float:
        with self._condition:
            return self._state.cooldown_until

    def reset(self, initial_concurrency: int = 2) -> None:
        clamped = max(self.min_concurrency, min(self.max_concurrency, initial_concurrency))
        with self._condition:
            self._state = LimiterState(limit=clamped)
            self._logged_wait_until = 0.0
            self._condition.notify_all()

    @contextmanager
    def slot(self) -> Iterator[None]:
        while True:
            should_log = False
            target_deadline = 0.0
            with self._condition:
                while self._state.in_flight >= self._state.limit:
                    self._condition.wait()
                now = time.time()
                ready, wait = can_acquire(self._state, now)
                if ready:
                    self._state = limiter_on_acquire(self._state)
                    break
                target_deadline = self._state.cooldown_until
                if target_deadline > self._logged_wait_until:
                    self._logged_wait_until = target_deadline
                    should_log = True
            if should_log:
                print(f"GitHub retry/limit; waiting {wait:.1f}s", flush=True)
            time.sleep(wait)
            with self._condition:
                if self._state.cooldown_until == target_deadline:
                    self._state = replace(self._state, cooldown_until=0.0)
        try:
            yield
        finally:
            with self._condition:
                self._state = limiter_on_release(self._state)
                self._condition.notify_all()

    def on_success(self, headers: Mapping[str, str]) -> None:
        remaining: int | None = None
        if "x-ratelimit-remaining" in headers:
            with suppress(ValueError):
                remaining = int(headers["x-ratelimit-remaining"])
        reset_delay = retry_delay(headers, 0, True) if remaining == 0 else 0.0
        with self._condition:
            self._state, woke = limiter_on_success(
                self._state,
                remaining=remaining,
                reset_delay=reset_delay,
                now=time.time(),
                config=self._config,
            )
            if woke:
                self._condition.notify_all()

    def on_throttle(self, delay: float, limited: bool) -> None:
        with self._condition:
            self._state = limiter_on_throttle(
                self._state,
                delay=delay,
                limited=limited,
                now=time.time(),
                min_concurrency=self.min_concurrency,
            )


limiter = AdaptiveLimiter()


def _get_connection() -> http.client.HTTPSConnection:
    connection = cast(http.client.HTTPSConnection | None, getattr(_thread_local, "connection", None))
    if connection is None:
        connection = http.client.HTTPSConnection("api.github.com", timeout=90)
        _thread_local.connection = connection
        with _connections_lock:
            _open_connections.append(connection)
    return connection


def _discard_connection() -> None:
    connection = cast(http.client.HTTPSConnection | None, getattr(_thread_local, "connection", None))
    if connection is not None:
        _thread_local.connection = None
        with _connections_lock, suppress(ValueError):
            _open_connections.remove(connection)
        with suppress(OSError):
            connection.close()


def close_connections() -> None:
    with _connections_lock:
        connections = list(_open_connections)
        _open_connections.clear()
    for connection in connections:
        with suppress(OSError):
            connection.close()
    _thread_local.connection = None


def _post_graphql(payload: bytes, headers: dict[str, str]) -> tuple[int, Mapping[str, str], bytes]:
    connection = _get_connection()
    connection.request("POST", "/graphql", body=payload, headers=headers)
    response = connection.getresponse()
    body = response.read()
    return response.status, cast(Mapping[str, str], response.headers), body


def cache_key(key: object) -> str:
    # Separate credentials can see different restricted contribution counts.
    scope = credential_scope()
    digest = hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()
    return scope + "/" + digest


def contribution_ttl(period: Period, *, today: datetime.date | None = None) -> int | None:
    current_day = datetime.datetime.now(datetime.UTC).date() if today is None else today
    parsed_to = datetime.datetime.fromisoformat(period["to"])
    end_date = (parsed_to.astimezone(datetime.UTC) if parsed_to.tzinfo is not None else parsed_to).date()
    historical = end_date < current_day
    return None if historical else 3600


def read_cache(key: str, ttl: int | None) -> dict[str, object] | None:
    if refresh_cache:
        return None
    return store.read_response_cache(key, ttl)


def write_cache(entries: dict[str, dict[str, object]]) -> None:
    store.write_response_cache(entries)


def api(query: str, variables: dict[str, str | None]) -> dict[str, object]:
    path = cache_key([query, variables])
    data = read_cache(path, 86400)
    if data is None:
        data = fetch_api(query, variables)
        write_cache({path: data})
        data = {**data, "_fetchedAt": time.time()}
    return data


def credential_scope() -> str:
    return hashlib.sha256(os.environ["GH_TOKEN"].encode()).hexdigest()


def cached_users(profiles: list[Profile], period: Period, reuse_snapshot: bool = False) -> dict[str, ObservedUser]:
    if refresh_cache:
        return {}
    return store.cached_observations(
        credential_scope(), profiles, period, contribution_ttl(period), reuse_snapshot=reuse_snapshot
    )


def validate_fetched_users(data: dict[str, object], profiles: list[Profile]) -> list[ApiUser]:
    valid: list[ApiUser] = []
    for index, profile in enumerate(profiles):
        alias = f"u{index}"
        if alias not in data:
            raise RuntimeError("GitHub omitted a requested account alias")
        user = cast(ApiUser | None, data[alias])
        if user is not None:
            if user.get("id") != profile["id"]:
                raise RuntimeError("GitHub returned a different account identity")
            if not isinstance(user.get("login"), str) or not user["login"]:
                raise RuntimeError("GitHub returned an account without a login")
            valid.append(user)
    return valid


def fetch_users(profiles: list[Profile], period: Period) -> dict[str, ObservedUser]:
    users = cached_users(profiles, period)
    missing = [profile for profile in profiles if profile["login"].lower() not in users]
    if not missing:
        return users
    fields = "\n".join(
        f"u{i}: node(id: {json.dumps(profile['id'])}) {{ ... on User {{ {FIELDS} }} }}"
        for i, profile in enumerate(missing)
    )
    try:
        data = fetch_api(
            "query($from: DateTime!, $to: DateTime!) { " + fields + " }", {"from": period["from"], "to": period["to"]}
        )
    except (RuntimeError, TimeoutError) as error:
        message = str(error).lower()
        splittable = isinstance(error, TimeoutError) or any(
            term in message
            for term in (
                "resource_limits_exceeded",
                "timeout",
                "timed out",
                "something went wrong",
                "http 502",
                "http 504",
            )
        )
        if not splittable or len(missing) == 1:
            raise
        middle = len(missing) // 2
        users.update(fetch_users(missing[:middle], period))
        users.update(fetch_users(missing[middle:], period))
        return users
    valid = validate_fetched_users(data, missing)
    saved = store.save_observations(credential_scope(), period, valid)
    for i, profile in enumerate(missing):
        user = cast(ApiUser | None, data[f"u{i}"])
        if user is not None:
            counts = user["contributionsCollection"]
            users[profile["login"].lower()] = {
                **profile,
                "login": user["login"],
                "_observation": saved[user["id"]],
                "totalContributions": counts["contributionCalendar"]["totalContributions"],
                "restrictedContributionsCount": counts["restrictedContributionsCount"],
            }
    return users


def retry_delay(headers: Mapping[str, str], attempt: int, limited: bool) -> float:
    delay = None
    if headers.get("Retry-After") is not None:
        try:
            delay = max(0, float(headers["Retry-After"]))
        except ValueError:
            with suppress(ValueError, TypeError, OverflowError):
                delay = max(0, parsedate_to_datetime(headers["Retry-After"]).timestamp() - time.time())
    if headers.get("x-ratelimit-remaining") == "0":
        with suppress(KeyError, ValueError):
            delay = max(delay or 0, float(headers["x-ratelimit-reset"]) - time.time() + 1)
    return max(0, delay) if delay is not None else (60 if limited else 2) * 2**attempt


def fetch_api(query: str, variables: dict[str, str | None]) -> dict[str, object]:
    payload = json.dumps({"query": query, "variables": variables}).encode()
    headers = {
        "Authorization": "Bearer " + os.environ["GH_TOKEN"],
        "Content-Type": "application/json",
        "User-Agent": "kazakhstan-ranking",
    }
    for attempt in range(API_ATTEMPTS):
        limited, response_headers = False, {}
        failure: object = None
        with limiter.slot():
            try:
                status, response_headers, body = _post_graphql(payload, headers)
                if not HTTP_OK_MIN <= status <= HTTP_OK_MAX:
                    limited = _http_status_retry_details(status, response_headers, body)
                    failure = f"HTTP {status}"
                else:
                    result = cast(GraphQLResponse, json.loads(body))
                    result_data, limited, failure = _graphql_response(result)
                    if result_data is not None:
                        limiter.on_success(response_headers)
                        return result_data
            except (
                urllib.error.URLError,
                TimeoutError,
                http.client.HTTPException,
                ConnectionError,
                OSError,
                json.JSONDecodeError,
                UnicodeDecodeError,
            ) as error:
                _discard_connection()
                failure = error
            if attempt == API_ATTEMPTS - 1:
                raise RuntimeError(f"GitHub request failed after five attempts: {failure}")
            limiter.on_throttle(retry_delay(response_headers, attempt, limited), limited)
    raise RuntimeError("GitHub request retry loop ended unexpectedly")


def _graphql_response(result: object) -> tuple[dict[str, object] | None, bool, str | None]:
    if not isinstance(result, dict):
        raise RuntimeError("GitHub returned a non-object JSON payload")
    typed_result = cast(GraphQLResponse, result)
    errors = typed_result.get("errors", [])
    if errors:
        message = json.dumps(errors)
        limited = (
            any(isinstance(error, dict) and error.get("type") == "RATE_LIMITED" for error in errors)
            or "rate limit" in message.lower()
        )
        data = typed_result.get("data")
        if not limited and _only_missing_alias_errors(errors, data):
            assert isinstance(data, dict)
            return data, False, message
        if not limited:
            if "timeout" in message.lower() or "something went wrong" in message.lower():
                return None, False, message
            raise RuntimeError(message)
        return None, True, message
    data = typed_result.get("data")
    if not isinstance(data, dict):
        raise RuntimeError("GitHub returned no data object")
    return data, False, None


def _only_missing_alias_errors(errors: list[GraphQLError], data: object) -> bool:
    if not isinstance(data, dict):
        return False
    for error in errors:
        path = error.get("path")
        if (
            error.get("type") != "NOT_FOUND"
            or path is None
            or len(path) != 1
            or not isinstance(path[0], str)
            or path[0] not in data
            or data[path[0]] is not None
        ):
            return False
    return True


def _http_status_retry_details(status: int, headers: Mapping[str, str], body: bytes) -> bool:
    if status in (HTTP_FORBIDDEN, HTTP_TOO_MANY_REQUESTS):
        text = body.decode("utf-8", errors="replace")
        limited = (
            status == HTTP_TOO_MANY_REQUESTS
            or headers.get("Retry-After") is not None
            or headers.get("x-ratelimit-remaining") == "0"
            or any(term in text.lower() for term in ("rate limit", "abuse", "temporarily"))
        )
        if not limited:
            raise RuntimeError(f"GitHub HTTP {status}: {text}")
        return limited
    if status not in (500, 502, 503, 504):
        raise RuntimeError(f"GitHub HTTP {status}: {body.decode('utf-8', errors='replace')}")
    return False


def _parse_period_dates(start_value: str, end_value: str) -> tuple[datetime.datetime, datetime.datetime]:
    try:
        start, end = (datetime.datetime.fromisoformat(value) for value in (start_value, end_value))
    except ValueError as error:
        raise ValueError("Invalid date: use YYYY-MM-DD, for example --from 2025-10-16 --to 2026-10-16") from error
    start, end = (
        value.replace(tzinfo=datetime.UTC) if value.tzinfo is None else value.astimezone(datetime.UTC)
        for value in (start, end)
    )
    start, end = (value.replace(hour=0, minute=0, second=0, microsecond=0) for value in (start, end))
    anniversary = start.replace(
        year=start.year + 1, day=28 if start.month == FEBRUARY and start.day == LEAP_DAY else start.day
    )
    if not start <= end <= anniversary:
        raise ValueError("Period must be ordered and at most one calendar year")
    if end.date() > datetime.datetime.now(datetime.UTC).date():
        raise ValueError("Period end must not be in the future")
    return start, end


def contribution_count(user: ObservedUser | RankingUser, metric: str) -> int:
    if metric == "visibleContributions":
        return user["totalContributions"] - user["restrictedContributionsCount"]
    if metric == "totalContributions":
        return user["totalContributions"]
    return user["restrictedContributionsCount"]


def result_directory(period: Period | SnapshotMetadata) -> Path:
    return Path("results") / (period["from"] + "--" + period["to"]).replace(":", "")


@dataclass(frozen=True)
class ReportFrontmatter:
    period: str = field(metadata={"label": "Period"})
    snapshot_completed: str = field(metadata={"label": "Collection completed"})
    accounts_fetched: int = field(metadata={"label": "Accounts included"})
    counts_provisional: bool = field(metadata={"label": "Last day may be incomplete"})
    unavailable_accounts: int = field(metadata={"label": "Accounts unavailable"})
    compared_to: str | None = field(default=None, metadata={"label": "Compared to"})

    def to_lines(self) -> list[str]:
        lines = ["---"]
        for schema_field in fields(self):
            value = cast(object, getattr(self, schema_field.name))
            label = cast(str, schema_field.metadata["label"])
            if schema_field.default is None:
                if value is None:
                    continue
                if type(value) is not str:
                    raise TypeError(f"Invalid frontmatter field {schema_field.name}: expected str")
            else:
                expected_type = cast(type[object], schema_field.type)
                if type(value) is not expected_type:
                    raise TypeError(f"Invalid frontmatter field {schema_field.name}: expected {expected_type.__name__}")
                if expected_type is int and type(value) is int and value < 0:
                    raise ValueError(f"Invalid frontmatter field {schema_field.name}: expected a nonnegative count")
                # JSON scalars are valid YAML and safely quote timestamps and special characters.
                if expected_type is bool:
                    value = "Yes" if value else "No"
            lines.append(f"{label}: {json.dumps(value, ensure_ascii=False)}")
        return [*lines, "---", ""]


def _period_label(metadata: SnapshotMetadata) -> str:
    return " — ".join(datetime.datetime.fromisoformat(metadata[key]).date().isoformat() for key in ("from", "to"))


def _ranked_users(users: list[RankingUser], metric: str) -> list[tuple[int, RankingUser]]:
    ranking = sorted(users, key=lambda u: (-contribution_count(u, metric), -u["followers"], u["login"].lower()))
    ranked: list[tuple[int, RankingUser]] = []
    previous = None
    current_rank = 0
    for position, user in enumerate(ranking, 1):
        count = contribution_count(user, metric)
        if count != previous:
            current_rank = position
        previous = count
        if count > 0:
            ranked.append((current_rank, user))
    return ranked


def _format_rank_change(current_rank: int, previous_rank: int | None) -> str:
    if previous_rank is None:
        return "NEW"
    delta = previous_rank - current_rank
    if delta > 0:
        return f"▲ {delta}"
    if delta < 0:
        return f"▼ {-delta}"
    return "—"


def build_report_files(metadata: SnapshotMetadata, previous: SnapshotMetadata | None = None) -> dict[str, str]:
    for user in metadata["users"]:
        store.validate_counts(user["totalContributions"], user["restrictedContributionsCount"])
    label = "Visible to acquisition viewer"
    parameters = ReportFrontmatter(
        period=_period_label(metadata),
        snapshot_completed=datetime.datetime.fromisoformat(metadata["generatedAt"])
        .astimezone(datetime.UTC)
        .strftime("%Y-%m-%d %H:%M:%S UTC"),
        accounts_fetched=len(metadata["users"]),
        counts_provisional=metadata.get("countsProvisional", False),
        unavailable_accounts=len(metadata.get("missingUsers", [])),
        compared_to=_period_label(previous) if previous is not None else None,
    )
    lines = [
        *parameters.to_lines(),
        "# Kazakhstan contribution rankings",
        "",
        "Both UTC dates are included. Counts reflect when each account was queried.",
        "Equal contribution counts share a rank. Counts are contributions, not only commits.",
        "Coverage is configured GitHub location search, not a census of Kazakhstan.",
        "The first metric is total minus restricted-detail counts. With an unrestricted or unknown observer, it may include private activity visible to that observer.",
        "Total includes disclosed restricted counts; undisclosed activity is unavailable.",
        "Locations and followers reflect collection time.",
        "",
    ]
    if metadata.get("missingUsers"):
        lines += ["Unavailable accounts: " + ", ".join(metadata.get("missingUsers", [])) + ".", ""]
    summary, reports = list(lines), {}
    for metric, title, filename in [
        ("visibleContributions", label, "visible-full.md"),
        ("totalContributions", "Total", "total-full.md"),
    ]:
        previous_ranks = (
            {user["id"]: rank for rank, user in _ranked_users(previous["users"], metric)}
            if previous is not None
            else None
        )
        if previous_ranks is not None:
            table = [
                f"| Rank | Change | User | {label} | Restricted detail | Total | Followers |",
                "| --- | --- | --- | --- | --- | --- | --- |",
            ]
        else:
            table = [
                f"| Rank | User | {label} | Restricted detail | Total | Followers |",
                "| --- | --- | --- | --- | --- | --- |",
            ]
        rows = []
        for current_rank, user in _ranked_users(metadata["users"], metric):
            if previous_ranks is not None:
                change = _format_rank_change(current_rank, previous_ranks.get(user["id"]))
                rows.append(
                    f"| {current_rank} | {change} | [{user['login']}](https://github.com/{user['login']}) | "
                    f"{contribution_count(user, 'visibleContributions')} | {user['restrictedContributionsCount']} | "
                    f"{user['totalContributions']} | {user['followers']} |"
                )
            else:
                rows.append(
                    f"| {current_rank} | [{user['login']}](https://github.com/{user['login']}) | "
                    f"{contribution_count(user, 'visibleContributions')} | {user['restrictedContributionsCount']} | "
                    f"{user['totalContributions']} | {user['followers']} |"
                )
        summary += [
            f"## Top 100 — {title}",
            "",
            f"[Full ranking]({filename}) · {len(rows)} accounts with positive contributions.",
            "",
            *table,
            *rows[:100],
            "",
        ]
        reports[filename] = "\n".join(
            [*lines, "[Back to top 100](README.md)", "", f"## {title}", "", *table, *rows, ""]
        )
    # Publish the summary last, after both full tables have been prepared.
    reports["README.md"] = "\n".join(summary)
    return reports


def _publish_report_files(directory: Path, reports: Mapping[str, str]) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    prepared = {}
    try:
        for filename, content in reports.items():
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False) as output:
                temporary = Path(output.name)
                prepared[filename] = temporary
                output.write(content)
                output.flush()
                os.fsync(output.fileno())
        for filename, temporary in prepared.items():
            temporary.replace(directory / filename)
        (directory / "contributions.md").unlink(missing_ok=True)
    finally:
        for temporary in prepared.values():
            temporary.unlink(missing_ok=True)
    return directory / "README.md"


def render_rankings(metadata: SnapshotMetadata, previous: SnapshotMetadata | None = None) -> Path:
    return _publish_report_files(result_directory(metadata), build_report_files(metadata, previous=previous))


def parse_period(arguments: list[str] | None = None) -> Period | None:
    parser = argparse.ArgumentParser(
        description="Collect Kazakhstan GitHub contribution rankings and create readable reports.\n"
        "Saved counts are reused automatically. Both dates are included, in UTC.\n"
        "The end date must be within one calendar year of the start and not in the future.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Examples (run from the repository root):
  Collect or resume a period:
    GH_TOKEN="$(gh auth token)" python3 scripts/kazakhstan_ranking.py --from 2025-10-16 --to 2026-10-16
  Keep saved counts after changing locations in config.json:
    GH_TOKEN="$(gh auth token)" python3 scripts/kazakhstan_ranking.py --from 2025-10-16 --to 2026-10-16 --keep-saved-counts
  Request fresh search results and counts: add --refresh to a collection command.
  Rebuild all saved reports without GitHub or a token:
    python3 scripts/kazakhstan_ranking.py --rebuild-reports

Authentication: set GH_TOKEN to a GitHub token, for example using gh auth token.
Only accounts matching the current location search appear in a new report.""",
    )
    parser.add_argument("--from", dest="start", metavar="YYYY-MM-DD", help="First included UTC date")
    parser.add_argument("--to", dest="end", metavar="YYYY-MM-DD", help="Last included UTC date")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument(
        "--keep-saved-counts",
        action="store_true",
        help="Keep saved counts regardless of age; fetch only missing counts for users matching current locations",
    )
    modes.add_argument(
        "--refresh", action="store_true", help="Request fresh location search results and contribution counts"
    )
    modes.add_argument(
        "--rebuild-reports",
        action="store_true",
        help="Recreate all Markdown reports from the local database; no GitHub access or token needed",
    )
    args = cast(CliArguments, vars(parser.parse_args(arguments)))
    if args["rebuild_reports"]:
        if args["start"] or args["end"]:
            parser.error("--rebuild-reports rebuilds all saved periods; omit --from and --to")
        return None
    if not args["start"] or not args["end"]:
        parser.error("--from and --to are required for collection")
    try:
        start, end = _parse_period_dates(args["start"], args["end"])
    except (ValueError, OverflowError) as error:
        parser.error(str(error))
    if not os.environ.get("GH_TOKEN", "").strip():
        parser.error('GitHub authentication is required. Set GH_TOKEN, for example: GH_TOKEN="$(gh auth token)"')
    period: Period = {
        "from": start.isoformat().replace("+00:00", "Z"),
        "to": end.isoformat().replace("+00:00", "Z"),
    }
    if args["keep_saved_counts"]:
        period["_expand"] = True
    if args["refresh"]:
        period["_refresh"] = True
    return period


def _keep_profile(user: Profile, users: dict[str, Profile], country: LocationConfig, fetched_at: float) -> None:
    location = (user.get("location") or "").lower()
    excluded = country.get("excludedLocationFragments", [])
    if any(fragment.lower() in location for fragment in excluded):
        return
    previous_user = users.get(user["id"])
    if previous_user is None or previous_user.get("_profileFetchedAt", 0) <= fetched_at:
        users[user["id"]] = {**user, "_profileFetchedAt": fetched_at}


SearchPartition = tuple[str, int, int, datetime.date | None, datetime.date | None]


def _split_bounds(
    low: int,
    high: int,
    created_start: datetime.date | None,
    created_end: datetime.date | None,
    *,
    today: datetime.date | None = None,
) -> list[tuple[int, int, datetime.date | None, datetime.date | None]]:
    if low != high:
        # Geometric midpoint splits dense low-follower buckets in far fewer steps than linear halving.
        middle = max(low, min(high - 1, math.isqrt((low + 1) * (high + 1)) - 1))
        return [(low, middle, None, None), (middle + 1, high, None, None)]
    start = created_start or datetime.date(2008, 1, 1)
    end = created_end or (datetime.datetime.now(datetime.UTC).date() if today is None else today)
    if start == end:
        raise RuntimeError(f"Search limit exceeded at {low} followers on {start}")
    # Account creation skews heavily toward recent years, so split 2/3 toward the end.
    span = (end - start).days
    middle = start + datetime.timedelta(days=min(span - 1, (span * 2) // 3))
    return [
        (low, high, start, middle),
        (low, high, middle + datetime.timedelta(days=1), end),
    ]


@dataclass
class ProfileSearch:
    query: str
    country: LocationConfig
    users: dict[str, Profile] = field(default_factory=dict)
    partitions: list[dict[str, str | int]] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def collect_partition(
        self,
        base: str,
        low: int,
        high: int,
        created_start: datetime.date | None = None,
        created_end: datetime.date | None = None,
    ) -> list[SearchPartition]:
        query = f"{base} followers:{low}..{high} sort:followers-desc"
        if created_start is not None:
            assert created_end is not None
            query += f" created:{created_start.isoformat()}..{created_end.isoformat()}"
        cursor, seen, first = None, set(), True
        while True:
            response = api(self.query, {"q": query, "cursor": cursor})
            data = cast(SearchData, response)["search"]
            if first and data["userCount"] > SEARCH_RESULT_LIMIT:
                return [(base, *child) for child in _split_bounds(low, high, created_start, created_end)]
            if first:
                with self._lock:
                    self.partitions.append({"query": query, "userCount": data["userCount"]})
            first = False
            fetched_at = cast(float, response.get("_fetchedAt", time.time()))
            for user in data["nodes"]:
                if not user.get("id") or not user.get("login"):
                    raise RuntimeError("User search returned an account without identity")
            with self._lock:
                for user in data["nodes"]:
                    _keep_profile(user, self.users, self.country, fetched_at)
                total = len(self.users)
            print(f"Fetched {total} users", flush=True)
            if not data["pageInfo"]["hasNextPage"]:
                return []
            cursor = data["pageInfo"]["endCursor"]
            if not cursor or cursor in seen:
                raise RuntimeError("GitHub pagination did not advance")
            seen.add(cursor)


def _fetch_max_followers(base: str) -> int | None:
    maximum = cast(
        MaximumSearchData,
        api(
            """query($q: String!) {
          search(type: USER, query: $q, first: 1) {
            nodes { ... on User { followers { totalCount } } }
          }
        }""",
            {"q": base + " sort:followers-desc"},
        ),
    )["search"]["nodes"]
    if not maximum:
        return None
    if "followers" not in maximum[0]:
        raise RuntimeError("Invalid country search")
    return maximum[0]["followers"]["totalCount"]


def _location_search_bases(country: LocationConfig) -> list[str]:
    locations = list(
        dict.fromkeys(
            place.lower() for place in [country["country"], *country["cities"], *country.get("locationAliases", [])]
        )
    )
    # Bound location groups so expanding aliases does not exceed GitHub search limits.
    return [
        "type:user "
        + " ".join(
            "location:" + (json.dumps(place, ensure_ascii=False) if " " in place else place)
            for place in locations[offset : offset + 12]
        )
        for offset in range(0, len(locations), 12)
    ]


def _run_search_partitions(
    executor: concurrent.futures.ThreadPoolExecutor,
    search: ProfileSearch,
    initial_tasks: list[SearchPartition],
) -> None:
    in_flight: set[concurrent.futures.Future[list[SearchPartition]]] = {
        executor.submit(search.collect_partition, *task) for task in initial_tasks
    }
    try:
        while in_flight:
            done, in_flight = concurrent.futures.wait(in_flight, return_when=concurrent.futures.FIRST_COMPLETED)
            for future in done:
                for child in future.result():
                    in_flight.add(executor.submit(search.collect_partition, *child))
    except BaseException:
        for pending in in_flight:
            pending.cancel()
        raise


def collect_profiles() -> tuple[list[Profile], list[dict[str, str | int]]]:
    config = cast(Config, json.loads(Path("config.json").read_text(encoding="utf-8")))
    country = config["locations"][0]
    query = """query($q: String!, $cursor: String) {
      search(type: USER, query: $q, first: 100, after: $cursor) {
        userCount pageInfo { hasNextPage endCursor }
        nodes { ... on User { id login location followers { totalCount } } }
      }
    }"""
    search = ProfileSearch(query, country)
    bases = _location_search_bases(country)
    with concurrent.futures.ThreadPoolExecutor(max_workers=limiter.max_concurrency) as executor:
        max_futures = [executor.submit(_fetch_max_followers, base) for base in bases]
        initial_tasks: list[SearchPartition] = []
        try:
            for base, future in zip(bases, max_futures, strict=True):
                max_followers = future.result()
                if max_followers is not None:
                    initial_tasks.append((base, 0, max_followers, None, None))
        except BaseException:
            for pending in max_futures:
                pending.cancel()
            raise
        _run_search_partitions(executor, search, initial_tasks)
    if not search.users:
        raise RuntimeError("Empty country search")
    if len({user["login"].lower() for user in search.users.values()}) != len(search.users):
        raise RuntimeError("Account names changed during search; refresh the search before retrying")
    return list(search.users.values()), search.partitions


def collect_ranking(period: Period, expand: bool = False) -> None:
    started = time.monotonic()
    print(f"Included UTC calendar dates: {period['from'][:10]} -> {period['to'][:10]}", flush=True)
    profiles, partitions = collect_profiles()
    print(f"Location search completed in {time.monotonic() - started:.1f}s: {len(profiles)} users", flush=True)
    users = cached_users(profiles, period, reuse_snapshot=expand)
    missing = [profile for profile in profiles if profile["login"].lower() not in users]
    print(f"Contributions cached: {len(users)}/{len(profiles)}; to fetch: {len(missing)}", flush=True)
    fetching_started = time.monotonic()
    batches = [
        missing[start : start + CONTRIBUTION_BATCH_SIZE] for start in range(0, len(missing), CONTRIBUTION_BATCH_SIZE)
    ]
    completed_batches = 0
    if batches:
        with concurrent.futures.ThreadPoolExecutor(max_workers=limiter.max_concurrency) as executor:
            futures = [executor.submit(fetch_users, batch, period) for batch in batches]
            try:
                for future in concurrent.futures.as_completed(futures):
                    users.update(future.result())
                    completed_batches += 1
                    completed_users = min(completed_batches * CONTRIBUTION_BATCH_SIZE, len(missing))
                    elapsed = time.monotonic() - fetching_started
                    eta = datetime.timedelta(
                        seconds=round(elapsed * (len(missing) - completed_users) / completed_users)
                    )
                    print(
                        f"Contributions fetched: {len(users)}/{len(profiles)}; concurrency={limiter.limit}; ETA ~{eta}",
                        flush=True,
                    )
            except BaseException:
                for pending in futures:
                    pending.cancel()
                raise
    records: list[RankingUser] = [{**user, "followers": user["followers"]["totalCount"]} for user in users.values()]
    unavailable_users: list[UnavailableUser] = [
        {
            "id": profile["id"],
            "login": profile["login"],
            "location": profile.get("location"),
            "followers": profile["followers"],
        }
        for profile in profiles
        if profile["login"].lower() not in users
    ]
    metadata: SnapshotMetadata = {
        **period,
        "generatedAt": datetime.datetime.now(datetime.UTC).isoformat(),
        "selectionMode": "full-location-search",
        "periodSemantics": "inclusive-UTC-calendar-dates",
        "observerPolicy": "authenticated-viewer",
        "credentialScope": credential_scope(),
        "searchPartitions": partitions,
        "users": records,
        "unavailableUsers": unavailable_users,
    }
    members = [*records, *unavailable_users]
    if len({user["login"].lower() for user in members}) != len(members):
        raise RuntimeError("Account names changed during collection; refresh the search before retrying")
    store.save_snapshot(metadata)
    # Project the committed database, never an uncommitted in-memory candidate.
    snapshots = store.load_snapshots()
    index = next(i for i, item in enumerate(snapshots) if item["from"] == period["from"] and item["to"] == period["to"])
    previous = snapshots[index - 1] if index > 0 else None
    path = render_rankings(snapshots[index], previous=previous)
    print(f"Completed in {time.monotonic() - started:.1f}s; report: {path}", flush=True)


def main():
    global refresh_cache
    period = parse_period()
    refresh_cache = period.pop("_refresh", False) if period is not None else False
    try:
        # Serialize collection and projection without holding a database transaction during HTTP.
        with store.exclusive_lock():
            if period is None:
                snapshots = store.load_snapshots()
                for index, metadata in enumerate(snapshots):
                    previous = snapshots[index - 1] if index > 0 else None
                    print(render_rankings(metadata, previous=previous))
            else:
                collect_ranking(period, expand=period.pop("_expand", False))
    finally:
        close_connections()


if __name__ == "__main__":
    main()
