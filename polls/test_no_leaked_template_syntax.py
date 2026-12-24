"""
Every rendered page must ship zero raw Django template syntax.

Why: Django's single-line comment form only spans ONE line — a multi-line
version is emitted verbatim into the response, and inside a <script> block
it is worse than ugly, it is a JavaScript syntax error that kills the whole
script. This bug class previously shipped on four live surfaces at once
(the vote form twice, the share page's clipboard script, and the create
page's empty-form block) because only the results partial had a leak guard.
This test renders every public surface — both vote-form branches, error
re-renders, frozen and voted states — and fails the suite on any leak, so
the category cannot come back.
"""

from django.contrib.auth.models import User
from django.test import TestCase

from .models import Poll
from .tests import make_poll


class NoLeakedTemplateSyntaxTests(TestCase):
    """No template syntax may ever reach a rendered response."""

    def setUp(self):
        self.poll = make_poll(n_choices=2)
        self.ranked = make_poll(
            title="Ranked poll", poll_type="ranked", n_choices=3
        )
        self.authed = make_poll(
            title="Auth poll", voting_mode="authenticated", n_choices=2
        )
        self.user = User.objects.create_user("viewer", "v@example.com", "pw12345!")

    def _assert_clean(self, resp, label):
        self.assertEqual(resp.status_code, 200, f"{label}: unexpected status")
        body = resp.content.decode()
        self.assertNotIn("{#", body, f"{label}: raw single-line comment leaked")
        self.assertNotIn("{%", body, f"{label}: raw template tag leaked")
        self.assertNotIn("{{", body, f"{label}: raw variable tag leaked")

    def _get(self, url, label):
        self._assert_clean(self.client.get(url), label)

    def test_public_pages_for_a_fresh_visitor(self):
        self._get("/", "home")
        self._get("/accounts/login/", "login")
        self._get("/accounts/signup/", "signup")
        self._get("/accounts/password_reset/", "password reset form")
        self._get(f"/{self.poll.slug}/", "poll detail (single, anonymous)")
        self._get(f"/{self.ranked.slug}/", "poll detail (ranked)")
        self._get(f"/{self.authed.slug}/", "poll detail (needs login branch)")
        self._get(f"/{self.poll.slug}/share/", "share page (clipboard script)")
        self._get(f"/{self.poll.slug}/widget/", "widget")
        self._get(f"/{self.poll.slug}/results/", "results partial")
        self._get(f"/{self.poll.slug}/results-page/", "results page")

    def test_create_page_and_vote_error_rerenders(self):
        self.client.force_login(self.user)
        self._get("/create/", "create poll (empty-form block)")

        # A vote that fails validation re-renders the vote-form partial.
        resp = self.client.post(f"/{self.poll.slug}/vote/", {})
        self._assert_clean(resp, "vote form partial (error re-render)")
        resp = self.client.post(f"/{self.ranked.slug}/vote/", {})
        self._assert_clean(resp, "ranked vote form partial (error re-render)")

    def test_voted_states_are_clean(self):
        # Anonymous: mint a signed token, vote, then send the same signed
        # cookie the app would set — the detail page must render the results
        # branch (not silently fall back to a fresh vote form).
        from .signing import cookie_name, mint_voter_token, verify_voter_token

        token = mint_voter_token(self.poll.id)
        self.poll.cast_vote(
            voter_token=verify_voter_token(token, self.poll.id),
            choice_id=self.poll.choices.first().id,
        )
        self.client.cookies[cookie_name(self.poll.id)] = token
        # The cookie must land us on the results branch, not the vote form —
        # otherwise this test would pass while silently rendering the form.
        detail = self.client.get(f"/{self.poll.slug}/")
        self.assertContains(detail, "Live results")
        self._assert_clean(detail, "poll detail (already voted)")

        # Authenticated: vote, then the detail page renders the results branch.
        self.authed.cast_vote(
            user=self.user, choice_id=self.authed.choices.first().id
        )
        self.client.force_login(self.user)
        self._get(f"/{self.authed.slug}/", "poll detail (authed, voted)")

        # Frozen results: the frozen partial keeps polling but must stay clean.
        self.poll.results_frozen = True
        self.poll.save(update_fields=["results_frozen"])
        self._get(f"/{self.poll.slug}/results/", "results partial (frozen)")
        self._get(f"/{self.poll.slug}/widget/", "widget (frozen)")

    def test_expired_poll_is_clean(self):
        Poll.objects.filter(pk=self.poll.pk).update(
            expires_at="2020-01-01T00:00:00Z"
        )
        self._get(f"/{self.poll.slug}/", "poll detail (expired)")
