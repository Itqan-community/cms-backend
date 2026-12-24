"""Recitation upload MCP tools (C17, scope ``mcp:write``): create a recitation, upload its audio, upload timings.

Design: ``docs/superpowers/specs/2026-12-16-mcp-recitation-upload-design.md``. On top of the write tools' rules
(``apps/mcp/tools/write.py``):
- Everything lands in the recitation's draft (B40). Apps see none of it until a version is published in the
  portal, which no tool does.
- Every tool calls the portal endpoint the web app uses, so its permission, publisher scope and validation apply.
  ``create_recitation`` sends the call's publisher as ``publisher_id``; the upload endpoints scope the
  recitation by the call's ``X-Tenant``. Every call names its publisher, the steps of one upload included: a step
  naming another publisher than the one the upload was started at gets the portal's own 403/404.
- Audio never travels through MCP. ``start_recitation_track_upload`` opens the portal's multipart upload to R2 and
  returns a signed ``PUT`` URL per part; the client sends the bytes there and confirms with
  ``finish_recitation_track_upload``.
- Timings go either inline (``upload_recitation_timings``, under the 1 MiB body cap) or as files: the client POSTs
  them with the token ``start_recitation_timings_upload`` signs (``apps/mcp/timing_files.py``).
"""

import json
import logging
import math
from typing import Any

from django.conf import settings
from pydantic import Field

from apps.content.api.portal.recitation_tracks_upload import MAX_DB_INTEGER
from apps.content.models import Asset, LicenseChoice
from apps.content.services.admin.asset_recitation_audio_tracks_direct_upload_service import (
    AssetRecitationAudioTracksDirectUploadService,
)
from apps.content.services.recitation import RecitationService
from apps.content.services.recitation_quality_resolution import resolve_quality_for_asset
from apps.core.ninja_utils.errors import ItqanError
from apps.mcp.constants import (
    MCP_TEXT_MAX_CHARS,
    MCP_TIMING_MAX_SURAHS,
    MCP_TIMING_UPLOAD_HEADER,
    MCP_TIMING_UPLOAD_MAX_BYTES,
    MCP_UPLOAD_MAX_BYTES,
    MCP_UPLOAD_MAX_PARTS,
    MCP_UPLOAD_PART_BYTES,
    MCP_UPLOAD_URL_SECONDS,
)
from apps.mcp.dispatch import PortalResponse, call_portal
from apps.mcp.timing_files import TimingUploadGrant, sign_grant, timing_file_errors, timing_result, upload_url
from apps.mcp.tools.base import PublisherInput, Tool, ToolContext, ToolError, ToolInput
from apps.mcp.tools.read import recitation_detail
from apps.mcp.tools.shaping import portal_error_text
from apps.mcp.tools.write import write_tool
from apps.mixins.recitations_helpers import extract_surah_number_from_mp3_filename
from apps.publishers.middlewares.publisher_middleware import publisher_q

_MIB = 1024 * 1024
UPLOADS = "/portal/recitation-tracks/uploads"

logger = logging.getLogger(__name__)


def _send(ctx: ToolContext, method: str, path: str, body: dict[str, Any]) -> Any:
    response = call_portal(ctx, method, path, body=body)
    if not 200 <= response.status < 300:
        raise ToolError(portal_error_text(response), response.status)
    return response.data


# ---- create_recitation -------------------------------------------------------------------------------------


class CreateRecitationIn(PublisherInput):
    name_ar: str = Field("", max_length=255, description="Arabic or English name required.")
    name_en: str = Field("", max_length=255)
    description_ar: str = Field("", max_length=MCP_TEXT_MAX_CHARS)
    description_en: str = Field("", max_length=MCP_TEXT_MAX_CHARS)
    reciter_id: int = Field(..., ge=1, description="From list_reciters.")
    qiraah_id: int | None = Field(None, ge=1)
    riwayah_id: int | None = Field(None, ge=1, description="From list_riwayahs.")
    madd_level: Asset.MaddLevelChoice | None = None
    meem_behaviour: Asset.MeemBehaviourChoice | None = None
    year: int | None = Field(None, ge=1, le=9999)
    license: LicenseChoice
    is_open_access: bool = False
    slug: str | None = Field(
        None, max_length=255, description="Package name, recitation-...; made from the names when omitted."
    )


