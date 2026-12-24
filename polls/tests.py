"""Test suite for the polls app.

Covers the core voting mechanics (single + ranked), the tamper-proof anonymous
token, the race-safe counter updates (including the IntegrityError -> AlreadyVoted
fallback), and the main view flows. Run with ``python manage.py test polls``.
"""

from datetime import timedelta
import re
import threading
from unittest.mock import patch

from django.conf import settings
from django.contrib.admin.sites import AdminSite
from django.contrib.auth.models import User
from django.contrib.messages import constants as message_constants
from django.contrib.messages.storage.base import Message
from django.core import mail
from django.core.cache import cache
from django.core.management import CommandError, call_command
from django.db import IntegrityError, connection, close_old_connections, transaction
from django.template import Context, Template
from django.test import RequestFactory, TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from .admin import BallotAdmin, ChoiceAdmin, ChoiceInline, PollAdmin, VoteAdmin
from .exceptions import AlreadyVoted, InvalidVote, PollClosed, RateLimited
from .models import Ballot, Choice, Poll, Vote
from .signing import cookie_name, mint_voter_token, verify_voter_token
from .templatetags.poll_extras import pct
from .throttling import anonymized_ip, client_ip, vote_attempt_allowed


def make_poll(title="Test poll", poll_type="single", voting_mode="anonymous",
              n_choices=3, **kwargs):
    """Factory: create a poll with ``n_choices`` choices."""
    poll = Poll.objects.create(
        title=title, poll_type=poll_type, voting_mode=voting_mode, **kwargs
    )
    Choice.objects.bulk_create(
        [Choice(poll=poll, text=f"Choice {i}", order=i) for i in range(n_choices)]
    )
    return poll


# ---------------------------------------------------------------------------
# Poll status & visibility helpers
# ---------------------------------------------------------------------------
class PollStatusTests(TestCase):
    def setUp(self):
        self.poll = make_poll()

    def test_active_when_no_expiry(self):
        self.assertTrue(self.poll.is_active)
        self.assertFalse(self.poll.is_expired)

    def test_expired_when_expiry_in_past(self):
        self.poll.expires_at = timezone.now() - timedelta(hours=1)
        self.poll.save()
        self.assertTrue(self.poll.is_expired)
        self.assertFalse(self.poll.is_active)

    def test_not_expired_when_expiry_in_future(self):
        self.poll.expires_at = timezone.now() + timedelta(hours=1)
        self.poll.save()
        self.assertFalse(self.poll.is_expired)

    def test_results_visible_by_default(self):
        self.assertTrue(self.poll.results_visible(user=None))

    def test_results_hidden_when_frozen(self):
        self.poll.results_frozen = True
        self.poll.save()
        self.assertFalse(self.poll.results_visible(user=None))

    def test_results_visible_to_owner_when_frozen(self):
        owner = User.objects.create_user("owner", password="x")
        self.poll.created_by = owner
        self.poll.results_frozen = True
        self.poll.save()
        self.assertTrue(self.poll.results_visible(user=owner))

    def test_results_visible_to_superuser_when_frozen(self):
        admin = User.objects.create_superuser("admin", password="x", email="a@a")
        self.poll.results_frozen = True
        self.poll.save()
        self.assertTrue(self.poll.results_visible(user=admin))

    def test_empty_poll_has_zero_totals(self):
        self.assertEqual(self.poll.total_votes(), 0)
        self.assertEqual(self.poll.total_ballots(), 0)


