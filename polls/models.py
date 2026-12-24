"""
Models for the Community Voting & Polling App.
"""

import uuid
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, models, transaction
from django.db.models import CheckConstraint, Count, Q, Sum, UniqueConstraint
from django.db.models.functions import Lower
from django.utils import timezone
from django.utils.text import slugify

from .throttling import (
    IP_HASH_WINDOW_SECONDS,
    anonymized_ip,
    anonymized_ip_candidates,
)

# Fallback for the per-IP anonymous-ballot cap, used when the project does
# not define settings.POLL_SETTINGS (cast_vote() previously raised KeyError).
DEFAULT_ANON_IP_BALLOT_LIMIT_PER_DAY = 20

SLUG_MAX_LENGTH = 220


class Poll(models.Model):
    """A single poll question with a set of choices."""

    class PollType(models.TextChoices):
        SINGLE = "single", "Single choice"
        RANKED = "ranked", "Ranked choice"

    class VotingMode(models.TextChoices):
        ANONYMOUS = "anonymous", "Anonymous"
        AUTHENTICATED = "authenticated", "Authenticated"

    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    slug = models.SlugField(
        max_length=SLUG_MAX_LENGTH,
        unique=True,
        blank=True,
        editable=False,
        help_text="Auto-generated unique URL slug (see Poll.save).",
    )
    poll_type = models.CharField(
        max_length=10, choices=PollType.choices, default=PollType.SINGLE
    )
    voting_mode = models.CharField(
        # "authenticated" is 13 chars; 20 leaves headroom for future modes.
        max_length=20,
        choices=VotingMode.choices,
        default=VotingMode.ANONYMOUS,
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="polls",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(
        null=True, blank=True, help_text="When the poll closes. Blank = never."
    )
    results_frozen = models.BooleanField(
        default=False,
        help_text="When True, results are hidden until unfrozen (manual freeze).",
    )

    class Meta:
        ordering = ("-created_at",)
        indexes = [
            # slug is unique, so it is already indexed. expires_at is used to
            # filter active/expired polls, so it benefits from an index.
            models.Index(fields=["expires_at"]),
        ]

    def __str__(self) -> str:
        return self.title

    # --- Slug generation --------------------------------------------------
    def save(self, *args, **kwargs):
        # Replaces django-autoslug with always_update=False semantics: the
        # slug is generated once, on the first save, and never rewritten.
        if not self.slug:
            self.slug = self._generate_unique_slug()
            update_fields = kwargs.get("update_fields")
            if update_fields:
                kwargs["update_fields"] = [*update_fields, "slug"]
        super().save(*args, **kwargs)

    def _generate_unique_slug(self) -> str:
        base = slugify(self.title)[:200] or f"poll-{uuid.uuid4().hex[:12]}"
        slug, suffix = base, 1
        while Poll.objects.filter(slug=slug).exclude(pk=self.pk).exists():
            suffix += 1
            tag = f"-{suffix}"
            slug = f"{base[:SLUG_MAX_LENGTH - len(tag)]}{tag}"
        return slug

    # --- Status helpers ---------------------------------------------------
    @property
    def is_expired(self) -> bool:
        """True if the poll's expiry has passed."""
        return self.expires_at is not None and self.expires_at <= timezone.now()

    @property
    def is_active(self) -> bool:
        """A poll is active when it has not expired."""
        return not self.is_expired

    @property
    def is_ranked(self) -> bool:
        return self.poll_type == self.PollType.RANKED

    @property
    def requires_auth(self) -> bool:
        return self.voting_mode == self.VotingMode.AUTHENTICATED

    def results_visible(self, user) -> bool:
        """Results are visible when not frozen, or when the viewer is the owner."""
        if not self.results_frozen:
            return True
        return user is not None and (user.is_superuser or user == self.created_by)

    def has_voted(self, user, voter_token) -> bool:
        """
        Has this visitor already cast a ballot on this poll?

        Follows the poll's *voting mode* and mirrors every uniqueness key
        ``cast_vote()`` actually enforces for this poll:

        * Authenticated poll → the user account is the identity.
        * Anonymous poll → the signed voter token is the *only* identity.
          ``cast_vote()`` never stores an account on an anonymous ballot
          (even when the voter happens to be logged in), so there is no
          account fallback here: an unrelated token must never inherit
          "voted", and no ballot can ever be matched back to an account.
          Strict one-vote-per-person is what the authenticated mode is for.
        """
        if self.requires_auth:
            return bool(
                user is not None
                and user.is_authenticated
                and self.ballots.filter(user=user).exists()
            )
        return bool(
            voter_token and self.ballots.filter(voter_token=voter_token).exists()
        )

    # --- Aggregate counts -------------------------------------------------
    def total_ballots(self) -> int:
        return self.ballots.count()

    def total_votes(self) -> int:
        """Sum of every choice's primary metric (votes for single, Borda for ranked).

        Uses an aggregate query rather than iterating in Python, so this stays
        cheap even when the ``percentage_bar`` template tag calls it per choice.
        """
        metric = "borda_score" if self.is_ranked else "vote_count"
        return self.choices.aggregate(total=Sum(metric))["total"] or 0

    def results(self):
        """
        One-shot results payload: ``([(choice, percent), ...], total)`` in two
        queries regardless of choice count. Use this for rendering percentage
        bars instead of calling ``total_votes()`` once per choice (which is
        N+1 queries); each percent is the choice's share of the metric sum.

        The score is read straight off the choice fields rather than via
        ``choice.effective_score``: that property dereferences ``choice.poll``,
        which is one poll-row query per choice when the choices queryset was
        not built with ``select_related('poll')`` — the exact N+1 that
        ``poll_extras.percentage_bar`` documents avoiding. ``self`` already
        knows its own type, so no per-choice lookup is needed.
        """
        is_ranked = self.is_ranked
        metric = "borda_score" if is_ranked else "vote_count"
        total = self.choices.aggregate(total=Sum(metric))["total"] or 0
        pairs = []
        for choice in self.choices.all():
            score = choice.borda_score if is_ranked else choice.vote_count
            pairs.append((choice, round(score / total * 100, 1) if total else 0.0))
        return pairs, total

    def recount(self):
        """
        Recalculate the denormalised ``vote_count`` / ``borda_score`` counters
        from the stored ``Vote`` rows, repairing any drift (e.g. after a ballot
        or vote row was deleted out-of-band rather than through ``cast_vote``).

        Single polls: one Vote row per ballot, so ``vote_count`` is the number
        of Vote rows and ``borda_score`` is zeroed. Ranked polls: ``vote_count``
        counts first-place votes and ``borda_score`` is the sum of
        ``N - rank + 1`` points (N = the poll's *current* choice count —
        historic ballots are re-scored against today's N, which is the closest
        possible repair when choices were added after voting).

        Runs inside a transaction that locks the poll row first, then the
        choice rows — the same lock order as ``cast_vote()`` — so a concurrent
        vote cannot interleave and have its counter updates clobbered by the
        recomputed values saved here. On SQLite ``select_for_update()`` is a
        no-op; on PostgreSQL / MySQL it takes real locks.
        """
        with transaction.atomic():
            Poll.objects.select_for_update().get(pk=self.pk)
            choices = list(self.choices.select_for_update().order_by("order", "id"))
            stats = {
                row["choice_id"]: row
                for row in Vote.objects.filter(choice__poll=self)
                .values("choice_id")
                .annotate(
                    n_votes=Count("id"),
                    first_place=Count("id", filter=Q(rank=1)),
                    rank_sum=Sum("rank"),
                )
            }
            n = len(choices)  # current N for Borda point scaling
            for choice in choices:
                row = stats.get(choice.id)
                if self.is_ranked:
                    choice.vote_count = row["first_place"] if row else 0
                    choice.borda_score = (
                        row["n_votes"] * (n + 1) - (row["rank_sum"] or 0)
                        if row
                        else 0
                    )
                else:
                    choice.vote_count = row["n_votes"] if row else 0
                    choice.borda_score = 0
                choice.save(update_fields=["vote_count", "borda_score"])

    # --- Vote casting -----------------------------------------------------
    def cast_vote(self, *, user=None, voter_token=None, choice_id=None, rankings=None, client_ip=None):
        """
        Atomically record a ballot and update denormalised counters.

        For single-choice polls pass ``choice_id``.
        For ranked polls pass ``rankings`` — a dict mapping choice_id -> rank
        (1 = favourite). Every choice must be ranked exactly once. Keys and
        ranks may be ints or numeric strings (as they arrive from a form);
        anything else raises ``InvalidVote``.
        ``client_ip`` (optional, anonymous polls only — the view passes it for
        anonymous polls) enables the per-IP successful-ballot cap. The
        address itself is never stored: the ballot records only a keyed,
        window-rotated digest of it (``Ballot.client_ip_hash``, see
        ``polls.throttling.anonymized_ip``), which expires with the cap's
        rolling window.

        Anonymity guarantee: on an anonymous poll (``requires_auth == False``)
        the ballot's identity is the signed voter token *alone*. ``user`` is
        always written as ``NULL`` there, even when the request comes from a
        logged-in account, so a ballot can never be linked back to a user in
        the database or the Django admin. Duplicate prevention on anonymous
        polls rests on the token (with the per-IP cap as an abuse brake);
        ``user`` is recorded only on authenticated polls.

        Returns the created ``Ballot``. Raises ``PollClosed`` if the poll has
        expired, ``AlreadyVoted`` if a ballot already exists, ``InvalidVote``
        for malformed input, and ``RateLimited`` when the per-IP cap is hit.
        """
        from .exceptions import AlreadyVoted, InvalidVote, PollClosed, RateLimited

        # --- Input shaping (cheap, no locks; no DB reads here) --------------
        # Normalise string keys/ranks from request data into ints here so the
        # checks inside the transaction compare like with like and a malformed
        # request raises InvalidVote instead of ValueError/TypeError → 500.
        if self.is_ranked:
            rankings = rankings or {}
            if not isinstance(rankings, dict):
                raise InvalidVote("Rankings must be a mapping of choice IDs to ranks.")
            try:
                rankings = {int(k): int(v) for k, v in rankings.items()}
            except (TypeError, ValueError):
                raise InvalidVote(
                    "Rankings must map choice IDs to integer ranks."
                ) from None
        else:
            if choice_id is None:
                raise InvalidVote("A choice is required.")
            try:
                rankings = {int(choice_id): 1}
            except (TypeError, ValueError):
                raise InvalidVote("Invalid choice.") from None

        # --- Transaction: lock the poll, re-check state, then write ---------
        # Locking the poll row serialises this vote against any concurrent
        # state change (an expiry edit or a freeze toggle) and against other
        # voters, so the state checks below are consistent with the writes
        # that follow on every backend. On SQLite select_for_update() is a
        # no-op (the DB-level write lock already serialises writers); on
        # PostgreSQL/MySQL it takes a real row lock.
        with transaction.atomic():
            poll = Poll.objects.select_for_update().get(pk=self.pk)

            if poll.is_expired:
                raise PollClosed("This poll has closed.")
            if poll.requires_auth and (user is None or not user.is_authenticated):
                raise InvalidVote("You must log in to vote on this poll.")
            if not poll.requires_auth and not voter_token:
                raise InvalidVote("Missing anonymous voter token.")

            # Existence / completeness checks run *inside* the lock so they
            # see a consistent snapshot: the cheap pre-lock pass above only
            # shapes the input, and cannot race a choice being added or
            # deleted while we validate.
            if poll.is_ranked:
                choice_ids = set(poll.choices.values_list("id", flat=True))
                if set(rankings.keys()) != choice_ids:
                    raise InvalidVote("You must rank every choice exactly once.")
                expected = list(range(1, len(choice_ids) + 1))
                if sorted(rankings.values()) != expected:
                    raise InvalidVote(
                        "Ranks must be 1..N with no gaps or duplicates."
                    )
            else:
                choice_pk = next(iter(rankings))
                if not poll.choices.filter(id=choice_pk).exists():
                    raise InvalidVote("Invalid choice.")

            # Lock the choice rows we are about to mutate.
            choices_qs = poll.choices.select_for_update().filter(
                id__in=rankings.keys()
            )
            choices_by_id = {c.id: c for c in choices_qs}
            # A choice can still have been deleted between the checks above
            # and the lock actually being taken; a short mapping would KeyError
            # below, so fail cleanly with InvalidVote instead of a 500.
            if len(choices_by_id) != len(rankings):
                raise InvalidVote(
                    "One or more choices no longer exist on this poll."
                )

            if poll.has_voted(user, voter_token):
                raise AlreadyVoted("You have already voted on this poll.")

            # Per-IP successful-ballot cap (anonymous polls). The attempt
            # throttle slows scripted spam; this caps how many ballots one IP
            # may actually record on one poll per rolling 24h window, closing
            # the cookie-less bypass (a fresh token per request). An abuse
            # brake, not a security boundary — best-effort under concurrency.
            #
            # Ballots store a keyed digest of the address, rotated per window
            # (see Ballot.client_ip_hash) — never the address itself. The
            # rolling window equals the digest rotation period (both
            # IP_HASH_WINDOW_SECONDS), so it spans at most two rotation
            # buckets: comparing against the current AND previous bucket's
            # digests, filtered by created_at, counts exactly the ballots
            # this address recorded inside the window — including ballots
            # minted just before a window boundary rolled over.
            if client_ip and not poll.requires_auth:
                limit = getattr(settings, "POLL_SETTINGS", {}).get(
                    "ANON_IP_BALLOT_LIMIT_PER_DAY", DEFAULT_ANON_IP_BALLOT_LIMIT_PER_DAY
                )
                window_start = timezone.now() - timedelta(seconds=IP_HASH_WINDOW_SECONDS)
                recent = poll.ballots.filter(
                    client_ip_hash__in=anonymized_ip_candidates(client_ip),
                    created_at__gte=window_start,
                ).count()
                if recent >= limit:
                    raise RateLimited(
                        "Too many votes from this network on this poll. "
                        "Please try again later."
                    )

            # The has_voted() check above and this insert are both inside the
            # poll-locked transaction, so the normal flow is race-free on every
            # backend. On PostgreSQL/SQLite the unique_ballot_per_user /
            # unique_ballot_per_token constraints are additionally the hard
            # database-level guard; on MySQL/MariaDB they are skipped (partial
            # constraints are unsupported), and the poll lock + has_voted()
            # re-check are the only guard — which holds as long as all writes
            # go through cast_vote(). If two first-votes ever both reach the
            # insert, the second trips the constraint and we translate
            # IntegrityError into AlreadyVoted rather than surfacing a 500.
            try:
                with transaction.atomic():
                    ballot = Ballot.objects.create(
                        poll=poll,
                        # Anonymity guarantee: on anonymous polls the signed
                        # voter token is the only identity — a logged-in
                        # account is never written onto the ballot, so an
                        # "anonymous" vote can never be linked back to a
                        # user (not in queries, not in the admin).
                        user=user
                        if (
                            poll.requires_auth
                            and user is not None
                            and user.is_authenticated
                        )
                        else None,
                        # CharField is NOT NULL — use "" not None for authenticated polls.
                        voter_token=voter_token if (voter_token and not poll.requires_auth) else "",
                        # Privacy: store only the keyed, window-rotated digest
                        # of the address (never the address itself) — and only
                        # on anonymous polls, mirroring the cap condition above
                        # (authenticated ballots carry no IP data at all).
                        client_ip_hash=(
                            anonymized_ip(client_ip)
                            if (client_ip and not poll.requires_auth)
                            else None
                        ),
                    )
            except IntegrityError as exc:
                raise AlreadyVoted("You have already voted on this poll.") from exc

            n = len(choices_by_id)
            for choice_pk, rank in rankings.items():
                choice = choices_by_id[choice_pk]
                if poll.is_ranked:
                    # Borda: rank 1 -> N points, rank N -> 1 point.
                    points = max(1, n - rank + 1)
                    choice.borda_score += points
                    if rank == 1:
                        choice.vote_count += 1
                else:
                    choice.vote_count += 1
                choice.save(update_fields=["vote_count", "borda_score"])

            vote_rows = [
                Vote(
                    ballot=ballot,
                    choice=choices_by_id[choice_pk],
                    rank=rank if poll.is_ranked else None,
                )
                for choice_pk, rank in rankings.items()
            ]
            Vote.objects.bulk_create(vote_rows)

        return ballot


class Choice(models.Model):
    """One option on a poll."""

    poll = models.ForeignKey(Poll, on_delete=models.CASCADE, related_name="choices")
    text = models.CharField(max_length=200)
    order = models.PositiveIntegerField(default=0)
    vote_count = models.PositiveIntegerField(
        default=0, help_text="Direct votes (single) or first-place votes (ranked)."
    )
    borda_score = models.PositiveIntegerField(
        default=0, help_text="Borda points for ranked polls."
    )

    class Meta:
        ordering = ("order", "id")
        constraints = [
            # Case-insensitive uniqueness of choice text within a poll, so
            # "Yes" and "yes" cannot both be created (an exact-case constraint
            # would treat them as distinct options). Enforced on PostgreSQL,
            # SQLite and MySQL 8.0.13+; ignored on MariaDB — Choice.clean()
            # below is the portable backstop.
            UniqueConstraint(Lower("text"), "poll", name="unique_choice_text_per_poll_ci"),
        ]

    def __str__(self) -> str:
        return self.text

    def clean(self):
        """
        Portable backstop for ``unique_choice_text_per_poll_ci``: that
        functional constraint is ignored on MariaDB, and SQLite's LOWER()
        only folds ASCII, so also reject case-variant duplicates at the
        application layer. Runs for ModelForm / admin validation (anything
        that calls ``full_clean()``).
        """
        super().clean()
        if self.poll_id and self.text:
            duplicate = Choice.objects.filter(
                poll_id=self.poll_id, text__iexact=self.text
            ).exclude(pk=self.pk)
            if duplicate.exists():
                raise ValidationError(
                    {"text": "A choice with this text already exists on this poll."},
                    code="duplicate_choice",
                )

    @property
    def effective_score(self) -> int:
        """The number the percentage bar is built from."""
        return self.borda_score if self.poll.is_ranked else self.vote_count


class Ballot(models.Model):
    """One voter's submission on a poll."""

    poll = models.ForeignKey(Poll, on_delete=models.CASCADE, related_name="ballots")
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        # SET_NULL (not CASCADE): deleting a user must not cascade their
        # ballots away — the stored counters count those ballots' votes, so a
        # cascade would leave vote_count/borda_score counting nothing.
        on_delete=models.SET_NULL,
        related_name="ballots",
        # Populated only on authenticated polls. On anonymous polls the
        # signed voter token is the sole identity — see cast_vote().
        help_text="Voter account (authenticated polls only; anonymous ballots store no account).",
    )
    voter_token = models.CharField(
        max_length=255,
        blank=True,
        default="",
        db_index=True,
        # Widened from 64: a *signed* token (payload + signature) does not
        # fit in 64 chars and would DataError on the first anonymous vote.
        # Both a fixed 64-char hex digest and a signed string now fit.
        help_text="Signed anonymous voter identifier (see polls.signing).",
    )
    client_ip_hash = models.CharField(
        max_length=64,
        null=True,
        blank=True,
        help_text=(
            "Keyed, window-rotated digest of the client address on anonymous "
            "ballots, collected solely for the per-IP ballot cap "
            "(ANON_IP_BALLOT_LIMIT_PER_DAY). The raw address is never stored: "
            "this is a 128-bit truncated HMAC-SHA256 whose subkey is derived "
            "from SECRET_KEY and rotated every 24h (the cap's rolling window, "
            "see polls.throttling), so the value cannot be reversed without "
            "the secret key and expires with its window (see README: "
            "Anonymous ballot privacy)."
        ),
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-created_at",)
        indexes = [
            # Serves the per-IP ballot cap in cast_vote() (poll + IP digest +
            # rolling 24h window) as a single index scan instead of filtering
            # the whole table by client_ip_hash.
            models.Index(
                fields=["poll", "client_ip_hash", "created_at"],
                name="polls_ballot_iphash_cap_idx",
            ),
        ]
        constraints = [
            # One ballot per authenticated user per poll. On MySQL/MariaDB the
            # condition is ignored (constraint not created — see module notes);
            # cast_vote()'s poll-row lock + has_voted() re-check covers those.
            UniqueConstraint(
                fields=["poll", "user"],
                condition=Q(user__isnull=False),
                name="unique_ballot_per_user",
            ),
            # One ballot per anonymous token per poll.
            UniqueConstraint(
                fields=["poll", "voter_token"],
                condition=~Q(voter_token=""),
                name="unique_ballot_per_token",
            ),
        ]

    def __str__(self) -> str:
        who = self.user.get_username() if self.user else f"anon:{self.voter_token[:8]}"
        return f"Ballot by {who} on {self.poll.title}"


class Vote(models.Model):
    """A single ranked row inside a ballot (one per choice)."""

    ballot = models.ForeignKey(Ballot, on_delete=models.CASCADE, related_name="votes")
    choice = models.ForeignKey(Choice, on_delete=models.CASCADE, related_name="votes")
    rank = models.PositiveIntegerField(
        null=True, blank=True, help_text="1-based rank for ranked polls; NULL for single."
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("rank",)
        constraints = [
            UniqueConstraint(fields=["ballot", "choice"], name="unique_vote_per_ballot_choice"),
            # Rank is NULL for single-choice ballots, otherwise a 1-based
            # positive integer. Enforced at the database level as well as in
            # cast_vote() / RankedVoteForm, so a buggy write path can never
            # store a zero or negative rank. The ``condition`` kwarg requires
            # Django >= 5.1 (see module docstring).
            CheckConstraint(
                condition=Q(rank__isnull=True) | Q(rank__gte=1),
                name="vote_rank_null_or_positive",
            ),
        ]

    def __str__(self) -> str:
        suffix = f" #{self.rank}" if self.rank else ""
        return f"Vote{suffix} for {self.choice.text}"
