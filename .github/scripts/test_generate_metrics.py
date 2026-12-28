"""ネットワークに接続せず、ページ取得からカード出力まで検証する。"""

import io
import json
import os
import unittest
import xml.etree.ElementTree as ET
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, call, patch
from urllib.error import HTTPError, URLError

import generate_metrics as metrics


def connection(nodes, cursor=None):
    return {"nodes": nodes, "pageInfo": {"hasNextPage": cursor is not None, "endCursor": cursor}}


def languages(edges, cursor=None):
    return {"edges": edges, "pageInfo": {"hasNextPage": cursor is not None, "endCursor": cursor}}


def edge(name, size, color=None):
    return {"size": size, "node": {"name": name, "color": color}}


def repository(name, private=False, disk=512, edges=()):
    return {
        "nameWithOwner": name, "isPrivate": private, "diskUsage": disk,
        "stargazerCount": 5, "forkCount": 3, "releases": {"totalCount": 2},
        "languages": languages(list(edges)),
    }


class RepositoryTests(unittest.TestCase):
    def test_deduplication_and_totals(self):
        first = repository("User/App", edges=[edge("Python", 40, "#3572a5"), edge("CSS", 10)])
        private = repository("Team/Private", True, 1024, [edge("Python", 20), edge("HTML", 0)])
        private["owner"] = {"__typename": "Organization", "login": "TEAM"}
        extra = repository("Team/Extra", disk=None, edges=[edge("Shell", 5), edge("C", -2)])
        client = Mock()
        client.query.side_effect = [
            {"viewer": {"repositories": connection([first, private])}},
            {"organization": {"repositories": connection([repository("TEAM/private"), extra])}},
        ]
        repos, orgs = metrics.fetch_repositories(client, ["Team"])
        self.assertEqual(orgs, ["Team"])
        self.assertEqual(set(repos), {"user/app", "team/private", "team/extra"})
        stats = metrics.aggregate_repositories(repos, len(orgs))
        self.assertEqual((stats.repo_count, stats.public_repo_count, stats.private_repo_count), (3, 2, 1))
        self.assertEqual(stats.org_count, 1)
        self.assertEqual((stats.total_stars, stats.total_releases, stats.total_forks), (15, 6, 9))
        self.assertEqual(stats.total_disk_kb, 1536)
        self.assertEqual(stats.language_bytes, {"Python": 60, "CSS": 10, "Shell": 5})
        self.assertEqual(stats.language_colors["Python"], "#3572a5")

    def test_every_repository_page_including_each_org(self):
        personal = [repository(f"user/repo{i}") for i in range(85)]
        teams = {"a": 52, "b": 8, "c": 5, "d": 2}
        org_repos = {org: [repository(f"{org}/repo{i}") for i in range(count)]
                     for org, count in teams.items()}
        org_repos["a"][0]["owner"] = {"__typename": "Organization", "login": "a"}

        def query(document, cursor, org=None):
            self.assertIn("first: 50", document)
            self.assertIn("isFork: false", document)
            self.assertIn("after: $cursor", document)
            if org is None:
                self.assertIn("affiliations: [OWNER, ORGANIZATION_MEMBER]", document)
                self.assertIn("owner { __typename login }", document)
                repos = personal + org_repos["a"]
                source = "viewer"
            else:
                repos = org_repos[org]
                source = "organization"
            start = int(cursor or 0)
            end = start + 50
            next_cursor = str(end) if end < len(repos) else None
            return {source: {"repositories": connection(repos[start:end], next_cursor)}}

        client = Mock()
        client.query.side_effect = query
        repos, orgs = metrics.fetch_repositories(client, ["b", "c", "d"])
        self.assertCountEqual(orgs, teams)
        self.assertEqual(len(repos), 152)
        self.assertEqual(client.query.call_count, 8)
        self.assertIn("user/repo84", repos)
        self.assertIn("d/repo1", repos)

    def test_organizations_and_permission_error(self):
        client = Mock()
        client.query.side_effect = [
            {"viewer": {"organizations": connection([{"login": "hidden"}], "next")}},
            {"viewer": {"organizations": connection([{"login": "visible"}])}},
            {"viewer": {"repositories": connection([])}},
            metrics.AccessDenied("権限不足"),
            {"organization": {"repositories": connection([repository("visible/app")])}},
        ]
        orgs = metrics.fetch_organizations(client)
        self.assertEqual(orgs, ["hidden", "visible"])
        self.assertEqual(client.query.call_args.kwargs["cursor"], "next")
        with redirect_stderr(io.StringIO()) as errors:
            repos, all_orgs = metrics.fetch_repositories(client, orgs)
        self.assertIn("hidden", errors.getvalue())
        self.assertEqual(list(repos), ["visible/app"])
        self.assertEqual(metrics.aggregate_repositories(repos, len(all_orgs)).org_count, 2)

    def test_organization_list_failures_propagate(self):
        client = Mock()
        for error in (metrics.TemporaryError("一時障害"), RuntimeError("通信失敗"), URLError("接続失敗")):
            with self.subTest(error=error):
                client.query.side_effect = error
                with self.assertRaises(type(error)):
                    metrics.fetch_organizations(client)

    def test_org_network_failure_is_not_skipped(self):
        client = Mock()
        client.query.side_effect = [
            {"viewer": {"repositories": connection([])}}, RuntimeError("通信失敗"),
        ]
        with self.assertRaisesRegex(RuntimeError, "通信失敗"):
            metrics.fetch_repositories(client, ["team"])

    def test_more_than_ten_languages_only_fetched_once(self):
        repo = repository("Team/Polyglot")
        repo["languages"] = languages([edge(f"L{i}", 20 - i) for i in range(10)], "more")
        client = Mock()
        client.query.side_effect = [
            {"viewer": {"repositories": connection([repo])}},
            {"repository": {"languages": languages([edge("Shell", 5)])}},
            {"organization": {"repositories": connection([repo])}},
        ]
        repos, orgs = metrics.fetch_repositories(client, ["Team"])
        stats = metrics.aggregate_repositories(repos, len(orgs))
        self.assertEqual(len(stats.language_bytes), 11)
        self.assertEqual(stats.language_bytes["Shell"], 5)
        self.assertEqual(client.query.call_args_list[1].kwargs,
                         {"owner": "Team", "name": "Polyglot", "cursor": "more"})
        self.assertEqual(client.query.call_count, 3)

    def test_broken_cursor_stops_pagination(self):
        for cursor in ("same", None):
            with self.subTest(cursor=cursor):
                page = {"pageInfo": {"hasNextPage": True, "endCursor": cursor}}
                with self.assertRaises(RuntimeError):
                    list(metrics.pages(lambda _: page))