def create_recitation(ctx: ToolContext, args: CreateRecitationIn) -> dict[str, Any]:
    # The call's resolved publisher; the portal checks the user's permission in it.
    body = {
        **args.model_dump(mode="json", exclude_none=True, exclude={"publisher_id"}),
        "publisher_id": ctx.publisher.id,
    }
    return recitation_detail(_send(ctx, "POST", "/portal/recitations/", body))


# ---- audio: start / finish / abort -------------------------------------------------------------------------


class StartTrackUploadIn(PublisherInput):
    recitation_id: int = Field(..., ge=1)
    filename: str = Field(..., min_length=1, max_length=255, description="Ends in the surah number: 002.mp3.")
    size_bytes: int = Field(..., ge=1, le=MCP_UPLOAD_MAX_BYTES, description="The file's exact size.")
    quality_id: int | None = Field(None, ge=1, description="Default quality when omitted.")
    replace: bool = Field(
        False,
        description="Replace the surah's draft track: it, its timings and its generated lower-bitrate copies stay "
        "until finishing this upload saves the new one. Confirm with the user first.",
    )


def _part_size(size_bytes: int) -> int:
    """At least the web app's chunk, in whole MiB, so that a file has at most ``MCP_UPLOAD_MAX_PARTS`` parts."""
    return max(MCP_UPLOAD_PART_BYTES, math.ceil(size_bytes / MCP_UPLOAD_MAX_PARTS / _MIB) * _MIB)


def start_recitation_track_upload(ctx: ToolContext, args: StartTrackUploadIn) -> dict[str, Any]:
    body = {"asset_id": args.recitation_id, "filename": args.filename, "quality_id": args.quality_id}
    if args.replace:
        body["replace"] = True
    response = call_portal(ctx, "POST", f"{UPLOADS}/start/", body=body)
    if not 200 <= response.status < 300:
        raise ToolError(_start_error_text(response), response.status)
    started = response.data

    # The portal's start call just checked the user, publisher and recitation for this key, so its parts are
    # signed here (no network, no query) rather than with one portal sign-part/ call per part.
    part_size = _part_size(args.size_bytes)
    storage = AssetRecitationAudioTracksDirectUploadService()
    parts = []
    try:
        for index in range(math.ceil(args.size_bytes / part_size)):
            signed = storage.sign_part(
                key=started["key"],
                upload_id=started["upload_id"],
                part_number=index + 1,
                expires_in=MCP_UPLOAD_URL_SECONDS,
            )
            first = index * part_size
            parts.append(
                {
                    "part_number": index + 1,
                    "first_byte": first,
                    "last_byte": min(first + part_size, args.size_bytes) - 1,
                    "url": signed["url"],
                }
            )
    except Exception:
        # R2 opened the upload but the client never gets its id, so it could neither finish nor abort it.
        _abort_unreturned_upload(storage, started)
        raise
    return {
        "recitation_id": args.recitation_id,
        "filename": args.filename,
        "quality_id": started["quality_id"],
        "surah_number": started["surah_number"],
        "key": started["key"],
        "upload_id": started["upload_id"],
        "size_bytes": args.size_bytes,
        "part_size_bytes": part_size,
        "replace": args.replace,
        # The draft track finishing this upload deletes: fixed now, so a draft saved meanwhile is never deleted.
        "replaces_track_id": started.get("replaces_track_id"),
        "expires_in_seconds": MCP_UPLOAD_URL_SECONDS,
        "parts": parts,
        "next_step": (
            "PUT each part's bytes (first_byte..last_byte of the file) to its url, e.g. "
            "`curl -sS -D - -o /dev/null --upload-file <part file> '<url>'`, and keep the ETag response header. "
            "Then call finish_recitation_track_upload with recitation_id, filename, key and upload_id as returned "
            "here, and parts [{part_number, etag}]; "
            "call abort_recitation_track_upload instead to give up."
        ),
    }


