import hashlib
import re
import time

from django.core.cache import cache

from apps.core.ninja_utils.paginations import DEFAULT_PAGE_SIZE, PUBLIC_RECITATION_MAX_PAGE_SIZE

# Stands in for "caller did not name a quality" in cache keys, so the default-quality
# response gets its own entry without a DB lookup to resolve the real slug. Every token
# starts with its kind ("@", "s~" or "h~"), so no ``?quality=`` value can produce this one.
DEFAULT_QUALITY_CACHE_TOKEN = "@default"

# Slug-shaped tokens are safe to embed in a cache key verbatim; see quality_cache_token.
_SAFE_CACHE_TOKEN_RE = re.compile(r"^[a-z0-9_.-]{1,64}$")

RECITATION_TRACKS_CACHE_TTL = 60 * 5  # 5 minutes
RECITATION_ASSET_META_CACHE_TTL = 60 * 60  # 1 hour - asset name/publisher rarely changes
RECITATION_RESPONSE_CACHE_TTL = 60 * 5  # 5 minutes
RECITATION_AYAH_RESPONSE_CACHE_TTL = 60 * 5  # 5 minutes
# Outlives every response it guards; when it expires, a new one is drawn and the older
# responses stop counting, which is safe.
RECITATION_GENERATION_CACHE_TTL = 60 * 60 * 24  # 1 day


def public_recitation_cache_control(is_open_access: bool) -> str:
    """``Cache-Control`` for a public recitation response.

    Never shared-cacheable: a CDN copy of an open response would outlive the asset
    being restricted, which only our own cache invalidation can retire. Warm hits are
    served from that cache without DB queries, so the CDN saves little.
    """
    return "private, max-age=300" if is_open_access else "private, no-cache"


def recitation_tracks_cache_key(asset_id: int) -> str:
    return f"public_recitation_tracks:{asset_id}"


def recitation_asset_meta_cache_key(asset_id: int) -> str:
    return f"public_recitation_asset_meta:{asset_id}"


def recitation_generation_cache_key(asset_id: int) -> str:
    return f"public_recitation_generation:{asset_id}"


def quality_cache_token(quality: str | None) -> str:
    """
    Turn a raw ``?quality=`` value into a safe, stable cache-key component.

    The value is user input and may be a quality *name*, so it can carry spaces,
    Arabic, or arbitrary length -- none of which belong in a cache key (memcached
    rejects such keys outright, and Django warns on every request under any backend).

    Slug-shaped values pass through (``s~with-echo``) so keys stay readable in Redis;
    anything else is hashed (``h~<hex>``). The kind prefix keeps the three namespaces
    apart: a slug can't equal a hash, and no value can equal the omitted-quality token.
    The token is lossless: case is *not* folded, because an exact slug wins over a
    case-insensitive name match, so ``with-echo`` (a slug) and ``With-Echo`` (another
    quality's name) can resolve to different qualities. Spellings of one name just get
    separate entries.
    """
    if quality is None:
        return DEFAULT_QUALITY_CACHE_TOKEN

    normalized = quality.strip()
    if _SAFE_CACHE_TOKEN_RE.match(normalized):
        return f"s~{normalized}"
    return "h~" + hashlib.blake2b(normalized.encode("utf-8"), digest_size=8).hexdigest()


def _legacy_quality_cache_token(quality: str) -> str:
    """The token workers before the v4 response format used: case-folded, unprefixed."""
    normalized = quality.strip().casefold()
    if _SAFE_CACHE_TOKEN_RE.match(normalized):
        return normalized
    return hashlib.blake2b(normalized.encode("utf-8"), digest_size=8).hexdigest()


def recitation_response_cache_key(
    asset_id: int,
    page: int,
    page_size: int,
    quality_slug: str,
    *,
    surahs: list[int] | None = None,
    words: bool = False,
    sentences: bool = False,
) -> str:
    # The quality is part of the key: two variants of the same recitation share an
    # asset_id, so omitting it would serve one variant's audio for the other. So are the
    # ``?surah=`` filter and the word/sentence includes, which change the payload.
    # v2: the payload gained the generated/audio fields; v3: `timing_levels` per track;
    # v4: the value is `(generation, body)`, see `recitation_response_generation`.
    # Old entries must not be served.
    surah_token = ",".join(map(str, surahs)) if surahs else "all"
    includes = f"{'w' if words else ''}{'s' if sentences else ''}" or "-"
    return f"public_recitation_resp:v4:{asset_id}:{quality_slug}:{page}:{page_size}:{surah_token}:{includes}"


