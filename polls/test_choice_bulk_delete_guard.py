"""
Regression tests for the ChoiceAdmin bulk-delete guard.

``ChoiceAdmin.delete_queryset`` (the admin's bulk "delete selected" action)
must refuse any batch in which ANY choice belongs to a poll that already has
ballots — partial deletion would corrupt that poll's Borda maths.

Why this file exists: Django's ``delete_selected`` action normally
short-circuits BEFORE the hook ever runs — ``get_deleted_objects()`` consults
``has_delete_permission()`` per object (which is already ``False`` for choices
on voted polls) and raises ``PermissionDenied`` from the action itself. That
is what the HTTP-level 403 test in ``tests.py`` asserts — and it means an
HTTP test alone cannot tell the app's own guard from Django's earlier check.
The refusal test below calls ``delete_queryset`` directly, so removing the
guard fails here instead of hiding behind Django's 403.
"""

from django.contrib.admin.sites import AdminSite
from django.contrib.auth.models import User
from django.contrib.messages.storage.fallback import FallbackStorage
from django.core.exceptions import PermissionDenied
from django.test import RequestFactory, TestCase

from .admin import ChoiceAdmin
from .models import Choice
from .tests import make_poll


class ChoiceAdminBulkDeleteGuardTests(TestCase):
    """The bulk-delete guard refuses voted batches; unvoted ones still work."""

    def setUp(self):
        self.superuser = User.objects.create_superuser(
            "root", "root@example.com", "pw12345!"
        )
        self.client.force_login(self.superuser)
        self.poll = make_poll(n_choices=3)
        self.choice = self.poll.choices.first()
        self.poll.cast_vote(voter_token="tok-1", choice_id=self.choice.id)

    def _admin_request(self):
        """A bare request carrying a messages storage, as message_user needs.

        FallbackStorage checks request.session for its session fallback, so a
        dummy session attribute is set (the pattern Django's own test suite
        uses for out-of-request-cycle message testing).
        """
        request = RequestFactory().post("/admin/polls/choice/")
        setattr(request, "session", "session")
        request._messages = FallbackStorage(request)
        return request

    def test_delete_queryset_guard_refuses_voted_batch_directly(self):
        """The guard itself refuses, and explains why via a messages error."""
        choice_admin = ChoiceAdmin(Choice, AdminSite())
        request = self._admin_request()
        with self.assertRaises(PermissionDenied):
            choice_admin.delete_queryset(
                request, Choice.objects.filter(pk=self.choice.pk)
            )
        self.assertTrue(Choice.objects.filter(pk=self.choice.pk).exists())
        self.choice.refresh_from_db()
        self.assertEqual(self.choice.vote_count, 1)
        self.assertEqual(self.choice.votes.count(), 1)
        self.assertTrue(
            any("cannot be deleted" in str(m.message) for m in request._messages)
        )

    def test_delete_queryset_guard_allows_unvoted_batch(self):
        """The guard must not overreach: choices on unvoted polls delete fine."""
        other = make_poll(title="Open poll", n_choices=2)
        choice_admin = ChoiceAdmin(Choice, AdminSite())
        request = self._admin_request()
        choice_admin.delete_queryset(request, Choice.objects.filter(poll=other))
        self.assertEqual(Choice.objects.filter(poll=other).count(), 0)

    def test_bulk_delete_mixed_batch_deletes_nothing(self):
        """A batch mixing voted and unvoted choices is refused in full.

        No partial deletion: the unvoted choice must survive the refusal.
        """
        open_poll = make_poll(title="Open poll", n_choices=1)
        open_choice = open_poll.choices.first()
        count_before = Choice.objects.count()
        resp = self.client.post(
            "/admin/polls/choice/",
            {
                "action": "delete_selected",
                "post": "yes",
                "select_across": "0",
                "_selected_action": [self.choice.pk, open_choice.pk],
            },
        )
        self.assertEqual(resp.status_code, 403)  # PermissionDenied
        self.assertEqual(Choice.objects.count(), count_before)
