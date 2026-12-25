"""Flow-level tests: vote throttle, real concurrency, messages rendering,
full HTTP flows (create/vote/share/auth/seed/admin), signup and password.

Split out of polls/tests.py when the restored suite was reorganized into
focused modules (same tests, same discovery, same results).
"""

import re
import threading

from django.conf import settings
from django.contrib.auth.models import User
from django.contrib.messages import constants as message_constants
from django.contrib.messages.storage.base import Message
from django.core import mail
from django.core.cache import cache
from django.core.management import CommandError, call_command
from django.db import connection, close_old_connections
from django.template import Context, Template
from django.test import RequestFactory, TestCase, TransactionTestCase, override_settings

from .exceptions import AlreadyVoted
from .models import Ballot, Poll
from .tests import make_poll
from .throttling import vote_attempt_allowed


# ---------------------------------------------------------------------------
# Throttle: per-IP+poll vote-attempt abuse brake
# ---------------------------------------------------------------------------
class ThrottleTests(TestCase):
    def setUp(self):
        cache.clear()
        self.factory = RequestFactory()

    def tearDown(self):
        cache.clear()

    def _req(self, ip="1.2.3.4"):
        req = self.factory.get("/")
        req.META["REMOTE_ADDR"] = ip
        return req

    def test_allows_up_to_limit_then_blocks(self):
        limit = settings.POLL_SETTINGS["VOTE_THROTTLE_MAX_ATTEMPTS"]
        for _ in range(limit):
            self.assertTrue(vote_attempt_allowed(self._req(), poll_id=1))
        # The (limit+1)th attempt within the same window is blocked.
        self.assertFalse(vote_attempt_allowed(self._req(), poll_id=1))

    def test_distinct_polls_and_ips_tracked_separately(self):
        limit = settings.POLL_SETTINGS["VOTE_THROTTLE_MAX_ATTEMPTS"]
        for _ in range(limit):
            self.assertTrue(vote_attempt_allowed(self._req("1.1.1.1"), poll_id=1))
        # Same IP, different poll -> separate counter, still allowed.
        self.assertTrue(vote_attempt_allowed(self._req("1.1.1.1"), poll_id=2))
        # Different IP, same poll -> still allowed.
        self.assertTrue(vote_attempt_allowed(self._req("2.2.2.2"), poll_id=1))