def recitation_range_cache_key(
    asset_id: int, surah_number: int, from_ayah: int, to_ayah: int, quality_slug: str
) -> str:
    # Combined ayah-range clip for one surah/quality variant. Keyed on the full
    # range identity so repeat requests for the same passage hit Django cache
    # (and R2, see RecitationRangeService) instead of re-running ffmpeg.
    # Shares RECITATION_RESPONSE_CACHE_TTL with the track-list responses.
    # v2: the value is `(generation, body)`, see `read_recitation_cache`.
    return f"public_recitation_range:v2:{asset_id}:{surah_number}:{from_ayah}:{to_ayah}:{quality_slug}"


def recitation_ayah_response_cache_key(asset_id: int, quality_token: str, ayah_key: str) -> str:
    """Build the Redis cache key for a single ayah audio public response.

    v2: the value is ``(generation, body)``, see ``read_recitation_cache``."""
    return f"public_recitation_ayah_resp:v2:{asset_id}:{quality_token}:{ayah_key}"


AYAH_TEXT_RESPONSE_CACHE_TTL = 60 * 5  # 5 minutes, like the recitation responses


# Every text-asset save that may change who can read it (access policy, status, channels)
# bumps this generation. It is part of the response key, so a warm response never
# authorizes from a policy cached before the change.
_AYAH_TEXT_GENERATION_KEY = "public_ayah_text_resp:generation"


def ayah_text_response_cache_key(surah: int, from_ayah: int, to_ayah: int, slugs: list[str]) -> str:
    """Cache key of one ``GET /ayahs/{ayah_key}/`` response.

    Slugs are free text and their order is the response's order, so the ordered
    list is hashed rather than embedded. The key carries the current generation
    (see :func:`invalidate_ayah_text_responses`).
    """
    digest = hashlib.blake2b(",".join(slugs).encode("utf-8"), digest_size=12).hexdigest()
    generation = cache.get(_AYAH_TEXT_GENERATION_KEY, 0)
    return f"public_ayah_text_resp:{generation}:{surah}:{from_ayah}:{to_ayah}:{digest}"


def invalidate_ayah_text_responses() -> None:
    """Retire every cached ayah text response: the next request rebuilds under a new key.

    Responses are keyed by ayah range and slugs, not by asset, so one asset's entries
    can't be found; the old ones expire within AYAH_TEXT_RESPONSE_CACHE_TTL.
    """
    cache.set(_AYAH_TEXT_GENERATION_KEY, time.time_ns(), None)


def recitation_response_generation(cached_generation: int | None) -> tuple[int, bool]:
    """The generation a track-list response is built and served under.

    Responses vary by page, quality, surah filter and includes, so invalidation can't
    delete them all. Each cached response carries the generation it was built under and
    counts only while that is the asset's current one; invalidation *replaces* the
    generation (see ``invalidate_recitation_tracks_cache``). A request that read the old
    generation before an invalidation can still finish, but it can only store a response
    under that retired generation, so it never revives an older variant or one built
    from state read before the change. Only invalidation changes it, so other writers of
    the asset meta can't evict warm responses.

    ``cached_generation`` is the value read alongside the response. When there is none
    (first request, or it expired), a new one is drawn but not stored yet, and the second
    value says so: see ``claim_recitation_generation``.
    """
    if cached_generation is not None:
        return cached_generation, False
    return time.time_ns(), True


def claim_recitation_generation(asset_id: int, generation: int, drawn: bool) -> bool:
    """Whether a response built under ``generation`` may be stored.

    A drawn generation is stored only now, once the asset is known to exist, so requests
    for missing assets leave nothing behind. If another request or an invalidation stored
    one meanwhile, the response is not stored: it may predate that change.
    """
    if not drawn:
        return True
    key = recitation_generation_cache_key(asset_id)
    if cache.add(key, generation, RECITATION_GENERATION_CACHE_TTL):
        return True
    return cache.get(key) == generation


