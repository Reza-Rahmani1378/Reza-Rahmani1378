"""Calculate aggregate profile cards with GitHub's API and the Python standard library."""
from collections import Counter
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
          followers { totalCount }
          pullRequests { totalCount }
          issues { totalCount }
          repositoriesContributedTo(first: 1, includeUserRepositories: true,
            contributionTypes: [COMMIT, ISSUE, PULL_REQUEST, REPOSITORY]) { totalCount }
          contributionsCollection { contributionYears totalPullRequestReviewContributions }
        }
      }""", login=login)
    if user["viewer"]["login"].lower() != login.lower():
        raise SystemExit("The stats token must belong to the profile owner.")
    return user["user"]


def contributions(login, years):
    # GitHub's calendar already includes private contributions. Do not add them twice.
    fields = " ".join(
        f'y{y}: contributionsCollection(from:"{y}-01-01T00:00:00Z",'
        f'to:"{y}-12-31T23:59:59Z") {{ contributionCalendar {{ totalContributions }} }}'
        for y in years
    )
    result = graphql("query($login:String!){user(login:$login){" + fields + "}}", login=login)
    return sum(year["contributionCalendar"]["totalContributions"] for year in result["user"].values())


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


def collect(login):
    user = account(login)
    activity = user["contributionsCollection"]
    total = contributions(login, activity["contributionYears"])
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
    stats = [stars, total, public + private_commits, user["pullRequests"]["totalCount"],
             user["issues"]["totalCount"], user["repositoriesContributedTo"]["totalCount"]]
    rank = ranking(stats, activity["totalPullRequestReviewContributions"], user["followers"]["totalCount"])
    return stats, rank, [(name, size, colors[name]) for name, size in sizes.most_common(6)]


# Rank formula and Tokyo Night colors from github-stats-extended (MIT, see LICENSE).
def ranking(stats, reviews, followers):
    stars, _, commits, prs, issues, _ = stats
    score = sum(w * (1 - 2 ** (-x / m)) for w, x, m in
                [(2, commits, 1000), (3, prs, 50), (1, issues, 25), (1, reviews, 2)])
    score += 4 * stars / (stars + 50) + followers / (followers + 10)
    percentile = 100 * (1 - score / 12)
    cutoffs = [1, 12.5, 25, 37.5, 50, 62.5, 75, 87.5, 100]
    grades = ["S", "A+", "A", "A-", "B+", "B", "B-", "C+", "C"]
    return next(grade for grade, limit in zip(grades, cutoffs) if percentile <= limit), score / 12


def card(width, height, title, description, body):
    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}"
 viewBox="0 0 {width} {height}" role="img" aria-labelledby="title desc">
<title id="title">{escape(title)}</title><desc id="desc">{escape(description)}</desc>
<style>
  text {{font-family:'Segoe UI', Ubuntu, sans-serif; fill:#38bdae}}
  .title {{font-size:18px; font-weight:600; fill:#70a5fd}}
  .stat {{font-size:14px; font-weight:600}}
  .lang {{font-size:11px}}
  .icon {{fill:none; stroke:#bf91f3; stroke-width:1.5; stroke-linejoin:round; stroke-linecap:round}}
  @media (prefers-reduced-motion:no-preference) {{
    .row {{animation:appear .45s ease-out backwards}}
    @keyframes appear {{from {{opacity:0}} to {{opacity:1}}}}
  }}
</style>
<rect width="100%" height="100%" rx="5" fill="#1a1b27"/>
<text x="25" y="35" class="title">{escape(title)}</text>
{body}
</svg>
"""


def stats_card(stats, rank):
    labels = ["Total Stars Earned", "Total Contributions", "Total Commits",
              "Total PRs", "Total Issues", "Contributed to (last year)"]
    icons = [
        "M8 1l2.2 4.6 5 .7-3.6 3.5.9 5L8 12.4l-4.5 2.4.9-5L.8 6.3l5-.7Z",
        "M8 1a7 7 0 1 0 .01 0M8 5v6M5 8h6",
        "M1 2v4h4M1.5 6a6.7 6.7 0 1 1 .2 4M8 4v4l3 2",
        "M3 5v6M3 1a2 2 0 1 0 .01 0M3 11a2 2 0 1 0 .01 0M13 11a2 2 0 1 0 .01 0M13 11V6q0-3-3-3H8m2-2L8 3l2 2",
        "M8 1a7 7 0 1 0 .01 0M8 5v3.5m0 3v.2",
        "M3 14V3q0-2 2-2h8v13H9M3 14q0-3 2-3h8M6 4v4",
    ]
    grade, fraction = rank
    body = []
    for i, (label, value, icon) in enumerate(zip(labels, stats, icons)):
        body.append(f'''<g class="row stat" transform="translate(25 {55 + 25*i})" style="animation-delay:{i*75}ms">
<path class="icon" d="{icon}"/>
<text x="25" y="13">{label}:</text><text x="245" y="13">{value:,}</text></g>''')
    body.append(f'''<g transform="translate(382 124)">
<g stroke="#70a5fd" stroke-width="6" fill="none">
<circle r="40" opacity=".2"/>
<circle r="40" transform="rotate(-90)" stroke-linecap="round" stroke-dasharray="{251.33*fraction:.2f} 252"/>
</g><text y="8" text-anchor="middle" font-size="24" font-weight="800">{grade}</text></g>''')
    desc = ", ".join(f"{k}: {v}" for k, v in zip(labels, stats))
    return card(467, 220, "Reza Rahmani's GitHub Stats", f"{desc}, Rank: {grade}", "\n".join(body))


def language_card(languages):
    total = sum(size for _, size, _ in languages)
    segments, items, labels = [], [], []
    left = 0
    for i, (name, size, color) in enumerate(languages):
        if not re.fullmatch(r"#[a-fA-F0-9]{6}", color):
            color = "#8b949e"
        ratio = size / total
        labels.append(f"{name} {ratio:.2%}")
        width = 250 * ratio
        segments.append(f'<rect x="{left:.2f}" width="{width:.2f}" height="8" fill="{color}"/>')
        left += width
        x, y = 25 + 133 * (i // 3), 85 + 25 * (i % 3)
        items.append(f'''<g class="row" transform="translate({x} {y})">
<circle cx="5" r="5" fill="{color}"/>
<text x="15" y="4" class="lang">{escape(labels[-1])}</text></g>''')
    body = ['<clipPath id="bar"><rect width="250" height="8" rx="4"/></clipPath>',
            '<g transform="translate(25 55)" clip-path="url(#bar)">', *segments, '</g>', *items]
    return card(300, 165, "Most Used Languages", ", ".join(labels), "\n".join(body))


if __name__ == "__main__":
    stats, rank, languages = collect(os.environ["GITHUB_REPOSITORY_OWNER"])
    output = Path("profile")
    output.mkdir(exist_ok=True)
    for filename, svg in [("stats.svg", stats_card(stats, rank)),
                          ("top-langs.svg", language_card(languages))]:
        ElementTree.fromstring(svg)
        (output / filename).write_text(svg, encoding="utf-8")