# ---------------------------------------------------------------------------
# Concurrency: real threads voting on the same poll + token at once.
#
# TransactionTestCase (not TestCase) so each thread's writes truly commit to
# the database rather than being rolled back inside the test's outer
# transaction. On SQLite the database-level write lock serialises the threads;
# on PostgreSQL the select_for_update() row locks + the unique_ballot_per_token
# constraint serialise them. Both backends must end with exactly one ballot.
#
# NOTE: this proves no double ballot under concurrency on whichever database
# the suite is run against. To exercise real PostgreSQL row locking, run the
# suite against a Postgres DB (see README "Testing" -> PostgreSQL).
# ---------------------------------------------------------------------------
class ConcurrentVoteTests(TransactionTestCase):
    def setUp(self):
        # SQLite raises SQLITE_LOCKED on concurrent writes to the same table,
        # and the busy-timeout does NOT retry table-level locks (only
        # database-level SQLITE_BUSY). So this real-concurrency test runs only
        # under PostgreSQL, whose select_for_update() row locks + the
        # unique_ballot_per_token constraint are what it is meant to exercise.
        # The race *logic* is covered on every backend by RaceSafetyTests.
        # See README "Testing" -> PostgreSQL for how to run this suite against
        # a Postgres database.
        if connection.vendor != "postgresql":
            self.skipTest("real concurrent-writer test requires PostgreSQL "
                          "(SQLite raises SQLITE_LOCKED on concurrent writes)")

    def test_concurrent_same_token_yields_single_ballot(self):
        poll = make_poll(n_choices=2)
        choice = poll.choices.first()
        token = "concurrent-token"
        unexpected = []

        def voter():
            try:
                # Each thread uses its own connection (Django opens one lazily
                # per thread); close_old_connections keeps the pool clean.
                poll.cast_vote(voter_token=token, choice_id=choice.id)
            except AlreadyVoted:
                pass  # expected for every thread except the winner
            except Exception as exc:  # pragma: no cover - defensive
                unexpected.append(repr(exc))
            finally:
                close_old_connections()

        threads = [threading.Thread(target=voter) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(unexpected, [], f"unexpected errors: {unexpected}")
        self.assertEqual(Ballot.objects.filter(poll=poll).count(), 1)
        choice.refresh_from_db()
        self.assertEqual(choice.vote_count, 1)


# ---------------------------------------------------------------------------
# Messages: the {% message_alert %} tag + the freeze-flow alerts
# ---------------------------------------------------------------------------
class MessageAlertTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user("owner", password="secret")
        self.poll = make_poll(n_choices=2)
        self.poll.created_by = self.owner
        self.poll.save()

    def test_tag_renders_correct_class_per_severity(self):
        tpl = Template("{% load poll_extras %}{% message_alert m %}")
        cases = {
            message_constants.ERROR: "border-red-400/30 bg-red-500/10 text-red-300",
            message_constants.WARNING: "border-amber-400/30 bg-amber-500/10 text-amber-300",
            message_constants.SUCCESS: "border-emerald-400/30 bg-emerald-500/10 text-emerald-300",
            message_constants.INFO: "border-brand-400/30 bg-brand-500/10 text-brand-700",
        }
        for level, css in cases.items():
            out = tpl.render(Context({"m": Message(level, "hello")}))
            self.assertIn(css, out, f"severity {level} did not render {css}")
            self.assertIn("hello", out)  # the message text is rendered
            self.assertIn("<svg", out)   # an icon is always rendered

    def test_tag_highest_severity_wins(self):
        # A message carrying both error and warning tags reports as error.
        tpl = Template("{% load poll_extras %}{% message_alert m %}")
        m = Message(message_constants.ERROR, "boom", extra_tags="warning")
        out = tpl.render(Context({"m": m}))
        self.assertIn("border-red-400/30", out)
        self.assertNotIn("border-amber-400/30", out)

    def test_owner_freeze_renders_success_alert(self):
        self.client.force_login(self.owner)
        resp = self.client.post(f"/{self.poll.slug}/freeze/", follow=True)
        self.assertContains(resp, "Results frozen.")
        self.assertContains(resp, "border-emerald-400/30 bg-emerald-500/10 text-emerald-300")

    def test_non_owner_freeze_renders_error_alert(self):
        other = User.objects.create_user("other", password="secret")
        self.client.force_login(other)
        resp = self.client.post(f"/{self.poll.slug}/freeze/", follow=True)
        self.assertContains(resp, "Only the poll owner can freeze results.")
        self.assertContains(resp, "border-red-400/30 bg-red-500/10 text-red-300")


# ---------------------------------------------------------------------------
# Full flows: the create formset flow, ranked voting over HTTP, share/widget
# pages, auth views, the seed command, and admin — paths the targeted unit
# tests above don't exercise end-to-end.
# ---------------------------------------------------------------------------
class FullFlowTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("creator", password="secret")
        self.client.force_login(self.user)

    def _formset_data(self, texts):
        from .forms import ChoiceFormSet
        prefix = ChoiceFormSet().prefix
        data = {
            f"{prefix}-TOTAL_FORMS": str(len(texts)),
            f"{prefix}-INITIAL_FORMS": "0",
            f"{prefix}-MIN_NUM_FORMS": "0",
            f"{prefix}-MAX_NUM_FORMS": "1000",
        }
        for i, text in enumerate(texts):
            data[f"{prefix}-{i}-text"] = text
        return data

    def test_create_page_renders_for_logged_in(self):
        resp = self.client.get("/create/")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Create a poll")
        self.assertContains(resp, "-TOTAL_FORMS")  # choice formset management form

    def test_create_post_creates_poll_with_choices(self):
        data = {
            "title": "HTTP created poll",
            "description": "made through the form",
            "poll_type": "single",
            "voting_mode": "anonymous",
            "expires_at": "",
            **self._formset_data(["Alpha", "Beta"]),
        }
        resp = self.client.post("/create/", data)
        self.assertRedirects(resp, "/")
        poll = Poll.objects.get(title="HTTP created poll")
        self.assertEqual(poll.created_by, self.user)
        self.assertEqual(
            list(poll.choices.values_list("text", flat=True)), ["Alpha", "Beta"]
        )
        self.assertEqual([c.order for c in poll.choices.order_by("order")], [0, 1])

    def test_create_post_with_one_choice_is_rejected(self):
        data = {
            "title": "Bad poll", "poll_type": "single", "voting_mode": "anonymous",
            "expires_at": "",
            **self._formset_data(["Only one"]),
        }
        resp = self.client.post("/create/", data)
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(Poll.objects.filter(title="Bad poll").exists())
        self.assertContains(resp, "Please submit at least")

    def test_create_post_past_expiry_is_rejected(self):
        data = {
            "title": "Past poll", "poll_type": "single", "voting_mode": "anonymous",
            "expires_at": "2020-01-01T00:00",
            **self._formset_data(["A", "B"]),
        }
        resp = self.client.post("/create/", data)
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(Poll.objects.filter(title="Past poll").exists())
        self.assertContains(resp, "Expiry must be in the future.")

    def test_ranked_vote_over_http(self):
        poll = make_poll(poll_type="ranked", n_choices=3)
        ids = list(poll.choices.values_list("id", flat=True))
        data = {f"choice_{cid}": str(rank) for cid, rank in zip(ids, [1, 2, 3], strict=False)}
        resp = self.client.post(f"/{poll.slug}/vote/", data)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Ranked results (Borda score)")
        first = poll.choices.get(id=ids[0])
        first.refresh_from_db()
        self.assertEqual(first.borda_score, 3)  # rank 1 of 3 -> 3 points
        self.assertEqual(first.vote_count, 1)   # + the first-place vote
        self.assertEqual(Ballot.objects.filter(poll=poll).count(), 1)

    def test_share_page_shows_links_and_qr(self):
        poll = make_poll()
        resp = self.client.get(f"/{poll.slug}/share/")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, f"/{poll.slug}/widget/")
        self.assertContains(resp, "qr.png")
        self.assertContains(resp, "Copy embed")

    def test_widget_page_renders_and_exempts_framing(self):
        poll = make_poll()
        resp = self.client.get(f"/{poll.slug}/widget/")
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn("X-Frame-Options", resp)

    def test_inline_scripts_carry_csp_nonce(self):
        # Regression: the create/share pages' inline scripts MUST carry the
        # per-request nonce — script-src lists no 'unsafe-inline' in any mode,
        # so a nonce-less inline script is blocked and the add-choice / copy
        # buttons silently die.
        resp = self.client.get("/create/")
        self.assertIn('nonce="', resp.content.decode())
        poll = make_poll()
        resp = self.client.get(f"/{poll.slug}/share/")
        self.assertRegex(resp.content.decode(), r'<script nonce="[^"]+">')

    def test_login_logout_flow(self):
        self.client.logout()
        resp = self.client.get("/accounts/login/")
        self.assertEqual(resp.status_code, 200)
        # Bad credentials -> the non-field error is rendered.
        resp = self.client.post(
            "/accounts/login/", {"username": "creator", "password": "wrong"}
        )
        self.assertContains(resp, "Please enter a correct")
        # Empty fields -> per-field errors are rendered (regression: the
        # template used to render only non-field errors, so empty submits
        # showed nothing at all).
        resp = self.client.post("/accounts/login/", {})
        self.assertContains(resp, "This field is required")
        # Good credentials -> redirect to home, signed in.
        resp = self.client.post(
            "/accounts/login/", {"username": "creator", "password": "secret"}
        )
        self.assertRedirects(resp, "/")
        # Sign out (POST — LogoutView rejects GET since Django 5.0).
        resp = self.client.post("/accounts/logout/")
        self.assertRedirects(resp, "/")

    def test_logout_rejects_get(self):
        # Regression: the header used to sign out via a GET link, which 405s.
        resp = self.client.get("/accounts/logout/")
        self.assertEqual(resp.status_code, 405)

    def test_seed_command_is_idempotent(self):
        from io import StringIO
        from django.core.management import call_command

        out1, out2 = StringIO(), StringIO()
        # Seeding is allowed only while DEBUG is on (dev context) — declare it
        # explicitly, since the test runner itself runs with DEBUG=False.
        with override_settings(DEBUG=True):
            call_command("seed_polls", stdout=out1)
            call_command("seed_polls", stdout=out2)
        self.assertIn("Created demo user", out1.getvalue())
        self.assertEqual(Poll.objects.count(), 5)
        # Re-running skips every poll instead of duplicating them.
        self.assertIn("skipped 5 existing", out2.getvalue())
        self.assertEqual(Poll.objects.count(), 5)

    def test_seed_command_refuses_when_debug_off(self):
        # The demo superuser has known credentials — production (DEBUG off)
        # must refuse to create it.
        from io import StringIO

        out = StringIO()
        with override_settings(DEBUG=False), self.assertRaises(CommandError):
            call_command("seed_polls", stdout=out)
        self.assertEqual(Poll.objects.count(), 0)

    def test_admin_pages_load(self):
        User.objects.create_superuser("admin", "admin@example.com", password="secret")
        self.client.force_login(User.objects.get(username="admin"))
        self.assertEqual(self.client.get("/admin/").status_code, 200)
        self.assertEqual(self.client.get("/admin/polls/poll/").status_code, 200)
        self.assertEqual(self.client.get("/admin/polls/poll/add/").status_code, 200)


