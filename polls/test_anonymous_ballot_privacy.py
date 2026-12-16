"""
Regression tests: anonymous ballots must never store a voter account —
and never store the voter's raw IP address.

A vote on an anonymous poll must be unattributable. Regression (review
finding): ``cast_vote()`` used to save the authenticated account on
*anonymous* polls too whenever the voter happened to be logged in, so a
ballot promised to be anonymous was silently linkable to a user in the
database — and exposed in the Django admin's Ballot page. An anonymous
ballot must carry no account at all: the signed voter token is the only
identity, no matter who was logged in when the vote was cast. The per-IP
ballot cap remains the abuse brake; strict one-vote-per-person is the
authenticated mode's job. Migration ``0005_anonymous_ballot_privacy``
scrubs any legacy account links recorded under the old behaviour.

Second review finding, same theme: the per-IP cap used to make ballots keep
the voter's *raw* client IP for as long as the ballot row existed. The cap
only needs a per-address counter, so the ballot now stores a keyed,
window-rotated digest instead (``Ballot.client_ip_hash``, see
``polls.throttling.anonymized_ip``): not reversible without SECRET_KEY,
not linkable across windows, worthless once its 24h window has passed.
``AnonymousIpAnonymizationTests`` guards that contract; migration
``0006_anonymize_ballot_client_ip`` converts legacy raw addresses to the
digest of their own window and drops the raw column.
"""

import importlib
from datetime import timedelta

from django.apps import apps
from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from .models import Ballot
from .throttling import anonymized_ip, ip_window_bucket_id
from .exceptions import RateLimited
from .tests import make_poll


class AnonymousBallotPrivacyTests(TestCase):
    def setUp(self):
        cache.clear()  # the vote-attempt throttle key lives across tests
        self.poll = make_poll(title="Secret ballot", n_choices=2)
        self.choice = self.poll.choices.first()
        self.alice = User.objects.create_user("alice", password="secret")

    def tearDown(self):
        cache.clear()

    def test_cast_vote_stores_no_user_for_a_logged_in_voter(self):
        # Model-level guard: even when cast_vote() is handed an
        # authenticated user on an anonymous poll, the ballot is anonymous.
        ballot = self.poll.cast_vote(
            user=self.alice, voter_token="tok-1", choice_id=self.choice.id
        )
        self.assertIsNone(ballot.user)
        self.assertEqual(ballot.voter_token, "tok-1")
        self.assertEqual(self.poll.total_ballots(), 1)
        self.choice.refresh_from_db()
        self.assertEqual(self.choice.vote_count, 1)  # the vote still counts

    def test_logged_in_vote_over_http_records_an_anonymous_ballot(self):
        # Full HTTP regression for the review finding: sign in, then vote on
        # the anonymous poll — the stored ballot must have user=None.
        self.client.force_login(self.alice)
        resp = self.client.post(
            f"/{self.poll.slug}/vote/", {"choice": self.choice.id}
        )
        self.assertEqual(resp.status_code, 200)
        ballot = Ballot.objects.get()
        self.assertIsNone(ballot.user)
        self.assertNotEqual(ballot.voter_token, "")

    def test_logged_in_voter_is_still_limited_to_one_ballot_per_token(self):
        # Anonymity does not grant unlimited voting: the same browser's
        # token still blocks a second ballot (has_voted keys off the token;
        # the unique_ballot_per_token constraint is the DB-level backstop).
        self.client.force_login(self.alice)
        self.client.post(f"/{self.poll.slug}/vote/", {"choice": self.choice.id})
        resp = self.client.post(
            f"/{self.poll.slug}/vote/", {"choice": self.choice.id}
        )
        self.assertEqual(Ballot.objects.count(), 1)
        self.assertContains(resp, "already voted")

    def test_unrelated_token_does_not_inherit_voted_state(self):
        # The signed-in viewer's account is not a duplicate-vote key on an
        # anonymous poll: a different token is still allowed to vote.
        self.poll.cast_vote(user=self.alice, voter_token="tok-1", choice_id=self.choice.id)
        self.assertFalse(self.poll.has_voted(self.alice, "tok-unrelated"))

    def test_ballot_str_shows_anonymous_identity_not_the_account(self):
        ballot = self.poll.cast_vote(
            user=self.alice, voter_token="tok-1", choice_id=self.choice.id
        )
        self.assertIn("anon:", str(ballot))
        self.assertNotIn("alice", str(ballot))

    def test_authenticated_poll_still_stores_the_account(self):
        # The guarantee cuts both ways: authenticated polls keep recording
        # the voter account (identity = account, enforced by the DB).
        auth_poll = make_poll(
            title="Open ballot", voting_mode="authenticated", n_choices=2
        )
        ballot = auth_poll.cast_vote(
            user=self.alice, choice_id=auth_poll.choices.first().id
        )
        self.assertEqual(ballot.user, self.alice)

    def test_migration_scrubs_legacy_account_links(self):
        # Migration 0005 forward: a ballot recorded under the old behaviour
        # (account attached to an anonymous poll) is scrubbed to user=None,
        # while authenticated-poll ballots keep their account.
        scrub = importlib.import_module(
            "polls.migrations.0005_anonymous_ballot_privacy"
        ).scrub_users_from_anonymous_ballots

        auth_poll = make_poll(
            title="Open ballot", voting_mode="authenticated", n_choices=2
        )
        anon_ballot = self.poll.cast_vote(
            user=self.alice, voter_token="tok-1", choice_id=self.choice.id
        )
        # Simulate the pre-fix write path: an account attached to an
        # anonymous ballot — exactly the row migration 0005 must scrub.
        Ballot.objects.filter(pk=anon_ballot.pk).update(user=self.alice)
        auth_ballot = auth_poll.cast_vote(
            user=self.alice, choice_id=auth_poll.choices.first().id
        )

        scrub(apps, None)

        anon_ballot.refresh_from_db()
        auth_ballot.refresh_from_db()
        self.assertIsNone(anon_ballot.user)
        self.assertEqual(auth_ballot.user, self.alice)
        self.assertEqual(self.poll.total_ballots(), 1)  # ballots survive


