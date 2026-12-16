"""
Privacy fix: the client address on anonymous ballots is anonymized at rest.

``Ballot.client_ip`` used to store the voter's raw IP address for as long as
the ballot row existed. The per-IP abuse cap needs *some* per-address value,
but the raw address outlives the cap's 24h rolling window, is personally
identifiable, and was readable by staff in the Django admin (review finding:
"Anonymous ballots still retain the voter's client IP for as long as the
ballot exists — consider a retention period or storing a short-lived,
non-reversible value for the abuse cap").

This migration takes the second option (the stronger one, which also makes a
retention policy unnecessary):

* ``AddField`` introduces ``Ballot.client_ip_hash`` — a 128-bit truncated
  HMAC-SHA256 digest of the address whose subkey is derived from SECRET_KEY
  and the 24h window id (see ``polls.throttling.anonymized_ip``). The digest
  is stable within a window (so the cap can count ballots per address),
  cannot be reversed without the secret key, cannot be linked across
  windows, and is worthless once its window has passed — short-lived and
  non-reversible by construction.
* ``RunPython`` converts every legacy raw address to the digest of *its
  own* window, so ballots inside the current cap window keep counting and
  the upgrade does not reset the brake mid-flight.
* ``RemoveField`` then drops the raw ``client_ip`` column together with the
  ``(poll, client_ip, created_at)`` index; a new composite index over
  ``(poll, client_ip_hash, created_at)`` serves the cap query instead.

Irreversible by design: the reverse migration keeps the rows but cannot
reconstruct raw addresses from digests (``RunPython.noop``).
"""

from django.db import migrations, models


def _legacy_ballot_digest(client_ip, created_at):
    """
    The digest a legacy ballot converts to: the keyed digest of the window
    the ballot itself was cast in (its own ``created_at``), NOT the current
    window. Hashing against the ballot's own window keeps the conversion
    consistent with how new ballots are written, so a ballot recorded 23
    hours ago still counts toward the cap after the upgrade instead of
    silently re-arming the brake.
    """
    from ..throttling import IP_HASH_WINDOW_SECONDS, anonymized_ip

    bucket_id = int(created_at.timestamp() // IP_HASH_WINDOW_SECONDS)
    return anonymized_ip(client_ip, bucket_id=bucket_id)


def convert_legacy_client_ips(apps, schema_editor):
    """
    Replace every stored raw address with the digest of the ballot's own
    window (see ``_legacy_ballot_digest``), then let the plan drop the raw
    column. Runs against the *historical* model state, where ``client_ip``
    still exists (this step precedes ``RemoveField``). On a database that
    has no legacy column (created fresh at this migration or later) there
    is nothing to convert — the guard keeps the function safe to call at
    any migration state, which is what the unit test relies on.
    """
    Ballot = apps.get_model("polls", "Ballot")
    field_names = {field.name for field in Ballot._meta.get_fields()}
    if "client_ip" not in field_names:
        return

    # NOTE: do NOT exclude empty strings through the ORM here. On Django 6.1
    # GenericIPAddressField.get_prep_value() maps "" to NULL, so an
    # ``exclude(client_ip="")`` compiles to ``NOT (client_ip = NULL AND ...)
    # `` and silently drops the NULL rows too — the conversion would find
    # nothing. Only the NULL filter is safe in SQL; empty values are skipped
    # in Python below (they cannot occur through cast_vote(), but raw data
    # may still contain them).
    legacy = (
        Ballot.objects.exclude(client_ip__isnull=True)
        .only("id", "client_ip", "created_at")
    )
    batch = []
    for ballot in legacy.iterator(chunk_size=500):
        if not ballot.client_ip:
            continue
        ballot.client_ip_hash = _legacy_ballot_digest(ballot.client_ip, ballot.created_at)
        batch.append(ballot)
        if len(batch) >= 500:
            Ballot.objects.bulk_update(batch, ["client_ip_hash"])
            batch = []
    if batch:
        Ballot.objects.bulk_update(batch, ["client_ip_hash"])


class Migration(migrations.Migration):

    dependencies = [
        ("polls", "0005_anonymous_ballot_privacy"),
    ]

    operations = [
        migrations.AddField(
            model_name="ballot",
            name="client_ip_hash",
            field=models.CharField(
                blank=True,
                help_text=(
                    "Keyed, window-rotated digest of the client address on "
                    "anonymous ballots, collected solely for the per-IP "
                    "ballot cap (ANON_IP_BALLOT_LIMIT_PER_DAY). The raw "
                    "address is never stored: this is a 128-bit truncated "
                    "HMAC-SHA256 whose subkey is derived from SECRET_KEY and "
                    "rotated every 24h (the cap's rolling window, see "
                    "polls.throttling), so the value cannot be reversed "
                    "without the secret key and expires with its window "
                    "(see README: Anonymous ballot privacy)."
                ),
                max_length=64,
                null=True,
            ),
        ),
        # The composite index over the raw address must be dropped before the
        # column itself (SQLite's DROP COLUMN refuses while any index still
        # references the column).
        migrations.RemoveIndex(
            model_name="ballot",
            name="polls_ballo_poll_id_2e5872_idx",
        ),
        migrations.RunPython(convert_legacy_client_ips, migrations.RunPython.noop),
        migrations.RemoveField(
            model_name="ballot",
            name="client_ip",
        ),
        migrations.AddIndex(
            model_name="ballot",
            index=models.Index(
                fields=["poll", "client_ip_hash", "created_at"],
                name="polls_ballot_iphash_cap_idx",
            ),
        ),
    ]
