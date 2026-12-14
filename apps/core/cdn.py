"""Purge files from the Cloudflare edge cache (B40).

The storage domain caches GETs (4 hours on staging). A served file rewritten under the same
URL, such as a recitation quality's JSON export, would keep serving its old content until the
cache expires, so the writer purges its URL after the commit.

The purge is optional: without a token it is skipped (logged at info) and such a file can
stay stale for up to the cache's 4 hours, unless someone purges it by hand in Cloudflare.
"""

from __future__ import annotations

import logging

from django.conf import settings
import httpx

logger = logging.getLogger(__name__)

PURGE_URL = "https://api.cloudflare.com/client/v4/zones/{zone}/purge_cache"
# Cloudflare accepts up to 30 files per purge request on every plan.
PURGE_BATCH_SIZE = 30
PURGE_TIMEOUT_SECONDS = 10


def purge_cdn_urls(urls: list[str]) -> None:
    """Purge ``urls`` from the edge cache. Best effort: failures are logged, never raised.

    Skipped, with an info log, when ``CLOUDFLARE_ZONE_ID`` / ``CLOUDFLARE_CACHE_PURGE_TOKEN``
    are not set.
    """
    urls = [url for url in dict.fromkeys(urls) if url]
    if not urls:
        return
    zone = getattr(settings, "CLOUDFLARE_ZONE_ID", "")
    token = getattr(settings, "CLOUDFLARE_CACHE_PURGE_TOKEN", "")
    if not zone or not token:
        logger.info(f"CDN purge skipped: not configured [urls={len(urls)}]")
        return
    for start in range(0, len(urls), PURGE_BATCH_SIZE):
        batch = urls[start : start + PURGE_BATCH_SIZE]
        try:
            response = httpx.post(
                PURGE_URL.format(zone=zone),
                headers={"Authorization": f"Bearer {token}"},
                json={"files": batch},
                timeout=PURGE_TIMEOUT_SECONDS,
            )
        except httpx.HTTPError as exc:
            logger.warning(f"CDN purge failed [urls={len(batch)}]: {exc}")
            continue
        try:
            body = response.json()
        except ValueError:
            body = {}
        if response.status_code != 200 or not body.get("success"):
            logger.warning(
                f"CDN purge refused [status={response.status_code}, errors={body.get('errors')}, urls={len(batch)}]"
            )
            continue
        logger.info(f"CDN purge done [urls={len(batch)}]")
