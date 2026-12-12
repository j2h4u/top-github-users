import datetime
import io
import json
import os
import sqlite3
import tempfile
import unittest
from collections.abc import Callable
from contextlib import closing
from dataclasses import fields, replace
from pathlib import Path
from unittest.mock import patch

import kazakhstan_ranking as ranking
import ranking_store as store
from ranking_types import ApiUser, ObservedUser, Period, Profile, RankingUser, SnapshotMetadata

PERIOD: Period = {"from": "2025-09-17T00:00:00Z", "to": "2026-09-17T00:00:00Z"}


def profile(login: str = "Alice", identifier: str = "ID-A", followers: int = 1) -> Profile:
    return {"id": identifier, "login": login, "location": "Kazakhstan", "followers": {"totalCount": followers}}


def api_user(item: Profile, total: int = 12, restricted: int = 3) -> ApiUser:
    return {
        "id": item["id"],
        "login": item["login"],
        "contributionsCollection": {
            "contributionCalendar": {"totalContributions": total},
            "restrictedContributionsCount": restricted,
        },
    }


def ranking_user(login: str, followers: int, total: int, restricted: int, identifier: str = "ID") -> RankingUser:
    return {
        "id": identifier,
        "login": login,
        "followers": followers,
        "totalContributions": total,
        "restrictedContributionsCount": restricted,
    }