# ---------------------------------------------------------------------------
# Single-choice voting
# ---------------------------------------------------------------------------
class SingleVoteTests(TestCase):
    def setUp(self):
        self.poll = make_poll(n_choices=3)
        self.choice = self.poll.choices.first()

    def test_cast_vote_increments_counter(self):
        ballot = self.poll.cast_vote(voter_token="tok-1", choice_id=self.choice.id)
        self.assertEqual(ballot.voter_token, "tok-1")
        self.choice.refresh_from_db()
        self.assertEqual(self.choice.vote_count, 1)
        self.assertEqual(self.poll.total_votes(), 1)

    def test_same_token_cannot_vote_twice(self):
        self.poll.cast_vote(voter_token="tok-1", choice_id=self.choice.id)
        with self.assertRaises(AlreadyVoted):
            self.poll.cast_vote(voter_token="tok-1", choice_id=self.choice.id)

    def test_distinct_tokens_each_count(self):
        for i in range(3):
            self.poll.cast_vote(voter_token=f"tok-{i}", choice_id=self.choice.id)
        self.choice.refresh_from_db()
        self.assertEqual(self.choice.vote_count, 3)
        self.assertEqual(self.poll.total_ballots(), 3)

    def test_invalid_choice_id_rejected(self):
        with self.assertRaises(InvalidVote):
            self.poll.cast_vote(voter_token="tok-1", choice_id=999999)

    def test_missing_choice_rejected(self):
        with self.assertRaises(InvalidVote):
            self.poll.cast_vote(voter_token="tok-1", choice_id=None)

    def test_expired_poll_rejects_vote(self):
        self.poll.expires_at = timezone.now() - timedelta(minutes=5)
        self.poll.save()
        with self.assertRaises(PollClosed):
            self.poll.cast_vote(voter_token="tok-1", choice_id=self.choice.id)

    def test_anonymous_poll_requires_token(self):
        with self.assertRaises(InvalidVote):
            self.poll.cast_vote(voter_token="", choice_id=self.choice.id)


# ---------------------------------------------------------------------------
# Ranked-choice voting (Borda)
# ---------------------------------------------------------------------------
class RankedVoteTests(TestCase):
    def setUp(self):
        self.poll = make_poll(poll_type="ranked", n_choices=3)
        self.ids = list(self.poll.choices.values_list("id", flat=True))

    def test_borda_scores_assigned_correctly(self):
        # rank 1 -> 3 pts, rank 2 -> 2 pts, rank 3 -> 1 pt
        rankings = {self.ids[0]: 1, self.ids[1]: 2, self.ids[2]: 3}
        self.poll.cast_vote(voter_token="tok-1", rankings=rankings)
        c1, c2, c3 = (self.poll.choices.get(id=cid) for cid in self.ids)
        self.assertEqual(c1.borda_score, 3)
        self.assertEqual(c2.borda_score, 2)
        self.assertEqual(c3.borda_score, 1)
        self.assertEqual(c1.vote_count, 1)  # first-place vote
        self.assertEqual(self.poll.total_votes(), 6)  # 3 + 2 + 1

    def test_missing_choice_rank_rejected(self):
        rankings = {self.ids[0]: 1, self.ids[1]: 2}
        with self.assertRaises(InvalidVote):
            self.poll.cast_vote(voter_token="tok-1", rankings=rankings)

    def test_duplicate_ranks_rejected(self):
        rankings = {self.ids[0]: 1, self.ids[1]: 1, self.ids[2]: 2}
        with self.assertRaises(InvalidVote):
            self.poll.cast_vote(voter_token="tok-1", rankings=rankings)

    def test_rank_gap_rejected(self):
        rankings = {self.ids[0]: 1, self.ids[1]: 3, self.ids[2]: 4}
        with self.assertRaises(InvalidVote):
            self.poll.cast_vote(voter_token="tok-1", rankings=rankings)

    def test_ranked_double_vote_blocked(self):
        rankings = {self.ids[0]: 1, self.ids[1]: 2, self.ids[2]: 3}
        self.poll.cast_vote(voter_token="tok-1", rankings=rankings)
        with self.assertRaises(AlreadyVoted):
            self.poll.cast_vote(voter_token="tok-1", rankings=rankings)


