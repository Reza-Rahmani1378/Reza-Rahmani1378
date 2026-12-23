from datetime import date
from io import BytesIO
from unittest import TestCase
from unittest.mock import patch
from xml.etree import ElementTree as ET

import generate


class ProfileTests(TestCase):
    def test_calendar_uses_one_verified_total_and_never_sends_credentials(self):
        page = b'''<h2 id="js-contribution-activity-description">3 contributions in 2025</h2>
            <div data-from="2025-01-01 00:00:00 UTC" data-to="2025-12-31 23:59:59 UTC">
            <span>1 contribution on May 4th.</span><span>2 contributions on May 5th.</span></div>'''
        with patch.object(generate, "urlopen", return_value=BytesIO(page)) as fetch:
            self.assertEqual(generate.calendar_total("user", 2025, 2), 3)
            self.assertFalse(fetch.call_args.args[0].has_header("Authorization"))
        for invalid in [page.replace(b"2025", b"2026"), page.replace(b"2 contributions", b"1 contribution")]:
            with patch.object(generate, "urlopen", return_value=BytesIO(invalid)), patch("builtins.print"):
                self.assertEqual(generate.calendar_total("user", 2025, 2), 2)
        with patch.object(generate, "urlopen", side_effect=TimeoutError), patch("builtins.print"):
            self.assertEqual(generate.calendar_total("user", 2025, 2), 2)

    def test_all_years_including_inactive_year_and_private_totals(self):
        dates = []
        repo = {"repository": {"id": "private-id"}}

        def query(_, login, start, end):
            dates.append((start, end))
            return {"user": {"contributionsCollection": {
                "contributionCalendar": {"totalContributions": [23, 0, 12][len(dates)-1]},
                "totalPullRequestReviewContributions": 0 if len(dates) == 2 else 1,
                "commits": [repo], "prs": [repo], "issues": [], "reviews": [],
                "created": {"nodes": [{"repository": {"id": "second-id"}}],
                            "pageInfo": {"hasNextPage": False}},
            }}}

        account = {"createdAt": "2024-12-02T11:00:00Z",
                   "contributionsCollection": {"contributionYears": [2026, 2024]}}
        today = date(2026, 2, 4)
        with patch.object(generate, "graphql", query), \
                patch.object(generate, "calendar_total", lambda login, year, value: value):
            yearly, reviews, repos = generate.contributions("user", account, today)
        self.assertEqual(dates, [(f"{y}-01-01T00:00:00Z", f"{y}-12-31T23:59:59Z")
                                 for y in [2024, 2025, 2026]])
        self.assertEqual(yearly, {2024: 23, 2025: 0, 2026: 12})
        self.assertEqual((reviews, repos), (2, "2"))
        svg = generate.stats_card(yearly, ("B-", .3), today)
        self.assertIn("35 public and private contributions", svg)
        self.assertNotIn("private-id", svg)
        ET.fromstring(svg)

    def test_zero_and_long_history(self):
        for n in [1, 7, 8, 9, 18]:
            counts = {2026-i: 0 for i in reversed(range(n))}
            svg = generate.stats_card(counts, ("C", 0), date(2026, 1, 1))
            ET.fromstring(svg)
            for year in counts:
                self.assertIn(f">{year}</text>", svg)

    def test_escape_labels_and_discard_invalid_colors(self):
        svg = generate.language_card({}, [('A&B', 5, 'invalid" onclick="test')])
        ET.fromstring(svg)
        self.assertIn("A&amp;B", svg)
        self.assertNotIn("onclick", svg)

    def test_rank_is_calculated_without_rounding_up_the_letter(self):
        low = generate.ranking(49, 424, 21, 0, 0, 14)
        high = generate.ranking(49, 425, 25, 0, 0, 14)
        self.assertGreater(high[1], low[1])
        self.assertEqual(high[0], low[0])
        self.assertEqual(low[0], "B-")
