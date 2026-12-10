"""Regression suites added after commit 82e05cf (review follow-ups).

Kept in a dedicated module so ``tests.py`` stays untouched while the suites
land in review-sized commits. ``python manage.py test polls`` discovers this
module automatically.

Contents:

* ``VotingModeLockRegressionTests`` / ``AnonymousLimitationUITests`` — the
  regression tests promised by 82e05cf's commit message ("Regression tests
  for both fixes follow in the next commit"): ``voting_mode`` freezes with
  the first ballot, and the one-vote-per-browser caveat is surfaced in-product.
* ``VoterIdentityRegressionTests`` — review must-fix: ``has_voted()`` must
  follow the poll's voting mode, so a visitor who voted signed-out and
  returns signed-in is recognised by their browser token.
* ``ClientIpResolutionTests`` — review should-fix: ``client_ip()`` must
  resolve the real client behind trusted proxies (per-IP throttle + ballot
  cap), while defaulting to REMOTE_ADDR-only trust.
"""

from django.conf import settings
from django.contrib.admin.sites import AdminSite
from django.contrib.auth.models import User
from django.test import RequestFactory, TestCase, override_settings

from .admin import PollAdmin, PollAdminForm
from .exceptions import AlreadyVoted
from .models import Ballot, Poll
from .tests import make_poll
from .throttling import client_ip


def admin_poll_change_data(poll, **overrides):
    """
    POST payload for the Poll admin change page, with honest values.

    Shared by the admin-tamper regression classes. Mirrors the *rendered*
    change page exactly so the inline formset sees what a browser submits:

      * the poll's initial choice rows (one entry per existing choice);
      * ``ChoiceInline.get_extra()``'s blank extra rows for a poll without
        ballots (poll=<parent>, order=0, empty text) — omitting them would
        make the formset treat the missing keys as *changed* data and fail
        "required" validation, which a real browser never triggers because
        it submits the rendered inputs;
      * no extra rows once voting has begun (the inline locks at extra=0).
    """
    choices = list(poll.choices.all())
    n_extra = 0 if poll.total_ballots() > 0 else 2
    data = {
        "title": poll.title,
        "description": poll.description,
        "poll_type": poll.poll_type,
        "voting_mode": poll.voting_mode,
        "results_frozen": "on" if poll.results_frozen else "",
        "choices-TOTAL_FORMS": str(len(choices) + n_extra),
        "choices-INITIAL_FORMS": str(len(choices)),
        "choices-MIN_NUM_FORMS": "0",
        "choices-MAX_NUM_FORMS": "1000",
    }
    for i, choice in enumerate(choices):
        data[f"choices-{i}-id"] = str(choice.pk)
        data[f"choices-{i}-text"] = choice.text
        data[f"choices-{i}-order"] = str(choice.order)
        data[f"choices-{i}-vote_count"] = str(choice.vote_count)
        data[f"choices-{i}-borda_score"] = str(choice.borda_score)
    for j in range(n_extra):
        i = len(choices) + j
        data[f"choices-{i}-id"] = ""
        data[f"choices-{i}-poll"] = str(poll.pk)
        data[f"choices-{i}-text"] = ""
        data[f"choices-{i}-order"] = "0"
    data.update(overrides)
    return data


# ---------------------------------------------------------------------------
# Regression tests: voting_mode locked once a poll has ballots (2025-12 review)
# ---------------------------------------------------------------------------