def _abort_unreturned_upload(storage: AssetRecitationAudioTracksDirectUploadService, started: dict[str, Any]) -> None:
    """Best effort: if this abort fails too, the stuck-upload cleanup takes the upload later."""
    try:
        storage.abort_upload(key=started["key"], upload_id=started["upload_id"])
    except Exception:
        logger.exception(f"Could not abort an MCP upload whose start failed [key={started['key']}]")


def _start_error_text(response: PortalResponse) -> str:
    text = portal_error_text(response)
    if isinstance(response.data, dict) and response.data.get("error_name") == "duplicate_track":
        text += " To upload a new file for this surah, call again with replace=true (confirm with the user first)."
    return text


class UploadedPartIn(ToolInput):
    part_number: int = Field(..., ge=1, le=MCP_UPLOAD_MAX_PARTS)
    etag: str = Field(..., min_length=1, max_length=200)


class FinishTrackUploadIn(PublisherInput):
    recitation_id: int = Field(..., ge=1)
    filename: str = Field(..., min_length=1, max_length=255)
    key: str = Field(..., min_length=1, max_length=255)
    upload_id: str = Field(..., min_length=1, max_length=1024)
    parts: list[UploadedPartIn] = Field(..., min_length=1, max_length=MCP_UPLOAD_MAX_PARTS)
    duration_ms: int | None = Field(
        None, ge=1, le=MAX_DB_INTEGER, description="If known; else the server reads the file to measure it."
    )
    generate_lower_qualities: bool | None = Field(
        None, description="Make lower-bitrate copies; default per recitation."
    )


def finish_recitation_track_upload(ctx: ToolContext, args: FinishTrackUploadIn) -> dict[str, Any]:
    # The track goes in the quality and surah its storage key was opened for, so the row always matches its file.
    # A key that is not an upload key is left to the portal, which answers 404.
    key_parts = AssetRecitationAudioTracksDirectUploadService().parse_key(args.key)
    if key_parts is not None:
        try:
            surah_number = extract_surah_number_from_mp3_filename(args.filename)
        except ItqanError as error:
            raise ToolError(f"{error.message} (HTTP 400, {error.error_name})", 400) from error
        if surah_number != key_parts.surah_number:
            raise ToolError(
                f"The file name is for surah {surah_number}, but the upload was started for surah "
                f"{key_parts.surah_number}: send the file name given to start_recitation_track_upload.",
                400,
            )
    body = {
        "asset_id": args.recitation_id,
        "filename": args.filename,
        "key": args.key,
        "upload_id": args.upload_id,
        "parts": [{"ETag": part.etag, "PartNumber": part.part_number} for part in args.parts],
        # No size_bytes: the portal then reads the stored object's size, so the track records what arrived.
        "duration_ms": args.duration_ms,
        "quality_id": key_parts.quality_id if key_parts is not None else None,
        "generate_lower_qualities": args.generate_lower_qualities,
    }
    data = _send(ctx, "POST", f"{UPLOADS}/finish/", {key: value for key, value in body.items() if value is not None})
    return {
        "track_id": data["track_id"],
        "recitation_id": data["asset_id"],
        "quality_id": data["quality_id"],
        "surah_number": data["surah_number"],
        "size_bytes": data["size_bytes"],
        "finished_at": data["finished_at"],
        "generation_status": data.get("generation_status", ""),
        "replaced_track_id": data.get("replaced_track_id"),
    }


class AbortTrackUploadIn(PublisherInput):
    key: str = Field(..., min_length=1, max_length=255)
    upload_id: str = Field(..., min_length=1, max_length=1024)


def abort_recitation_track_upload(ctx: ToolContext, args: AbortTrackUploadIn) -> dict[str, Any]:
    data = _send(ctx, "POST", f"{UPLOADS}/abort/", {"key": args.key, "upload_id": args.upload_id})
    return {"key": data["key"], "upload_id": data["upload_id"], "aborted": data["aborted"]}