class LanguageTests(unittest.TestCase):
    def test_seven_plus_other(self):
        stats = metrics.RepositoryStats(0, language_bytes={f"L{i}": i for i in range(1, 11)})
        shares = metrics.language_shares(stats)
        self.assertEqual([item.name for item in shares],
                         ["L10", "L9", "L8", "L7", "L6", "L5", "L4", "Other"])
        self.assertEqual(shares[-1].color, "#8b949e")
        self.assertEqual(shares[-1].size, 6)
        self.assertAlmostEqual(shares[-1].percentage, 100 * 6 / 55)
        self.assertAlmostEqual(sum(item.percentage for item in shares), 100)

    def test_up_to_eight_languages(self):
        for count in (1, 7, 8):
            with self.subTest(count=count):
                sizes = {f"L{i}": i + 1 for i in range(count)}
                shares = metrics.language_shares(metrics.RepositoryStats(0, language_bytes=sizes))
                self.assertEqual([item.name for item in shares], list(reversed(sizes)))
                self.assertAlmostEqual(sum(item.percentage for item in shares), 100)

    def test_empty(self):
        for sizes in ({}, {"C": 0}):
            self.assertEqual(metrics.language_shares(metrics.RepositoryStats(0, language_bytes=sizes)), [])


class ContributionTests(unittest.TestCase):
    def test_yearly_and_rolling_windows(self):
        client = Mock()
        annual = {
            "contributionCalendar": {"totalContributions": 20},
            "totalCommitContributions": 10, "restrictedContributionsCount": 3,
            "totalPullRequestContributions": 4, "totalIssueContributions": 2,
            "totalPullRequestReviewContributions": 1,
        }
        recent = {"contributionCalendar": {"totalContributions": 15}}
        client.query.side_effect = [{"viewer": {"contributionsCollection": value}}
                                    for value in [annual, annual, annual, recent]]
        start = datetime(2023, 8, 1, 12, 34, 56, tzinfo=timezone.utc)
        now = datetime(2025, 2, 1, 1, 2, 3, tzinfo=timezone.utc)
        activity = metrics.fetch_contributions(client, start, now)
        self.assertEqual(activity, metrics.Contributions(60, 30, 9, 12, 6, 3, 15))
        self.assertEqual(activity.total_commits, 39)
        self.assertEqual([entry.kwargs for entry in client.query.call_args_list], [
            {"from": "2023-08-01T12:34:56Z", "to": "2023-12-31T23:59:59Z"},
            {"from": "2024-01-01T00:00:00Z", "to": "2024-12-31T23:59:59Z"},
            {"from": "2025-01-01T00:00:00Z", "to": "2025-02-01T01:02:03Z"},
            {"from": "2024-02-02T01:02:03Z", "to": "2025-02-01T01:02:03Z"},
        ])

    def test_empty_year_boundaries(self):
        client = Mock()
        client.query.return_value = {"viewer": {"contributionsCollection": {
            "contributionCalendar": {"totalContributions": 0},
        }}}
        start = datetime(2025, 12, 31, 23, 59, 59, tzinfo=timezone.utc)
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        activity = metrics.fetch_contributions(client, start, now)
        self.assertEqual(activity, metrics.Contributions())
        self.assertEqual(client.query.call_count, 1)
        self.assertEqual(client.query.call_args.args[0], metrics.RECENT_QUERY)


