"""Calculate aggregate profile cards with GitHub's API and the Python standard library."""
from collections import Counter
from datetime import datetime, timezone
from http.client import HTTPException
from html import escape
import json
import os
from pathlib import Path
import re
from time import sleep
from urllib.error import URLError
from urllib.request import Request, urlopen
from xml.etree import ElementTree


def request(path, payload=None):
    # Never print API bodies, which can include private data even on failure.
    token = os.environ.get("STATS_TOKEN")
    if not token:
        raise SystemExit("Set PROFILE_STATS_TOKEN in this repository's Actions secrets.")
    req = Request("https://api.github.com/" + path,
                  data=json.dumps(payload).encode() if payload else None,
                  headers={"Authorization": "Bearer " + token,
                           "Content-Type": "application/json",
                           "Accept": "application/vnd.github+json"})
    for attempt in range(3):
        try:
            with urlopen(req, timeout=45) as response:
                data = json.load(response)
            if not data.get("errors") and not data.get("incomplete_results"):
                return data
            reason = "incomplete GitHub result or insufficient permissions"
        except (URLError, TimeoutError) as exc:
            reason = f"GitHub request failed (HTTP {getattr(exc, 'code', 'timeout')})"
        if attempt < 2:
            sleep(3 * (attempt + 1))
    raise SystemExit(reason + ". Keeping the previous cards.")


def graphql(query, **variables):
    return request("graphql", {"query": query, "variables": variables})["data"]


def account(login):
    user = graphql("""
      query($login: String!) {
        viewer { login }
        user(login: $login) {
          id
          createdAt
          followers { totalCount }
          pullRequests { totalCount }
          merged: pullRequests(states: [MERGED]) { totalCount }
          issues { totalCount }
          contributionsCollection { contributionYears }
        }
      }""", login=login)
    if user["viewer"]["login"].lower() != login.lower():
        raise SystemExit("The stats token must belong to the profile owner.")
    return user["user"]


def calendar_total(login, year, api_total):
    # Match the yearly graph a profile visitor sees. A scoped token can miss
    # activity that GitHub aggregates anonymously on the profile. No token here.
    url = f"https://github.com/users/{login}/contributions?from={year}-01-01&to={year}-12-31"
    try:
        req = Request(url, headers={"Accept": "text/html", "Accept-Language": "en"})
        with urlopen(req, timeout=15) as response:
            page = response.read().decode("utf-8")
        title = re.search(r'id="js-contribution-activity-description"[^>]*>\s*'
                          rf'([\d,]+)\s+contributions?\s+in\s+{year}\s*</h2>', page)
        if (title and f'data-from="{year}-01-01 00:00:00 UTC"' in page
                and f'data-to="{year}-12-31 23:59:59 UTC"' in page):
            total = int(title[1].replace(",", ""))
            days = re.findall(r'>([\d,]+) contributions? on [^<]+<', page)
            if total == sum(int(d.replace(",", "")) for d in days):
                return total
    except (OSError, HTTPException, ValueError):
        pass
    print(f"::warning::Cannot verify the {year} profile calendar. Using GitHub GraphQL.")
    return api_total


def contributions(login, user, today):
    # Include quiet years too. GitHub limits each collection to one year.
    first = min([int(user["createdAt"][:4]), *user["contributionsCollection"]["contributionYears"]])
    by_year = {}
    reviews = 0
    repo_ids = set()
    truncated = False
    for year in range(first, today.year + 1):
        row = graphql("""
          query($login: String!, $start: DateTime!, $end: DateTime!) {
            user(login: $login) {
              contributionsCollection(from: $start, to: $end) {
                contributionCalendar { totalContributions }
                totalPullRequestReviewContributions
                commits: commitContributionsByRepository(maxRepositories: 100) { repository { id } }
                issues: issueContributionsByRepository(maxRepositories: 100) { repository { id } }
                prs: pullRequestContributionsByRepository(maxRepositories: 100) { repository { id } }
                reviews: pullRequestReviewContributionsByRepository(maxRepositories: 100) { repository { id } }
                created: repositoryContributions(first: 100) {
                  nodes { repository { id } }
                  pageInfo { hasNextPage }
                }
              }
            }
          }""", login=login, start=f"{year}-01-01T00:00:00Z",
          end=f"{year}-12-31T23:59:59Z")["user"]["contributionsCollection"]
        # The calendar already includes private contributions. Never add them a second time.
        by_year[year] = calendar_total(login, year, row["contributionCalendar"]["totalContributions"])
        reviews += row["totalPullRequestReviewContributions"]
        # Deduplicate across contribution types AND across years. Never publish repository IDs.
        for key in ("commits", "issues", "prs", "reviews"):
            truncated |= len(row[key]) == 100
            repo_ids.update(item["repository"]["id"] for item in row[key])
        truncated |= row["created"]["pageInfo"]["hasNextPage"]
        repo_ids.update(item["repository"]["id"] for item in row["created"]["nodes"])
    count = str(len(repo_ids)) + ("+" if truncated else "")
    return by_year, reviews, count


