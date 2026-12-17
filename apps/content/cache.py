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
    return f"public_recitation_range:{asset_id}:{surah_number}:{from_ayah}:{to_ayah}:{quality_slug}"


def recitation_ayah_response_cache_key(asset_id: int, quality_token: str, ayah_key: str) -> str:
    """Build the Redis cache key for a single ayah audio public response."""
    return f"public_recitation_ayah_resp:{asset_id}:{quality_token}:{ayah_key}"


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


def recitation_response_generation(cached_meta: dict | None) -> int:
    """The generation a track-list response is built under.

    Responses vary by page, quality, surah filter and includes, so invalidation can't
    delete them all; it deletes the asset meta instead. The meta carries a generation and
    each cached response the generation it was built under: a response counts only while
    they match. Rebuilding one variant after an invalidation writes a new meta with a new
    generation, so it can't make the other, older variants valid again. A rebuild while
    the meta is still current keeps its generation, so variants don't evict each other.
    """
    if cached_meta and "generation" in cached_meta:
        return cached_meta["generation"]
    return time.time_ns()


def invalidate_recitation_tracks_cache(asset_id: int) -> None:
    # Deleting meta is sufficient: the view requires both resp AND meta for a cache hit,
    # and a track-list resp only counts under the meta's generation, so clearing meta
    # retires every (page, quality, surah, includes) variant at once; see
    # recitation_response_generation. Untouched variants expire within
    # RECITATION_RESPONSE_CACHE_TTL (5 min).
    # The same holds for ayah-range clips: the range view also requires its range
    # resp key AND this meta key, so clearing meta busts range responses too while
    # per-range bytes expire naturally. The persisted R2 range objects are
    # deterministic (asset/quality/surah/from/to) and safe to keep: rebuilt timings
    # produce the same key only when the underlying audio offsets are unchanged.
    cache.delete_many(
        [
            recitation_tracks_cache_key(asset_id),
            recitation_asset_meta_cache_key(asset_id),
        ]
    )


def invalidate_recitation_quality_cache(asset_id: int, quality) -> None:
    """
    Bust public recitation caches after a quality's visibility or default status changes.

    Per-quality response keys for every page size cannot be enumerated cheaply, so the
    asset meta key is cleared to force rebuilds; known quality tokens are deleted when
    present so the common first-page case is immediate.
    """
    invalidate_recitation_tracks_cache(asset_id)

    tokens = {quality.slug, quality_cache_token(quality.slug)}
    for name in (quality.name, quality.name_ar, quality.name_en):
        if name:
            tokens.add(quality_cache_token(name))

    for token in tokens:
        for page in (1,):
            for page_size in (DEFAULT_PAGE_SIZE, PUBLIC_RECITATION_MAX_PAGE_SIZE):
                cache.delete(recitation_response_cache_key(asset_id, page, page_size, token))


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
