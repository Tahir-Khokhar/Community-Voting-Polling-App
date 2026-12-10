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
"""

from __future__ import annotations

import ipaddress

from django.conf import settings
from django.core.cache import cache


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
