"""
Privacy fix: anonymous ballots must never carry a voter account.

``cast_vote()`` used to store the authenticated account on anonymous-poll
ballots too whenever the voter happened to be logged in, so a vote meant to
be unattributable could be linked back to a user in the database (and via
the Django admin's Ballot page). From now on the signed voter token is the
*only* identity on anonymous polls:

* ``AlterField`` operations document the privacy rules on ``Ballot.user``
  (authenticated polls only) and ``Ballot.client_ip`` (per-IP cap, staff-only
  visibility), and capture model drift left behind by the recent Poll/Choice
  refactor (``voter_token``, ``Poll.slug``, ``Poll.voting_mode`` and the
  ``(poll, client_ip, created_at)`` index serving the per-IP cap query).
* ``RunPython`` scrubs any account recorded on anonymous-poll ballots under
  the old behaviour, so existing rows honour the same promise. The removal
  is irreversible by design: keeping a copy would defeat the point.
"""

from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


def scrub_users_from_anonymous_ballots(apps, schema_editor):
    """
    Null out ``user`` on every ballot that belongs to a non-authenticated
    poll. Ballots on authenticated polls keep their account: there the
    account *is* the voting identity (one ballot per user per poll).
    """
    Ballot = apps.get_model("polls", "Ballot")
    # Compare against the literal value rather than the historical enum so
    # the scrub cannot break if the choices are ever relabelled.
    Ballot.objects.filter(user__isnull=False).exclude(
        poll__voting_mode="authenticated"
    ).update(user=None)


class Migration(migrations.Migration):

    dependencies = [
        ('polls', '0004_integrity_guards'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AlterField(
            model_name='ballot',
            name='client_ip',
            field=models.GenericIPAddressField(blank=True, db_index=True, help_text='Client IP on anonymous ballots, collected solely for the per-IP ballot cap (ANON_IP_BALLOT_LIMIT_PER_DAY). Visible only to staff via the Django admin; kept as long as the ballot row exists (see README: Anonymous ballot privacy).', null=True),
        ),
        migrations.AlterField(
            model_name='ballot',
            name='user',
            field=models.ForeignKey(blank=True, help_text='Voter account (authenticated polls only; anonymous ballots store no account).', null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='ballots', to=settings.AUTH_USER_MODEL),
        ),
        migrations.AlterField(
            model_name='ballot',
            name='voter_token',
            field=models.CharField(blank=True, db_index=True, default='', help_text='Signed anonymous voter identifier (see polls.signing).', max_length=255),
        ),
        migrations.AlterField(
            model_name='poll',
            name='slug',
            field=models.SlugField(blank=True, editable=False, help_text='Auto-generated unique URL slug (see Poll.save).', max_length=220, unique=True),
        ),
        migrations.AlterField(
            model_name='poll',
            name='voting_mode',
            field=models.CharField(choices=[('anonymous', 'Anonymous'), ('authenticated', 'Authenticated')], default='anonymous', max_length=20),
        ),
        migrations.AddIndex(
            model_name='ballot',
            index=models.Index(fields=['poll', 'client_ip', 'created_at'], name='polls_ballo_poll_id_2e5872_idx'),
        ),
        migrations.RunPython(
            scrub_users_from_anonymous_ballots,
            # Reverse migration keeps the rows but cannot restore the scrubbed
            # accounts — that data was removed on purpose.
            reverse_code=migrations.RunPython.noop,
        ),
    ]
