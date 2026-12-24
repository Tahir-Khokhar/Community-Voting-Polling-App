"""Admin registration for the polls app."""

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.db.models import Count

from .models import Ballot, Choice, Poll, Vote


def poll_has_ballots(poll) -> bool:
    """
    THE shared post-vote lock rule.

    A poll that already has ballots must not gain, lose, or re-label choices —
    recorded ballots (and their Borda scores) refer to the choice set that
    existed when the votes were cast. Both admin surfaces that edit choices
    (the ChoiceInline on the Poll page and the standalone ChoiceAdmin page)
    go through this one helper so they can never drift apart again.
    """
    return poll is not None and poll.total_ballots() > 0


class ChoiceEditGuardMixin:
    """
    Guard rules shared by every admin surface that edits Choice rows.

    Two protections, applied identically to the inline (on the Poll page) and
    the standalone Choice page:

    1. The denormalised counters (``vote_count`` / ``borda_score``) are
       maintained exclusively by ``Poll.cast_vote()`` / ``Poll.recount()``.
       Hand-editing them desyncs the displayed results from the Ballot/Vote
       rows, so they are read-only on EVERY form — locked or not, add page or
       change page, inline or standalone.
    2. Once the parent poll has ballots, the fields in ``LOCKED_FIELDS``
       become read-only too. The standalone admin additionally locks the
       ``poll`` FK (re-pointing a recorded vote's choice onto another poll
       corrupts that poll's results); the inline cannot change the parent
       anyway, so it only locks the label text.
    """

    COUNTER_FIELDS = ("vote_count", "borda_score")
    LOCKED_FIELDS = ("text", "poll")

    def _is_locked(self, obj) -> bool:
        """True when ``obj`` (a Poll or a Choice) belongs to a voted poll."""
        poll = obj if isinstance(obj, Poll) else getattr(obj, "poll", None)
        return poll_has_ballots(poll)

    def get_readonly_fields(self, request, obj=None):
        readonly = list(super().get_readonly_fields(request, obj))
        for field in self.COUNTER_FIELDS:
            if field not in readonly:
                readonly.append(field)
        if self._is_locked(obj):
            for field in self.LOCKED_FIELDS:
                if field not in readonly:
                    readonly.append(field)
        return tuple(readonly)


class ChoiceInline(ChoiceEditGuardMixin, admin.TabularInline):
    model = Choice
    extra = 2
    ordering = ("order",)
    # Each inline row is fixed to its parent poll, so only the label text
    # freezes once voting begins (the poll FK is handled by the parent page).
    LOCKED_FIELDS = ("text",)

    def has_add_permission(self, request, obj):
        return not self._is_locked(obj)

    def has_delete_permission(self, request, obj):
        return not self._is_locked(obj)

    def get_extra(self, request, obj=None, **kwargs):
        # No blank "add another choice" rows once the poll has ballots.
        return 0 if self._is_locked(obj) else self.extra


class PollAdminForm(forms.ModelForm):
    """
    Second line of defence for the Poll admin's post-vote locks.

    ``PollAdmin.get_readonly_fields`` makes ``poll_type`` / ``voting_mode``
    read-only once a poll has ballots, and Django then excludes those fields
    from the submitted form entirely — a browser cannot change them. This
    form-level guard covers the day a refactor re-exposes the fields (or a
    script writes through a bare ``PollAdminForm``): an explicit flip of
    either rule-defining field on a poll that already has ballots fails
    validation with a clear message instead of silently rewriting the rules
    the recorded ballots were cast under.
    """

    class Meta:
        model = Poll
        fields = "__all__"

    def clean(self):
        cleaned = super().clean()
        if self.instance.pk is None:
            return cleaned  # add page — no ballots can exist yet
        # Fetch the persisted values: ``self.instance`` already carries the
        # form's submitted data, so it is not a trustworthy "old" copy.
        stored = Poll.objects.get(pk=self.instance.pk)
        if stored.total_ballots() == 0:
            return cleaned  # not locked yet — both fields stay editable
        if cleaned.get("poll_type") and cleaned["poll_type"] != stored.poll_type:
            self.add_error(
                "poll_type",
                forms.ValidationError(
                    "This poll already has ballots — the scoring model "
                    "(poll_type) is baked into them and can no longer change."
                ),
            )
        if cleaned.get("voting_mode") and cleaned["voting_mode"] != stored.voting_mode:
            self.add_error(
                "voting_mode",
                forms.ValidationError(
                    "This poll already has ballots — the voter identity rule "
                    "(voting_mode) can no longer change. Switching between "
                    "anonymous and authenticated changes how repeat voters "
                    "are identified and could hand someone a second ballot."
                ),
            )
        return cleaned