def read_recitation_cache(asset_id: int, resp_key: str) -> tuple[int, bool, bytes | None, bool | None]:
    """A public recitation response and its access decision from the cache, in one round trip.

    Returns ``(generation, drawn, body, is_open_access)``: the generation to build under (see
    ``recitation_response_generation``), and the cached body with the asset's open-access flag
    when both were stored under that generation, else ``(None, None)``. The response and the
    asset meta that authorizes it are checked against the same current generation, so a request
    that read the asset before an access change can store neither in a form that is served: not
    its own body, and not an old access decision beside a newer body.
    """
    meta_key = recitation_asset_meta_cache_key(asset_id)
    generation_key = recitation_generation_cache_key(asset_id)
    cached = cache.get_many([resp_key, meta_key, generation_key])
    generation, drawn = recitation_response_generation(cached.get(generation_key))
    entry = cached.get(resp_key)
    meta = cached.get(meta_key)
    if (
        not drawn
        and isinstance(entry, tuple)
        and entry[0] == generation
        and isinstance(meta, dict)
        and meta.get("generation") == generation
        and "is_open_access" in meta
    ):
        return generation, drawn, entry[1], meta["is_open_access"]
    return generation, drawn, None, None


def store_recitation_cache(
    asset_id: int,
    generation: int,
    drawn: bool,
    asset_meta: dict,
    resp_key: str | None = None,
    body: bytes | None = None,
    ttl: int = RECITATION_RESPONSE_CACHE_TTL,
) -> None:
    """Stores a response (when ``resp_key`` is given) and the asset meta that authorizes it,
    both under ``generation``; nothing if another generation was stored meanwhile (see
    ``claim_recitation_generation``)."""
    if not claim_recitation_generation(asset_id, generation, drawn):
        return
    if resp_key is not None:
        cache.set(resp_key, (generation, body), ttl)
    cache.set(
        recitation_asset_meta_cache_key(asset_id),
        {**asset_meta, "generation": generation},
        RECITATION_ASSET_META_CACHE_TTL,
    )


def invalidate_recitation_tracks_cache(asset_id: int) -> None:
    # A response (track list, single ayah or range) and the asset meta that authorizes it only
    # count under the asset's current generation, so replacing it retires every cached
    # variant and access decision at once, including ones an in-flight request stores later;
    # see read_recitation_cache. Untouched entries expire within RECITATION_RESPONSE_CACHE_TTL
    # (5 min). The persisted R2 range objects are
    # deterministic (asset/quality/surah/from/to) and safe to keep: rebuilt timings
    # produce the same key only when the underlying audio offsets are unchanged.
    cache.set(recitation_generation_cache_key(asset_id), time.time_ns(), RECITATION_GENERATION_CACHE_TTL)
    cache.delete_many(
        [
            recitation_tracks_cache_key(asset_id),
            recitation_asset_meta_cache_key(asset_id),
        ]
    )


def invalidate_recitation_quality_cache(asset_id: int, quality) -> None:
    """
    Bust public recitation caches after a quality's visibility or default status changes.

    The generation retires every current response. Workers still running the format
    before v4 (during a deploy, or after a rollback) don't check it, so their common
    first-page entries for this quality are deleted by key, as they were then.
    """
    invalidate_recitation_tracks_cache(asset_id)

    tokens = {quality.slug, _legacy_quality_cache_token(quality.slug)}
    for name in (quality.name, quality.name_ar, quality.name_en):
        if name:
            tokens.add(_legacy_quality_cache_token(name))

    cache.delete_many(
        [
            f"public_recitation_resp:v2:{asset_id}:{token}:1:{page_size}"
            for token in tokens
            for page_size in (DEFAULT_PAGE_SIZE, PUBLIC_RECITATION_MAX_PAGE_SIZE)
        ]
    )


# Portal home asset counts. Every asset write bumps the version, so a new or deleted asset
# shows on the next request; the short TTL covers writes that skip signals (`QuerySet.update`).
PORTAL_ASSET_COUNTS_CACHE_TTL = 60  # 1 minute
_PORTAL_ASSET_COUNTS_VERSION_KEY = "portal_asset_counts:version"


def portal_asset_counts_version() -> int:
    """The current generation of the cached portal asset counts (0 until the first write)."""
    return cache.get(_PORTAL_ASSET_COUNTS_VERSION_KEY, 0)


def invalidate_portal_asset_counts() -> None:
    """Retire every cached portal asset count: the next request recomputes under a new key."""
    cache.set(_PORTAL_ASSET_COUNTS_VERSION_KEY, time.time_ns(), None)
