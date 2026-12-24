"""Regression tests: admin tamper paths, create-flow fixes, atomic creation
rollback, and the owner's feedback fixes.

Split out of polls/tests.py when the restored suite was reorganized into
focused modules (same tests, same discovery, same results).
"""

from unittest.mock import patch

from django.contrib.admin.sites import AdminSite
from django.contrib.auth.models import User
from django.test import RequestFactory, TestCase

from .admin import ChoiceInline
from .models import Ballot, Choice, Poll
from .tests import make_poll


# ---------------------------------------------------------------------------
# Regression tests: admin tamper paths (added 2025 follow-up review)
# ---------------------------------------------------------------------------

class AdminTamperRegressionTests(TestCase):
    """
    Real HTTP POSTs to the Django admin — the two recorded-result tamper paths
    from the follow-up review must stay closed:

      1. vote_count / borda_score editable through the ChoiceInline on the
         Poll page (probe: a choice with 1 vote row accepted vote_count=999).
      2. the standalone Choice admin re-labelling / re-pointing / adding /
         deleting choices on a poll that already has ballots.

    These submit the admin forms exactly like a browser would; permission- and
    readonly-state unit checks alone did not catch the original bugs.
    """

    def setUp(self):
        self.superuser = User.objects.create_superuser("root", "root@example.com", "pw12345!")
        self.client.force_login(self.superuser)
        self.poll = make_poll(n_choices=3)
        self.choice = self.poll.choices.first()
        self.poll.cast_vote(voter_token="tok-1", choice_id=self.choice.id)

    def _poll_change_data(self, **overrides):
        data = {
            "title": self.poll.title,
            "description": self.poll.description,
            "poll_type": self.poll.poll_type,
            "voting_mode": self.poll.voting_mode,
            "results_frozen": "on" if self.poll.results_frozen else "",
            "choices-TOTAL_FORMS": "5",
            "choices-INITIAL_FORMS": "3",
            "choices-MIN_NUM_FORMS": "0",
            "choices-MAX_NUM_FORMS": "1000",
            "choices-0-id": str(self.choice.pk),
            "choices-0-text": self.choice.text,
            "choices-0-order": "0",
            "choices-0-vote_count": "1",   # honest value
            "choices-0-borda_score": "0",
            "choices-1-id": str(self.poll.choices.all()[1].pk),
            "choices-1-text": "Choice 1",
            "choices-1-order": "1",
            "choices-1-vote_count": "0",
            "choices-1-borda_score": "0",
            "choices-2-id": str(self.poll.choices.all()[2].pk),
            "choices-2-text": "Choice 2",
            "choices-2-order": "2",
            "choices-2-vote_count": "0",
            "choices-2-borda_score": "0",
        }
        data.update(overrides)
        return data

    def test_inline_counter_tamper_is_ignored(self):
        """vote_count=999 through the Poll page inline must not reach the DB."""
        resp = self.client.post(
            f"/admin/polls/poll/{self.poll.pk}/change/",
            self._poll_change_data(
                **{
                    "choices-0-vote_count": "999",
                    "choices-0-borda_score": "777",
                }
            ),
        )
        self.assertRedirects(resp, "/admin/polls/poll/")  # save succeeded
        self.choice.refresh_from_db()
        self.assertEqual(self.choice.vote_count, 1)
        self.assertEqual(self.choice.borda_score, 0)
        self.assertEqual(self.choice.votes.count(), 1)

    def test_inline_counters_are_readonly_even_before_votes(self):
        """The counter lock is not conditional on the post-vote lock."""
        fresh = make_poll(n_choices=2)
        inline = ChoiceInline(Poll, AdminSite())
        readonly = inline.get_readonly_fields(RequestFactory().get("/"), fresh)
        self.assertIn("vote_count", readonly)
        self.assertIn("borda_score", readonly)
        self.assertNotIn("text", readonly)  # label still editable pre-vote

    def test_inline_label_rename_is_ignored_once_voted(self):
        """Locked inline text cannot be re-labelled through the form either."""
        resp = self.client.post(
            f"/admin/polls/poll/{self.poll.pk}/change/",
            self._poll_change_data(**{"choices-0-text": "Rewritten label"}),
        )
        self.assertRedirects(resp, "/admin/polls/poll/")
        self.choice.refresh_from_db()
        self.assertEqual(self.choice.text, "Choice 0")

    def test_standalone_choice_rename_is_ignored_once_voted(self):
        """Renaming a voted choice through the standalone admin must not stick."""
        resp = self.client.post(
            f"/admin/polls/choice/{self.choice.pk}/change/",
            {"poll": self.poll.pk, "text": "Tampered label", "order": "0"},
        )
        self.assertRedirects(resp, "/admin/polls/choice/")
        self.choice.refresh_from_db()
        self.assertEqual(self.choice.text, "Choice 0")

    def test_standalone_choice_poll_reassignment_is_ignored_once_voted(self):
        """A recorded vote's choice cannot be moved onto another poll."""
        other = make_poll(title="Other poll", n_choices=2)
        resp = self.client.post(
            f"/admin/polls/choice/{self.choice.pk}/change/",
            {"poll": other.pk, "text": "Choice 0", "order": "0"},
        )
        self.assertRedirects(resp, "/admin/polls/choice/")
        self.choice.refresh_from_db()
        self.assertEqual(self.choice.poll_id, self.poll.pk)

    def test_standalone_choice_add_to_voted_poll_rejected(self):
        """No sneaky late options through the standalone add page."""
        n_before = Choice.objects.count()
        resp = self.client.post(
            "/admin/polls/choice/add/",
            {"poll": self.poll.pk, "text": "Sneaky late option", "order": "3"},
        )
        self.assertEqual(resp.status_code, 200)  # re-rendered with an error
        self.assertContains(resp, "already has ballots")
        self.assertEqual(Choice.objects.count(), n_before)

    def test_standalone_choice_delete_blocked_once_voted(self):
        """Deleting a voted choice through the delete view must not stick."""
        resp = self.client.post(
            f"/admin/polls/choice/{self.choice.pk}/delete/", {"post": "yes"}
        )
        self.assertEqual(resp.status_code, 403)  # PermissionDenied
        self.assertEqual(Choice.objects.filter(pk=self.choice.pk).exists(), True)
        self.assertEqual(self.choice.votes.count(), 1)
        self.choice.refresh_from_db()
        self.assertEqual(self.choice.vote_count, 1)

    def test_standalone_choice_bulk_delete_blocked_once_voted(self):
        """delete_selected refuses batches that touch a voted poll."""
        resp = self.client.post(
            "/admin/polls/choice/",
            {
                "action": "delete_selected",
                "post": "yes",
                "select_across": "0",
                "_selected_action": [self.choice.pk],
            },
        )
        self.assertEqual(resp.status_code, 403)  # PermissionDenied
        self.assertTrue(Choice.objects.filter(pk=self.choice.pk).exists())
        self.choice.refresh_from_db()
        self.assertEqual(self.choice.vote_count, 1)

    def test_standalone_choice_add_to_unvoted_poll_still_works(self):
        """The lock must not overreach: unvoted polls stay manageable."""
        other = make_poll(title="Open poll", n_choices=2)
        resp = self.client.post(
            "/admin/polls/choice/add/",
            {"poll": other.pk, "text": "Legit addition", "order": "2"},
        )
        self.assertRedirects(resp, "/admin/polls/choice/")
        self.assertTrue(
            Choice.objects.filter(poll=other, text="Legit addition").exists()
        )