class VotingModeLockRegressionTests(TestCase):
    """
    Review must-fix: ``voting_mode`` stayed editable in the admin after
    ballots existed — only ``poll_type`` was locked. Flipping a voted poll
    between anonymous and authenticated changes how repeat voters are
    identified (per signed browser token vs. per account), which can hand
    someone a second ballot under the new mode. Both rule-defining fields
    now freeze with the first ballot, enforced at two layers:

      * ``PollAdmin.get_readonly_fields`` — Django excludes readonly fields
        from the submitted form entirely, so a tampering POST is ignored.
      * ``PollAdminForm.clean`` — an explicit flip through a form that still
        carries the fields fails validation with a clear message.
    """

    def setUp(self):
        self.superuser = User.objects.create_superuser(
            "lockroot", "lockroot@example.com", "pw12345!"
        )
        self.client.force_login(self.superuser)
        self.poll = make_poll(n_choices=3)
        self.choice = self.poll.choices.first()

    def test_voting_mode_readonly_once_voted(self):
        pa = PollAdmin(Poll, AdminSite())
        rf = RequestFactory()
        readonly = pa.get_readonly_fields(rf.get("/"), self.poll)
        self.assertNotIn("voting_mode", readonly)  # editable before ballots
        self.poll.cast_vote(voter_token="tok-1", choice_id=self.choice.id)
        readonly = pa.get_readonly_fields(rf.get("/"), self.poll)
        self.assertIn("voting_mode", readonly)
        self.assertIn("poll_type", readonly)  # pre-existing lock preserved

    def test_voting_mode_flip_via_admin_post_is_ignored(self):
        """Real admin POST: switching a voted poll's mode must not stick."""
        self.poll.cast_vote(voter_token="tok-1", choice_id=self.choice.id)
        resp = self.client.post(
            f"/admin/polls/poll/{self.poll.pk}/change/",
            admin_poll_change_data(self.poll, voting_mode="authenticated"),
        )
        self.assertRedirects(resp, "/admin/polls/poll/")  # save succeeded
        self.poll.refresh_from_db()
        self.assertEqual(self.poll.voting_mode, "anonymous")
        self.assertEqual(self.poll.ballots.count(), 1)

    def test_poll_type_flip_via_admin_post_is_ignored(self):
        """HTTP-level lock for poll_type (previously only unit-checked)."""
        self.poll.cast_vote(voter_token="tok-1", choice_id=self.choice.id)
        resp = self.client.post(
            f"/admin/polls/poll/{self.poll.pk}/change/",
            admin_poll_change_data(self.poll, poll_type="ranked"),
        )
        self.assertRedirects(resp, "/admin/polls/poll/")
        self.poll.refresh_from_db()
        self.assertEqual(self.poll.poll_type, "single")
        self.assertEqual(self.poll.choices.first().vote_count, 1)  # counters intact

    def test_mode_and_type_still_editable_before_ballots(self):
        """The lock must not overreach: a poll without ballots stays editable."""
        resp = self.client.post(
            f"/admin/polls/poll/{self.poll.pk}/change/",
            admin_poll_change_data(
                self.poll, voting_mode="authenticated", poll_type="ranked"
            ),
        )
        self.assertRedirects(resp, "/admin/polls/poll/")
        self.poll.refresh_from_db()
        self.assertEqual(self.poll.voting_mode, "authenticated")
        self.assertEqual(self.poll.poll_type, "ranked")

    def test_form_guard_rejects_voting_mode_flip_on_voted_poll(self):
        """The PollAdminForm second line of defence catches an explicit flip."""
        self.poll.cast_vote(voter_token="tok-1", choice_id=self.choice.id)
        form = PollAdminForm(
            data=admin_poll_change_data(self.poll, voting_mode="authenticated"),
            instance=self.poll,
        )
        self.assertFalse(form.is_valid())
        self.assertIn("voting_mode", form.errors)

    def test_form_guard_rejects_poll_type_flip_on_voted_poll(self):
        self.poll.cast_vote(voter_token="tok-1", choice_id=self.choice.id)
        form = PollAdminForm(
            data=admin_poll_change_data(self.poll, poll_type="ranked"),
            instance=self.poll,
        )
        self.assertFalse(form.is_valid())
        self.assertIn("poll_type", form.errors)

    def test_form_guard_accepts_honest_change_on_voted_poll(self):
        """Title edits and honest resubmissions still validate cleanly."""
        self.poll.cast_vote(voter_token="tok-1", choice_id=self.choice.id)
        form = PollAdminForm(
            data=admin_poll_change_data(self.poll, title="Renamed but honest"),
            instance=self.poll,
        )
        self.assertTrue(form.is_valid())