# ---- timings -----------------------------------------------------------------------------------------------


class UploadTimingsIn(PublisherInput):
    recitation_id: int = Field(..., ge=1)
    quality_id: int | None = Field(None, ge=1, description="Default quality when omitted.")
    surahs: list[dict[str, Any]] = Field(
        ...,
        min_length=1,
        max_length=MCP_TIMING_MAX_SURAHS,
        description=(
            "One timing object per surah, the portal's timing file format: {surah_number, ayahs: [{ayah_number, "
            "start, end (seconds), words?: [{word, start, end}]}], breath_groups?}."
        ),
    )


def _timing_file_name(index: int, surah: dict[str, Any]) -> str:
    number = surah.get("surah_number", surah.get("surah_id"))
    return (
        f"surah-{number:03}.json" if isinstance(number, int) and not isinstance(number, bool) else f"file-{index}.json"
    )


def upload_recitation_timings(ctx: ToolContext, args: UploadTimingsIn) -> dict[str, Any]:
    # Each object goes to the portal's upload endpoint as one JSON file, so it is read and checked exactly as an
    # uploaded file would be; one bad file rolls the whole upload back.
    try:
        files = [
            (_timing_file_name(index, surah), json.dumps(surah, ensure_ascii=False).encode())
            for index, surah in enumerate(args.surahs, start=1)
        ]
    except UnicodeEncodeError as error:  # a lone surrogate (\ud800) cannot be written as UTF-8
        raise ToolError("A timing object contains text that is not valid Unicode (a lone surrogate).", 422) from error
    body = {"asset_id": args.recitation_id, "quality_id": args.quality_id}
    response = call_portal(ctx, "POST", "/portal/timing/upload/", body=body, files={"files": files})
    if not 200 <= response.status < 300:
        raise ToolError(_timing_error_text(response), response.status)
    return timing_result(response.data)


def _timing_error_text(response: PortalResponse) -> str:
    """The portal's message, plus its per-file errors (in ``extra.file_errors``, which the generic text drops)."""
    text = portal_error_text(response)
    file_errors = timing_file_errors(response.data)
    if file_errors:
        text += ": " + "; ".join(file_errors)
    return text


class StartTimingsUploadIn(PublisherInput):
    recitation_id: int = Field(..., ge=1)
    quality_id: int | None = Field(None, ge=1, description="Default quality when omitted.")


def start_recitation_timings_upload(ctx: ToolContext, args: StartTimingsUploadIn) -> dict[str, Any]:
    # The quality is resolved now, as the portal upload resolves it, so the token names one quality even when the
    # recitation's default changes before an upload. The token names the call's publisher, which every upload
    # checks against the connection again; each upload still goes through the portal on that publisher, which
    # checks the user's permission, the publisher's recitation and the quality again.
    try:
        recitation = RecitationService().get_recitation_for_upload(
            args.recitation_id, publisher_q=publisher_q(ctx.publisher)
        )
        quality_id = resolve_quality_for_asset(recitation.id, args.quality_id).id
    except ItqanError as error:
        raise ToolError(f"{error.message} (HTTP {error.status_code}, {error.error_name})", error.status_code) from error
    token = sign_grant(
        TimingUploadGrant(
            connection_id=ctx.connection.pk,
            publisher_id=ctx.publisher.id,
            recitation_id=recitation.id,
            quality_id=quality_id,
        )
    )
    url = upload_url()
    return {
        "recitation_id": recitation.id,
        "quality_id": quality_id,
        "upload_url": url,
        "header": MCP_TIMING_UPLOAD_HEADER,
        "upload_token": token,
        "expires_in_seconds": MCP_UPLOAD_URL_SECONDS,
        # A whole khatmah (114 surah files) plus its khatmah_manifest.json; the manifest is checked
        # only against the files sent with it, so they must fit in one request.
        "max_files_per_request": settings.DATA_UPLOAD_MAX_NUMBER_FILES,
        "max_bytes_per_request": MCP_TIMING_UPLOAD_MAX_BYTES,
        "next_step": (
            "POST the timing JSON files (one per surah, the portal's timing file format) as multipart field "
            f"`files`: `curl -sS -H '{MCP_TIMING_UPLOAD_HEADER}: {token}' -F files=@001.json -F files=@002.json "
            f"'{url}'`. Up to {settings.DATA_UPLOAD_MAX_NUMBER_FILES} files and "
            f"{MCP_TIMING_UPLOAD_MAX_BYTES // _MIB} MiB per request; send a khatmah_manifest.json in the same "
            "request as the surah files it covers. Send more in several requests with the same token until it "
            "expires. The JSON response has "
            "the same counts as upload_recitation_timings, or error_name, message and file_errors; one bad file "
            "rolls back its whole request."
        ),
    }