def repositories(author, private):
    # Ask for counts only. Never fetch file contents, names or private commit messages.
    query = """
      query($cursor: String, $privacy: RepositoryPrivacy!, $private: Boolean!, $author: ID!) {
        viewer {
          repositories(first: 20, after: $cursor, ownerAffiliations: [OWNER],
                       privacy: $privacy) {
            pageInfo { endCursor hasNextPage }
            nodes {
              isFork
              stargazerCount
              languages(first: 100, orderBy: {field: SIZE, direction: DESC}) {
                edges { size node { name color } }
              }
              defaultBranchRef @include(if: $private) {
                target {
                  ... on Commit { history(first: 1, author: {id: $author}) { totalCount } }
                }
              }
            }
          }
        }
      }"""
    args = {"privacy": "PRIVATE" if private else "PUBLIC", "cursor": None,
            "private": private, "author": author}
    while True:
        page = graphql(query, **args)["viewer"]["repositories"]
        yield from page["nodes"]
        if not page["pageInfo"]["hasNextPage"]:
            break
        args["cursor"] = page["pageInfo"]["endCursor"]


def collect(login, today):
    user = account(login)
    by_year, reviews, repo_count = contributions(login, user, today)
    # Keep the existing all-time public search, including public work outside owned repos.
    public = request(f"search/commits?q=author:{login}+is:public&per_page=1")["total_count"]
    sizes = Counter()
    colors = {}
    stars = private_commits = 0
    for private in (False, True):
        for repo in repositories(user["id"], private):
            stars += repo["stargazerCount"]
            # Count all earned stars. Forks can duplicate upstream code and commit history.
            if repo["isFork"]:
                continue
            if private and repo["defaultBranchRef"]:
                private_commits += repo["defaultBranchRef"]["target"]["history"]["totalCount"]
            for edge in repo["languages"]["edges"]:
                name = edge["node"]["name"]
                sizes[name] += edge["size"]
                colors[name] = edge["node"]["color"] or "#8b949e"
    if not sizes or not private_commits or not public:
        raise SystemExit("Missing language or commit totals. Check private repository read access.")
    stats = {"Stars earned": stars, "Commits": public + private_commits,
             "Pull requests": user["pullRequests"]["totalCount"], "Repositories": repo_count,
             "Issues": user["issues"]["totalCount"], "Merged PRs": user["merged"]["totalCount"]}
    rank = ranking(stars, stats["Commits"], stats["Pull requests"], stats["Issues"],
                   reviews, user["followers"]["totalCount"])
    languages = [(name, size, colors[name]) for name, size in sizes.most_common()]
    if len(languages) > 6:
        languages = languages[:5] + [("Other", sum(size for _, size, _ in languages[5:]), "#8697ae")]
    return by_year, stats, rank, languages


# Rank formula from github-stats-extended (MIT, see LICENSE).
def ranking(stars, commits, prs, issues, reviews, followers):
    score = sum(w * (1 - 2 ** (-x / m)) for w, x, m in
                [(2, commits, 1000), (3, prs, 50), (1, issues, 25), (1, reviews, 2)])
    score += 4 * stars / (stars + 50) + followers / (followers + 10)
    percentile = 100 * (1 - score / 12)
    cutoffs = [1, 12.5, 25, 37.5, 50, 62.5, 75, 87.5, 100]
    grades = ["S", "A+", "A", "A-", "B+", "B", "B-", "C+", "C"]
    return next(grade for grade, limit in zip(grades, cutoffs) if percentile <= limit), score / 12


def text(x, y, label, size=14, color="#eaf2ff", weight=500, anchor="start"):
    return (f'<text x="{x}" y="{y}" fill="{color}" font-size="{size}" '
            f'font-weight="{weight}" text-anchor="{anchor}">{escape(str(label))}</text>')


def card(title, description, body, height=338):
    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="396" height="{height}"
 viewBox="0 0 396 {height}" role="img" aria-labelledby="title desc">
<title id="title">{escape(title)}</title><desc id="desc">{escape(description)}</desc>
<defs>
  <linearGradient id="activity" x2="0" y2="1">
    <stop stop-color="#5ce1c7"/><stop offset="1" stop-color="#207d86"/>
  </linearGradient>
  <linearGradient id="latest" x2="0" y2="1">
    <stop stop-color="#b7a3ff"/><stop offset="1" stop-color="#6856c8"/>
  </linearGradient>