# ---------------------------------------------------------------------------
# Authenticated polls
# ---------------------------------------------------------------------------
class AuthenticatedPollTests(TestCase):
    def setUp(self):
        self.poll = make_poll(voting_mode="authenticated", n_choices=2)
        self.user = User.objects.create_user("alice", password="secret")
        self.choice = self.poll.choices.first()

    def test_anonymous_rejected_on_auth_poll(self):
        with self.assertRaises(InvalidVote):
            self.poll.cast_vote(voter_token="tok", choice_id=self.choice.id)

    def test_authenticated_user_can_vote(self):
        ballot = self.poll.cast_vote(user=self.user, choice_id=self.choice.id)
        self.assertEqual(ballot.user, self.user)
        self.choice.refresh_from_db()
        self.assertEqual(self.choice.vote_count, 1)

    def test_same_user_cannot_vote_twice(self):
        self.poll.cast_vote(user=self.user, choice_id=self.choice.id)
        with self.assertRaises(AlreadyVoted):
            self.poll.cast_vote(user=self.user, choice_id=self.choice.id)

    def test_different_users_can_each_vote(self):
        bob = User.objects.create_user("bob", password="secret")
        self.poll.cast_vote(user=self.user, choice_id=self.choice.id)
        self.poll.cast_vote(user=bob, choice_id=self.choice.id)
        self.choice.refresh_from_db()
        self.assertEqual(self.choice.vote_count, 2)


# ---------------------------------------------------------------------------
# Race safety: the unique constraint is the real guard
# ---------------------------------------------------------------------------
class RaceSafetyTests(TestCase):
    def test_concurrent_double_vote_raises_already_voted_not_500(self):
        """If has_voted() misses a concurrent insert, the unique constraint
        catches it and we translate IntegrityError into AlreadyVoted."""
        poll = make_poll(n_choices=2)
        choice = poll.choices.first()
        poll.cast_vote(voter_token="tok-1", choice_id=choice.id)
        # Simulate the race: pretend has_voted doesn't see the existing ballot.
        with patch.object(Poll, "has_voted", return_value=False):
            with self.assertRaises(AlreadyVoted):
                poll.cast_vote(voter_token="tok-1", choice_id=choice.id)
        self.assertEqual(Ballot.objects.filter(poll=poll).count(), 1)


# ---------------------------------------------------------------------------
# Token signing
# ---------------------------------------------------------------------------
class TokenSigningTests(TestCase):
    def test_minted_token_verifies(self):
        token = mint_voter_token(poll_id=42)
        self.assertIsNotNone(verify_voter_token(token, poll_id=42))

    def test_token_wrong_poll_rejected(self):
        token = mint_voter_token(poll_id=42)
        self.assertIsNone(verify_voter_token(token, poll_id=99))

    def test_garbage_token_rejected(self):
        self.assertIsNone(verify_voter_token("not-a-real-token", poll_id=42))

    def test_empty_token_rejected(self):
        self.assertIsNone(verify_voter_token("", poll_id=42))

    def test_cookie_name_scoped_per_poll(self):
        self.assertEqual(cookie_name(1), "poll_voter_1")
        self.assertNotEqual(cookie_name(1), cookie_name(2))


# ---------------------------------------------------------------------------
# Template tag
# ---------------------------------------------------------------------------
class PctTagTests(TestCase):
    def test_simple_percentage(self):
        self.assertEqual(pct(3, 10), 30)

    def test_zero_total_returns_zero(self):
        self.assertEqual(pct(5, 0), 0)

    def test_rounds_to_nearest(self):
        self.assertEqual(pct(2, 3), 67)

    def test_full_total(self):
        self.assertEqual(pct(10, 10), 100)