@admin.register(Poll)
class PollAdmin(admin.ModelAdmin):
    list_display = ("title", "slug", "poll_type", "voting_mode", "total_ballots", "is_expired", "results_frozen")
    list_filter = ("poll_type", "voting_mode", "results_frozen")
    search_fields = ("title", "slug", "description")
    readonly_fields = ("slug", "created_at")
    inlines = [ChoiceInline]
    form = PollAdminForm

    def get_queryset(self, request):
        # Annotate the ballot count once for the whole change-list so the
        # ``total_ballots`` column below does not fire a COUNT query per row
        # (an N+1 across the admin's poll listing — the same fix the home
        # page listing already applies). The display method prefers the
        # annotation and falls back to the model method for bare instances.
        return super().get_queryset(request).annotate(_ballot_total=Count("ballots"))

    @admin.display(description="Total ballots", ordering="_ballot_total")
    def total_ballots(self, obj):
        # This admin method shadows the Poll model method of the same name in
        # list_display only; every other caller (guards, forms) keeps using
        # the model method unchanged.
        annotated = getattr(obj, "_ballot_total", None)
        return obj.total_ballots() if annotated is None else annotated

    def get_readonly_fields(self, request, obj=None):
        readonly = super().get_readonly_fields(request, obj)
        if obj is not None and obj.total_ballots() > 0:
            # Both rule-defining fields freeze with the first ballot:
            #   * poll_type — the scoring model (single vs. Borda) is baked
            #     into recorded ballots; flipping it corrupts the results.
            #   * voting_mode — the repeat-voter identity rule; flipping a
            #     voted poll between anonymous and authenticated changes how
            #     "already voted" is resolved and can hand the same person
            #     a second ballot under the new mode.
            return readonly + ("poll_type", "voting_mode")
        return readonly


class ChoiceAdminForm(forms.ModelForm):
    """
    Guard the standalone Choice admin against the one thing its permissions
    cannot see: which poll a choice lands on.

    ``has_add_permission()`` runs before a poll is selected, so the "no new
    choices once voting has begun" rule is enforced here at form-cleaning
    time. The same check blocks re-pointing an existing choice onto a poll
    that already has ballots. (Moving a choice between polls without ballots
    stays allowed — no recorded ballot refers to it.)
    """

    class Meta:
        model = Choice
        fields = "__all__"

    def clean(self):
        cleaned = super().clean()
        poll = cleaned.get("poll")
        if poll is None:
            return cleaned
        # self.instance.poll_id is the poll the choice currently belongs to
        # (None while adding); cleaned_data["poll"] is the *submitted* one.
        if poll_has_ballots(poll) and poll.pk != self.instance.poll_id:
            self.add_error(
                "poll",
                forms.ValidationError(
                    "Choices cannot be added to or moved onto a poll that "
                    "already has ballots."
                ),
            )
        return cleaned