class FormatTests(unittest.TestCase):
    def test_numbers_and_sizes(self):
        self.assertEqual(metrics.format_number(1234567), "1,234,567")
        self.assertEqual(metrics.format_number(0), "0")
        self.assertEqual(metrics.format_bytes(0), "0 B")
        self.assertEqual(metrics.format_bytes(512), "512 B")
        self.assertEqual(metrics.format_bytes(1024), "1 KB")
        self.assertEqual(metrics.format_bytes(round(18.1 * 1024**2)), "18.1 MB")
        self.assertEqual(metrics.format_kb(512 * 1024), "512 MB")
        self.assertEqual(metrics.format_kb(7864320), "7.5 GB")

    def test_trim_text(self):
        self.assertEqual(metrics.trim_text("Objective-C++"), "Objective-C++")
        self.assertEqual(metrics.trim_text("abcdefghijklmnop"), "abcdefghijkl…")
        self.assertEqual(metrics.trim_text("abcdef", 4), "abc…")


class SvgTests(unittest.TestCase):
    def test_four_cards_with_escaped_text(self):
        special = '<>&"'
        now = datetime(2026, 6, 8, tzinfo=timezone.utc)
        profile = metrics.Profile(special, None, now, 5, 6, 7)
        activity = metrics.Contributions(12345, 3000, 500)
        stats = metrics.RepositoryStats(4, 152, 67, language_bytes={special: 123, "Swift": 45})
        with TemporaryDirectory() as directory:
            output = Path(directory) / "nested" / "output"
            metrics.write_cards(output, profile, activity, stats, now)
            self.assertEqual({path.name for path in output.iterdir()}, {
                "metrics.overview.light.svg", "metrics.overview.dark.svg",
                "metrics.languages.light.svg", "metrics.languages.dark.svg",
            })
            for path in output.iterdir():
                with self.subTest(file=path.name):
                    svg = path.read_text(encoding="utf-8")
                    root = ET.fromstring(svg)
                    self.assertEqual(root.tag, "{http://www.w3.org/2000/svg}svg")
                    self.assertEqual(root.get("viewBox"), "0 0 460 310")
                    self.assertEqual((root.get("width"), root.get("height")), ("460", "310"))
                    self.assertNotIn("foreignObject", svg)
                    self.assertIn("&lt;&gt;&amp;&quot;", svg)
                    self.assertIn(special, "".join(root.itertext()))
                    self.assertIn("Updated 2026-06-08 UTC", svg)
                    background = "#0d1117" if ".dark." in path.name else "#ffffff"
                    self.assertEqual(root.find("{*}rect").get("fill"), background)
                    if ".overview." in path.name:
                        self.assertIn("12,345", svg)
                        self.assertIn("3,500", svg)
                    else:
                        self.assertIn("Public 85 · Private 67 (Non-fork) · 2 Languages", svg)
                        self.assertEqual(len(root.findall("{*}circle")), 2)
                        bar = root.find(".//{*}clipPath/{*}rect")
                        self.assertEqual([bar.get(k) for k in ("width", "height", "rx")], ["420", "10", "5"])
                        segments = root.findall("{*}g/{*}rect")
                        self.assertAlmostEqual(sum(float(rect.get("width")) for rect in segments), 420, places=3)

    def test_no_languages(self):
        svg = metrics.render_languages(metrics.RepositoryStats(0), metrics.THEMES["dark"],
                                       datetime(2026, 1, 1, tzinfo=timezone.utc))
        self.assertIn("0 Languages", svg)
        self.assertEqual(ET.fromstring(svg).findall("{*}circle"), [])


def response(**payload):
    stream = io.BytesIO(json.dumps(payload).encode("utf-8"))
    stream.headers = {}
    return stream