def capture_api_query(
    queries: list[str], reply: dict[str, object]
) -> Callable[[str, dict[str, str | None]], dict[str, object]]:
    def fetch_api(query: str, _variables: dict[str, str | None]) -> dict[str, object]:
        queries.append(query)
        return reply

    return fetch_api


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.previous = Path.cwd()
        self.directory = tempfile.TemporaryDirectory()
        os.chdir(self.directory.name)
        self.enterContext(patch.dict(os.environ, {"GH_TOKEN": "test-only"}))
        self.addCleanup(self.directory.cleanup)
        self.addCleanup(os.chdir, self.previous)

    def snapshot(
        self,
        users: list[ObservedUser | RankingUser],
        period: Period | None = None,
        *,
        countsProvisional: bool | None = None,
        missingUsers: list[str] | None = None,
        unavailableUsers: list[Profile] | None = None,
    ) -> SnapshotMetadata:
        snapshot_users: list[RankingUser] = []
        for user in users:
            followers = user["followers"]
            snapshot_user = ranking_user(
                user["login"],
                followers["totalCount"] if isinstance(followers, dict) else followers,
                user["totalContributions"],
                user["restrictedContributionsCount"],
                user["id"],
            )
            if "location" in user:
                snapshot_user["location"] = user["location"]
            if "_observation" in user:
                snapshot_user["_observation"] = user["_observation"]
            snapshot_users.append(snapshot_user)
        result: SnapshotMetadata = {
            **(period or PERIOD),
            "generatedAt": "2026-09-18T12:00:00Z",
            "selectionMode": "full-location-search",
            "observerPolicy": "authenticated-viewer",
            "periodSemantics": "inclusive-UTC-calendar-dates",
            "users": snapshot_users,
        }
        if countsProvisional is not None:
            result["countsProvisional"] = countsProvisional
        if missingUsers is not None:
            result["missingUsers"] = missingUsers
        if unavailableUsers is not None:
            result["unavailableUsers"] = [
                {
                    "login": user["login"],
                    "id": user["id"],
                    "location": user.get("location"),
                    "followers": user["followers"],
                }
                for user in unavailableUsers
            ]
        return result

    def seed_snapshot(self, profiles: list[Profile], period: Period = PERIOD) -> dict[str, ObservedUser]:
        reply = {f"u{index}": api_user(user) for index, user in enumerate(profiles)}
        with patch.object(ranking, "fetch_api", return_value=reply):
            users = ranking.fetch_users(profiles, period)
        store.save_snapshot(self.snapshot(list(users.values()), period))
        return users

    def rebuild_reports_offline(self) -> None:
        with (
            patch.dict(os.environ, {}, clear=True),
            patch("sys.argv", ["ranking", "--rebuild-reports"]),
            patch.object(ranking, "fetch_api", side_effect=AssertionError("offline")),
            patch("builtins.print"),
        ):
            ranking.main()

    def test_period_normalization_inclusive_dates_and_open_day(self):
        self.assertEqual(
            ranking.parse_period(["--from", "2025-09-17T03:11:00Z", "--to", "2026-09-17T12:00:00Z"]), PERIOD
        )
        self.assertEqual(ranking.parse_period(["--from", "2025-09-17T05:00:00+05:00", "--to", "2026-09-17"]), PERIOD)
        shifted = ranking.parse_period(["--from", "2025-09-17T23:00:00-02:00", "--to", "2026-09-17"])
        assert shifted is not None
        self.assertEqual(shifted["from"], "2025-09-18T00:00:00Z")
        today = datetime.datetime.now(datetime.UTC).date().isoformat()
        current = ranking.parse_period(["--from", today, "--to", today])
        assert current is not None
        self.assertEqual(ranking.contribution_ttl(current), 3600)
        self.assertIsNone(ranking.contribution_ttl(PERIOD))
        for start, end in [
            ("2026-10-16", "2025-10-16"),
            ("2024-01-01", "2026-01-01"),
            ("bad", "2026-10-16"),
            ("2026-10-16", "2099-01-01"),
        ]:
            with patch("sys.stderr"), self.assertRaises(SystemExit):
                ranking.parse_period(["--from", start, "--to", end])
        self.assertIsNone(ranking.parse_period(["--rebuild-reports"]))

    def test_cli_errors_and_help_do_not_touch_database_or_github(self):
        dates = ["--from", PERIOD["from"][:10], "--to", PERIOD["to"][:10]]
        cases = [
            ([*dates, "--refresh", "--keep-saved-counts"], "not allowed with argument"),
            (["--rebuild-reports", "--refresh"], "not allowed with argument"),
            (["--rebuild-reports", "--keep-saved-counts"], "not allowed with argument"),
            (["--rebuild-reports", *dates], "omit --from and --to"),
            (["--from", "oops", "--to", PERIOD["to"][:10]], "use YYYY-MM-DD"),
            ([], "--from and --to are required"),
            (["--project"], "unrecognized arguments"),
            (["--expand"], "unrecognized arguments"),
        ]
        with patch.object(ranking, "fetch_api", side_effect=AssertionError("offline")):
            for arguments, message in cases:
                with (
                    self.subTest(arguments=arguments),
                    patch("sys.argv", ["ranking", *arguments]),
                    patch("sys.stderr", new_callable=io.StringIO) as errors,
                    self.assertRaises(SystemExit) as error,
                ):
                    ranking.main()
                self.assertEqual(error.exception.code, 2)
                self.assertIn(message, errors.getvalue())
            for token in ("", "   "):
                with (
                    patch.dict(os.environ, {"GH_TOKEN": token}),
                    patch("sys.argv", ["ranking", *dates]),
                    patch("sys.stderr", new_callable=io.StringIO) as errors,
                    self.assertRaises(SystemExit),
                ):
                    ranking.main()
                self.assertIn("Set GH_TOKEN", errors.getvalue())
            with (
                patch.dict(os.environ, {}, clear=True),
                patch("sys.stdout", new_callable=io.StringIO) as output,
                self.assertRaises(SystemExit) as error,
            ):
                ranking.parse_period(["--help"])
            self.assertEqual(error.exception.code, 0)
            for text in ("YYYY-MM-DD", "--rebuild-reports", "--keep-saved-counts", "--refresh", "Examples", "GH_TOKEN"):
                self.assertIn(text, output.getvalue())
        self.assertFalse(store.DATABASE.exists())

    def test_refresh_cli_bypasses_both_caches_without_leaking_flags_to_github(self):
        alice = profile()
        with patch.object(ranking, "fetch_api", return_value={"cached": True}):
            ranking.api("search", {})
        with patch.object(ranking, "fetch_api", return_value={"u0": api_user(alice)}):
            ranking.fetch_users([alice], PERIOD)

        def collect(period: Period, expand: bool) -> None:
            self.assertEqual(period, PERIOD)
            self.assertFalse(expand)
            with patch.object(ranking, "fetch_api", return_value={"fresh": True}) as fetching:
                self.assertEqual(ranking.api("search", {})["fresh"], True)
                fetching.assert_called_once()
            with patch.object(ranking, "fetch_api", return_value={"u0": api_user(alice, 20, 4)}) as fetching:
                self.assertEqual(ranking.fetch_users([alice], period)["alice"]["totalContributions"], 20)
                fetching.assert_called_once()

        self.addCleanup(setattr, ranking, "refresh_cache", False)
        with (
            patch("sys.argv", ["ranking", "--from", PERIOD["from"], "--to", PERIOD["to"], "--refresh"]),
            patch.object(ranking, "collect_ranking", side_effect=collect) as collecting,
        ):
            ranking.main()
            collecting.assert_called_once()
        with (
            patch("sys.argv", ["ranking", "--from", PERIOD["from"], "--to", PERIOD["to"]]),
            patch.object(ranking, "collect_ranking"),
        ):
            ranking.main()
        self.assertFalse(ranking.refresh_cache)

    def test_stable_identity_reuse_rename_and_login_reassignment(self):
        alice = profile()
        queries: list[str] = []
        response: dict[str, object] = {"u0": api_user(alice)}

        def fetch_api(query: str, _variables: dict[str, str | None]) -> dict[str, object]:
            queries.append(query)
            return response

        with patch.object(ranking, "fetch_api", side_effect=fetch_api) as fetch:
            ranking.fetch_users([alice], PERIOD)
            renamed = profile("NewName", "ID-A")
            reused = ranking.fetch_users([renamed], PERIOD)
            self.assertEqual(reused["newname"]["totalContributions"], 12)
            self.assertEqual(fetch.call_count, 1)
            replacement = profile("ALICE", "ID-B")
            response = {"u0": api_user(replacement, 0, 0)}
            self.assertEqual(ranking.fetch_users([replacement], PERIOD)["alice"]["totalContributions"], 0)
            self.assertEqual(fetch.call_count, 2)
            self.assertIn("node(id:", queries[-1])
            with patch.dict(os.environ, {"GH_TOKEN": "other-credential"}):
                ranking.fetch_users([replacement], PERIOD)
            self.assertEqual(fetch.call_count, 3)
            with patch.object(ranking, "refresh_cache", True):
                ranking.fetch_users([replacement], PERIOD)
            self.assertEqual(fetch.call_count, 4)

    def test_expiration_search_cache_and_failed_response(self):
        alice = profile()
        with patch.object(ranking, "fetch_api", return_value={"value": 1}) as fetch:
            ranking.api("search", {"q": "test"})
            ranking.api("search", {"q": "test"})
            self.assertEqual(fetch.call_count, 1)
            with closing(store.connect()) as connection, connection:
                connection.execute("UPDATE responses SET fetched_at=0")
                connection.execute("INSERT INTO responses VALUES ('retired-search-key', 0, '{}')")
            ranking.api("search", {"q": "test"})
            self.assertEqual(fetch.call_count, 2)
        with patch.object(ranking, "fetch_api", return_value={"u0": api_user(alice)}):
            ranking.fetch_users([alice], PERIOD)
        with closing(store.connect()) as connection, connection:
            connection.execute(
                "UPDATE observations SET fetched_at=?",
                (datetime.datetime(2026, 9, 18, tzinfo=datetime.UTC).timestamp(),),
            )
        self.assertEqual(len(ranking.cached_users([alice], PERIOD)), 1)
        current: Period = {**PERIOD, "to": datetime.datetime.now(datetime.UTC).isoformat()}
        with patch.object(ranking, "fetch_api", return_value={"u0": api_user(alice)}):
            ranking.fetch_users([alice], current)
        with closing(store.connect()) as connection, connection:
            connection.execute("UPDATE observations SET fetched_at=0")
        self.assertEqual(ranking.cached_users([alice], current), {})
        with patch.object(ranking, "fetch_api", side_effect=RuntimeError("failure")), self.assertRaises(RuntimeError):
            ranking.api("failed", {})
        with closing(store.connect()) as connection, connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM responses").fetchone()[0], 1)

    def test_wrong_identity_missing_alias_and_bad_counts_are_not_cached(self):
        alice = profile()
        for reply in (
            {},
            {"u0": api_user(profile(identifier="OTHER"))},
            {"u0": api_user(alice, 1, 2)},
            {"u0": {**api_user(alice), "login": ""}},
            {"u0": {**api_user(alice), "login": None}},
        ):
            with (
                patch.object(ranking, "fetch_api", return_value=reply),
                self.assertRaises((RuntimeError, ValueError)),
            ):
                ranking.fetch_users([alice], PERIOD)
            self.assertEqual(ranking.cached_users([alice], PERIOD), {})

    def test_rename_and_reused_login_keep_each_account_and_its_counts(self):
        alice, bob = profile("OldName"), profile("OtherSearchName", "ID-B")
        renamed = {**api_user(alice), "login": "NewName"}
        reused = {**api_user(bob, 20, 4), "login": "OldName"}
        with (
            patch.object(ranking, "collect_profiles", return_value=([alice, bob], [])),
            patch.object(ranking, "fetch_api", return_value={"u0": renamed, "u1": reused}),
            patch("builtins.print"),
        ):
            ranking.collect_ranking(PERIOD)
        saved = store.load_snapshots()[0]
        self.assertNotIn("missingUsers", saved)
        users = {u["id"]: u for u in saved["users"]}
        self.assertEqual((users["ID-A"]["login"], users["ID-A"]["totalContributions"]), ("NewName", 12))
        self.assertEqual((users["ID-B"]["login"], users["ID-B"]["totalContributions"]), ("OldName", 20))
        text = (ranking.result_directory(PERIOD) / "README.md").read_text()
        self.assertIn("[NewName](https://github.com/NewName)", text)
        with patch.object(ranking, "fetch_api", side_effect=AssertionError("cached")):
            cached = ranking.fetch_users([profile("NewName"), profile("OldName", "ID-B")], PERIOD)
        self.assertEqual(cached["newname"]["totalContributions"], 12)
        self.assertEqual(cached["oldname"]["totalContributions"], 20)

    def test_case_only_rename_uses_returned_login(self):
        alice = profile()
        with patch.object(ranking, "fetch_api", return_value={"u0": {**api_user(alice), "login": "ALICE"}}):
            users = ranking.fetch_users([alice], PERIOD)
        self.assertEqual(users["alice"]["login"], "ALICE")

    def test_cached_search_cannot_revert_a_newer_login_observation(self):
        baseline = datetime.datetime(2026, 9, 18, tzinfo=datetime.UTC).timestamp()
        alice: Profile = {**profile("OldName"), "_profileFetchedAt": baseline + 100}
        with (
            patch.object(store.time, "time", return_value=baseline + 200),
            patch.object(ranking, "fetch_api", return_value={"u0": {**api_user(alice), "login": "NewName"}}),
        ):
            original = ranking.fetch_users([alice], PERIOD)
        self.assertEqual(original["oldname"]["login"], "NewName")
        with patch.object(ranking, "fetch_api", side_effect=AssertionError("cached")):
            warm = ranking.fetch_users([alice], PERIOD)
            self.assertEqual(warm["oldname"]["login"], "NewName")
            fresh_profile: Profile = {**alice, "login": "NewestName", "_profileFetchedAt": baseline + 300}
            fresh = ranking.fetch_users([fresh_profile], PERIOD)
            self.assertEqual(fresh["newestname"]["login"], "NewestName")

    def test_final_login_collisions_preserve_previous_snapshot_and_report(self):
        ready = profile("Ready", "ID-READY")
        self.seed_snapshot([ready])
        before = store.load_snapshots()
        report = ranking.render_rankings(before[0])
        previous = report.read_bytes()
        for unavailable in (False, True):
            profiles = [profile(f"u{i}", f"ID-{i}") for i in range(21)]
            profiles[-1]["login"] = "same"

            def fetch(
                query: str,
                _variables: dict[str, str | None],
                unavailable: bool = unavailable,
                profiles: list[Profile] = profiles,
            ) -> dict[str, object]:
                batch = [p for p in profiles if json.dumps(p["id"]) in query]
                return {
                    f"u{i}": None
                    if unavailable and p["id"] == "ID-20"
                    else {**api_user(p), "login": "Same" if p["id"] in ("ID-0", "ID-20") else p["login"]}
                    for i, p in enumerate(batch)
                }

            with (
                patch.object(ranking, "refresh_cache", True),
                patch.object(ranking, "collect_profiles", return_value=(profiles, [])),
                patch.object(ranking, "fetch_api", side_effect=fetch),
                patch("builtins.print"),
                self.assertRaisesRegex(RuntimeError, "names changed during collection"),
            ):
                ranking.collect_ranking(PERIOD)
            self.assertEqual(store.load_snapshots(), before)
            self.assertEqual(report.read_bytes(), previous)

    def test_resource_limited_batch_splits_without_losing_successes(self):
        profiles = [profile(), profile("Bob", "ID-B")]
        replies = [
            RuntimeError("RESOURCE_LIMITS_EXCEEDED"),
            {"u0": api_user(profiles[0])},
            {"u0": api_user(profiles[1])},
        ]
        with patch.object(ranking, "fetch_api", side_effect=replies) as fetch:
            self.assertEqual(len(ranking.fetch_users(profiles, PERIOD)), 2)
            self.assertEqual(fetch.call_count, 3)
        self.assertEqual(len(ranking.cached_users(profiles, PERIOD)), 2)

    def test_partial_day_is_not_promoted_to_permanent_after_midnight(self):
        alice = profile()
        period: Period = {**PERIOD, "to": "2026-10-16T00:00:00Z"}
        midnight = datetime.datetime(2026, 10, 17, tzinfo=datetime.UTC).timestamp()
        with patch.object(store.time, "time", return_value=midnight - 600):
            store.save_observations(ranking.credential_scope(), period, [api_user(alice)])
        with patch.object(store.time, "time", return_value=midnight + 60):
            self.assertEqual(store.cached_observations(ranking.credential_scope(), [alice], period, None), {})
            store.save_observations(ranking.credential_scope(), period, [api_user(alice, 14, 4)])
        with patch.object(store.time, "time", return_value=midnight + 90 * 86400):
            cached = store.cached_observations(ranking.credential_scope(), [alice], period, None)
            self.assertEqual(cached["alice"]["totalContributions"], 14)
            self.assertEqual(cached["alice"]["restrictedContributionsCount"], 4)

    def test_partial_null_accounts_and_independent_snapshots(self):
        alice, bob = profile(), profile("Bob", "ID-B")
        with patch.object(ranking, "fetch_api", return_value={"u0": api_user(alice), "u1": None}):
            users = ranking.fetch_users([alice, bob], PERIOD)
        first = self.snapshot(list(users.values()), unavailableUsers=[bob])
        store.save_snapshot(first)
        before = store.load_snapshots()[0]
        self.assertEqual(before.get("missingUsers"), ["Bob"])
        self.assertEqual(len(before["users"]), 1)
        self.assertNotIn("_observation", before["users"][0])
        other: Period = {**PERIOD, "from": "2025-09-18T00:00:00Z"}
        with patch.object(ranking, "fetch_api", return_value={"u0": api_user(alice, 10, 1)}):
            users = ranking.fetch_users([alice], other)
        store.save_snapshot(self.snapshot(list(users.values()), other))
        self.assertEqual(store.load_snapshots()[0], before)
        self.assertEqual(len(store.load_snapshots()), 2)
        with closing(store.connect()) as connection, connection:
            self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertEqual(store.DATABASE.stat().st_mode & 0o777, 0o600)
        self.assertEqual(list(Path("results").glob("**/*.json")), [])

    def test_expansion_keeps_provisional_warning_until_final_counts_are_acquired(self):
        alice, bob = profile(), profile("Bob", "ID-B")
        closed_at = datetime.datetime(2026, 9, 18, tzinfo=datetime.UTC).timestamp()
        with patch.object(store.time, "time", return_value=closed_at - 600):
            self.seed_snapshot([alice])
        with closing(store.connect()) as connection:
            before = tuple(
                connection.execute("SELECT id,total,restricted,fetched_at FROM observations").fetchone() or ()
            )
        queries: list[str] = []
        fetch_api = capture_api_query(queries, {"u0": api_user(bob, 20, 4)})

        with (
            patch.object(store.time, "time", return_value=closed_at + 60),
            patch.object(ranking, "collect_profiles", return_value=([alice, bob], [])),
            patch.object(ranking, "fetch_api", side_effect=fetch_api) as fetch,
            patch("builtins.print"),
        ):
            ranking.collect_ranking(PERIOD, expand=True)
        self.assertEqual(fetch.call_count, 1)
        self.assertNotIn("ID-A", queries[-1])
        saved = store.load_snapshots()[0]
        self.assertTrue(saved.get("countsProvisional"))
        with closing(store.connect()) as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT id,total,restricted,fetched_at FROM observations WHERE user_id=?", (alice["id"],)
                ).fetchone(),
                before,
            )
        self.rebuild_reports_offline()
        report = ranking.result_directory(PERIOD) / "README.md"
        self.assertIn('Last day may be incomplete: "Yes"', report.read_text())
        with (
            patch.object(store.time, "time", return_value=closed_at),
            patch.object(ranking, "refresh_cache", True),
            patch.object(ranking, "collect_profiles", return_value=([alice, bob], [])),
            patch.object(ranking, "fetch_api", return_value={"u0": api_user(alice, 14, 4), "u1": api_user(bob, 20, 4)}),
            patch("builtins.print"),
        ):
            ranking.collect_ranking(PERIOD)
        self.assertFalse(store.load_snapshots()[0].get("countsProvisional"))
        self.assertIn('Last day may be incomplete: "No"', report.read_text())

    def test_refresh_preserves_ready_snapshot_then_removes_old_observation(self):
        alice = profile()
        self.seed_snapshot([alice])
        with (
            patch.object(ranking, "refresh_cache", True),
            patch.object(ranking, "fetch_api", return_value={"u0": api_user(alice, 20, 4)}),
        ):
            refreshed = ranking.fetch_users([alice], PERIOD)
        self.assertEqual(store.load_snapshots()[0]["users"][0]["totalContributions"], 12)
        with closing(store.connect()) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM observations").fetchone()[0], 2)
        store.save_snapshot(self.snapshot(list(refreshed.values())))
        self.assertEqual(store.load_snapshots()[0]["users"][0]["totalContributions"], 20)
        with closing(store.connect()) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM observations").fetchone()[0], 1)

    def test_transaction_failure_preserves_old_snapshot(self):
        alice = profile()
        with patch.object(ranking, "fetch_api", return_value={"u0": api_user(alice)}):
            users = ranking.fetch_users([alice], PERIOD)
        good = self.snapshot(list(users.values()))
        store.save_snapshot(good)
        before = store.load_snapshots()
        bad = self.snapshot(list(users.values()))
        bad["users"][0]["totalContributions"] = 999
        with self.assertRaises(ValueError):
            store.save_snapshot(bad)
        self.assertEqual(store.load_snapshots(), before)

    def test_atomic_projector_two_rankings_ties_and_policy(self):
        metadata: SnapshotMetadata = {
            **PERIOD,
            "generatedAt": "2026-09-18T12:00:00Z",
            "selectionMode": "full-location-search",
            "observerPolicy": "authenticated-viewer",
            "periodSemantics": "inclusive-UTC-calendar-dates",
            "countsProvisional": False,
            "users": [
                ranking_user("A", 1, 9, 0, "A"),
                ranking_user("B", 0, 25, 20, "B"),
                ranking_user("C", 2, 10, 1, "C"),
            ],
        }
        path = ranking.render_rankings(metadata)
        self.assertIn('Last day may be incomplete: "No"', path.read_text())
        metadata["generatedAt"] = "2026-09-17T12:00:00Z"
        metadata["countsProvisional"] = True
        path = ranking.render_rankings(metadata)
        old = path.read_bytes()
        text = old.decode()
        self.assertIn('Last day may be incomplete: "Yes"', text)
        visible, total = text.split("## Top 100 — Total")
        self.assertIn("## Top 100 — Visible to acquisition viewer", visible)
        self.assertNotIn("## Public", text)
        self.assertIn("| 1 | [A]", visible)
        self.assertIn("| 1 | [C]", visible)
        self.assertIn("| 3 | [B]", visible)
        self.assertIn("| 1 | [B]", total)
        before = {p.name: p.read_bytes() for p in path.parent.iterdir()}
        metadata["users"][0]["totalContributions"] = 99
        with (
            patch.object(ranking.os, "fsync", side_effect=[None, None, OSError("disk full")]),
            self.assertRaises(OSError),
        ):
            ranking.render_rankings(metadata)
        self.assertEqual({p.name: p.read_bytes() for p in path.parent.iterdir()}, before)
        metadata["users"][0]["restrictedContributionsCount"] = 999
        with self.assertRaises(ValueError):
            ranking.render_rankings(metadata)
        self.assertEqual(path.read_bytes(), old)

    def test_summary_limits_each_ranking_to_100_and_links_to_complete_tables(self):
        users = [ranking_user(f"u{i}", 0, i + 1, 0 if i < 65 else i, f"ID-{i}") for i in range(130)]
        users += [
            ranking_user("Zero", 0, 0, 0, "ID-Zero"),
            ranking_user("RestrictedOnly", 0, 50, 50, "ID-RestrictedOnly"),
        ]
        metadata: SnapshotMetadata = {**self.snapshot([]), "countsProvisional": False, "users": users}
        directory = ranking.result_directory(metadata)
        directory.mkdir(parents=True)
        (directory / "contributions.md").write_text("old combined report")
        path = ranking.render_rankings(metadata)
        self.assertEqual(path.name, "README.md")
        self.assertEqual({p.name for p in directory.iterdir()}, {"README.md", "visible-full.md", "total-full.md"})
        summary = path.read_text()
        sections = summary.split("## Top 100 — ")[1:]
        self.assertEqual(len(sections), 2)
        for section, filename, expected in zip(sections, ("visible-full.md", "total-full.md"), (130, 131), strict=True):
            full = (directory / filename).read_text()
            short_rows = [line for line in section.splitlines() if line.startswith("| ")][2:]
            full_rows = [line for line in full.splitlines() if line.startswith("| ")][2:]
            self.assertEqual(len(full_rows), expected)
            self.assertEqual(short_rows, full_rows[:100])
            self.assertIn(f"[Full ranking]({filename})", section)
            self.assertIn("[Back to top 100](README.md)", full)
            self.assertNotIn("[Zero]", full)
        self.assertNotIn("[RestrictedOnly]", (directory / "visible-full.md").read_text())
        self.assertIn("[RestrictedOnly]", (directory / "total-full.md").read_text())

    def test_frontmatter_schema_round_trips_metadata_and_rejects_wrong_types(self):
        metadata = self.snapshot(
            [ranking_user("Alice", 1, 12, 3, "ID-A")],
            countsProvisional=True,
            missingUsers=["Bob"],
        )
        path = ranking.render_rankings(metadata)
        headers = []
        for filename in ("README.md", "visible-full.md", "total-full.md"):
            prefix, header, body = (path.parent / filename).read_text().split("---\n", 2)
            self.assertEqual(prefix, "")
            values = dict(line.split(": ", 1) for line in header.splitlines())
            required_labels = {
                field.metadata["label"]
                for field in fields(ranking.ReportFrontmatter)
                if field.default is not None or field.name != "compared_to"
            }
            self.assertEqual(set(values), required_labels)
            self.assertEqual(
                values,
                {
                    "Period": json.dumps(PERIOD["from"][:10] + " — " + PERIOD["to"][:10], ensure_ascii=False),
                    "Collection completed": json.dumps(
                        datetime.datetime.fromisoformat(metadata["generatedAt"])
                        .astimezone(datetime.UTC)
                        .strftime("%Y-%m-%d %H:%M:%S UTC"),
                        ensure_ascii=False,
                    ),
                    "Accounts included": json.dumps(1),
                    "Last day may be incomplete": json.dumps("Yes"),
                    "Accounts unavailable": json.dumps(1),
                },
            )
            self.assertTrue(body.startswith("\n# Kazakhstan contribution rankings"))
            self.assertIn("Both UTC dates are included. Counts reflect when each account was queried.", body)
            self.assertNotIn("Snapshot completed:", body)
            self.assertNotIn("Selection mode:", body)
            headers.append(header)
        self.assertEqual(len(set(headers)), 1)
        parameters = ranking.ReportFrontmatter(
            period=PERIOD["from"][:10] + " — " + PERIOD["to"][:10],
            snapshot_completed=datetime.datetime.fromisoformat(metadata["generatedAt"])
            .astimezone(datetime.UTC)
            .strftime("%Y-%m-%d %H:%M:%S UTC"),
            accounts_fetched=1,
            counts_provisional=True,
            unavailable_accounts=1,
        )
        special = 'period: "Қазақстан"\nsecond line'
        self.assertEqual(
            replace(parameters, period=special).to_lines()[1].split(": ", 1)[1],
            json.dumps(special, ensure_ascii=False),
        )
        for invalid in (
            {"accounts_fetched": True},
            {"counts_provisional": "true"},
            {"snapshot_completed": None},
            {"compared_to": 123},
        ):
            with self.assertRaises(TypeError):
                replace(parameters, **invalid).to_lines()
        with self.assertRaises(ValueError):
            replace(parameters, unavailable_accounts=-1).to_lines()

    def test_interrupted_publication_keeps_summary_and_reprojection_recovers(self):
        metadata: SnapshotMetadata = {
            **self.snapshot([]),
            "countsProvisional": False,
            "users": [ranking_user("Alice", 0, 12, 3, "ID-A")],
        }
        path = ranking.render_rankings(metadata)
        previous = path.read_bytes()
        legacy = path.parent / "contributions.md"
        legacy.write_text("old combined report")
        metadata["users"][0]["totalContributions"] = 99
        replace = Path.replace

        def interrupted(source: Path, target: Path) -> Path:
            if target.name == "total-full.md":
                raise OSError("interrupted publication")
            return replace(source, target)

        with patch.object(Path, "replace", new=interrupted), self.assertRaises(OSError):
            ranking.render_rankings(metadata)
        self.assertEqual(path.read_bytes(), previous)
        self.assertTrue(legacy.exists())
        self.assertEqual(
            {p.name for p in path.parent.iterdir()},
            {"README.md", "visible-full.md", "total-full.md", "contributions.md"},
        )
        ranking.render_rankings(metadata)
        self.assertFalse(legacy.exists())
        self.assertNotEqual(path.read_bytes(), previous)
        for filename in ("README.md", "visible-full.md", "total-full.md"):
            self.assertIn("| 99 |", (path.parent / filename).read_text())

    def test_bulk_cached_reads_use_one_connection(self):
        profiles = [profile(f"u{i}", f"ID-{i}") for i in range(300)]
        store.save_observations(ranking.credential_scope(), PERIOD, [api_user(p) for p in profiles])
        connect = store.connect

        def limited_connection():
            connection = connect()
            connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 20)
            return connection

        with patch.object(store, "connect", side_effect=limited_connection) as connection:
            users = ranking.cached_users(profiles, PERIOD)
        self.assertEqual(len(users), 300)
        self.assertEqual(connection.call_count, 1)

    def test_period_filter_reads_one_membership_and_project_still_renders_all(self):
        alice = profile()
        other: Period = {**PERIOD, "from": "2025-09-18T00:00:00Z"}
        for period in (PERIOD, other):
            self.seed_snapshot([alice], period)
        all_snapshots = store.load_snapshots()
        statements = []
        connect = store.connect

        def traced_connection():
            connection = connect()
            connection.set_trace_callback(statements.append)
            return connection

        with patch.object(store, "connect", side_effect=traced_connection):
            selected = store.load_snapshots(PERIOD)
        self.assertEqual(selected, [all_snapshots[0]])
        self.assertEqual(sum("FROM members m" in sql for sql in statements), 1)
        self.assertEqual(store.load_snapshots({**PERIOD, "from": "2025-09-19T00:00:00Z"}), [])
        path = ranking.render_rankings(selected[0])
        before = path.read_bytes()
        self.rebuild_reports_offline()
        self.assertEqual(path.read_bytes(), before)
        self.assertTrue((ranking.result_directory(other) / "README.md").is_file())
        with (
            patch.object(store, "load_snapshots", wraps=store.load_snapshots) as loading,
            patch.object(ranking, "collect_profiles", return_value=([alice], [])),
            patch("builtins.print"),
        ):
            ranking.collect_ranking(PERIOD)
        loading.assert_called_once_with()

    def test_offline_projector_and_writer_lock(self):
        alice = profile()
        self.seed_snapshot([alice])
        self.rebuild_reports_offline()
        with store.exclusive_lock(), self.assertRaises(BlockingIOError):
            self.rebuild_reports_offline()

    def test_expand_retains_expired_snapshot_counts_and_fetches_new_identity_only(self):
        alice = profile()
        self.seed_snapshot([alice])
        with closing(store.connect()) as connection, connection:
            connection.execute("UPDATE observations SET fetched_at=0")
        renamed = profile("Renamed", alice["id"])
        bob = profile("Bob", "ID-B")
        queries: list[str] = []
        fetch_api = capture_api_query(queries, {"u0": api_user(bob, 20, 4)})

        with (
            patch.object(ranking, "collect_profiles", return_value=([renamed, bob], [])),
            patch.object(ranking, "fetch_api", side_effect=fetch_api) as fetch,
            patch("builtins.print"),
        ):
            ranking.collect_ranking(PERIOD, expand=True)
        self.assertEqual(fetch.call_count, 1)
        self.assertIn("ID-B", queries[-1])
        self.assertNotIn("ID-A", queries[-1])
        saved = {u["login"]: u for u in store.load_snapshots()[0]["users"]}
        self.assertEqual(saved["Renamed"]["totalContributions"], 12)
        self.assertEqual(saved["Bob"]["totalContributions"], 20)
        expanded = ranking.parse_period(["--from", PERIOD["from"], "--to", PERIOD["to"], "--keep-saved-counts"])
        assert expanded is not None
        self.assertTrue(expanded.pop("_expand"))
        self.assertEqual(expanded, PERIOD)

    def test_integration_missing_account_no_special_target_and_warm_restart(self):
        profiles = [profile(f"u{i}", f"ID-{i}") for i in range(41)]

        def fetch(query: str, _variables: dict[str, str | None]) -> dict[str, object]:
            ids = [p for p in profiles if json.dumps(p["id"]) in query]
            return {f"u{i}": None if p["id"] == "ID-0" else api_user(p) for i, p in enumerate(ids)}

        with (
            patch.object(ranking, "collect_profiles", return_value=(profiles, [])),
            patch.object(ranking, "fetch_api", side_effect=fetch) as fetching,
            patch("builtins.print") as printing,
        ):
            ranking.collect_ranking(PERIOD)
            self.assertEqual(fetching.call_count, 2)
            self.assertTrue(any("ETA ~" in call.args[0] for call in printing.call_args_list))
            fetching.reset_mock()
            ranking.collect_ranking(PERIOD)
            self.assertEqual(fetching.call_count, 1)
        saved = store.load_snapshots()[0]
        self.assertEqual(len(saved["users"]), 40)
        self.assertEqual(saved.get("missingUsers"), ["u0"])
        report = (ranking.result_directory(saved) / "README.md").read_text()
        self.assertIn("Accounts unavailable: 1", report)

    def test_render_rankings_includes_change_column_and_compared_to_when_previous_given(self):
        previous_period: Period = {"from": "2025-10-16T00:00:00Z", "to": "2026-10-16T00:00:00Z"}
        previous: SnapshotMetadata = {
            **self.snapshot(
                [
                    ranking_user("Alice", 10, 50, 0, "ID-A"),
                    ranking_user("BobOld", 5, 40, 0, "ID-B"),
                    ranking_user("Charlie", 1, 20, 0, "ID-C"),
                    ranking_user("ZeroBefore", 1, 0, 0, "ID-Z"),
                ]
            ),
            **previous_period,
        }
        current: SnapshotMetadata = self.snapshot(
            [
                ranking_user("BobNew", 5, 60, 0, "ID-B"),
                ranking_user("Alice", 10, 50, 0, "ID-A"),
                ranking_user("Charlie", 1, 50, 0, "ID-C"),
                ranking_user("Newcomer", 2, 10, 0, "ID-N"),
                ranking_user("ZeroBefore", 1, 5, 0, "ID-Z"),
            ]
        )
        path = ranking.render_rankings(current, previous=previous)
        for filename in ("README.md", "visible-full.md", "total-full.md"):
            content = (path.parent / filename).read_text()
            self.assertIn('Compared to: "2025-10-16 — 2026-10-16"', content)
            self.assertIn("| Rank | Change | User |", content)
        readme = path.read_text()
        # BobNew (id=ID-B) rose from rank 2 to 1; Alice & Charlie tied at rank 2 (Alice was 1, Charlie was 3).
        self.assertIn("| 1 | ▲ 1 | [BobNew](https://github.com/BobNew) |", readme)
        self.assertIn("| 2 | ▼ 1 | [Alice](https://github.com/Alice) |", readme)
        self.assertIn("| 2 | ▲ 1 | [Charlie](https://github.com/Charlie) |", readme)
        self.assertIn("| 4 | NEW | [Newcomer](https://github.com/Newcomer) |", readme)
        self.assertIn("| 5 | NEW | [ZeroBefore](https://github.com/ZeroBefore) |", readme)

        # Unchanged rank renders "—"
        same_path = ranking.render_rankings(previous, previous=previous)
        self.assertIn("| 1 | — | [Alice](https://github.com/Alice) |", same_path.read_text())

        # First snapshot (previous=None) omits Compared to and Change
        first_path = ranking.render_rankings(previous, previous=None)
        first_text = first_path.read_text()
        self.assertNotIn("Compared to:", first_text)
        self.assertNotIn("| Change |", first_text)

    def test_pure_calculations_and_response_cache_barrier(self):
        metadata = self.snapshot([ranking_user("Alice", 1, 12, 3, "ID-A")])
        reports = ranking.build_report_files(metadata)
        self.assertEqual(list(reports), ["visible-full.md", "total-full.md", "README.md"])
        self.assertIn("[Alice](https://github.com/Alice)", reports["README.md"])
        self.assertIsNone(ranking.contribution_ttl(PERIOD, today=datetime.date(2026, 9, 18)))
        self.assertEqual(ranking.contribution_ttl(PERIOD, today=datetime.date(2026, 9, 17)), 3600)

        store.write_response_cache({"k": {"ok": True}}, now=1000.0)
        self.assertEqual(store.read_response_cache("k", 60, now=1050.0), {"ok": True, "_fetchedAt": 1000.0})
        self.assertIsNone(store.read_response_cache("k", 60, now=1060.0))


if __name__ == "__main__":
    unittest.main()