# ---------------------------------------------------------------------------
# Views (HTTP flow)
# ---------------------------------------------------------------------------
class ViewTests(TestCase):
    def setUp(self):
        self.poll = make_poll(n_choices=2)
        self.choice = self.poll.choices.first()

    def test_home_lists_polls(self):
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, self.poll.title)

    def test_detail_sets_voter_cookie_for_anonymous_poll(self):
        resp = self.client.get(f"/{self.poll.slug}/")
        self.assertEqual(resp.status_code, 200)
        self.assertIn(cookie_name(self.poll.id), resp.cookies)

    def test_detail_404_for_unknown_slug(self):
        resp = self.client.get("/no-such-poll/")
        self.assertEqual(resp.status_code, 404)

    def test_vote_post_records_vote(self):
        resp = self.client.post(
            f"/{self.poll.slug}/vote/", {"choice": self.choice.id}
        )
        self.assertEqual(resp.status_code, 200)
        self.choice.refresh_from_db()
        self.assertEqual(self.choice.vote_count, 1)
        self.assertEqual(Ballot.objects.count(), 1)

    def test_stored_voter_token_fits_field_max_length(self):
        """Regression: the view flow must store the short voter id (16 hex
        chars) on Ballot.voter_token, NOT the full signed token. The signed
        blob is ~70 chars and exceeds the field's max_length=64 — silently
        tolerated by SQLite but a hard DataError on PostgreSQL/MySQL."""
        self.client.post(f"/{self.poll.slug}/vote/", {"choice": self.choice.id})
        ballot = Ballot.objects.get()
        max_length = Ballot._meta.get_field("voter_token").max_length
        self.assertLessEqual(
            len(ballot.voter_token), max_length,
            f"stored voter_token is {len(ballot.voter_token)} chars, "
            f"field max_length is {max_length}",
        )
        # The voter id is 16 hex chars with no separators; the signed blob
        # contains ":" separators and is ~70 chars.
        self.assertEqual(len(ballot.voter_token), 16)
        self.assertNotIn(":", ballot.voter_token)

    def test_double_vote_does_not_add_second_ballot(self):
        self.client.post(f"/{self.poll.slug}/vote/", {"choice": self.choice.id})
        # The test client preserves the voter cookie, so the second POST is
        # recognised as a repeat and rejected at the ballot layer.
        self.client.post(f"/{self.poll.slug}/vote/", {"choice": self.choice.id})
        self.assertEqual(Ballot.objects.count(), 1)
        self.choice.refresh_from_db()
        self.assertEqual(self.choice.vote_count, 1)

    def test_results_partial_responds(self):
        self.poll.cast_vote(voter_token="tok-1", choice_id=self.choice.id)
        resp = self.client.get(f"/{self.poll.slug}/results/")
        self.assertEqual(resp.status_code, 200)

    def test_results_html_contains_no_template_comment(self):
        # Regression: a multi-line {# ... #} comment used to leak its text to
        # voters above the result bars — Django's {# #} only works on a single
        # line, so the raw comment was rendered. Multi-line comments must use
        # {% comment %}...{% endcomment %}.
        self.poll.cast_vote(voter_token="tok-1", choice_id=self.choice.id)
        for url in (f"/{self.poll.slug}/results/", f"/{self.poll.slug}/results-page/"):
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200)
            self.assertNotIn(b"{#", resp.content)
            self.assertNotIn(b"Compute the aggregate totals", resp.content)

    def test_favicon_redirects_to_static_asset(self):
        # Regression: /favicon.ico used to 404 on every page.
        resp = self.client.get("/favicon.ico")
        self.assertEqual(resp.status_code, 301)
        self.assertEqual(resp["Location"], "/static/favicon.ico")

    def test_qr_endpoint_returns_png(self):
        resp = self.client.get(f"/{self.poll.slug}/qr.png")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Type"], "image/png")

    def test_create_requires_login(self):
        resp = self.client.get("/create/")
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/accounts/login/", resp["Location"])

    def test_results_page_renders(self):
        resp = self.client.get(f"/{self.poll.slug}/results-page/")
        self.assertEqual(resp.status_code, 200)


# ---------------------------------------------------------------------------
# Security: anonymous voter cookie flags + token/cookie lifetime alignment
# ---------------------------------------------------------------------------
class AnonymousCookieTests(TestCase):
    def setUp(self):
        self.poll = make_poll(n_choices=2)

    def test_cookie_max_age_does_not_exceed_token_max_age(self):
        # The cookie must not outlive the signed token inside it, otherwise an
        # expired token + live cookie lets a visitor be minted a fresh token
        # and vote again within the cookie's life.
        self.assertLessEqual(
            settings.POLL_SETTINGS["ANON_COOKIE_MAX_AGE"],
            settings.POLL_SETTINGS["ANON_TOKEN_MAX_AGE"],
        )

    def test_detail_sets_httponly_lax_cookie(self):
        resp = self.client.get(f"/{self.poll.slug}/")
        c = resp.cookies[cookie_name(self.poll.id)]
        self.assertTrue(c["httponly"])
        self.assertEqual(c["samesite"], "Lax")

    def test_cookie_max_age_matches_setting(self):
        resp = self.client.get(f"/{self.poll.slug}/")
        c = resp.cookies[cookie_name(self.poll.id)]
        self.assertEqual(int(c["max-age"]), settings.POLL_SETTINGS["ANON_COOKIE_MAX_AGE"])

    @override_settings(DEBUG=True)
    def test_cookie_not_secure_in_dev(self):
        # DEBUG=True -> Secure=False so the browser sets the cookie over plain
        # HTTP during local development.
        resp = self.client.get(f"/{self.poll.slug}/")
        self.assertFalse(resp.cookies[cookie_name(self.poll.id)]["secure"])

    @override_settings(DEBUG=False)
    def test_cookie_marked_secure_in_production(self):
        # DEBUG=False -> Secure=True so the cookie is never leaked over HTTP.
        resp = self.client.get(f"/{self.poll.slug}/")
        self.assertTrue(resp.cookies[cookie_name(self.poll.id)]["secure"])