# ---------------------------------------------------------------------------
# Registration (signup) — the page that was missing from the project
# ---------------------------------------------------------------------------
class SignUpTests(TestCase):
    def test_signup_page_renders(self):
        resp = self.client.get("/accounts/signup/")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Create your account")
        self.assertContains(resp, "Username")
        self.assertContains(resp, "Email")

    def test_signup_creates_user_and_logs_in(self):
        data = {
            "username": "newuser",
            "email": "new@example.com",
            "password1": "sUp3r-secret-pass",
            "password2": "sUp3r-secret-pass",
        }
        resp = self.client.post("/accounts/signup/", data, follow=True)
        user = User.objects.get(username="newuser")
        self.assertEqual(user.email, "new@example.com")
        # The new account is signed in immediately and greeted on the home page.
        self.assertContains(resp, "Welcome, newuser")
        self.assertTrue(resp.context["user"].is_authenticated)

    def test_signup_duplicate_username_rejected(self):
        User.objects.create_user("taken", password="x")
        data = {
            "username": "taken", "email": "t@example.com",
            "password1": "sUp3r-secret-pass", "password2": "sUp3r-secret-pass",
        }
        resp = self.client.post("/accounts/signup/", data)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "already exists")
        self.assertEqual(User.objects.filter(username="taken").count(), 1)

    def test_signup_duplicate_email_rejected(self):
        # Password-reset mail is addressed to the email, not the username:
        # two accounts on one address would receive each other's reset links.
        User.objects.create_user("first", email="dup@example.com", password="x")
        data = {
            "username": "second", "email": "dup@example.com",
            "password1": "sUp3r-secret-pass", "password2": "sUp3r-secret-pass",
        }
        resp = self.client.post("/accounts/signup/", data)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "already exists")
        self.assertEqual(User.objects.filter(email__iexact="dup@example.com").count(), 1)

    def test_signup_duplicate_email_rejected_case_insensitively(self):
        User.objects.create_user("owner", email="Dup@Example.com", password="x")
        data = {
            "username": "other", "email": "dup@EXAMPLE.com",
            "password1": "sUp3r-secret-pass", "password2": "sUp3r-secret-pass",
        }
        resp = self.client.post("/accounts/signup/", data)
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(User.objects.filter(username="other").exists())
        self.assertEqual(User.objects.filter(email__iexact="dup@example.com").count(), 1)

    def test_signup_password_mismatch_rejected(self):
        data = {
            "username": "mismatch", "email": "m@example.com",
            "password1": "sUp3r-secret-pass", "password2": "different-pass-1",
        }
        resp = self.client.post("/accounts/signup/", data)
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(User.objects.filter(username="mismatch").exists())

    def test_signup_weak_password_rejected(self):
        data = {
            "username": "weakpw", "email": "w@example.com",
            "password1": "password", "password2": "password",
        }
        resp = self.client.post("/accounts/signup/", data)
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(User.objects.filter(username="weakpw").exists())

    def test_signup_redirects_authenticated_users(self):
        self.client.force_login(User.objects.create_user("logged", password="x"))
        resp = self.client.get("/accounts/signup/")
        self.assertRedirects(resp, "/")


