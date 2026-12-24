"""Counter/admin integrity tests: user deletion keeps ballots, recount
repairs drift, the admin locks voted polls, and the per-IP ballot cap.

Split out of polls/tests.py when the restored suite was reorganized into
focused modules (same tests, same discovery, same results).
"""

from datetime import timedelta

from django.contrib.admin.sites import AdminSite
from django.contrib.auth.models import User
from django.core.management import CommandError, call_command
from django.db import IntegrityError, transaction
from django.test import RequestFactory, TestCase
from django.utils import timezone

from .admin import BallotAdmin, ChoiceAdmin, ChoiceInline, PollAdmin, VoteAdmin
from .exceptions import RateLimited
from .models import Ballot, Choice, Poll, Vote
from .tests import make_poll


# ---------------------------------------------------------------------------
# Counter integrity: ballots survive user deletion, recount repairs drift,
# the admin locks voted polls, and the per-IP anonymous ballot cap holds.
# ---------------------------------------------------------------------------
class CounterIntegrityTests(TestCase):
    def setUp(self):
        self.poll = make_poll(n_choices=3)
        self.choice = self.poll.choices.first()

    def test_user_deletion_keeps_ballot_and_counters(self):
        user = User.objects.create_user("voter", password="secret")
        auth_poll = make_poll(voting_mode="authenticated", n_choices=2)
        choice = auth_poll.choices.first()
        auth_poll.cast_vote(user=user, choice_id=choice.id)
        choice.refresh_from_db()
        self.assertEqual(choice.vote_count, 1)
        # Regression: deleting the voter used to cascade the ballot away while
        # the counter kept counting — 0 ballots, 1 vote. SET_NULL keeps both.
        user.delete()
        self.assertEqual(auth_poll.ballots.count(), 1)
        self.assertIsNone(auth_poll.ballots.get().user)
        choice.refresh_from_db()
        self.assertEqual(choice.vote_count, 1)

    def test_recount_repairs_single_counter_drift(self):
        other = self.poll.choices.last()
        self.poll.cast_vote(voter_token="tok-1", choice_id=self.choice.id)
        self.poll.cast_vote(voter_token="tok-2", choice_id=other.id)
        self.poll.choices.update(vote_count=0, borda_score=0)  # simulate drift
        self.poll.recount()
        self.choice.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual(self.choice.vote_count, 1)
        self.assertEqual(other.vote_count, 1)
        self.assertEqual(self.poll.total_votes(), 2)

    def test_recount_repairs_ranked_borda(self):
        poll = make_poll(poll_type="ranked", n_choices=3)
        ids = list(poll.choices.values_list("id", flat=True))
        poll.cast_vote(voter_token="tok-1", rankings={ids[0]: 1, ids[1]: 2, ids[2]: 3})
        poll.cast_vote(voter_token="tok-2", rankings={ids[0]: 2, ids[1]: 1, ids[2]: 3})
        poll.choices.update(vote_count=0, borda_score=0)  # simulate drift
        poll.recount()
        c1, c2, c3 = (poll.choices.get(id=cid) for cid in ids)
        # Borda with N=3: rank 1 -> 3 points, rank 2 -> 2, rank 3 -> 1.
        self.assertEqual(c1.borda_score, 5)  # 3 + 2
        self.assertEqual(c2.borda_score, 5)  # 2 + 3
        self.assertEqual(c3.borda_score, 2)  # 1 + 1
        self.assertEqual(c1.vote_count, 1)
        self.assertEqual(c2.vote_count, 1)
        self.assertEqual(c3.vote_count, 0)

    def test_recount_poll_command_rebuilds_counters(self):
        from io import StringIO

        self.poll.cast_vote(voter_token="tok-1", choice_id=self.choice.id)
        self.poll.choices.update(vote_count=0, borda_score=0)
        out = StringIO()
        call_command("recount_poll", stdout=out)
        self.assertIn("recounted", out.getvalue())
        self.choice.refresh_from_db()
        self.assertEqual(self.choice.vote_count, 1)

    def test_recount_poll_command_rejects_unknown_slug(self):
        with self.assertRaises(CommandError):
            call_command("recount_poll", "no-such-slug")

    def test_case_insensitive_choice_text_rejected(self):
        # Regression: the exact-case unique constraint let "Yes" and "yes"
        # coexist as separate choices on one poll.
        self.poll.choices.create(text="Yes", order=10)
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.poll.choices.create(text="yes", order=11)