@admin.register(Choice)
class ChoiceAdmin(ChoiceEditGuardMixin, admin.ModelAdmin):
    list_display = ("text", "poll", "order", "vote_count", "borda_score")
    list_filter = ("poll__poll_type",)
    search_fields = ("text",)
    autocomplete_fields = ("poll",)
    form = ChoiceAdminForm

    def has_delete_permission(self, request, obj=None):
        # A single-choice delete is per-object, so the lock is visible here.
        if obj is not None and self._is_locked(obj):
            return False
        return super().has_delete_permission(request, obj)

    def delete_queryset(self, request, queryset):
        # The delete_selected action only checks has_delete_permission(request)
        # with no object, so per-object lock enforcement happens here: refuse
        # the whole batch if ANY selected choice belongs to a poll with
        # ballots (partial deletion would corrupt that poll's Borda maths).
        if any(self._is_locked(choice) for choice in queryset):
            self.message_user(
                request,
                "Choices on polls that already have ballots cannot be deleted "
                "(recorded ballots refer to the choice set that existed when "
                "the votes were cast).",
                level=messages.ERROR,
            )
            raise PermissionDenied()
        super().delete_queryset(request, queryset)


@admin.register(Ballot)
class BallotAdmin(admin.ModelAdmin):
    list_display = ("poll", "voter", "voter_token", "client_ip_hash", "created_at")
    list_filter = ("poll",)
    search_fields = ("voter_token", "user__username")
    # Ballots are immutable operational records: editing one by hand (its poll,
    # user, or token) would desync the denormalised counters from the rows.
    readonly_fields = ("poll", "voter", "voter_token", "client_ip_hash", "created_at")

    def has_add_permission(self, request):
        # Ballots are written only by Poll.cast_vote(). With every field
        # read-only, the admin's "Add ballot" form rendered empty, and saving
        # it crashed with a raw 500 (NOT NULL constraint failed:
        # polls_ballot.poll_id) — the moment anyone clicked the button.
        # Block adds outright: the vote path is the only writer.
        return False

    @admin.display(
        description="Voter (account shown on authenticated polls only)",
        ordering="user",
    )
    def voter(self, obj):
        """
        The ballot's identity, respecting the poll's voting mode.

        Anonymous ballots NEVER carry an account — cast_vote() stores
        user=None on anonymous polls (guarded by a regression test, with
        migration 0005 scrubbing legacy rows) — so those ballots display
        only the token-prefixed anonymous identity. Only authenticated
        polls, where the account is the deliberate voting identity, name
        a user.
        """
        if obj.user_id:
            return obj.user
        if obj.voter_token:
            return f"anon:{obj.voter_token[:8]}"
        return "anonymous"

    def delete_model(self, request, obj):
        poll = obj.poll
        super().delete_model(request, obj)
        poll.recount()  # deleting a ballot removes its votes — recompute counters

    def delete_queryset(self, request, queryset):
        poll_ids = set(queryset.values_list("poll_id", flat=True))
        super().delete_queryset(request, queryset)
        for poll in Poll.objects.filter(id__in=poll_ids):
            poll.recount()


@admin.register(Vote)
class VoteAdmin(admin.ModelAdmin):
    list_display = ("ballot", "choice", "rank")
    list_filter = ("choice__poll",)
    # Same immutability rule as Ballot: hand-editing vote rows (or deleting
    # them) would leave the stored counters counting votes that no longer exist.
    readonly_fields = ("ballot", "choice", "rank")

    def has_add_permission(self, request):
        # Same footgun as BallotAdmin: an all-readonly add form whose submit
        # crashed with a 500 (NOT NULL constraint failed: polls_vote.choice_id).
        # Vote rows are written only by Poll.cast_vote() / bulk_create.
        return False

    def delete_model(self, request, obj):
        poll = obj.choice.poll
        super().delete_model(request, obj)
        poll.recount()

    def delete_queryset(self, request, queryset):
        poll_ids = set(queryset.values_list("choice__poll_id", flat=True))
        super().delete_queryset(request, queryset)
        for poll in Poll.objects.filter(id__in=poll_ids):
            poll.recount()