class AnonymousLimitationUITests(TestCase):
    """
    Review should-fix: the one-vote-per-browser caveat must be visible on the
    poll creation page and above the vote form, not only in the README —
    participants should understand it before voting, on every surface that
    renders the vote form (detail page and the embeddable widget).
    """

    def setUp(self):
        self.poll = make_poll(n_choices=2)  # anonymous by default

    def test_vote_form_shows_limitation_on_detail_page(self):
        resp = self.client.get(f"/{self.poll.slug}/")
        self.assertContains(resp, "one vote per browser")

    def test_vote_form_shows_limitation_in_widget(self):
        resp = self.client.get(f"/{self.poll.slug}/widget/")
        self.assertContains(resp, "one vote per browser")

    def test_authenticated_poll_does_not_show_the_caveat(self):
        poll = make_poll(voting_mode="authenticated", n_choices=2)
        resp = self.client.get(f"/{poll.slug}/")
        self.assertNotContains(resp, "one vote per browser")

    def test_create_page_shows_limitation(self):
        user = User.objects.create_user("creator", password="secret")
        self.client.force_login(user)
        resp = self.client.get("/create/")
        self.assertContains(resp, "one vote per browser")
        # The JS-toggled warning box is present (revealed while Anonymous is
        # selected — the default).
        self.assertContains(resp, "anon-mode-warning")


# ---------------------------------------------------------------------------
# Regression tests: has_voted() must follow the poll's voting mode
# (review must-fix: signed-in visitors on anonymous polls)
# ---------------------------------------------------------------------------
class VoterIdentityRegressionTests(TestCase):
    """
    On an anonymous poll the ballot's identity is the signed browser token,
    not the account. A visitor who voted signed-out and returned signed-in
    used to be invisible to ``has_voted()``: the user-first lookup missed the
    ``user=None`` ballot, the poll page re-rendered a fresh vote form, and the
    resubmit was rejected by the ``unique_ballot_per_token`` database
    constraint. ``has_voted()`` now follows the poll's voting mode — token
    first on anonymous polls (regardless of login state, with the account as
    a second chance for ballots that carry one), account on authenticated
    polls.
    """

    def setUp(self):
        self.poll = make_poll(n_choices=2)  # anonymous by default
        self.choice = self.poll.choices.first()
        self.user = User.objects.create_user("returning", password="secret")

    def test_signed_in_recognises_token_ballot_cast_signed_out(self):
        """THE regression: voted signed-out, comes back signed-in."""
        self.poll.cast_vote(voter_token="tok-1", choice_id=self.choice.id)
        # The ballot carries no account (the vote was cast signed-out)...
        self.assertIsNone(Ballot.objects.get().user)
        # ...but the signed-in visitor presenting the same browser token is
        # recognised as having voted.
        self.assertTrue(self.poll.has_voted(self.user, "tok-1"))

    def test_signed_in_recognised_via_account_when_token_unknown(self):
        """A signed-in vote stores the account too, so a return visit whose
        cookie was lost (fresh minted token) is still recognised."""
        self.poll.cast_vote(
            user=self.user, voter_token="tok-1", choice_id=self.choice.id
        )
        self.assertEqual(Ballot.objects.get().user, self.user)
        self.assertTrue(self.poll.has_voted(self.user, "tok-fresh-mint"))

    def test_no_false_positives_for_other_visitors(self):
        """A different browser token (signed in or not) must still see the form."""
        other = User.objects.create_user("other", password="secret")
        self.poll.cast_vote(
            user=self.user, voter_token="tok-1", choice_id=self.choice.id
        )
        # A different token means a different browser, whatever the account.
        self.assertFalse(self.poll.has_voted(other, "tok-other"))
        self.assertFalse(self.poll.has_voted(None, "tok-other"))
        self.assertFalse(self.poll.has_voted(None, ""))

    def test_authenticated_poll_identity_is_still_the_account(self):
        """Mode-follow means authenticated polls do NOT accept a bare token
        as proof of voting."""
        auth_poll = make_poll(voting_mode="authenticated", n_choices=2)
        choice = auth_poll.choices.first()
        auth_poll.cast_vote(user=self.user, choice_id=choice.id)
        self.assertEqual(Ballot.objects.get().voter_token, "")  # no token stored
        self.assertFalse(auth_poll.has_voted(None, "tok-1"))
        self.assertTrue(auth_poll.has_voted(self.user, "tok-1"))

    def test_signed_in_resubmit_is_rejected_not_counted_twice(self):
        """cast_vote must recognise the signed-out ballot when the voter
        returns signed-in: AlreadyVoted, no second ballot, counters intact."""
        self.poll.cast_vote(voter_token="tok-1", choice_id=self.choice.id)
        with self.assertRaises(AlreadyVoted):
            self.poll.cast_vote(
                user=self.user, voter_token="tok-1", choice_id=self.choice.id
            )
        self.assertEqual(Ballot.objects.count(), 1)
        self.choice.refresh_from_db()
        self.assertEqual(self.choice.vote_count, 1)

    def test_detail_page_shows_results_not_form_after_signing_in(self):
        """HTTP-level regression: vote signed-out, sign in, reload the poll
        page — results render, not a fresh vote form."""
        self.client.post(f"/{self.poll.slug}/vote/", {"choice": self.choice.id})
        self.assertIsNone(Ballot.objects.get().user)  # voted signed-out
        self.client.force_login(self.user)  # browser cookies (token) kept
        resp = self.client.get(f"/{self.poll.slug}/")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.context["has_voted"])
        self.assertContains(resp, "Live results")
        self.assertNotContains(resp, "hx-post")  # the vote form is gone