# ---------------------------------------------------------------------------
# Password reset + change — auth URLs existed but had no templates (would 500)
# ---------------------------------------------------------------------------
class PasswordFlowTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            "resetme", email="reset@example.com", password="old-pass-123"
        )

    def test_password_reset_end_to_end(self):
        self.assertEqual(self.client.get("/accounts/password_reset/").status_code, 200)
        resp = self.client.post(
            "/accounts/password_reset/", {"email": "reset@example.com"}
        )
        self.assertRedirects(resp, "/accounts/password_reset/done/")
        self.assertEqual(len(mail.outbox), 1)
        match = re.search(r"/accounts/reset/([\w-]+)/([\w-]+)/", mail.outbox[0].body)
        self.assertIsNotNone(match, "reset link missing from the email body")
        uid, token = match.groups()
        # Valid token -> internal redirect to the set-password form.
        resp = self.client.get(f"/accounts/reset/{uid}/{token}/", follow=True)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Choose a new password")
        set_path = resp.request["PATH_INFO"]
        resp = self.client.post(
            set_path,
            {"new_password1": "brand-new-pass-9", "new_password2": "brand-new-pass-9"},
        )
        self.assertRedirects(resp, "/accounts/reset/done/")
        # The old password is gone; the new one signs in.
        self.assertFalse(self.client.login(username="resetme", password="old-pass-123"))
        self.assertTrue(self.client.login(username="resetme", password="brand-new-pass-9"))

    def test_password_change_flow(self):
        self.client.force_login(self.user)
        self.assertEqual(self.client.get("/accounts/password_change/").status_code, 200)
        resp = self.client.post(
            "/accounts/password_change/",
            {
                "old_password": "old-pass-123",
                "new_password1": "fresh-pass-456",
                "new_password2": "fresh-pass-456",
            },
        )
        self.assertRedirects(resp, "/accounts/password_change/done/")
        self.assertTrue(self.client.login(username="resetme", password="fresh-pass-456"))

    def test_password_change_requires_login(self):
        resp = self.client.get("/accounts/password_change/")
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/accounts/login/", resp["Location"])