# ---------------------------------------------------------------------------
# Security: CSP header, nonce, and frame restrictions
# ---------------------------------------------------------------------------
class SecurityHeadersTests(TestCase):
    def setUp(self):
        self.poll = make_poll(n_choices=2)

    def test_csp_header_present_with_nonce(self):
        resp = self.client.get("/")
        csp = resp["Content-Security-Policy"]
        self.assertIn("script-src", csp)
        # A per-request nonce is injected so inline scripts can run without a
        # blanket 'unsafe-inline'.
        self.assertIn("'nonce-", csp)

    @override_settings(DEBUG=True)
    def test_csp_unsafe_inline_kept_in_dev(self):
        # DEBUG=True -> 'unsafe-inline' retained for dev convenience. A nonce
        # takes precedence over 'unsafe-inline' per the CSP spec, so the nonce
        # still governs inline scripts.
        resp = self.client.get("/")
        script_src = resp["Content-Security-Policy"].split("script-src")[1].split(";")[0]
        self.assertIn("'unsafe-inline'", script_src)

    @override_settings(DEBUG=False)
    def test_csp_unsafe_inline_dropped_in_production(self):
        resp = self.client.get("/")
        script_src = resp["Content-Security-Policy"].split("script-src")[1].split(";")[0]
        self.assertNotIn("'unsafe-inline'", script_src)
        self.assertIn("'nonce-", script_src)

    def test_normal_page_denies_framing(self):
        resp = self.client.get(f"/{self.poll.slug}/")
        self.assertEqual(resp["X-Frame-Options"], "DENY")
        fa = resp["Content-Security-Policy"].split("frame-ancestors")[1].split(";")[0]
        self.assertIn("'none'", fa)

    def test_widget_allows_framing(self):
        resp = self.client.get(f"/{self.poll.slug}/widget/")
        # xframe_options_exempt -> no legacy X-Frame-Options header on widget.
        self.assertNotIn("X-Frame-Options", resp)
        fa = resp["Content-Security-Policy"].split("frame-ancestors")[1].split(";")[0]
        self.assertIn("*", fa)

    def test_other_security_headers(self):
        resp = self.client.get("/")
        self.assertEqual(resp["X-Content-Type-Options"], "nosniff")
        self.assertEqual(resp["Referrer-Policy"], "strict-origin-when-cross-origin")
        self.assertIn("geolocation=()", resp["Permissions-Policy"])


# ---------------------------------------------------------------------------
# Authorization: only the owner / a superuser may freeze results
# ---------------------------------------------------------------------------
class FreezeAuthorizationTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user("owner", password="secret")
        self.poll = make_poll(n_choices=2)
        self.poll.created_by = self.owner
        self.poll.save()

    def test_anonymous_redirected_to_login(self):
        resp = self.client.post(f"/{self.poll.slug}/freeze/")
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/accounts/login/", resp["Location"])
        self.poll.refresh_from_db()
        self.assertFalse(self.poll.results_frozen)

    def test_non_owner_cannot_freeze(self):
        other = User.objects.create_user("other", password="secret")
        self.client.force_login(other)
        resp = self.client.post(f"/{self.poll.slug}/freeze/")
        self.assertEqual(resp.status_code, 302)
        self.poll.refresh_from_db()
        self.assertFalse(self.poll.results_frozen)  # state unchanged

    def test_owner_can_freeze(self):
        self.client.force_login(self.owner)
        resp = self.client.post(f"/{self.poll.slug}/freeze/")
        self.assertEqual(resp.status_code, 302)
        self.poll.refresh_from_db()
        self.assertTrue(self.poll.results_frozen)

    def test_superuser_can_freeze(self):
        admin = User.objects.create_superuser("admin", password="x", email="a@a")
        self.client.force_login(admin)
        resp = self.client.post(f"/{self.poll.slug}/freeze/")
        self.assertEqual(resp.status_code, 302)
        self.poll.refresh_from_db()
        self.assertTrue(self.poll.results_frozen)