# ---------------------------------------------------------------------------
# Regression tests: client_ip behind a reverse proxy (review should-fix)
# ---------------------------------------------------------------------------
def _proxy_settings(count):
    """POLL_SETTINGS with ``count`` trusted proxies configured."""
    return {**settings.POLL_SETTINGS, "TRUSTED_PROXY_COUNT": count}


class ClientIpResolutionTests(TestCase):
    """
    Behind a reverse proxy ``REMOTE_ADDR`` is the proxy's address, so every
    visitor used to share one throttle bucket and one per-IP ballot cap.
    ``client_ip()`` now resolves the client from the trusted-proxy chain
    configured in ``POLL_SETTINGS`` (``TRUSTED_PROXY_COUNT`` +
    ``TRUSTED_PROXY_HEADER``) and still trusts only ``REMOTE_ADDR`` by
    default, so a client-supplied header cannot influence the result until a
    deployment explicitly opts in.
    """

    def setUp(self):
        self.factory = RequestFactory()

    def test_default_trusts_only_remote_addr(self):
        """No proxies configured: a client-supplied X-Forwarded-For is
        ignored (the safe default, and spoof-resistant)."""
        req = self.factory.get(
            "/", REMOTE_ADDR="203.0.113.7", HTTP_X_FORWARDED_FOR="6.6.6.6"
        )
        self.assertEqual(client_ip(req), "203.0.113.7")

    def test_single_trusted_proxy_resolves_client_from_forwarded_for(self):
        with override_settings(POLL_SETTINGS=_proxy_settings(1)):
            req = self.factory.get(
                "/",
                REMOTE_ADDR="10.0.0.1",  # the proxy's address
                HTTP_X_FORWARDED_FOR="203.0.113.7",
            )
            self.assertEqual(client_ip(req), "203.0.113.7")

    def test_client_supplied_left_entries_are_skipped(self):
        """Only the entry appended by the outermost trusted proxy counts;
        anything further left was supplied by the client (spoofable)."""
        with override_settings(POLL_SETTINGS=_proxy_settings(2)):
            req = self.factory.get(
                "/",
                REMOTE_ADDR="10.0.0.2",  # innermost proxy
                HTTP_X_FORWARDED_FOR="6.6.6.6, 203.0.113.7, 10.0.0.1",
            )
            self.assertEqual(client_ip(req), "203.0.113.7")

    def test_header_shorter_than_proxy_count_falls_back(self):
        """Fewer entries than trusted proxies: not the chain we trust."""
        with override_settings(POLL_SETTINGS=_proxy_settings(3)):
            req = self.factory.get(
                "/", REMOTE_ADDR="10.0.0.1", HTTP_X_FORWARDED_FOR="203.0.113.7"
            )
            self.assertEqual(client_ip(req), "10.0.0.1")

    def test_missing_header_falls_back_to_remote_addr(self):
        with override_settings(POLL_SETTINGS=_proxy_settings(1)):
            req = self.factory.get("/", REMOTE_ADDR="10.0.0.1")
            self.assertEqual(client_ip(req), "10.0.0.1")

    def test_non_ip_in_trusted_slot_falls_back(self):
        """A misconfigured proxy must not inject a non-IP value:
        ``Ballot.client_ip`` is a GenericIPAddressField (``inet`` on
        PostgreSQL — a bad value would 500 the vote)."""
        with override_settings(POLL_SETTINGS=_proxy_settings(1)):
            req = self.factory.get(
                "/", REMOTE_ADDR="10.0.0.1", HTTP_X_FORWARDED_FOR="not-an-ip"
            )
            self.assertEqual(client_ip(req), "10.0.0.1")

    def test_ipv6_client_is_resolved(self):
        with override_settings(POLL_SETTINGS=_proxy_settings(1)):
            req = self.factory.get(
                "/", REMOTE_ADDR="10.0.0.1", HTTP_X_FORWARDED_FOR="2001:db8::1"
            )
            self.assertEqual(client_ip(req), "2001:db8::1")

    def test_custom_proxy_header_can_be_trusted(self):
        """Deployments can point the trust at another header (e.g. the
        single-value X-Real-IP their proxy sets)."""
        with override_settings(
            POLL_SETTINGS={
                **settings.POLL_SETTINGS,
                "TRUSTED_PROXY_COUNT": 1,
                "TRUSTED_PROXY_HEADER": "HTTP_X_REAL_IP",
            }
        ):
            req = self.factory.get(
                "/",
                REMOTE_ADDR="10.0.0.1",
                HTTP_X_FORWARDED_FOR="6.6.6.6",
                HTTP_X_REAL_IP="203.0.113.7",
            )
            self.assertEqual(client_ip(req), "203.0.113.7")

    def test_per_ip_ballot_cap_uses_proxied_client_ip(self):
        """End-to-end: two visitors behind one proxy (same REMOTE_ADDR,
        different real IPs) get separate ballot caps instead of sharing the
        proxy's single bucket — and one client's own cap still applies."""
        poll = make_poll(n_choices=2)
        choice = poll.choices.first()
        with override_settings(POLL_SETTINGS=_proxy_settings(1)):
            # Client A (real IP 203.0.113.0, behind the proxy) fills their own
            # cap: 3 ballots in the rolling 24h window (cookie cleared each
            # time so a fresh token is minted).
            for _ in range(3):
                self.client.post(
                    f"/{poll.slug}/vote/",
                    {"choice": choice.id},
                    REMOTE_ADDR="10.0.0.1",
                    HTTP_X_FORWARDED_FOR="203.0.113.0",
                )
                self.client.cookies.clear()
            self.assertEqual(Ballot.objects.filter(poll=poll).count(), 3)
            # A fourth ballot from the SAME client trips the cap…
            resp = self.client.post(
                f"/{poll.slug}/vote/",
                {"choice": choice.id},
                REMOTE_ADDR="10.0.0.1",
                HTTP_X_FORWARDED_FOR="203.0.113.0",
            )
            self.assertContains(resp, "Too many votes from this network")
            # …while a DIFFERENT real client behind the same proxy is fine
            # (pre-fix, the shared proxy REMOTE_ADDR would have capped them
            # too).
            resp = self.client.post(
                f"/{poll.slug}/vote/",
                {"choice": choice.id},
                REMOTE_ADDR="10.0.0.1",
                HTTP_X_FORWARDED_FOR="203.0.113.9",
            )
            self.assertNotContains(resp, "Too many votes from this network")
        self.assertEqual(Ballot.objects.filter(poll=poll).count(), 4)
