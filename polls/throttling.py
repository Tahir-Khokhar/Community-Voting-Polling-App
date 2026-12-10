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
client's — every visitor would then share one throttle bucket and one
per-IP ballot cap. Deployments behind a trusted proxy set
``POLL_SETTINGS["TRUSTED_PROXY_COUNT"]`` (see ``client_ip``); for the dev
server ``REMOTE_ADDR`` is the real client and nothing needs configuring.
"""

from __future__ import annotations

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.validators import validate_ipv46_address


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
    Best-effort client IP, used by the vote-attempt throttle and the per-IP
    successful-ballot cap.

    Default (``POLL_SETTINGS["TRUSTED_PROXY_COUNT"] = 0``): return
    ``REMOTE_ADDR`` — the transport-level peer. This is the real client for
    direct deployments and the dev server, and it means a client-supplied
    ``X-Forwarded-For`` header can never influence the result.

    Behind a reverse proxy ``REMOTE_ADDR`` is the *proxy's* address, so every
    visitor would share one throttle bucket and one ballot cap. Set
    ``TRUSTED_PROXY_COUNT`` to the number of proxies between the browser and
    Django; the client address is then read from ``TRUSTED_PROXY_HEADER``
    (default ``HTTP_X_FORWARDED_FOR``) as the entry *count* places from the
    RIGHT — the value appended by the outermost proxy you control. Entries
    further left were supplied before the request reached your infrastructure
    and can be spoofed by the client, so the count must match the real proxy
    chain (e.g. a browser -> Cloudflare -> nginx -> Django path sets 2).

    Safety rails:

      * a header shorter than the configured count (the request did not come
        through the proxies we were told to trust) falls back to REMOTE_ADDR;
      * the extracted entry is validated as an IPv4/IPv6 address — a
        misconfigured proxy must not put garbage into ``Ballot.client_ip``
        (a GenericIPAddressField, i.e. ``inet`` on PostgreSQL, where a bad
        value would 500 the vote instead of just miscategorising it).
    """
    remote = request.META.get("REMOTE_ADDR", "") or "unknown"
    poll_settings = getattr(settings, "POLL_SETTINGS", {})
    count = poll_settings.get("TRUSTED_PROXY_COUNT", 0)
    if count <= 0:
        return remote
    header = poll_settings.get("TRUSTED_PROXY_HEADER", "HTTP_X_FORWARDED_FOR")
    forwarded = request.META.get(header, "")
    entries = [entry.strip() for entry in forwarded.split(",") if entry.strip()]
    if len(entries) < count:
        # Fewer entries than trusted proxies: the header was not supplied by
        # the proxy chain we trust — fall back to the transport peer.
        return remote
    candidate = entries[-count]
    try:
        validate_ipv46_address(candidate)
    except ValidationError:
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
