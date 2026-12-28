"""Maps Cloudflare request paths for asset files to (asset, file kind, surah/version).

Path shapes come from `apps/core/uploads.py` and `RecitationRangeService.build_range_key`,
served under `/media/`.
"""

from __future__ import annotations

from dataclasses import dataclass
import re

from apps.usage_tracking.models import AssetDownloadFileKind

_RECITATIONS_PREFIX = r"^/media/uploads/assets/(?P<asset_id>\d+)/recitations/"
# Whole-surah track: `{surah}.mp3` (old flat files have no quality folder), then optionally the
# upload's random token and, for a replacement upload, `-r{track id}-{state}`.
_SURAH_RE = re.compile(
    _RECITATIONS_PREFIX + r"(?:\d+/)?(?P<surah>\d{3})(?:-[0-9a-f]+(?:-r\d+-[0-9a-f]+)?)?\.[A-Za-z0-9]+$"
)
# Sliced ayah: `ayah_{ayah}.mp3`, or content-addressed `ayah_{ayah}_{token}.mp3`.
_AYAH_RE = re.compile(_RECITATIONS_PREFIX + r"\d+/(?P<surah>\d{3})/ayah_\d{3}(?:_[0-9a-f]+)?\.[A-Za-z0-9]+$")
# Combined ayah-range clip: `range_{from}_{to}_b{build}_{token}.mp3`.
_RANGE_RE = re.compile(
    _RECITATIONS_PREFIX + r"(?P<quality_id>\d+)/(?P<surah>\d{3})/range_\d{3}_\d{3}_b\d+_[0-9a-f]+\.[A-Za-z0-9]+$"
)
_VERSION_RE = re.compile(r"^/media/uploads/assets/(?P<asset_id>\d+)/versions/(?P<version>[^/]+)/[^/]+$")

_UNKNOWN_COUNTRY = "XX"
# Postgres `integer` upper bound: larger ids cannot be stored and would fail the whole hour.
_MAX_DB_INTEGER = 2_147_483_647
SURAH_RANGE = range(1, 115)


@dataclass(frozen=True, slots=True)
class DownloadFile:
    asset_id: int
    file_kind: str
    surah: int | None
    asset_version_id: int | None


@dataclass(frozen=True, slots=True)
class RangeClip:
    asset_id: int
    quality_id: int
    surah: int


def db_integer(value: str) -> int | None:
    # ASCII only: "²" and other Unicode digits pass isdigit() but int() rejects them.
    return int(value) if value.isascii() and value.isdigit() and int(value) <= _MAX_DB_INTEGER else None


def parse_download_path(path: str) -> DownloadFile | None:
    """Return the file a request path refers to, or None for anything that is not a countable download.

    Request paths are attacker-controlled (anyone can request any URL on the CDN), so ids
    that cannot be stored and surah numbers outside 1-114 are rejected rather than stored.
    """
    if match := _SURAH_RE.match(path) or _AYAH_RE.match(path) or _RANGE_RE.match(path):
        kind = AssetDownloadFileKind.SURAH if match.re is _SURAH_RE else AssetDownloadFileKind.AYAH
        asset_id = db_integer(match["asset_id"])
        surah = int(match["surah"])
        if asset_id is None or surah not in SURAH_RANGE:
            return None
        return DownloadFile(asset_id, kind, surah, None)
    if match := _VERSION_RE.match(path):
        asset_id = db_integer(match["asset_id"])
        if asset_id is None:
            return None
        # `versions/tmp-xxxx/` paths were uploaded before the version row had a pk.
        return DownloadFile(asset_id, AssetDownloadFileKind.VERSION, None, db_integer(match["version"]))
    return None


def parse_range_clip_path(path: str) -> RangeClip | None:
    """Return the track a combined ayah-range clip was cut from, or None for any other path."""
    if not (match := _RANGE_RE.match(path)):
        return None
    asset_id = db_integer(match["asset_id"])
    quality_id = db_integer(match["quality_id"])
    surah = int(match["surah"])
    if asset_id is None or quality_id is None or surah not in SURAH_RANGE:
        return None
    return RangeClip(asset_id, quality_id, surah)


def normalize_country(value: str | None) -> str:
    return (value or _UNKNOWN_COUNTRY)[:2].upper()