class ClientTests(unittest.TestCase):
    @patch("generate_metrics.datetime", wraps=datetime)
    @patch("generate_metrics.urlopen")
    def test_complete_run_without_read_org(self, urlopen, clock):
        clock.now.return_value = datetime(2026, 6, 8, tzinfo=timezone.utc)
        viewer = {
            "login": "user", "name": None, "createdAt": "2026-03-15T00:00:00Z",
            "followers": {"totalCount": 1}, "starredRepositories": {"totalCount": 2},
            "repositoriesContributedTo": {"totalCount": 3},
        }
        activity = {
            "contributionCalendar": {"totalContributions": 100},
            "totalCommitContributions": 80, "restrictedContributionsCount": 5,
            "totalPullRequestContributions": 10, "totalIssueContributions": 4,
            "totalPullRequestReviewContributions": 1,
        }
        personal = repository("user/app")
        personal["owner"] = {"__typename": "User", "login": "user"}
        repo = repository("team/secret", private=True, edges=[edge("Swift", 4096)])
        repo["owner"] = {"__typename": "Organization", "login": "team"}
        urlopen.side_effect = [
            response(data={"viewer": viewer}),
            response(errors=[{"message": (
                "Your token has not been granted the required scopes to execute this query. "
                "The 'login' field requires one of the following scopes: ['read:org']"
            )}]),
            response(data={"viewer": {"contributionsCollection": activity}}),
            response(data={"viewer": {"contributionsCollection": activity}}),
            response(data={"viewer": {"repositories": connection([personal, repo])}}),
            response(data={"organization": {"repositories": connection([repo, repository("team/extra")])}}),
        ]
        with TemporaryDirectory() as directory, patch.dict(os.environ, GITHUB_TOKEN="test"):
            output = Path(directory) / "output"
            with (
                patch.object(metrics, "OUTPUT_DIR", output),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()) as errors,
            ):
                self.assertEqual(metrics.main(), 0)
            self.assertIn("警告", errors.getvalue())
            request = json.loads(urlopen.call_args.args[0].data)
            self.assertEqual(request["query"], metrics.ORG_REPOSITORIES_QUERY)
            self.assertEqual(request["variables"], {"org": "team", "cursor": None})
            self.assertEqual(len(list(output.glob("*.svg"))), 4)
            overview = (output / "metrics.overview.light.svg").read_text(encoding="utf-8")
            self.assertIn("@user · GitHub Overview", overview)
            self.assertIn(">85</text>", overview)
            card = (output / "metrics.languages.dark.svg").read_text(encoding="utf-8")
            self.assertIn("3 Repos · 1 Orgs", card)
            self.assertIn("Public 2 · Private 1", card)
            self.assertIn("100.0% · 4 KB", card)
            self.assertNotIn("team/secret", card)

    def test_missing_token(self):
        with patch.dict(os.environ, {"GITHUB_TOKEN": ""}), redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(metrics.main(), 1)
        self.assertIn("GITHUB_TOKEN", errors.getvalue())

    @patch("generate_metrics.time.sleep")
    @patch("generate_metrics.urlopen")
    def test_transient_failures_and_request(self, urlopen, sleep):
        urlopen.side_effect = [
            URLError("通信エラー"),
            HTTPError(metrics.API_URL, 502, "", {}, io.BytesIO()),
            response(errors=[{"message": "Something went wrong while executing your query"}]),
            response(data={"viewer": {"login": "test"}}),
        ]
        with redirect_stderr(io.StringIO()):
            data = metrics.GitHubClient("test").query("query", cursor="next")
        self.assertEqual(data["viewer"]["login"], "test")
        self.assertEqual(sleep.call_args_list, [call(1), call(2), call(4)])
        request = urlopen.call_args.args[0]
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.full_url, "https://api.github.com/graphql")
        self.assertEqual(json.loads(request.data)["variables"], {"cursor": "next"})

    @patch("generate_metrics.time.sleep")
    @patch("generate_metrics.urlopen")
    def test_rate_limits_and_retry_cap(self, urlopen, sleep):
        urlopen.side_effect = [
            HTTPError(metrics.API_URL, 403, "", {"X-RateLimit-Remaining": "0"}, io.BytesIO()),
            HTTPError(metrics.API_URL, 429, "", {"Retry-After": "10"}, io.BytesIO()),
            response(errors=[{"type": "RATE_LIMITED", "message": "上限到達"}]),
            TimeoutError(),
        ]
        with redirect_stderr(io.StringIO()), self.assertRaises(RuntimeError):
            metrics.GitHubClient("test").query("query")
        self.assertEqual(urlopen.call_count, 4)
        self.assertEqual(sleep.call_args_list, [call(1), call(10), call(4)])

    @patch("generate_metrics.urlopen")
    def test_forbidden_and_invalid_queries_do_not_retry(self, urlopen):
        urlopen.side_effect = [
            response(data={"organization": None}, errors=[{"type": "FORBIDDEN", "message": "拒否"}]),
            response(errors=[{"message": "不正なクエリ"}]),
        ]
        client = metrics.GitHubClient("test")
        with self.assertRaises(metrics.AccessDenied):
            client.query("query")
        with self.assertRaisesRegex(RuntimeError, "不正なクエリ"):
            client.query("query")
        self.assertEqual(urlopen.call_count, 2)


if __name__ == "__main__":
    unittest.main()
