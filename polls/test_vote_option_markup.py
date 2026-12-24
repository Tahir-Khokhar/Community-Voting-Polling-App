"""
Regression test: the vote form must carry the ``vote-option`` hook class.

premium3d.js marks the selected radio's label with ``.is-selected`` (styled
in premium3d.css) — but it only selects ``.vote-option input[type="radio"]``.
The label once shipped without the ``vote-option`` class, so the documented
selected-option highlight silently never fired (dead JS + dead CSS, no
visible bug). This pins the markup hook so the feature cannot silently die
again; every option label carries the class so the JS can toggle the
highlight across all options, not just the checked one.

The same test asserts the removed donut-chart hooks ([data-donut] /
[data-pct]) stay out of the markup: their JS and CSS are gone, and a
re-introduced hook would just be dead weight again.
"""

from django.test import TestCase

from .tests import make_poll


class VoteOptionHighlightMarkupTests(TestCase):
    def setUp(self):
        self.poll = make_poll(n_choices=2)

    def test_vote_form_labels_carry_vote_option_class(self):
        resp = self.client.get(f"/{self.poll.slug}/")
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode()
        self.assertEqual(html.count('class="vote-option '), self.poll.choices.count())
        self.assertNotIn("data-donut", html)  # dead chart hooks stay removed
        self.assertNotIn("data-pct", html)

    def test_ranked_vote_form_uses_selects_not_vote_options(self):
        # The highlight JS targets radio inputs only; ranked forms render
        # per-choice selects and must not carry the radio hook class.
        ranked = make_poll(title="Ranked probe", poll_type="ranked", n_choices=3)
        resp = self.client.get(f"/{ranked.slug}/")
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn('class="vote-option ', resp.content.decode())