# ---- registry entries --------------------------------------------------------------------------------------


_DRAFT = " Changes the draft only; apps get it when a version is published in the Fanar portal."

UPLOAD_TOOLS: tuple[Tool, ...] = (
    write_tool(
        "create_recitation",
        "Create a recitation for the publisher. Find reciter_id with list_reciters and riwayah_id/qiraah_id with "
        "list_riwayahs. Then upload its audio and timings." + _DRAFT,
        CreateRecitationIn,
        create_recitation,
        idempotent=False,
        destructive=False,
    ),
    write_tool(
        "start_recitation_track_upload",
        "Start uploading one surah's MP3 to a recitation. Returns a signed PUT URL per part of the file; upload the "
        "parts, then call finish_recitation_track_upload. replace=true starts a replacement of the surah's draft "
        "track (replaces_track_id): finishing this upload deletes that track, its timings and its generated "
        "lower-bitrate copies as the new track is saved, and an abandoned upload deletes nothing. The new track gets "
        "new copies only if lower-quality generation is on for it. Confirm with the user before replacing." + _DRAFT,
        StartTrackUploadIn,
        start_recitation_track_upload,
        idempotent=False,
        destructive=True,
    ),
    write_tool(
        "finish_recitation_track_upload",
        "Finish an upload from start_recitation_track_upload with each part's ETag; creates the surah's track. "
        "An upload started with replace=true deletes the track start named (replaces_track_id), with its timings "
        "and generated lower-bitrate copies, in the same step, if it is still the surah's draft." + _DRAFT,
        FinishTrackUploadIn,
        finish_recitation_track_upload,
        idempotent=False,
        destructive=True,
    ),
    write_tool(
        "abort_recitation_track_upload",
        "Cancel an unfinished upload from start_recitation_track_upload.",
        AbortTrackUploadIn,
        abort_recitation_track_upload,
        idempotent=True,
        destructive=False,
    ),
    write_tool(
        "upload_recitation_timings",
        "Upload ayah timings, with word timings in each ayah's words, for surahs whose tracks are uploaded. "
        "Replaces those ayahs' timings. Word timings and breath groups are handled separately: a level with at "
        "least one usable entry replaces all of the surah's stored ones of that level, so send every one to keep. A "
        "word or breath group without a usable start and end time (or a breath group without ayah_numbers) is "
        "skipped, not kept, and counted in words_skipped or sentences_skipped. A level with no usable entries "
        "counts as left out. If an ayah is added or its times change, each level left out is deleted (word timings "
        "without breath groups delete the stored breath groups); otherwise levels left out are kept. "
        "A surah with no audio track is skipped and listed in "
        "missing_tracks. Under 1 MB per request; for files on disk use start_recitation_timings_upload." + _DRAFT,
        UploadTimingsIn,
        upload_recitation_timings,
        idempotent=True,
        destructive=True,
    ),
    write_tool(
        "start_recitation_timings_upload",
        "Get a token to POST timing JSON files from disk with curl, for one recitation and quality, instead of "
        "writing them into upload_recitation_timings; stored the same way. Needs a shell." + _DRAFT,
        StartTimingsUploadIn,
        start_recitation_timings_upload,
        idempotent=True,
        # Signing changes nothing; the upload it allows replaces timings as upload_recitation_timings does.
        destructive=True,
    ),
)
