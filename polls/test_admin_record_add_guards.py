"""
Regression tests: the Ballot / Vote admins must NOT offer an add form.

Both admins ship every field read-only (ballots and vote rows are immutable
operational records written only by ``Poll.cast_vote()``). With
``has_add_permission`` still returning True, Django rendered an empty "Add"
form whose submit crashed with a raw 500 — ``NOT NULL constraint failed:
polls_ballot.poll_id`` (and equivalently ``polls_vote.choice_id``) — the
moment anyone clicked "Add ballot" / "Add vote" in the admin. Blocking adds
turns that footgun into a clean permission refusal and keeps the vote path
as the only writer of these tables.

Also covers the PollAdmin changelist ballot-count column: it must render
from a single annotated aggregate (no per-row COUNT) and stay sortable.
"""

from django.contrib.auth.models import User
from django.test import RequestFactory, TestCase

from .admin import BallotAdmin, PollAdmin, VoteAdmin
from .models import Ballot, Poll, Vote
from .tests import make_poll


class AdminRecordAddGuardTests(TestCase):
    """Adds to the immutable Ballot / Vote records are refused, not crashed."""

    def setUp(self):
        self.superuser = User.objects.create_superuser(
            "root", "root@example.com", "pw12345!"
        )
        self.client.force_login(self.superuser)
        self.poll = make_poll(n_choices=2)
        self.poll.cast_vote(
            voter_token="tok-1", choice_id=self.poll.choices.first().id
        )

    def test_add_permission_is_false_on_both_record_admins(self):
        request = RequestFactory().get("/admin/")
        self.assertFalse(BallotAdmin(Ballot, None).has_add_permission(request))
        self.assertFalse(VoteAdmin(Vote, None).has_add_permission(request))

    def test_ballot_add_view_get_is_refused(self):
        resp = self.client.get("/admin/polls/ballot/add/")
        self.assertEqual(resp.status_code, 403)

    def test_ballot_add_view_post_is_refused_not_crashed(self):
        """The empty-form submit returns 403 — no more IntegrityError 500."""
        resp = self.client.post("/admin/polls/ballot/add/", {})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(Ballot.objects.count(), 1)

    def test_vote_add_view_get_is_refused(self):
        resp = self.client.get("/admin/polls/vote/add/")
        self.assertEqual(resp.status_code, 403)

    def test_vote_add_view_post_is_refused_not_crashed(self):
        resp = self.client.post("/admin/polls/vote/add/", {})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(Vote.objects.count(), 1)

    def test_changelists_hide_the_add_buttons(self):
        ballot_html = self.client.get("/admin/polls/ballot/").content.decode()
        vote_html = self.client.get("/admin/polls/vote/").content.decode()
        self.assertNotIn("Add ballot", ballot_html)
        self.assertNotIn("Add vote", vote_html)

    def test_delete_view_refuses_a_voted_choice_with_403(self):
        """Companion assertion for the standalone delete-view lock (403).

        The equivalent test in tests.py asserts the choice survives; this one
        pins the refusal status itself, so weakening the per-object lock to a
        silent no-op would fail here too.
        """
        resp = self.client.post(
            f"/admin/polls/choice/{self.poll.choices.first().pk}/delete/",
            {"post": "yes"},
        )
        self.assertEqual(resp.status_code, 403)
        self.assertTrue(
            self.poll.choices.filter(pk=self.poll.choices.first().pk).exists()
        )


class PollAdminChangelistBallotCountTests(TestCase):
    """The Ballots column reads one annotation, not one COUNT per row."""

    def setUp(self):
        self.superuser = User.objects.create_superuser(
            "root", "root@example.com", "pw12345!"
        )
        self.client.force_login(self.superuser)
        self.voted = make_poll(title="Voted poll", n_choices=2)
        self.voted.cast_vote(
            voter_token="tok-1", choice_id=self.voted.choices.first().id
        )
        self.empty = make_poll(title="Empty poll", n_choices=2)

    def test_annotation_counts_ballots_per_poll(self):
        admin = PollAdmin(Poll, None)
        queryset = admin.get_queryset(RequestFactory().get("/admin/"))
        counts = {p.title: p._ballot_total for p in queryset}
        self.assertEqual(counts["Voted poll"], 1)
        self.assertEqual(counts["Empty poll"], 0)

    def test_changelist_renders_with_counts_and_sorts(self):
        resp = self.client.get("/admin/polls/poll/")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Voted poll")
        # Sorting by the annotated column must not crash (ordering on the
        # annotation name), ascending and descending.
        self.assertEqual(self.client.get("/admin/polls/poll/?o=5").status_code, 200)
        self.assertEqual(self.client.get("/admin/polls/poll/?o=-5").status_code, 200)
