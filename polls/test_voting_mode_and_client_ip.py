"""has_voted() must follow the poll's voting mode, and the client address
must resolve spoof-proof behind trusted proxies.

Split out of polls/tests.py when the restored suite was reorganized into
focused modules (same tests, same discovery, same results).
"""

from django.conf import settings
from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import RequestFactory, TestCase, override_settings

from .models import Ballot
from .signing import cookie_name, verify_voter_token
from .tests import make_poll
from .throttling import anonymized_ip, client_ip, vote_attempt_allowed


# ---------------------------------------------------------------------------
# Regression tests: has_voted() must follow the poll's voting mode
# ---------------------------------------------------------------------------
class VotingModeHasVotedTests(TestCase):
    """
    has_voted() must key off the poll's voting mode, not the viewer's login
    state. Regression: on an *anonymous* poll the ballot identity is the
    signed voter token, but the old implementation checked the user filter
    first whenever the viewer was signed in. A visitor who had voted
    logged-out and then signed in was shown the vote form again on reload —
    and only the unique_ballot_per_token database constraint stopped the
    resubmission from becoming a second ballot. The branch must mirror the
    uniqueness key cast_vote() actually enforces for the poll.
    """

    def setUp(self):
        cache.clear()  # the vote-attempt throttle key lives across tests
        self.anon_poll = make_poll(title="Anon poll", n_choices=2)
        self.choice = self.anon_poll.choices.first()
        self.alice = User.objects.create_user("alice", password="secret")

    def tearDown(self):
        cache.clear()

    def test_anonymous_ballot_seen_by_signed_in_viewer_with_same_token(self):
        # Ballot recorded for a logged-out visitor (user=NULL, token=T):
        # the same browser, now signed in, is still recognised by its token.
        self.anon_poll.cast_vote(voter_token="tok-1", choice_id=self.choice.id)
        self.assertTrue(self.anon_poll.has_voted(self.alice, "tok-1"))

    def test_anonymous_ballot_not_seen_for_a_different_token(self):
        self.anon_poll.cast_vote(voter_token="tok-1", choice_id=self.choice.id)
        self.assertFalse(self.anon_poll.has_voted(self.alice, "tok-other"))
        self.assertFalse(self.anon_poll.has_voted(None, "tok-other"))

    def test_anonymous_poll_keys_off_token_not_user(self):
        # On an anonymous poll the token is THE identity, even when the
        # ballot happens to carry a user (cast_vote stores both for a
        # signed-in voter): an unrelated token must not inherit "voted".
        self.anon_poll.cast_vote(
            user=self.alice, voter_token="tok-1", choice_id=self.choice.id
        )
        self.assertTrue(self.anon_poll.has_voted(None, "tok-1"))
        self.assertFalse(self.anon_poll.has_voted(self.alice, "tok-unrelated"))

    def test_authenticated_poll_keys_off_user(self):
        auth_poll = make_poll(
            title="Auth poll", voting_mode="authenticated", n_choices=2
        )
        achoice = auth_poll.choices.first()
        auth_poll.cast_vote(user=self.alice, choice_id=achoice.id)
        self.assertTrue(auth_poll.has_voted(self.alice, None))
        bob = User.objects.create_user("bob", password="secret")
        self.assertFalse(auth_poll.has_voted(bob, None))
        # No token logic on authenticated polls — cast_vote stores "" there.
        self.assertFalse(auth_poll.has_voted(None, "tok-1"))

    def test_signed_out_voter_signing_in_still_sees_results_not_form(self):
        # Full HTTP regression for the reported bug: vote logged-out, sign
        # in, reload — the page must show results (token-based has_voted),
        # not re-offer the vote form.
        resp = self.client.post(
            f"/{self.anon_poll.slug}/vote/", {"choice": self.choice.id}
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(Ballot.objects.count(), 1)
        self.client.force_login(self.alice)
        resp = self.client.get(f"/{self.anon_poll.slug}/")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.context["has_voted"])
        self.assertTrue(resp.context["show_results"])
        self.assertNotIn("vote_form", resp.context)

    def test_signed_in_resubmission_from_same_browser_is_rejected(self):
        # Voting again from the same browser (same token) after signing in
        # stays a no-op: one ballot, counters unchanged, error surfaced.
        self.client.post(f"/{self.anon_poll.slug}/vote/", {"choice": self.choice.id})
        self.client.force_login(self.alice)
        resp = self.client.post(
            f"/{self.anon_poll.slug}/vote/", {"choice": self.choice.id}
        )
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "already voted")
        self.assertEqual(Ballot.objects.count(), 1)
        self.choice.refresh_from_db()
        self.assertEqual(self.choice.vote_count, 1)

    def test_widget_view_also_follows_voting_mode(self):
        # Drive the real widget flow: an anonymous visit mints + sets the
        # signed voter cookie, that visitor votes, then signs in and reloads
        # — the widget must still recognise them by token.
        resp = self.client.get(f"/{self.anon_poll.slug}/widget/")
        self.assertEqual(resp.status_code, 200)
        token = self.client.cookies[cookie_name(self.anon_poll.id)].value
        voter_id = verify_voter_token(token, self.anon_poll.id)
        self.anon_poll.cast_vote(voter_token=voter_id, choice_id=self.choice.id)
        self.client.force_login(self.alice)
        resp = self.client.get(f"/{self.anon_poll.slug}/widget/")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.context["has_voted"])


