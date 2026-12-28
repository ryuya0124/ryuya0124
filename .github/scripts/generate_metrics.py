"""GitHub の個人・所属組織の活動を集計し、明暗両テーマのカードを生成する。"""

import html
import json
import os
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.message import Message
from http.client import HTTPException
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

API_URL = "https://api.github.com/graphql"
OUTPUT_DIR = Path(__file__).resolve().parents[2] / "output"
MAX_RETRIES = 3
DEFAULT_COLOR = "#8b949e"
JsonObject = dict[str, Any]

PROFILE_QUERY = """
query Profile {
  viewer {
    login name createdAt
    followers { totalCount }
    starredRepositories { totalCount }
    repositoriesContributedTo(
      includeUserRepositories: true
      contributionTypes: [COMMIT, ISSUE, PULL_REQUEST, PULL_REQUEST_REVIEW]
    ) { totalCount }
  }
}
"""

ORGANIZATIONS_QUERY = """
query Organizations($cursor: String) {
  viewer {
    organizations(first: 50, after: $cursor) {
      nodes { login }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""

CONTRIBUTIONS_QUERY = """
query Contributions($from: DateTime!, $to: DateTime!) {
  viewer {
    contributionsCollection(from: $from, to: $to) {
      contributionCalendar { totalContributions }
      totalCommitContributions
      restrictedContributionsCount
      totalPullRequestContributions
      totalIssueContributions
      totalPullRequestReviewContributions
    }
  }
}
"""

RECENT_QUERY = """
query Recent($from: DateTime!, $to: DateTime!) {
  viewer {
    contributionsCollection(from: $from, to: $to) {
      contributionCalendar { totalContributions }
    }
  }
}
"""

LANGUAGE_FRAGMENT = """
fragment LanguagePage on LanguageConnection {
  edges { size node { name color } }
  pageInfo { hasNextPage endCursor }
}
"""

REPOSITORY_FRAGMENT = """
fragment RepositoryPage on RepositoryConnection {
  nodes {
    nameWithOwner isPrivate diskUsage stargazerCount forkCount
    owner { __typename login }
    releases { totalCount }
    languages(first: 10, orderBy: {field: SIZE, direction: DESC}) { ...LanguagePage }
  }
  pageInfo { hasNextPage endCursor }
}
""" + LANGUAGE_FRAGMENT

# タイムアウトを避けるため、どちらの経路でもリポジトリは最大50件ずつ取得する。
VIEWER_REPOSITORIES_QUERY = """
query ViewerRepositories($cursor: String) {
  viewer {
    repositories(first: 50, affiliations: [OWNER, ORGANIZATION_MEMBER],
                 isFork: false, after: $cursor) { ...RepositoryPage }
  }
}
""" + REPOSITORY_FRAGMENT

ORG_REPOSITORIES_QUERY = """
query OrganizationRepositories($org: String!, $cursor: String) {
  organization(login: $org) {
    repositories(first: 50, isFork: false, after: $cursor) { ...RepositoryPage }
  }
}
""" + REPOSITORY_FRAGMENT

MORE_LANGUAGES_QUERY = """
query MoreLanguages($owner: String!, $name: String!, $cursor: String!) {
  repository(owner: $owner, name: $name) {
    languages(first: 10, after: $cursor, orderBy: {field: SIZE, direction: DESC}) {
      ...LanguagePage
    }
  }
}
""" + LANGUAGE_FRAGMENT


class AccessDenied(RuntimeError):
    """指定した組織やリポジトリを参照できない。"""


class TemporaryError(RuntimeError):
    """一時的な障害で集計を完了できなかった。"""


def check_graphql_errors(errors: list[JsonObject]) -> None:
    """部分的な応答をそのまま集計せず、一時障害と権限不足を区別する。"""
    if not errors:
        return
    messages = []
    retry = False
    for error in errors:
        message = error.get("message", "不明な GraphQL エラー")
        code = error.get("type") or error.get("extensions", {}).get("code", "")
        reason = f"{code} {message}".lower().replace("_", " ")
        if any(term in reason for term in (
            "rate limit", "timeout", "timed out", "internal", "unavailable",
            "temporarily", "something went wrong", "try again",
        )):
            retry = True
        elif not any(term in reason for term in (
            "forbidden", "not found", "insufficient scopes", "not accessible",
            "not been granted the required scopes", "permission", "saml",
        )):
            raise RuntimeError(message)
        messages.append(message)
    error_type = TemporaryError if retry else AccessDenied
    raise error_type(" / ".join(messages))


def retry_delay(attempt: int, headers: Message | None) -> int:
    """指数バックオフと API 指定の待機時間のうち長い方を採用する。"""
    delay = 2 ** attempt
    if headers:
        wait = headers.get("Retry-After", "")
        reset = headers.get("X-RateLimit-Reset", "")
        if wait.isdigit():
            delay = max(delay, int(wait))
        if headers.get("X-RateLimit-Remaining") == "0" and reset.isdigit():
            delay = max(delay, int(reset) - int(time.time()))
    return delay


class GitHubClient:
    def __init__(self, token: str):
        self.token = token

    def query(self, query: str, **variables: Any) -> JsonObject:
        request = Request(
            API_URL,
            data=json.dumps({"query": query, "variables": variables}).encode("utf-8"),
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"},
            method="POST",
        )
        for attempt in range(MAX_RETRIES + 1):
            headers = None
            try:
                with urlopen(request, timeout=45) as response:
                    headers = response.headers
                    payload = json.load(response)
                check_graphql_errors(payload.get("errors", []))
                if payload.get("data") is None:
                    raise TemporaryError("GitHub からデータが返りませんでした")
                return payload["data"]
            except HTTPError as error:
                with error:
                    headers = error.headers or Message()
                    reason = f"HTTP {error.code}"
                    if error.code == 403:
                        limited = (headers.get("X-RateLimit-Remaining") == "0"
                                   or headers.get("Retry-After") or b"rate limit" in error.read().lower())
                        if not limited:
                            raise AccessDenied("GitHub API のアクセス権限がありません") from error
                    elif error.code != 429 and not 500 <= error.code < 600:
                        raise RuntimeError(f"GitHub API の呼び出しに失敗しました ({reason})") from error
            except (URLError, TimeoutError, ConnectionError, HTTPException,
                    json.JSONDecodeError, TemporaryError) as error:
                reason = str(error)

            if attempt == MAX_RETRIES:
                raise RuntimeError(f"GitHub API の再試行上限に達しました ({reason})")
            delay = retry_delay(attempt, headers)
            print(f"一時エラー ({reason})。{delay} 秒後に再試行します", file=sys.stderr)
            time.sleep(delay)


def pages(fetch: Callable[[str | None], JsonObject],
          first_page: JsonObject | None = None) -> Iterator[JsonObject]:
    """次ページがあるのにカーソルが進まない場合は不完全なカードを出力しない。"""
    page = first_page if first_page is not None else fetch(None)
    seen = set()
    while True:
        yield page
        info = page["pageInfo"]
        if not info["hasNextPage"]:
            return
        cursor = info["endCursor"]
        if not cursor or cursor in seen:
            raise RuntimeError("GitHub API のページカーソルが進みません")
        seen.add(cursor)
        page = fetch(cursor)


@dataclass
class Profile:
    login: str
    name: str | None
    created_at: datetime
    followers: int
    starred_repos: int
    contributed_repos: int


def fetch_profile(client: GitHubClient) -> Profile:
    viewer = client.query(PROFILE_QUERY)["viewer"]
    return Profile(
        login=viewer["login"],
        name=viewer["name"],
        created_at=datetime.fromisoformat(viewer["createdAt"].replace("Z", "+00:00")).astimezone(timezone.utc),
        followers=viewer["followers"]["totalCount"],
        starred_repos=viewer["starredRepositories"]["totalCount"],
        contributed_repos=viewer["repositoriesContributedTo"]["totalCount"],
    )


def fetch_organizations(client: GitHubClient) -> list[str]:
    def fetch(cursor):
        return client.query(ORGANIZATIONS_QUERY, cursor=cursor)["viewer"]["organizations"]

    try:
        return [node["login"] for page in pages(fetch) for node in page["nodes"]]
    except AccessDenied:
        print("警告: 権限不足で所属組織の一覧を取得できないため、リポジトリの所有者から組織を検出します。",
              file=sys.stderr)
        return []


@dataclass
class Contributions:
    total: int = 0
    commits: int = 0
    restricted: int = 0
    pull_requests: int = 0
    issues: int = 0
    reviews: int = 0
    last_365_days: int = 0

    @property
    def total_commits(self) -> int:
        return self.commits + self.restricted


def fetch_contributions(client: GitHubClient, created_at: datetime, now: datetime) -> Contributions:
    def fetch(query, start, end):
        interval = {"from": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "to": end.strftime("%Y-%m-%dT%H:%M:%SZ")}
        return client.query(query, **interval)["viewer"]["contributionsCollection"]

    result = Contributions()
    for year in range(created_at.year, now.year + 1):
        start = created_at if year == created_at.year else datetime(year, 1, 1, tzinfo=timezone.utc)
        end = now if year == now.year else datetime(year, 12, 31, 23, 59, 59, tzinfo=timezone.utc)
        if start >= end:
            continue
        activity = fetch(CONTRIBUTIONS_QUERY, start, end)
        result.total += activity["contributionCalendar"]["totalContributions"]
        result.commits += activity["totalCommitContributions"]
        result.restricted += activity["restrictedContributionsCount"]
        result.pull_requests += activity["totalPullRequestContributions"]
        result.issues += activity["totalIssueContributions"]
        result.reviews += activity["totalPullRequestReviewContributions"]

    recent = fetch(RECENT_QUERY, now - timedelta(days=365), now)
    result.last_365_days = recent["contributionCalendar"]["totalContributions"]
    return result


def fetch_language_edges(client: GitHubClient, repo: JsonObject) -> list[JsonObject]:
    """最初の10言語は取得済みなので、11言語以上ある場合のみ追加で問い合わせる。"""
    if repo["languages"] is None:
        return []
    owner, name = repo["nameWithOwner"].split("/", 1)

    def fetch(cursor):
        data = client.query(MORE_LANGUAGES_QUERY, owner=owner, name=name, cursor=cursor)
        return data["repository"]["languages"]

    return [edge for page in pages(fetch, repo["languages"]) for edge in page["edges"]]


def fetch_repositories(client: GitHubClient,
                       organizations: list[str]) -> tuple[dict[str, JsonObject], list[str]]:
    """リポジトリと、所有者情報で補った所属組織の一覧を返す。"""
    repositories = {}
    orgs_by_login = {org.lower(): org for org in organizations}

    def collect(org: str | None):
        def fetch(cursor):
            if org is None:
                return client.query(VIEWER_REPOSITORIES_QUERY, cursor=cursor)["viewer"]["repositories"]
            data = client.query(ORG_REPOSITORIES_QUERY, org=org, cursor=cursor)
            if data["organization"] is None:
                raise AccessDenied("組織を参照できません")
            return data["organization"]["repositories"]

        for page in pages(fetch):
            for repo in page["nodes"]:
                if org is None:
                    owner = repo.get("owner") or {}
                    login = owner.get("login")
                    if owner.get("__typename") == "Organization" and login:
                        orgs_by_login.setdefault(login.lower(), login)
                key = repo["nameWithOwner"].lower()
                if key not in repositories:
                    repositories[key] = {**repo, "languages": fetch_language_edges(client, repo)}

    collect(None)
    all_organizations = list(orgs_by_login.values())
    for org in all_organizations:
        try:
            collect(org)
        except AccessDenied:
            print(f"警告: 権限不足のため組織 {org} の残りの取得をスキップします", file=sys.stderr)
    return repositories, all_organizations


@dataclass
class RepositoryStats:
    org_count: int
    repo_count: int = 0
    private_repo_count: int = 0
    total_stars: int = 0
    total_forks: int = 0
    total_releases: int = 0
    total_disk_kb: int = 0
    language_bytes: dict[str, int] = field(default_factory=dict)
    language_colors: dict[str, str] = field(default_factory=dict)

    @property
    def public_repo_count(self) -> int:
        return self.repo_count - self.private_repo_count


def aggregate_repositories(repositories: dict[str, JsonObject], org_count: int) -> RepositoryStats:
    """両経路の重複を除いたリポジトリから、言語を除外せずに集計する。"""
    stats = RepositoryStats(org_count, repo_count=len(repositories))
    for repo in repositories.values():
        stats.private_repo_count += int(repo["isPrivate"])
        stats.total_stars += repo["stargazerCount"]
        stats.total_forks += repo["forkCount"]
        stats.total_releases += repo["releases"]["totalCount"]
        stats.total_disk_kb += repo["diskUsage"] or 0
        for edge in repo["languages"]:
            if edge["size"] <= 0:
                continue
            name = edge["node"]["name"]
            stats.language_bytes[name] = stats.language_bytes.get(name, 0) + edge["size"]
            if edge["node"]["color"]:
                stats.language_colors[name] = edge["node"]["color"]
    return stats


@dataclass(frozen=True)
class LanguageShare:
    name: str
    size: int
    color: str
    percentage: float


def language_shares(stats: RepositoryStats) -> list[LanguageShare]:
    sizes = stats.language_bytes
    total = sum(sizes.values())
    if not total:
        return []
    ranked = sorted(sizes.items(), key=lambda item: (-item[1], item[0]))
    if len(ranked) > 8:
        ranked = ranked[:7] + [("Other", sum(size for _, size in ranked[7:]))]
    return [
        LanguageShare(name, size, stats.language_colors.get(name, DEFAULT_COLOR), 100 * size / total)
        for name, size in ranked
    ]


def format_number(value: int) -> str:
    return f"{value:,}"


def format_bytes(size: int) -> str:
    units = ("B", "KB", "MB", "GB", "TB", "PB")
    value = float(size)
    index = 0
    while value >= 1024 and index < len(units) - 1:
        index += 1
        value /= 1024
    return f"{value:.1f}".removesuffix(".0") + f" {units[index]}"


def format_kb(size_kb: int) -> str:
    return format_bytes(size_kb * 1024)


def trim_text(value: str, limit: int = 13) -> str:
    return value if len(value) <= limit else value[:limit - 1] + "…"


@dataclass(frozen=True)
class Theme:
    bg: str
    border: str
    title: str
    text: str
    muted: str
    tile_bg: str
    tile_border: str
    bar_track: str


THEMES = {
    "light": Theme("#ffffff", "#d0d7de", "#0969da", "#1f2328", "#656d76", "#f6f8fa", "#d8dee4", "#eaeef2"),
    "dark": Theme("#0d1117", "#30363d", "#58a6ff", "#e6edf3", "#8b949e", "#161b22", "#30363d", "#21262d"),
}


def glyph_width(char: str) -> float:
    """フォントサイズを1としたときの文字幅を、余裕を持たせて見積もる。"""
    if char in " .,:il·":
        return 0.36
    if char in "MW@%…" or not char.isascii():
        return 1.05
    if char.isupper() or char in "mw":
        return 0.85
    return 0.64


def svg_text(x: int, y: int, value: str, size: float, color: str, weight: int = 400,
             *, right: bool = False, max_width: int | None = None) -> str:
    """長い名前や桁数の多い数値は、隣の列に入らないように横幅を制限する。"""
    anchor = "end" if right else "start"
    fit = ""
    if max_width:
        width = sum(glyph_width(char) for char in value) * size
        if width > max_width:
            # textLength に未対応の描画環境でも左端または右端を固定する。
            scale = max_width / width
            fit = f' transform="translate({x} 0) scale({scale:.4f} 1) translate({-x} 0)"'
    return (f'<text x="{x}" y="{y}" text-anchor="{anchor}" font-size="{size}" '
            f'font-weight="{weight}" fill="{color}"{fit}>{html.escape(value)}</text>')


def render_card(theme: Theme, title: str, badge: str, body: list[str], footer: str,
                now: datetime) -> str:
    return "\n".join([
        '<svg xmlns="http://www.w3.org/2000/svg" width="460" height="310" viewBox="0 0 460 310" '
        'role="img" font-family="-apple-system, BlinkMacSystemFont, Segoe UI, Helvetica, Arial, sans-serif">',
        f'<title>{html.escape(title)}</title>',
        f'<rect x="0.5" y="0.5" width="459" height="309" rx="12" fill="{theme.bg}" stroke="{theme.border}"/>',
        svg_text(20, 30, title, 16, theme.title, 600, max_width=287),
        svg_text(440, 30, badge, 11.5, theme.muted, right=True, max_width=125),
        *body,
        f'<path d="M20 264H440" stroke="{theme.border}"/>',
        svg_text(20, 289, footer, 11.5, theme.muted),
        svg_text(440, 289, f"Updated {now:%Y-%m-%d} UTC", 11.5, theme.muted, right=True),
        "</svg>",
        "",
    ])


def render_tile(theme: Theme, x: int, y: int, width: int, label: str, value: str) -> str:
    compact = width < 150
    padding = 10 if compact else 13
    return "\n".join([
        f'<rect x="{x}" y="{y}" width="{width}" height="55" rx="8" '
        f'fill="{theme.tile_bg}" stroke="{theme.tile_border}"/>',
        svg_text(x + padding, y + 19, label, 12, theme.muted, 500),
        svg_text(x + padding, y + 43, value, 18 if compact else 21, theme.text, 600,
                 max_width=width - 2 * padding),
    ])


def render_overview(profile: Profile, activity: Contributions, stats: RepositoryStats,
                    theme: Theme, now: datetime) -> str:
    tiles = [
        ("Total Contributions", activity.total),
        ("Total Commits", activity.total_commits),
        ("Last 12 Months", activity.last_365_days),
        ("Organizations", stats.org_count),
    ]
    body = [
        render_tile(theme, 20 + i % 2 * 215, 46 + i // 2 * 63, 205, label, format_number(value))
        for i, (label, value) in enumerate(tiles)
    ]
    body.append(f'<path d="M230 180V250" stroke="{theme.tile_border}"/>')
    details = [
        ("Pull Requests", format_number(activity.pull_requests)),
        ("Issues", format_number(activity.issues)),
        ("Followers", format_number(profile.followers)),
        ("Starred Repos", format_number(profile.starred_repos)),
        ("Contributed Repos", format_number(profile.contributed_repos)),
        ("Joined", str(profile.created_at.year)),
    ]
    for i, (label, value) in enumerate(details):
        x, y = 22 + i % 2 * 221, 192 + i // 2 * 26
        body.append(svg_text(x, y, label, 12.5, theme.muted))
        body.append(svg_text(x + 195, y, value, 13, theme.text, 600, right=True, max_width=76))
    return render_card(theme, f"@{profile.login} · GitHub Overview", "All Repos & Orgs",
                       body, "Full personal & org activity", now)


def render_languages(stats: RepositoryStats, theme: Theme, now: datetime) -> str:
    tiles = [
        ("Stars", format_number(stats.total_stars)),
        ("Releases", format_number(stats.total_releases)),
        ("Forks", format_number(stats.total_forks)),
        ("Storage", format_kb(stats.total_disk_kb)),
    ]
    body = [render_tile(theme, 20 + i * 107, 46, 99, label, value)
            for i, (label, value) in enumerate(tiles)]
    summary = (f"Public {format_number(stats.public_repo_count)} · "
               f"Private {format_number(stats.private_repo_count)} (Non-fork) · "
               f"{format_number(len(stats.language_bytes))} Languages")
    body.append(svg_text(20, 126, summary, 12, theme.text, max_width=420))

    track = 'x="20" y="138" width="420" height="10" rx="5"'
    body.extend([
        f'<defs><clipPath id="bar"><rect {track}/></clipPath></defs>',
        f'<rect {track} fill="{theme.bar_track}"/>',
        '<g clip-path="url(#bar)">',
    ])
    shares = language_shares(stats)
    offset = 20.0
    for share in shares:
        width = 420 * share.percentage / 100
        body.append(f'<rect x="{offset:.4f}" y="138" width="{width:.4f}" height="10" '
                    f'fill="{html.escape(share.color)}"/>')
        offset += width
    body.append("</g>")

    # 各列204pxを、ドットと余白、言語名、右寄せの割合と容量に分ける。
    for i, share in enumerate(shares):
        x, y = 20 + i % 2 * 216, 174 + i // 2 * 24
        body.append(f'<circle cx="{x + 4}" cy="{y - 4}" r="4" fill="{html.escape(share.color)}"/>')
        body.append(svg_text(x + 14, y, trim_text(share.name), 11.5, theme.text, 500, max_width=89))
        value = f"{share.percentage:.1f}% · {format_bytes(share.size)}"
        body.append(svg_text(x + 204, y, value, 11, theme.muted, right=True, max_width=95))

    badge = f"{format_number(stats.repo_count)} Repos · {format_number(stats.org_count)} Orgs"
    return render_card(theme, "Repositories & Languages", badge, body, "All non-fork repos included", now)


def write_cards(output: Path, profile: Profile, activity: Contributions,
                stats: RepositoryStats, now: datetime) -> None:
    output.mkdir(parents=True, exist_ok=True)
    for name, theme in THEMES.items():
        overview = render_overview(profile, activity, stats, theme, now)
        languages = render_languages(stats, theme, now)
        (output / f"metrics.overview.{name}.svg").write_text(overview, encoding="utf-8")
        (output / f"metrics.languages.{name}.svg").write_text(languages, encoding="utf-8")


def main() -> int:
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if not token:
        print("エラー: 環境変数 GITHUB_TOKEN に GitHub のアクセストークンを設定してください。", file=sys.stderr)
        return 1

    client = GitHubClient(token)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    try:
        profile = fetch_profile(client)
        organizations = fetch_organizations(client)
        activity = fetch_contributions(client, profile.created_at, now)
        repositories, all_organizations = fetch_repositories(client, organizations)
        stats = aggregate_repositories(repositories, len(all_organizations))
        write_cards(OUTPUT_DIR, profile, activity, stats, now)
    except (RuntimeError, OSError, KeyError, TypeError, ValueError) as error:
        print(f"エラー: カードを生成できませんでした ({error})", file=sys.stderr)
        return 1

    print(f"所属組織 {stats.org_count} 件、リポジトリ {stats.repo_count} 件、"
          f"言語 {len(stats.language_bytes)} 件を集計しました。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
