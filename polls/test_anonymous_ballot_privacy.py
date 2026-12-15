"""
Regression tests: anonymous ballots must never store a voter account.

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
"""

from django.apps import apps
from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase
import importlib

from .models import Ballot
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