# ---------------------------------------------------------------------------
# Performance: the results partial must not run per-choice queries (no N+1)
# ---------------------------------------------------------------------------
class ResultsQueryCountTests(TestCase):
    def _count_queries(self, n_choices):
        poll = make_poll(n_choices=n_choices)
        choices = list(poll.choices.all())
        poll.cast_vote(voter_token="tok-1", choice_id=choices[0].id)
        with CaptureQueriesContext(connection) as ctx:
            resp = self.client.get(f"/{poll.slug}/results/")
        self.assertEqual(resp.status_code, 200)
        return len(ctx.captured_queries)

    def test_query_count_does_not_scale_with_choices(self):
        # The defining property of "no N+1": increasing the choice count must
        # not increase the query count. Before the fix the results partial ran
        # an aggregate + a choice.poll lookup per choice (~2 queries/choice).
        small = self._count_queries(3)
        large = self._count_queries(8)
        self.assertEqual(
            small, large,
            f"query count grew with choice count ({small} -> {large}); N+1 present.",
        )


class PollResultsPayloadQueryCountTests(TestCase):
    """
    ``Poll.results()`` must stay a two-query payload regardless of choice
    count. Regression: the payload read each score via
    ``choice.effective_score``, which dereferences ``choice.poll`` — one
    poll-row query per choice, the exact N+1 that ``percentage_bar``
    documents avoiding. The score now comes straight off the choice fields
    (``self`` already knows whether the poll is ranked).
    """

    def test_payload_query_count_does_not_scale_with_choices(self):
        def count(n_choices):
            poll = make_poll(n_choices=n_choices)
            with CaptureQueriesContext(connection) as ctx:
                poll.results()
            return len(ctx.captured_queries)

        small = count(3)
        large = count(8)
        self.assertEqual(
            small, large,
            f"results() query count grew with choice count ({small} -> {large}); "
            "the effective_score N+1 is back.",
        )

    def test_payload_values_match_total_votes_for_single_polls(self):
        poll = make_poll(n_choices=3)
        first = poll.choices.first()
        last = poll.choices.last()
        poll.cast_vote(voter_token="tok-1", choice_id=first.id)
        poll.cast_vote(voter_token="tok-2", choice_id=first.id)
        poll.cast_vote(voter_token="tok-3", choice_id=last.id)
        pairs, total = poll.results()
        self.assertEqual(total, 3)
        by_id = {choice.id: percent for choice, percent in pairs}
        self.assertAlmostEqual(by_id[first.id], round(2 / 3 * 100, 1))
        self.assertAlmostEqual(by_id[last.id], round(1 / 3 * 100, 1))

    def test_payload_values_match_borda_for_ranked_polls(self):
        poll = make_poll(poll_type="ranked", n_choices=3)
        ids = list(poll.choices.values_list("id", flat=True))
        poll.cast_vote(voter_token="tok-1", rankings={ids[0]: 1, ids[1]: 2, ids[2]: 3})
        pairs, total = poll.results()
        self.assertEqual(total, 6)  # 3 + 2 + 1
        by_id = {choice.id: percent for choice, percent in pairs}
        self.assertAlmostEqual(by_id[ids[0]], round(3 / 6 * 100, 1))
        self.assertAlmostEqual(by_id[ids[1]], round(2 / 6 * 100, 1))
        self.assertAlmostEqual(by_id[ids[2]], round(1 / 6 * 100, 1))