# ---------------------------------------------------------------------------
# Trusted-proxy client IP resolution (polls.throttling.client_ip)
# ---------------------------------------------------------------------------
class ClientIpTests(TestCase):
    """
    client_ip() must return a spoof-proof client address: REMOTE_ADDR when no
    proxy is configured; the entry the *outermost trusted proxy* appended
    (``TRUSTED_PROXY_DEPTH`` places from the right of ``TRUSTED_PROXY_HEADER``)
    otherwise; and REMOTE_ADDR as the fail-closed fallback for any missing,
    malformed or too-short header. Regression: only REMOTE_ADDR used to be
    read, so behind a reverse proxy every visitor shared the proxy's address
    and the per-IP throttle / anonymous-ballot cap lumped them together.
    """

    def setUp(self):
        cache.clear()
        self.factory = RequestFactory()

    def tearDown(self):
        cache.clear()

    def _req(self, remote="10.0.0.9", **meta):
        return self.factory.get("/", REMOTE_ADDR=remote, **meta)

    def test_default_reads_remote_addr_only(self):
        # depth 0 (default): X-Forwarded-For must be ignored — the CLIENT can
        # send that header on a direct connection.
        req = self._req(HTTP_X_FORWARDED_FOR="6.6.6.6")
        self.assertEqual(client_ip(req), "10.0.0.9")

    @override_settings(TRUSTED_PROXY_DEPTH=1)
    def test_single_proxy_takes_rightmost_entry(self):
        # Chain: client -> proxy -> Django. The proxy appended the client.
        req = self._req(HTTP_X_FORWARDED_FOR="6.6.6.6, 198.51.100.7")
        self.assertEqual(client_ip(req), "198.51.100.7")
        # Single entry: the proxy saw no chain (the client sent none).
        req = self._req(HTTP_X_FORWARDED_FOR="198.51.100.7")
        self.assertEqual(client_ip(req), "198.51.100.7")

    @override_settings(TRUSTED_PROXY_DEPTH=1)
    def test_client_spoofed_entries_are_ignored(self):
        # The client injected the left-most entries; only the proxy-appended
        # tail is consulted.
        req = self._req(HTTP_X_FORWARDED_FOR="6.6.6.6,6.6.6.7, 203.0.113.5")
        self.assertEqual(client_ip(req), "203.0.113.5")

    @override_settings(TRUSTED_PROXY_DEPTH=2)
    def test_two_proxies_skip_the_last_hop(self):
        # Chain: client -> p1 -> p2 -> Django. p2 appended p1's address
        # (right-most); p1 appended the real client. REMOTE_ADDR is p2's.
        req = self._req(
            remote="10.0.0.2",
            HTTP_X_FORWARDED_FOR="6.6.6.6, 198.51.100.7, 10.0.0.1",
        )
        self.assertEqual(client_ip(req), "198.51.100.7")

    @override_settings(TRUSTED_PROXY_DEPTH=2)
    def test_chain_shorter_than_depth_falls_back(self):
        req = self._req(HTTP_X_FORWARDED_FOR="198.51.100.7")
        self.assertEqual(client_ip(req), "10.0.0.9")

    @override_settings(TRUSTED_PROXY_DEPTH=1)
    def test_missing_header_falls_back_to_remote_addr(self):
        self.assertEqual(client_ip(self._req()), "10.0.0.9")
        self.assertEqual(client_ip(self._req(HTTP_X_FORWARDED_FOR="")), "10.0.0.9")

    @override_settings(TRUSTED_PROXY_DEPTH=1)
    def test_malformed_entry_falls_back_to_remote_addr(self):
        for garbage in ("not-an-ip", "for=198.51.100.7", "unknown"):
            req = self._req(HTTP_X_FORWARDED_FOR=garbage)
            self.assertEqual(client_ip(req), "10.0.0.9", garbage)

    @override_settings(TRUSTED_PROXY_DEPTH=1, TRUSTED_PROXY_HEADER="HTTP_X_REAL_IP")
    def test_single_address_header_via_x_real_ip(self):
        req = self._req(HTTP_X_REAL_IP="198.51.100.7")
        self.assertEqual(client_ip(req), "198.51.100.7")
        # No X-Real-IP on the request -> REMOTE_ADDR.
        self.assertEqual(client_ip(self._req()), "10.0.0.9")

    @override_settings(TRUSTED_PROXY_DEPTH=1)
    def test_ipv6_entry_accepted(self):
        req = self._req(HTTP_X_FORWARDED_FOR="2001:db8::1")
        self.assertEqual(client_ip(req), "2001:db8::1")

    @override_settings(TRUSTED_PROXY_DEPTH=1)
    def test_throttle_keys_on_resolved_ip_not_proxy_addr(self):
        # The vote-attempt throttle must bucket on the resolved client
        # address: ten attempts from the same client behind DIFFERENT
        # transport peers (per-hop proxies) still exhaust one bucket.
        limit = settings.POLL_SETTINGS["VOTE_THROTTLE_MAX_ATTEMPTS"]
        for i in range(limit):
            req = self._req(
                remote=f"10.0.0.{i % 250}", HTTP_X_FORWARDED_FOR="198.51.100.7"
            )
            self.assertTrue(vote_attempt_allowed(req, poll_id=990001))
        req = self._req(remote="10.0.0.99", HTTP_X_FORWARDED_FOR="198.51.100.7")
        self.assertFalse(vote_attempt_allowed(req, poll_id=990001))

    @override_settings(TRUSTED_PROXY_DEPTH=1)
    def test_vote_view_records_only_a_hashed_ip_on_ballot(self):
        # The resolved client address is stored ONLY as the keyed, window-
        # rotated digest (Ballot.client_ip_hash): the raw address must never
        # reach the database (see AnonymousIpAnonymizationTests).
        poll = make_poll(title="IP probe", n_choices=2)
        choice = poll.choices.first()
        self.client.post(
            f"/{poll.slug}/vote/",
            {"choice": choice.id},
            REMOTE_ADDR="10.0.0.9",
            HTTP_X_FORWARDED_FOR="198.51.100.7",
        )
        ballot = Ballot.objects.get(poll=poll)
        self.assertEqual(ballot.client_ip_hash, anonymized_ip("198.51.100.7"))
        self.assertNotEqual(ballot.client_ip_hash, "198.51.100.7")