# ---------------------------------------------------------------------------
# Regression tests: create-flow fixes (added-choice names, duplicate message)
# ---------------------------------------------------------------------------

class CreateFlowRegressionTests(TestCase):
    """Fixes confirmed in the follow-up review, locked in with HTTP tests."""

    def setUp(self):
        self.user = User.objects.create_user("creator", password="secret")
        self.client.force_login(self.user)

    def _formset_data(self):
        return {
            "title": "Probe poll",
            "description": "d",
            "poll_type": "single",
            "voting_mode": "anonymous",
            "choices-TOTAL_FORMS": "5",
            "choices-INITIAL_FORMS": "0",
            "choices-MIN_NUM_FORMS": "0",
            "choices-MAX_NUM_FORMS": "1000",
        }

    def test_added_choice_with_prefixed_name_is_saved(self):
        """A dynamically added 7th row (prefix-4-text) must not vanish."""
        data = self._formset_data()
        data.update({
            "choices-0-text": "Alpha",
            "choices-1-text": "Beta",
            "choices-4-text": "Late option",  # the row the JS appends
        })
        resp = self.client.post("/create/", data)
        self.assertRedirects(resp, "/")
        poll = Poll.objects.get(title="Probe poll")
        self.assertEqual(
            set(poll.choices.values_list("text", flat=True)),
            {"Alpha", "Beta", "Late option"},
        )

    def test_empty_form_template_carries_formset_prefix(self):
        """The JS clones the empty form — its name must include the prefix."""
        resp = self.client.get("/create/")
        self.assertContains(resp, 'name="choices-__prefix__-text"')

    def test_duplicate_choice_rejection_is_visible(self):
        """"Yes"/"yes" is rejected AND the page explains why."""
        data = self._formset_data()
        data.update({"choices-0-text": "Yes", "choices-1-text": "yes"})
        resp = self.client.post("/create/", data)
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(Poll.objects.filter(title="Probe poll").exists())
        self.assertContains(resp, "Duplicate choice")

    def test_duplicate_choice_error_attached_to_the_row(self):
        """The duplicate message renders at the offending row, not nowhere."""
        data = self._formset_data()
        data.update({"choices-0-text": "Yes", "choices-1-text": "YES"})
        resp = self.client.post("/create/", data)
        formset = resp.context["choice_formset"]
        self.assertTrue(formset.non_form_errors() or formset.errors[1].get("text"))