</defs>
<rect x=".5" y=".5" width="395" height="{height - 1}" rx="16" fill="#101923" stroke="#293c4b"/>
<g font-family="'Segoe UI', Ubuntu, Arial, sans-serif">
{body}
</g>
</svg>
"""


def stats_card(by_year, rank, today):
    grade, fraction = rank
    total = sum(by_year.values())
    years = list(by_year)
    # Split longer histories into rows and preserve one scale across all years.
    rows = (len(years) + 7) // 8
    columns = (len(years) + rows - 1) // rows
    height = 338 + (rows - 1) * 170
    body = [
        text(22, 35, "All-time contributions", 17, weight=650),
        text(21, 82, f"{total:,}", 42, "#60e3cc", 700),
        text(23, 107, f"{years[0]} – {years[-1]}  ·  Public + private", 13, "#aec1d6"),
        '<g fill="none" stroke-width="5" transform="translate(333 57)">',
        '<circle r="32" stroke="#29364b"/>',
        f'<circle r="32" stroke="#b5a2ff" stroke-linecap="round" transform="rotate(-90)" '
        f'stroke-dasharray="{201.062 * fraction:.2f} 202"/></g>',
        text(333, 65, grade, 23, "#d4c9ff", 700, "middle"),
        text(333, 108, "Rank", 12, "#aec1d6", 550, "middle"),
    ]
    maximum = max(1, max(by_year.values()))
    for row in range(rows):
        subset = years[row*columns:(row+1)*columns]
        baseline = 258 + row * 170
        for level in range(3):
            y = baseline - 54 * level
            body.append(f'<path d="M22 {y}H374" stroke="#283847" stroke-dasharray="3 4"/>')
        for i, year in enumerate(subset):
            x = round(22 + 352 * (i + .5) / len(subset), 2)
            count = by_year[year]
            bar = max(3, round(108 * count / maximum)) if count else 0
            fill = "latest" if year == years[-1] else "activity"
            if bar:
                body.append(f'<rect x="{x-14}" y="{baseline-bar}" width="28" height="{bar}" '
                            f'rx="{min(5, bar / 2)}" fill="url(#{fill})"/>')
            body.append(text(x, baseline-bar-9, f"{count:,}", 13, weight=650, anchor="middle"))
            body.append(text(x, baseline+22, year, 13, "#b2c5da", anchor="middle"))
    body += [
        f'<path d="M22 {height-40}H374" stroke="#293b4a"/>',
        f'<circle cx="26" cy="{height-20}" r="3.5" fill="#5ce1c7"/>',
        text(37, height-15, f"Updated {today:%d %b %Y} UTC", 12, "#b2c5da"),
        text(374, height-15, "GitHub Actions", 12, "#b2c5da", anchor="end"),
    ]
    history = ", ".join(f"{y}: {n}" for y, n in by_year.items())
    return card("All-time contributions", f"{total:,} public and private contributions. {history}. "
                f"Profile rank: {grade}. Updated {today} UTC.", "\n".join(body), height)


def language_card(stats, languages, height=338):
    body = [text(22, 35, "GitHub stats", 17, weight=650)]
    labels = []
    for i, (label, value) in enumerate(stats.items()):
        x, y = 22 + 121 * (i % 3), 73 + 61 * (i // 3)
        display = f"{value:,}" if isinstance(value, int) else value
        labels.append(f"{label}: {display}")
        body.append(text(x, y, display, 23, "#eaf2ff", 650))
        body.append(text(x, y+19, label, 13, "#b2c5da"))
    body += [
        '<path d="M22 174H374" stroke="#293b4a"/>',
        text(22, 201, "Languages", 16, weight=650),
        '<clipPath id="bar"><rect x="22" y="214" width="352" height="10" rx="5"/></clipPath>',
    ]
    total = sum(size for _, size, _ in languages)
    offset = 22
    for i, (name, size, color) in enumerate(languages):
        if not re.fullmatch(r"#[a-fA-F0-9]{6}", color):
            color = "#8b949e"
        ratio = size / total
        labels.append(f"{name} {ratio:.2%}")
        width = 352 * ratio
        body.append(f'<rect clip-path="url(#bar)" x="{offset:.3f}" y="214" width="{width:.3f}" '
                    f'height="10" fill="{color}"/>')
        offset += width
        x, y = 27 + 185 * (i % 2), 252 + 29 * (i // 2)
        body.append(f'<circle cx="{x}" cy="{y-4}" r="5" fill="{color}"/>')
        body.append(text(x+12, y, name if len(name) <= 13 else name[:12]+"…", 13))
        body.append(text(x+162, y, f"{ratio:.1%}", 13, "#b2c5da", anchor="end"))
    return card("GitHub stats and languages", ", ".join(labels), "\n".join(body), height)


if __name__ == "__main__":
    today = datetime.now(timezone.utc).date()
    yearly, stats, rank, languages = collect(os.environ["GITHUB_REPOSITORY_OWNER"], today)
    output = Path("profile")
    output.mkdir(exist_ok=True)
    for filename, svg in [("stats.svg", stats_card(yearly, rank, today)),
                          ("top-langs.svg", language_card(stats, languages))]:
        ElementTree.fromstring(svg)
        (output / filename).write_text(svg, encoding="utf-8")
