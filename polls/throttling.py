"""Lightweight, dependency-free vote-attempt rate limiting.

Limits how often a single IP can *attempt* to vote on a given poll. This is an
abuse brake, not a security boundary: the real one-vote-per-token guarantee
comes from the signed anonymous token plus the ``unique_ballot_per_token``
database constraint. The throttle only slows scripted spam / scraping of the
vote endpoint.

The counter lives in Django's cache framework (see ``CACHES`` in settings). In
production a shared backend (memcached/Redis) must be configured so the counter
is consistent across workers; with ``LocMemCache`` (the dev default) the
counter is per-process, which is fine for a single dev server.

Behind a reverse proxy, ``REMOTE_ADDR`` is the proxy's address, not the
client's. Set ``TRUSTED_PROXY_DEPTH`` (env: ``DJANGO_TRUSTED_PROXY_DEPTH``)
to the number of trusted proxies in front of Django and ``client_ip()``
recovers the real client address from ``X-Forwarded-For`` (or
``DJANGO_TRUSTED_PROXY_HEADER``) — spoof-proof, because only the entries
*trusted proxies appended* are consulted, and anything missing or malformed
falls back to ``REMOTE_ADDR``. For the dev server ``REMOTE_ADDR`` is the real
client. (See ``SECURE_PROXY_SSL_HEADER`` for the analogous trust pattern.)

This module also owns the anonymization of the client address that the
per-IP *successful-ballot* cap stores on anonymous ballots (see
``Ballot.client_ip_hash``): the raw address is never written to the
database — ``anonymized_ip()`` replaces it with a keyed, window-rotated
digest that serves the cap and then expires (see README:
Anonymous ballot privacy).
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress

from django.conf import settings
from django.core.cache import cache
from django.utils import timezone


def _config():
    polls = settings.POLL_SETTINGS
    return (
        polls.get("VOTE_THROTTLE_WINDOW_SECONDS", 60),
        polls.get("VOTE_THROTTLE_MAX_ATTEMPTS", 10),
    )


def _key(ip: str, poll_id: int) -> str:
    return f"vote_throttle:{ip}:{poll_id}"


def client_ip(request) -> str:
    """
    Best-effort client address for the throttle and the per-IP ballot cap.

    Direct connections (``TRUSTED_PROXY_DEPTH`` = 0, the default):
    ``REMOTE_ADDR`` — the transport-level peer, which the client cannot
    spoof.

    Behind trusted reverse proxies (depth >= 1): each trusted proxy APPENDS
    the address it received the request from to the ``TRUSTED_PROXY_HEADER``
    chain (``HTTP_X_FORWARDED_FOR`` by default; a single-address header such
    as nginx's ``HTTP_X_REAL_IP`` works with depth=1). Client-supplied
    entries therefore always end up to the LEFT of everything the trusted
    proxies appended, so taking the entry ``depth`` places from the RIGHT
    cannot be spoofed by the client — with depth=1 that is simply the
    right-most entry. A missing, malformed or too-short header falls back to
    ``REMOTE_ADDR``: fail closed to the transport address rather than
    trusting an unverifiable value (the worst case behind a proxy is that
    visitors share the proxy's address, never that a forged header is
    believed).
    """
    remote = request.META.get("REMOTE_ADDR", "") or "unknown"
    depth = getattr(settings, "TRUSTED_PROXY_DEPTH", 0)
    if depth <= 0:
        return remote
    header = getattr(settings, "TRUSTED_PROXY_HEADER", "HTTP_X_FORWARDED_FOR")
    raw = request.META.get(header, "")
    if not raw:
        return remote
    parts = [part.strip() for part in raw.split(",") if part.strip()]
    if len(parts) < depth:
        # Fewer hops than configured — misconfiguration, or a request that
        # skipped part of the proxy chain. Do not trust the header.
        return remote
    candidate = parts[-depth]
    try:
        ipaddress.ip_address(candidate)
    except ValueError:
        # Garbage entry (e.g. "unknown", or RFC 7239 "for=..." syntax — the
        # proxy did not do what we configured it to). Do not trust the header.
        return remote
    return candidate


def vote_attempt_allowed(request, poll_id: int) -> bool:
    """Record a vote attempt and return True if still within the limit.

    Uses the cache's atomic add/incr so the counter is updated in one round
    trip. The check is deliberately approximate (a true lock-free throttle) —
    a tiny overrun under concurrency is acceptable for an abuse brake.
    """
    window, limit = _config()
    key = _key(client_ip(request), poll_id)
    # cache.add returns True only if the key was absent (sets value=1, ttl=window).
    if cache.add(key, 1, window):
        return True
    try:
        count = cache.incr(key)
    except ValueError:
        # Key evicted between add and incr — treat as first attempt.
        cache.add(key, 1, window)
        return True
    return count <= limit


# ---------------------------------------------------------------------------
# Client-IP anonymization for the per-IP successful-ballot cap
# ---------------------------------------------------------------------------

# Rotation period of the stored address digest, and the rolling window of
# the per-IP ballot cap in Poll.cast_vote() — they MUST stay equal: the cap
# lookup compares against the current and previous digest windows, which is
# exact for a rolling window of exactly one rotation period (a rolling 24h
# window spans at most two 24h buckets). Poll.cast_vote() derives its window
# from this constant for the same reason.
IP_HASH_WINDOW_SECONDS = 60 * 60 * 24

# Domain-separation label for the per-window subkey derivation, so the same
# SECRET_KEY can safely key other HMAC purposes without cross-protocol reuse.
_IP_HASH_CONTEXT = b"polls:anon-ip-cap:v1"


def ip_window_bucket_id(now=None) -> int:
    """The id of the digest window covering ``now`` (epoch seconds // window)."""
    moment = now or timezone.now()
    return int(moment.timestamp() // IP_HASH_WINDOW_SECONDS)


def _ip_hash_key(bucket_id: int) -> bytes:
    """Per-window HMAC subkey, derived from SECRET_KEY and never stored.

    Only the derived subkey for the *current* window is ever needed by a
    running process; earlier subkeys remain computable from SECRET_KEY until
    the key itself is rotated, after which old digests become permanently
    unverifiable — which is fine, they expired with their window anyway.
    """
    return hmac.new(
        settings.SECRET_KEY.encode("utf-8"),
        _IP_HASH_CONTEXT + str(bucket_id).encode("ascii"),
        hashlib.sha256,
    ).digest()


def anonymized_ip(ip: str, *, bucket_id: int | None = None) -> str:
    """A keyed, window-rotated digest of the client address (never the address).

    Returns the first 32 hex chars (128 bits) of
    ``HMAC-SHA256(subkey_for_bucket, ip)``. Properties that matter for the
    per-IP ballot cap:

    * **Keyed.** The digest cannot be reversed to the address without
      SECRET_KEY — a leaked database dump alone yields nothing. (An unsalted
      or unkeyed hash of an IPv4 address would be worthless: the whole
      address space fits in a lookup table.)
    * **Rotated.** The subkey changes every ``IP_HASH_WINDOW_SECONDS`` (24h,
      the cap's rolling window), so a digest stored on a ballot can only
      match cap lookups during the window it was minted in — the stored
      value is short-lived by construction, and digests cannot be linked
      across windows.
    * **Stable within a window.** Every ballot from the same address in the
      same window carries the same digest, so ``cast_vote()`` can count them
      with a plain indexed filter.

    Addresses are normalized via ``ipaddress`` first so equivalent spellings
    (e.g. IPv6 forms) always hash to the same digest; anything that is not a
    valid address (e.g. the ``"unknown"`` REMOTE_ADDR fallback) hashes as an
    opaque string.
    """
    try:
        value = ipaddress.ip_address(ip).compressed
    except ValueError:
        value = ip
    if bucket_id is None:
        bucket_id = ip_window_bucket_id()
    return hmac.new(
        _ip_hash_key(bucket_id), value.encode("utf-8"), hashlib.sha256
    ).hexdigest()[:32]


def anonymized_ip_candidates(ip: str, *, now=None) -> tuple[str, str]:
    """Digests a rolling-window cap lookup must consider for ``ip``.

    Returns the digests of ``ip`` under the current and the previous window.
    Because the rotation period equals the cap's rolling window, any ballot
    cast by ``ip`` inside the last window was hashed under one of exactly
    these two buckets; ``cast_vote()`` filters on ``created_at`` as well, so
    the pair is a superset of nothing — the count is exact.
    """
    bucket_id = ip_window_bucket_id(now)
    return (
        anonymized_ip(ip, bucket_id=bucket_id),
        anonymized_ip(ip, bucket_id=bucket_id - 1),
    )