# ---------------------------------------------------------------------------
# Regression tests: poll creation must roll back atomically
# ---------------------------------------------------------------------------

class PollCreationRollbackTests(TestCase):
    """form_valid() wraps the poll + its choices in ONE transaction.

    If saving any choice blows up mid-way, the whole creation must roll
    back: no half-written choice set, and no poll row stranded without its
    choices (it would show up as a votable poll with zero options).
    """

    def setUp(self):
        self.user = User.objects.create_user("creator", password="secret")
        self.client.force_login(self.user)

    def _post_two_choices(self):
        data = {
            "title": "Rollback probe",
            "description": "d",
            "poll_type": "single",
            "voting_mode": "anonymous",
            "choices-TOTAL_FORMS": "5",
            "choices-INITIAL_FORMS": "0",
            "choices-MIN_NUM_FORMS": "0",
            "choices-MAX_NUM_FORMS": "1000",
            "choices-0-text": "Alpha",
            "choices-1-text": "Beta",
        }
        # The simulated failure propagates out of the view (after the
        # rollback); the test client surfaces it here rather than turning
        # it into a 500 page.
        with self.assertRaises(RuntimeError):
            self.client.post("/create/", data)

    def test_failure_during_second_choice_save_leaves_nothing_behind(self):
        """Poll saved, choice 1 saved, choice 2 explodes -> ALL of it rolls back."""
        real_save = Choice.save
        calls = {"n": 0}

        def flaky_save(choice_instance, *args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 2:  # first choice written, second one fails
                raise RuntimeError("simulated database failure")
            return real_save(choice_instance, *args, **kwargs)

        with patch.object(Choice, "save", flaky_save):
            self._post_two_choices()

        self.assertEqual(Poll.objects.count(), 0)    # no empty/orphan poll
        self.assertEqual(Choice.objects.count(), 0)  # no partial choice set

    def test_failure_on_first_choice_also_rolls_back_poll(self):
        """Even the very first choice failing must leave no poll behind."""
        def broken_save(choice_instance, *args, **kwargs):
            raise RuntimeError("simulated database failure")

        with patch.object(Choice, "save", broken_save):
            self._post_two_choices()

        self.assertEqual(Poll.objects.count(), 0)
        self.assertEqual(Choice.objects.count(), 0)

    def test_without_failure_the_request_persists_everything(self):
        """Contrast guard: a clean request still commits poll AND choices,
        proving the rollback tests fail for the right reason."""
        resp = self.client.post("/create/", {
            "title": "Sane probe",
            "description": "d",
            "poll_type": "single",
            "voting_mode": "anonymous",
            "choices-TOTAL_FORMS": "2",
            "choices-INITIAL_FORMS": "0",
            "choices-MIN_NUM_FORMS": "0",
            "choices-MAX_NUM_FORMS": "1000",
            "choices-0-text": "Alpha",
            "choices-1-text": "Beta",
        })
        self.assertRedirects(resp, "/")
        poll = Poll.objects.get(title="Sane probe")
        self.assertEqual(poll.choices.count(), 2)


# ---------------------------------------------------------------------------
# Regression tests: keep the owner's feedback fixes from regressing
# ---------------------------------------------------------------------------

class FeedbackFixRegressionTests(TestCase):
    """Vote-form error display and frozen-partial polling attributes."""

    def setUp(self):
        self.poll = make_poll(n_choices=2)
        self.choice = self.poll.choices.first()

    def test_vote_without_choice_shows_field_error_and_saves_nothing(self):
        resp = self.client.post(f"/{self.poll.slug}/vote/", {})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "This field is required")
        self.assertEqual(Ballot.objects.count(), 0)

    def test_frozen_results_partial_keeps_polling_trigger(self):
        self.poll.results_frozen = True
        self.poll.save(update_fields=["results_frozen"])
        resp = self.client.get(f"/{self.poll.slug}/results/")
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        self.assertIn("hx-get", body)
        self.assertIn("every", body)  # hx-trigger="every Ns" discovers unfreeze