class AdminIntegrityTests(TestCase):
    def setUp(self):
        self.poll = make_poll(n_choices=3)
        self.choice = self.poll.choices.first()
        self.rf = RequestFactory()

    def test_poll_type_readonly_once_voted(self):
        pa = PollAdmin(Poll, AdminSite())
        readonly = pa.get_readonly_fields(self.rf.get("/"), self.poll)
        self.assertNotIn("poll_type", readonly)  # still editable before votes
        self.assertIn("slug", readonly)          # existing guards preserved
        self.poll.cast_vote(voter_token="tok-1", choice_id=self.choice.id)
        readonly = pa.get_readonly_fields(self.rf.get("/"), self.poll)
        self.assertIn("poll_type", readonly)

    def test_poll_admin_ballot_count_is_annotated_for_the_change_list(self):
        """The change-list ballot column reads a queryset annotation, not a
        per-row COUNT query: get_queryset() carries _ballot_total, and the
        display method prefers it over the model method (an N+1 fix)."""
        pa = PollAdmin(Poll, AdminSite())
        self.poll.cast_vote(voter_token="tok-1", choice_id=self.choice.id)
        annotated = pa.get_queryset(self.rf.get("/")).get(pk=self.poll.pk)
        self.assertEqual(annotated._ballot_total, 1)
        self.assertEqual(pa.total_ballots(annotated), 1)
        # A bare (unannotated) instance still resolves via the model method.
        self.assertEqual(pa.total_ballots(Poll.objects.get(pk=self.poll.pk)), 1)
        # And on an unvoted poll the annotation reads zero, not None.
        fresh = make_poll(title="Fresh admin probe", n_choices=2)
        annotated_fresh = pa.get_queryset(self.rf.get("/")).get(pk=fresh.pk)
        self.assertEqual(annotated_fresh._ballot_total, 0)
        self.assertEqual(pa.total_ballots(annotated_fresh), 0)

    def test_choice_inline_locked_once_voted(self):
        inline = ChoiceInline(Poll, AdminSite())
        self.poll.cast_vote(voter_token="tok-1", choice_id=self.choice.id)
        self.assertFalse(inline.has_add_permission(self.rf.get("/"), self.poll))
        self.assertFalse(inline.has_delete_permission(self.rf.get("/"), self.poll))
        self.assertEqual(inline.get_extra(self.rf.get("/"), self.poll), 0)
        self.assertIn("text", inline.get_readonly_fields(self.rf.get("/"), self.poll))
        # A poll without ballots keeps full editing.
        fresh = make_poll(n_choices=2)
        self.assertTrue(inline.has_add_permission(self.rf.get("/"), fresh))
        self.assertEqual(inline.get_extra(self.rf.get("/"), fresh), 2)

    def test_choice_counters_readonly(self):
        ca = ChoiceAdmin(Choice, AdminSite())
        readonly = ca.get_readonly_fields(self.rf.get("/"), None)
        self.assertIn("vote_count", readonly)
        self.assertIn("borda_score", readonly)

    def test_ballot_admin_delete_recounts(self):
        self.poll.cast_vote(voter_token="tok-1", choice_id=self.choice.id)
        self.poll.cast_vote(voter_token="tok-2", choice_id=self.choice.id)
        ballot = Ballot.objects.get(voter_token="tok-2")
        BallotAdmin(Ballot, AdminSite()).delete_model(self.rf.post("/"), ballot)
        self.choice.refresh_from_db()
        self.assertEqual(self.choice.vote_count, 1)
        self.assertEqual(Ballot.objects.count(), 1)

    def test_vote_admin_delete_recounts(self):
        self.poll.cast_vote(voter_token="tok-1", choice_id=self.choice.id)
        vote = self.choice.votes.get()
        VoteAdmin(Vote, AdminSite()).delete_model(self.rf.post("/"), vote)
        self.choice.refresh_from_db()
        self.assertEqual(self.choice.vote_count, 0)


class RateLimitTests(TestCase):
    """The per-IP successful-ballot cap (3 per rolling 24h, anonymous polls)."""

    def setUp(self):
        self.poll = make_poll(n_choices=2)
        self.choice = self.poll.choices.first()

    def test_fourth_anonymous_ballot_from_same_ip_rejected(self):
        for i in range(3):
            self.poll.cast_vote(
                voter_token=f"tok-{i}", choice_id=self.choice.id, client_ip="9.9.9.9"
            )
        with self.assertRaises(RateLimited):
            self.poll.cast_vote(
                voter_token="tok-3", choice_id=self.choice.id, client_ip="9.9.9.9"
            )
        # A distinct IP is unaffected.
        self.poll.cast_vote(
            voter_token="tok-4", choice_id=self.choice.id, client_ip="8.8.8.8"
        )
        self.assertEqual(Ballot.objects.filter(poll=self.poll).count(), 4)

    def test_ballots_older_than_24h_do_not_count(self):
        self.poll.cast_vote(
            voter_token="tok-old", choice_id=self.choice.id, client_ip="9.9.9.9"
        )
        Ballot.objects.update(created_at=timezone.now() - timedelta(hours=25))
        self.poll.cast_vote(
            voter_token="tok-new", choice_id=self.choice.id, client_ip="9.9.9.9"
        )
        self.assertEqual(Ballot.objects.filter(poll=self.poll).count(), 2)

    def test_authenticated_polls_are_not_ip_capped(self):
        poll = make_poll(voting_mode="authenticated", n_choices=2)
        choice = poll.choices.first()
        for i in range(4):
            user = User.objects.create_user(f"u{i}", password="x")
            poll.cast_vote(user=user, choice_id=choice.id, client_ip="9.9.9.9")
        self.assertEqual(poll.ballots.count(), 4)

    def test_vote_view_returns_rate_limit_error_after_cap(self):
        for _ in range(3):
            self.client.post(
                f"/{self.poll.slug}/vote/",
                {"choice": self.choice.id},
                REMOTE_ADDR="9.9.9.9",
            )
            self.client.cookies.clear()  # cookie-less: each POST mints a fresh token
        resp = self.client.post(
            f"/{self.poll.slug}/vote/",
            {"choice": self.choice.id},
            REMOTE_ADDR="9.9.9.9",
        )
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Too many votes from this network")
        self.assertEqual(Ballot.objects.filter(poll=self.poll).count(), 3)