class AnonymousIpAnonymizationTests(TestCase):
    """
    The per-IP ballot cap must never persist the voter's raw address.

    ``Ballot.client_ip_hash`` stores a keyed, window-rotated HMAC-SHA256
    digest (``polls.throttling.anonymized_ip``) that is just strong enough
    to keep counting ballots per address inside the cap's rolling 24h
    window — and nothing more: no reversal without SECRET_KEY, no linkage
    across windows, no usefulness after the window (review finding: "the
    raw IP is retained for as long as the ballot exists").
    """

    def setUp(self):
        cache.clear()
        self.poll = make_poll(title="Ip privacy", n_choices=2)
        self.choice = self.poll.choices.first()

    def tearDown(self):
        cache.clear()

    def test_anonymous_ballot_stores_a_digest_never_the_raw_ip(self):
        ballot = self.poll.cast_vote(
            voter_token="tok-1", choice_id=self.choice.id, client_ip="203.0.113.9"
        )
        self.assertEqual(ballot.client_ip_hash, anonymized_ip("203.0.113.9"))
        self.assertNotEqual(ballot.client_ip_hash, "203.0.113.9")
        # The digest is a truncated hex string, so an accidental raw write
        # cannot hide inside the column either.
        self.assertRegex(ballot.client_ip_hash, r"^[0-9a-f]{32}$")
        # And nothing else on the ballot carries the address.
        self.assertNotIn("203.0.113.9", ballot.voter_token)
        self.assertNotIn("203.0.113.9", str(ballot))

    def test_authenticated_polls_store_no_ip_data_at_all(self):
        auth_poll = make_poll(
            title="Open ballot", voting_mode="authenticated", n_choices=2
        )
        user = User.objects.create_user("carol", password="x")
        ballot = auth_poll.cast_vote(
            user=user, choice_id=auth_poll.choices.first().id, client_ip="203.0.113.9"
        )
        self.assertIsNone(ballot.client_ip_hash)

    def test_digest_is_keyed_by_the_secret_key(self):
        # An unkeyed hash of an IPv4 address is reversible by table lookup;
        # the HMAC subkey comes from SECRET_KEY, so a leaked database alone
        # yields nothing.
        first = anonymized_ip("198.51.100.7")
        with override_settings(SECRET_KEY="a-different-secret-key-value"):
            second = anonymized_ip("198.51.100.7")
        self.assertNotEqual(first, second)
        self.assertEqual(first, anonymized_ip("198.51.100.7"))

    def test_digest_is_stable_within_a_window_and_rotates_across_windows(self):
        bucket = ip_window_bucket_id()
        # Same window -> same digest: cast_vote() can count ballots of one
        # address with a plain indexed filter.
        self.assertEqual(
            anonymized_ip("198.51.100.7", bucket_id=bucket),
            anonymized_ip("198.51.100.7", bucket_id=bucket),
        )
        # Next window -> different digest: stored values cannot be linked
        # across windows and expire with their window.
        self.assertNotEqual(
            anonymized_ip("198.51.100.7", bucket_id=bucket),
            anonymized_ip("198.51.100.7", bucket_id=bucket + 1),
        )

    def test_cap_still_counts_ballots_cast_in_the_previous_window(self):
        # A rolling 24h window spans at most two rotation buckets, so the
        # cap lookup consults the current AND previous bucket's digests:
        # ballots cast just before a window boundary must keep counting.
        for i in range(3):
            self.poll.cast_vote(
                voter_token=f"tok-{i}", choice_id=self.choice.id, client_ip="9.9.9.9"
            )
        twelve_hours_ago = timezone.now() - timedelta(hours=12)
        Ballot.objects.update(
            created_at=twelve_hours_ago,
            client_ip_hash=anonymized_ip(
                "9.9.9.9", bucket_id=ip_window_bucket_id(twelve_hours_ago)
            ),
        )
        with self.assertRaises(RateLimited):
            self.poll.cast_vote(
                voter_token="tok-3", choice_id=self.choice.id, client_ip="9.9.9.9"
            )

    def test_migration_converts_legacy_raw_ips_with_their_own_window(self):
        # Migration 0006 forward: a legacy ballot's raw address converts to
        # the digest of the window the ballot itself was cast in — NOT the
        # current window — so it still counts toward the cap after the
        # upgrade instead of silently re-arming the brake.
        migration = importlib.import_module(
            "polls.migrations.0006_anonymize_ballot_client_ip"
        )
        created_at = timezone.now() - timedelta(hours=12)
        self.assertEqual(
            migration._legacy_ballot_digest("9.9.9.9", created_at),
            anonymized_ip("9.9.9.9", bucket_id=ip_window_bucket_id(created_at)),
        )

    def test_migration_conversion_is_a_noop_without_a_legacy_column(self):
        # At migration-head state the raw column is gone (the plan's
        # RemoveField ran): the conversion must be a safe no-op there, and
        # must not touch already-anonymized rows. During a real upgrade the
        # step runs against the historical state where client_ip still
        # exists, so the guard never short-circuits the actual conversion.
        migration = importlib.import_module(
            "polls.migrations.0006_anonymize_ballot_client_ip"
        )
        ballot = self.poll.cast_vote(
            voter_token="tok-1", choice_id=self.choice.id, client_ip="9.9.9.9"
        )
        migration.convert_legacy_client_ips(apps, None)
        ballot.refresh_from_db()
        self.assertEqual(ballot.client_ip_hash, anonymized_ip("9.9.9.9"))
