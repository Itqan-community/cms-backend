import json
import logging

from django.contrib import admin
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Count
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils.html import format_html
from django.utils.translation import gettext_lazy as _

from apps.content.repositories.access_request import AssetAccessRequestRepository
from apps.content.services.admin.asset_recitation_audio_tracks_direct_upload_service import (
    AssetRecitationAudioTracksDirectUploadService,
)
from apps.content.services.admin.asset_recitation_json_file_sync_service import sync_asset_recitations_json_file
from apps.content.services.asset_access import AssetAccessRequestService
from apps.core.admin import AuditedModelAdmin
from apps.core.audit import update_with_history
from apps.core.ninja_utils.errors import ItqanError

from ..core.mixins.constants import QURAN_SURAHS
from .forms.direct_upload_recitations_form import DirectUploadRecitationsForm
from .forms.recitation_ayah_timestamps_bulk_upload_form import RecitationAyahTimestampsBulkUploadForm
from .models import (
    Asset,
    AssetAccess,
    AssetAccessRequest,
    AssetColumn,
    AssetLanguage,
    AssetPreview,
    AssetTag,
    AssetVersion,
    AssetVersionChange,
    AssetVersionChangeReview,
    AssetVersionEntry,
    CategoryChoice,
    ContentIssueReport,
    EditorialRecommendation,
    EditorialRecommendationAsset,
    MushafLayout,
    Qiraah,
    RecitationAyahTiming,
    RecitationQuality,
    RecitationSurahTrack,
    Reciter,
    Riwayah,
    UsageEvent,
)
from .services.admin.asset_recitation_ayah_timestamps_upload_service import bulk_upload_recitation_ayah_timestamps

logger = logging.getLogger(__name__)


class AssetVersionInline(admin.TabularInline):
    model = AssetVersion
    extra = 0
    fields = ["name", "file_url"]
    readonly_fields = ["created_at"]


class RecitationQualityInline(admin.TabularInline):
    """Variants of a recitation, shown inline on the Asset page."""

    model = RecitationQuality
    extra = 0
    fields = ["name_ar", "name_en", "slug", "is_default", "tracks_count"]
    readonly_fields = ["slug", "tracks_count"]

    @admin.display(description="Tracks")
    def tracks_count(self, obj: RecitationQuality) -> int:
        return obj.tracks.count() if obj.pk else 0

    def get_queryset(self, request):
        return super().get_queryset(request).order_by("-is_default", "name")


@admin.register(AssetTag)
class AssetTagAdmin(AuditedModelAdmin):
    """Itqan staff manage the tag list here. A tag in use can't be deleted: assets would lose their kind."""

    list_display = ["slug", "name", "is_builtin"]
    search_fields = ["slug", "name"]
    readonly_fields = ["is_builtin"]
    actions = None

    def has_delete_permission(self, request: HttpRequest, obj: AssetTag | None = None) -> bool:
        if obj is not None and (obj.is_builtin or obj.assets.exists()):
            return False
        return super().has_delete_permission(request, obj)

    def get_readonly_fields(self, request: HttpRequest, obj: AssetTag | None = None) -> list[str]:
        # The code relies on the built-in slugs (group templates, sample data).
        return ["slug", "is_builtin"] if obj is not None and obj.is_builtin else ["is_builtin"]


@admin.register(Asset)
class AssetAdmin(AuditedModelAdmin):
    list_display = [
        "name",
        "publisher_name",
        "category",
        "status",
        "file_size",
        "format",
        "license",
        "is_open_access",
        "in_gallery",
        "in_public_api",
        "in_cli",
        "in_tenants",
        "created_at",
    ]
    list_filter = [
        "category",
        "status",
        "license",
        "is_open_access",
        "in_gallery",
        "in_public_api",
        "in_cli",
        "in_tenants",
        "shelf",
        "publisher",
        "format",
        "created_at",
    ]
    search_fields = ["name", "description", "long_description"]
    inlines = [AssetVersionInline]

    def get_inlines(self, request, obj=None):
        # Qualities only mean something for recitations, so keep them off other categories.
        inlines = list(super().get_inlines(request, obj))
        if obj and obj.category == CategoryChoice.RECITATION:
            inlines.append(RecitationQualityInline)
        return inlines

    # Custom change form for actions for recitation assets
    change_form_template = "content/admin/asset_change_form.html"

    fieldsets = (
        (
            "Basic Information",
            {
                "fields": (
                    "name_en",
                    "name_ar",
                    "publisher",
                    "category",
                    "template",
                    "mushaf_layout",
                    "status",
                    "riwayah",
                    "qiraah",
                ),
            },
        ),
        (
            "Recitation Details",
            {
                "fields": ("reciter", "madd_level", "meem_behaviour", "year"),
            },
        ),
        (
            "Content",
            {
                "fields": (
                    "description_en",
                    "description_ar",
                    "long_description_en",
                    "long_description_ar",
                    "thumbnail_url",
                ),
            },
        ),
        (
            "Technical Details",
            {
                "fields": ("format", "encoding", "file_size", "language"),
            },
        ),
        (
            "Licensing",
            {
                "fields": ("license", "is_external", "external_url", "is_open_access"),
            },
        ),
        (
            "Distribution channels",
            {
                "fields": ("in_gallery", "in_public_api", "in_cli", "in_tenants", "shelf"),
            },
        ),
        (
            "Timestamps",
            {
                "fields": ("created_at", "updated_at"),
                "classes": ("collapse",),
            },
        ),
    )
    readonly_fields = ["created_at", "updated_at"]

    def get_readonly_fields(self, request: HttpRequest, obj: Asset | None = None) -> list[str]:
        readonly = list(super().get_readonly_fields(request, obj))
        if obj is not None:
            readonly += ["template", "mushaf_layout"]
        return readonly

    def get_queryset(self, request):
        """Optimize queryset with annotations"""
        return (
            super()
            .get_queryset(request)
            .select_related("publisher")
            .annotate(
                access_requests_count=Count("access_requests"),
                user_accesses_count=Count("user_accesses"),
            )
        )

    @admin.display(description="Publisher", ordering="publisher")
    def publisher_name(self, obj):
        return obj.publisher.name

    @admin.display(description="Access Requests", ordering="access_requests_count")
    def access_requests_count(self, obj):
        return obj.access_requests_count

    @admin.display(description="Active Access", ordering="user_accesses_count")
    def user_accesses_count(self, obj):
        return obj.user_accesses_count

    @admin.display(description="Access Requests")
    def view_access_requests(self, obj):
        """Link to view asset access requests"""
        url = reverse("admin:content_assetaccessrequest_changelist")
        return format_html(
            '<a href="{}?asset__id__exact={}">View Requests ({})</a>',
            url,
            obj.pk,
            obj.access_requests_count,
        )

    @admin.display(description="Usage Analytics")
    def view_usage_events(self, obj):
        """Link to view usage events for this asset"""
        url = reverse("admin:content_usageevent_changelist")
        return format_html(
            '<a href="{}?asset_id__exact={}">View Usage Events</a>',
            url,
            obj.pk,
        )

    @admin.display(description="File Size")
    def file_size_display(self, obj):
        """Display file size in human-readable format"""
        return obj.file_size

    @admin.display(description="Download")
    def download_url_display(self, obj):
        """Display download URL with link"""
        published = obj.get_published_version()
        if published and published.file_url:
            return format_html(
                '<a href="{}" target="_blank">Download</a>',
                published.file_url.url,
            )
        return "No download URL"

    def save_formset(self, request, form, formset, change):
        """
        Override save_formset to use AssetService for version creation.
        """
        if formset.model != AssetVersion:
            return super().save_formset(request, form, formset, change)

        instances = formset.save(commit=False)

        # Handle deletions
        for obj in formset.deleted_objects:
            obj.delete()

        from apps.content.services.asset import AssetService

        service = AssetService()

        for instance in instances:
            # If it's a new instance (no pk), use service to create and notify
            if not instance.pk:
                service.create_version(instance)
            else:
                instance.save()

        formset.save_m2m()

    def get_urls(self):
        urls = super().get_urls()
        custom_urls = [
            path(
                "<int:asset_id>/sync-recitations-json/",
                self.admin_site.admin_view(self.sync_recitations_json_view),
                name="asset_sync_recitations_json",
            ),
            path(
                "<int:asset_id>/bulk-upload-ayahs-timestamps/",
                self.admin_site.admin_view(self.bulk_upload_ayahs_timestamps_view),
                name="asset_bulk_upload_recitation_ayah_timestamps",
            ),
            path(
                "validate-recitation-filenames/",
                self.admin_site.admin_view(self.validate_recitation_filenames_view),
                name="asset_validate_recitation_filenames",
            ),
            path(
                "<int:asset_id>/recitations/direct-upload/",
                self.admin_site.admin_view(self.upload_page),
                name="asset_direct_upload_recitations",
            ),
            path(
                "uploads/start/",
                self.admin_site.admin_view(self.uploads_start_view),
                name="asset_uploads_start",
            ),
            path(
                "uploads/sign-part/",
                self.admin_site.admin_view(self.uploads_sign_part_view),
                name="asset_uploads_sign_part",
            ),
            path(
                "uploads/finish/",
                self.admin_site.admin_view(self.uploads_finish_view),
                name="asset_uploads_finish",
            ),
            path(
                "uploads/abort/",
                self.admin_site.admin_view(self.uploads_abort_view),
                name="asset_uploads_abort",
            ),
        ]
        return custom_urls + urls

    def sync_recitations_json_view(self, request, asset_id: int):
        if request.method != "POST":
            return redirect(reverse("admin:content_asset_change", args=[asset_id]))

        try:
            # No quality given: syncs the default quality. Other variants are synced
            # from the portal API, which passes an explicit quality_id.
            _version, filename = sync_asset_recitations_json_file(asset_id=asset_id)
        except Exception as e:
            self.message_user(request, f"Sync failed: {e}", level="ERROR")
            return redirect(reverse("admin:content_asset_change", args=[asset_id]))

        self.message_user(request, f"Default quality JSON synced successfully ({filename}).")
        return redirect(reverse("admin:content_asset_change", args=[asset_id]))

    def bulk_upload_ayahs_timestamps_view(self, request, asset_id: int):
        if request.method == "POST":
            form = RecitationAyahTimestampsBulkUploadForm(request.POST, request.FILES)
            if form.is_valid():
                files = request.FILES.getlist("json_files")

                stats = bulk_upload_recitation_ayah_timestamps(
                    asset_id=asset_id,
                    files=files,
                )

                if stats.get("missing_tracks"):
                    self.message_user(
                        request,
                        f"Missing RecitationSurahTrack for surah(s): {stats['missing_tracks']} (asset_id={asset_id})",
                        level="WARNING",
                    )
                if stats.get("file_errors"):
                    preview = "; ".join(stats["file_errors"][:5])
                    more = "" if len(stats["file_errors"]) <= 5 else f" and {len(stats['file_errors']) - 5} more"
                    self.message_user(request, f"Some files failed to parse: {preview}{more}", level="WARNING")

                self.message_user(
                    request,
                    f"Done. created={stats.get('created_total', 0)}, updated={stats.get('updated_total', 0)}, "
                    f"skipped={stats.get('skipped_total', 0)}, files={len(files)}, asset_id={asset_id}",
                )
                return redirect(reverse("admin:content_asset_change", args=[asset_id]))
        else:
            form = RecitationAyahTimestampsBulkUploadForm()

        context = {
            **self.admin_site.each_context(request),
            "title": "Bulk Upload Recitation Ayah Timestamps",
            "form": form,
        }
        return render(
            request,
            "content/admin/recitationayahtiming_bulk_upload.html",
            context,
        )

    # -------- Direct-to-R2 Upload Views (Admin-only) --------
    def upload_page(self, request: HttpRequest, asset_id: int) -> HttpResponse:
        if not request.user.is_staff:
            raise PermissionDenied(_("Staff only"))
        form = DirectUploadRecitationsForm()
        ctx = {
            **self.admin_site.each_context(request),
            "opts": self.model._meta,
            "asset_id": asset_id,
            "title": "Direct Upload Recitation Tracks",
            "form": form,
            "redirect_url": reverse("admin:content_asset_change", args=[asset_id]),
            "surah_map_ar": {k: v.get("name", "") for k, v in QURAN_SURAHS.items()},
            "surah_map_en": {k: v.get("name_en", "") for k, v in QURAN_SURAHS.items()},
        }
        return TemplateResponse(request, "content/admin/direct_upload_recitations.html", ctx)

    def uploads_start_view(self, request: HttpRequest) -> JsonResponse:
        if not request.user.is_staff:
            raise PermissionDenied(_("Staff only"))
        if request.method != "POST":
            return JsonResponse({"error_name": "method_not_allowed", "message": str(_("POST required"))}, status=405)
        try:
            if request.content_type == "application/json":
                body = json.loads(request.body or "{}")
                asset_id = int(body.get("assetId"))
                filename = str(body.get("filename", "")).strip()
                duration_ms = body.get("durationMs")
                if duration_ms is not None:
                    duration_ms = int(duration_ms)
            else:
                asset_id = int(request.POST.get("assetId"))
                filename = str(request.POST.get("filename", "")).strip()
                duration_ms = request.POST.get("durationMs")
                if duration_ms is not None:
                    duration_ms = int(duration_ms)
            service = AssetRecitationAudioTracksDirectUploadService()
            data = service.start_upload(asset_id=asset_id, filename=filename)
            return JsonResponse(data)
        except ItqanError as e:
            return JsonResponse(
                {"error_name": e.error_name, "message": e.message, "extra": e.extra}, status=e.status_code
            )
        except Exception:
            logger.exception(f"uploads_start_view failed (asset_id={locals().get('asset_id')})")
            return JsonResponse(
                {"error_name": "server_error", "message": str(_("An unexpected error occurred"))},
                status=500,
            )

    def uploads_sign_part_view(self, request: HttpRequest) -> JsonResponse:
        """Signs a single part URL for multi-part direct S3 uploads."""
        if not request.user.is_staff:
            raise PermissionDenied(_("Staff only"))
        if request.method != "POST":
            return JsonResponse({"error_name": "method_not_allowed", "message": str(_("POST required"))}, status=405)
        try:
            body = json.loads(request.body or "{}")
            service = AssetRecitationAudioTracksDirectUploadService()
            result = service.sign_part(
                key=body["key"],
                upload_id=body["uploadId"],
                part_number=int(body["partNumber"]),
                expires_in=3600,
            )
            return JsonResponse({"url": result["url"]})
        except ItqanError as e:
            return JsonResponse(
                {"error_name": e.error_name, "message": e.message, "extra": e.extra}, status=e.status_code
            )
        except Exception:
            body = locals().get("body") or {}
            key = body.get("key")
            upload_id = body.get("uploadId")
            part_number = body.get("partNumber")
            logger.exception(
                "uploads_sign_part_view failed (key=%s, upload_id=%s, part_number=%s)",
                key,
                upload_id,
                part_number,
            )
            return JsonResponse(
                {"error_name": "server_error", "message": str(_("An unexpected error occurred"))},
                status=500,
            )

    def uploads_finish_view(self, request: HttpRequest) -> JsonResponse:
        """Completes multi-part direct S3 upload and persists track."""
        if not request.user.is_staff:
            raise PermissionDenied(_("Staff only"))
        if request.method != "POST":
            return JsonResponse({"error_name": "method_not_allowed", "message": str(_("POST required"))}, status=405)
        try:
            body = json.loads(request.body or "{}")
            service = AssetRecitationAudioTracksDirectUploadService()
            result = service.finish_upload(
                key=body["key"],
                upload_id=body["uploadId"],
                parts=body["parts"],
                asset_id=int(body["assetId"]),
                filename=str(body.get("filename", "")),
                duration_ms=int(body["durationMs"]) if body.get("durationMs") else 0,
                size_bytes=int(body["sizeBytes"]) if body.get("sizeBytes") else 0,
            )
            return JsonResponse(result)
        except ItqanError as e:
            return JsonResponse(
                {"error_name": e.error_name, "message": e.message, "extra": e.extra}, status=e.status_code
            )
        except Exception:
            body = locals().get("body") or {}
            key = body.get("key")
            upload_id = body.get("uploadId")
            logger.exception(
                "uploads_finish_view failed (key=%s, upload_id=%s)",
                key,
                upload_id,
            )
            return JsonResponse(
                {"error_name": "server_error", "message": str(_("An unexpected error occurred"))},
                status=500,
            )

    def uploads_abort_view(self, request: HttpRequest) -> JsonResponse:
        """Aborts an active multi-part direct S3 upload session."""
        if not request.user.is_staff:
            raise PermissionDenied(_("Staff only"))
        if request.method != "POST":
            return JsonResponse({"error_name": "method_not_allowed", "message": str(_("POST required"))}, status=405)
        try:
            body = json.loads(request.body or "{}")
            service = AssetRecitationAudioTracksDirectUploadService()
            result = service.abort_upload(key=body["key"], upload_id=body["uploadId"])
            return JsonResponse(result)
        except ItqanError as e:
            return JsonResponse(
                {"error_name": e.error_name, "message": e.message, "extra": e.extra}, status=e.status_code
            )
        except Exception:
            body = locals().get("body") or {}
            key = body.get("key")
            upload_id = body.get("uploadId")
            logger.exception(
                "uploads_abort_view failed (key=%s, upload_id=%s)",
                key,
                upload_id,
            )
            return JsonResponse(
                {"error_name": "server_error", "message": str(_("An unexpected error occurred"))},
                status=500,
            )

    def validate_recitation_filenames_view(self, request: HttpRequest) -> JsonResponse:
        if not request.user.is_staff:
            raise PermissionDenied(_("Staff only"))
        if request.method != "POST":
            return JsonResponse({"error_name": "method_not_allowed", "message": str(_("POST required"))}, status=405)

        try:
            from apps.mixins.recitations_helpers import extract_surah_number_from_mp3_filename

            # Parse request
            if request.content_type == "application/json":
                body = json.loads(request.body or "{}")
                filenames = body.get("filenames", [])
                asset_id = body.get("asset_id")
            else:
                filenames = request.POST.getlist("filenames")
                asset_id = request.POST.get("asset_id")

            if not filenames:
                return JsonResponse({"results": []})

            # Validate each filename
            results = []
            for filename in filenames:
                try:
                    surah_number = extract_surah_number_from_mp3_filename(filename)

                    # Check if track already exists in database. Scoped to the default
                    # quality, which is where admin uploads land -- an asset-wide check
                    # would report "exists" for a surah only present in another variant.
                    exists = False
                    if asset_id:
                        exists = RecitationSurahTrack.objects.filter(
                            asset_id=int(asset_id),
                            quality__is_default=True,
                            surah_number=surah_number,
                            is_published=False,
                        ).exists()

                    # Get surah names
                    surah_info = QURAN_SURAHS.get(surah_number, {})

                    results.append(
                        {
                            "filename": filename,
                            "valid": True,
                            "surah_number": surah_number,
                            "exists": exists,
                            "surah_name_en": surah_info.get("name_en", ""),
                            "surah_name_ar": surah_info.get("name", ""),
                        }
                    )
                except ItqanError as e:
                    results.append(
                        {
                            "filename": filename,
                            "valid": False,
                            "error_name": e.error_name,
                            "error_message": e.message,
                        }
                    )
                except Exception as e:
                    results.append(
                        {
                            "filename": filename,
                            "valid": False,
                            "error_name": "validation_error",
                            "error_message": str(e),
                        }
                    )

            return JsonResponse({"results": results})
        except Exception as e:
            return JsonResponse({"error_name": "server_error", "message": str(e)}, status=500)


@admin.register(AssetVersion)
class AssetVersionAdmin(AuditedModelAdmin):
    list_display = ["asset", "name", "label", "size_bytes", "created_at"]
    list_filter = ["created_at"]
    search_fields = ["asset__name", "name", "label"]
    # Package availability changes go through the portal, which enforces its rules
    # (the served version can't be removed).
    readonly_fields = [
        "created_at",
        "updated_at",
        "first_published_at",
        "withdrawal_reason",
        "removed_at",
        "removed_by",
        "removal_reason",
    ]


@admin.register(MushafLayout)
class MushafLayoutAdmin(AuditedModelAdmin):
    list_display = ("name", "page_count")
    search_fields = ("name",)


@admin.register(AssetPreview)
class AssetPreviewAdmin(AuditedModelAdmin):
    list_display = ["asset", "image_url", "title", "description", "order", "created_at"]
    search_fields = ["asset__name"]
    readonly_fields = ["created_at", "updated_at"]


@admin.register(AssetAccessRequest)
class AssetAccessRequestAdmin(AuditedModelAdmin):
    list_display = [
        "developer_user",
        "asset",
        "status",
        "intended_use",
        "created_at",
        "approved_at",
        "approved_by",
    ]
    list_filter = ["status", "intended_use", "created_at", "approved_at"]
    search_fields = ["developer_user__email", "asset__name", "developer_access_reason"]
    readonly_fields = ["created_at", "approved_at", "rejected_at"]
    autocomplete_fields = ["developer_user", "asset", "approved_by", "rejected_by"]

    fieldsets = (
        (
            "Request Information",
            {
                "fields": (
                    "developer_user",
                    "asset",
                    "developer_access_reason",
                    "intended_use",
                )
            },
        ),
        (
            "Admin Review",
            {"fields": ("status", "approved_by", "approved_at", "rejected_by", "rejected_at", "rejection_reason")},
        ),
        (
            "Timestamps",
            {"fields": ("created_at",), "classes": ("collapse",)},
        ),
    )

    actions = ["approve_requests", "reject_requests"]

    @admin.action(description="Approve selected requests")
    def approve_requests(self, request, queryset):
        """Bulk approve access requests"""
        service = AssetAccessRequestService(AssetAccessRequestRepository())
        count = 0
        for access_request in queryset.filter(status="pending"):
            try:
                service.accept(request.user, access_request.id)
                count += 1
            except ItqanError as e:
                self.message_user(
                    request,
                    f"Error approving request {access_request.id}: {e.message}",
                    level="ERROR",
                )

        self.message_user(request, f"Successfully approved {count} requests.")

    @admin.action(description="Reject selected requests")
    def reject_requests(self, request, queryset):
        """Bulk reject access requests"""
        service = AssetAccessRequestService(AssetAccessRequestRepository())
        count = 0
        for access_request in queryset.filter(status="pending"):
            try:
                service.reject(request.user, access_request.id, "Bulk rejection from admin")
                count += 1
            except ItqanError as e:
                self.message_user(
                    request,
                    f"Error rejecting request {access_request.id}: {e.message}",
                    level="ERROR",
                )

        self.message_user(request, f"Successfully rejected {count} requests.")

    def get_queryset(self, request):
        """Optimize queryset"""
        return super().get_queryset(request).select_related("developer_user", "asset", "approved_by", "rejected_by")


@admin.register(AssetAccess)
class AssetAccessAdmin(AuditedModelAdmin):
    list_display = [
        "user",
        "asset",
        "effective_license",
        "granted_at",
        "expires_at",
        "is_active_status",
        "usage_count",
    ]
    list_filter = ["granted_at", "expires_at", "effective_license"]
    search_fields = ["user__email", "asset__name"]
    readonly_fields = ["granted_at", "usage_count"]

    fieldsets = (
        ("Access Information", {"fields": ("asset_access_request", "user", "asset")}),
        ("License Information", {"fields": ("effective_license",)}),
        (
            "Access Details",
            {
                "fields": ("granted_at", "expires_at", "download_url"),
                "classes": ("collapse",),
            },
        ),
        ("Statistics", {"fields": ("usage_count",), "classes": ("collapse",)}),
    )

    def get_queryset(self, request):
        """Optimize queryset"""
        return super().get_queryset(request).select_related("user", "asset", "asset_access_request")

    @admin.display(description="Status")
    def is_active_status(self, obj):
        """Show if access is currently active"""
        return "✅ Active" if obj.is_active else "❌ Expired"

    @admin.display(description="Usage Events")
    def usage_count(self, obj):
        """Count usage events for this access"""
        return UsageEvent.objects.filter(developer_user=obj.user, asset_id=obj.asset.id).count()


@admin.register(UsageEvent)
class UsageEventAdmin(admin.ModelAdmin):
    """Admin for Usage Events"""

    list_display = ["developer_user", "usage_kind", "asset_id", "created_at"]
    list_filter = ["usage_kind", "created_at"]
    search_fields = ["developer_user__email"]
    readonly_fields = [
        "developer_user",
        "usage_kind",
        "asset_id",
        "metadata",
        "ip_address",
        "user_agent",
        "created_at",
        "updated_at",
    ]

    # Make the model read-only in admin
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(Qiraah)
class QiraahAdmin(AuditedModelAdmin):
    list_display = ["id", "name", "slug", "is_active", "created_at"]
    list_filter = ["is_active", "created_at"]
    search_fields = ["name", "slug"]
    prepopulated_fields = {"slug": ("name_en",)}
    readonly_fields = ["created_at", "updated_at"]

    fieldsets = (
        (
            "Basic Information",
            {
                "fields": ("name_en", "name_ar", "bio_en", "bio_ar", "slug", "is_active"),
            },
        ),
        (
            "Timestamps",
            {
                "fields": ("created_at", "updated_at"),
                "classes": ("collapse",),
            },
        ),
    )


@admin.register(Reciter)
class ReciterAdmin(AuditedModelAdmin):
    list_display = ["id", "name", "slug", "is_active", "created_at"]
    list_filter = ["is_active", "created_at"]
    search_fields = ["name", "slug"]
    prepopulated_fields = {"slug": ("name_en",)}
    readonly_fields = ["created_at", "updated_at"]

    fieldsets = (
        (
            "Basic Information",
            {
                "fields": (
                    "name_en",
                    "name_ar",
                    "bio_en",
                    "bio_ar",
                    "slug",
                    "nationality",
                    "date_of_death",
                    "is_active",
                    "image_url",
                ),
            },
        ),
        (
            "Timestamps",
            {
                "fields": ("created_at", "updated_at"),
                "classes": ("collapse",),
            },
        ),
    )


@admin.register(Riwayah)
class RiwayahAdmin(AuditedModelAdmin):
    list_display = ["id", "name", "slug", "qiraah", "is_active", "created_at"]
    list_filter = ["is_active", "qiraah", "created_at"]
    search_fields = ["name", "slug"]
    prepopulated_fields = {"slug": ("name_en",)}
    readonly_fields = ["created_at", "updated_at"]

    fieldsets = (
        (
            "Basic Information",
            {
                "fields": ("qiraah", "name_en", "name_ar", "bio_en", "bio_ar", "slug", "is_active"),
            },
        ),
        (
            "Timestamps",
            {
                "fields": ("created_at", "updated_at"),
                "classes": ("collapse",),
            },
        ),
    )


@admin.register(RecitationQuality)
class RecitationQualityAdmin(AuditedModelAdmin):
    list_display = ["id", "asset", "name", "slug", "is_default", "tracks_count", "created_at"]
    list_filter = ["is_default", "created_at"]
    search_fields = ["name", "slug", "asset__name"]
    # Generation lineage is written by the generation service only (B43): set by hand, it would
    # make an ordinary quality read-only and tie its deletion to another quality.
    readonly_fields = ["slug", "generated_from", "generated_bitrate_kbps", "created_at", "updated_at"]

    def get_readonly_fields(self, request, obj=None):
        readonly = list(super().get_readonly_fields(request, obj))
        if obj is not None and obj.generated_from_id is not None:
            # A generated quality follows its source's visibility and is never the default.
            readonly += ["is_visible", "is_default"]
        return readonly

    def save_model(self, request, obj, form, change):
        from apps.content.services.recitation_quality import RecitationQualityService

        with transaction.atomic():
            super().save_model(request, obj, form, change)
            if change and "is_visible" in form.changed_data:
                # Generated qualities follow their source's visibility, as through the portal.
                RecitationQualityService().sync_generated_state(obj)

    @admin.display(description="Tracks")
    def tracks_count(self, obj: RecitationQuality) -> int:
        return obj.tracks.count()

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("asset")


@admin.register(RecitationSurahTrack)
class RecitationSurahTrackAdmin(AuditedModelAdmin):
    list_display = [
        "id",
        "asset",
        "quality",
        "surah_number",
        "surah_name",
        "surah_name_en",
        "duration_ms",
        "size_bytes",
        "created_at",
    ]
    list_filter = ["asset", "quality__is_default", "created_at"]
    search_fields = ["asset__name", "quality__name", "quality__slug"]
    raw_id_fields = ["quality"]
    readonly_fields = [
        "surah_name",
        "surah_name_en",
        "original_filename",
        "size_bytes",
        "duration_ms",
        "created_at",
        "updated_at",
        "upload_finished_at",
        # Generation lineage, job state and measurements are written by their jobs only (B43).
        "generated_from",
        "timing_offset_ms",
        "generation_status",
        "generation_error",
        "generation_bitrates_kbps",
        "bitrate_kbps",
        "sha256",
        "sample_rate_hz",
        "channels",
    ]

    def get_readonly_fields(self, request, obj=None):
        readonly = list(super().get_readonly_fields(request, obj))
        if obj is not None and obj.generated_from_id is not None:
            # A copy's file is made by the generation job, with its duration, size and measurements.
            readonly.append("audio_file")
        return readonly

    @admin.display(description="Surah Name (AR)", ordering="surah_number")
    def surah_name(self, obj: RecitationSurahTrack) -> str | None:
        if obj.surah_number:
            return QURAN_SURAHS[obj.surah_number]["name"]

    @admin.display(description="Surah Name (EN)", ordering="surah_number")
    def surah_name_en(self, obj: RecitationSurahTrack) -> str | None:
        if obj.surah_number:
            return QURAN_SURAHS[obj.surah_number]["name_en"]

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("asset", "quality")


@admin.register(RecitationAyahTiming)
class RecitationAyahTimingAdmin(AuditedModelAdmin):
    list_display = [
        "id",
        "track",
        "surah_name",
        "ayah_key",
        "start_ms",
        "end_ms",
        "duration_ms",
        "size_bytes",
        "audio_file",
    ]
    list_filter = ["track__asset", "track__surah_number"]
    search_fields = ["ayah_key", "track__surah_number"]
    readonly_fields = ["created_at", "updated_at", "audio_file", "size_bytes"]

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("track", "track__asset")

    @admin.display(description="Surah Name (AR)", ordering="track__surah_number")
    def surah_name(self, obj: RecitationAyahTiming) -> str:
        return QURAN_SURAHS[obj.track.surah_number]["name"]


@admin.register(ContentIssueReport)
class ContentIssueReportAdmin(AuditedModelAdmin):
    list_display = [
        "id",
        "reporter",
        "source_app",
        "asset",
        "context_display",
        "status",
        "created_at",
    ]
    # Reports on community shelf packages are how Itqan staff find shelves to take down.
    list_filter = ["status", ("asset__shelf", admin.EmptyFieldListFilter), "created_at"]
    search_fields = ["reporter__email", "contact_email", "source_app__name", "description", "asset__name"]
    readonly_fields = [
        "context_display",
        "context",
        "created_at",
        "updated_at",
    ]
    raw_id_fields = ["reporter", "source_app"]

    fieldsets = (
        (
            "Issue Information",
            {
                "fields": (
                    "reporter",
                    "source_app",
                    "contact_email",
                    "asset",
                )
            },
        ),
        ("Description", {"fields": ("description", "context_display", "context")}),
        ("Status", {"fields": ("status",)}),
        (
            "Timestamps",
            {"fields": ("created_at", "updated_at"), "classes": ("collapse",)},
        ),
    )

    actions = ["mark_as_under_review", "mark_as_resolved", "mark_as_dismissed"]

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("reporter", "source_app", "asset")

    @admin.display(description=_("Location"))
    def context_display(self, obj: ContentIssueReport) -> str:
        return obj.context_label or "-"

    def save_model(self, request, obj, form, change):
        old_status = form.initial.get("status") if change and "status" in form.changed_data else None
        super().save_model(request, obj, form, change)
        if old_status is not None:
            from apps.content.tasks import send_issue_status_update_email

            send_issue_status_update_email.delay(obj.pk, old_status, obj.status)

    @admin.action(description="Mark as Under Review")
    def mark_as_under_review(self, request, queryset):
        new_status = ContentIssueReport.StatusChoice.UNDER_REVIEW
        self._bulk_update_status(request, queryset, new_status, "under review")

    @admin.action(description="Mark as Resolved")
    def mark_as_resolved(self, request, queryset):
        new_status = ContentIssueReport.StatusChoice.RESOLVED
        self._bulk_update_status(request, queryset, new_status, "resolved")

    @admin.action(description="Mark as Dismissed")
    def mark_as_dismissed(self, request, queryset):
        new_status = ContentIssueReport.StatusChoice.DISMISSED
        self._bulk_update_status(request, queryset, new_status, "dismissed")

    def _bulk_update_status(self, request, queryset, new_status, label):
        from apps.content.tasks import send_issue_status_update_email

        changing = list(queryset.exclude(status=new_status).values("id", "status"))
        count = update_with_history(queryset, default_user=request.user, status=new_status)
        for item in changing:
            send_issue_status_update_email.delay(item["id"], item["status"], new_status)
        self.message_user(request, f"Marked {count} reports as {label}.")


class EditorialRecommendationAssetInline(admin.TabularInline):
    """Ordered assets within an editorial recommendation collection."""

    model = EditorialRecommendationAsset
    extra = 1
    fields = ["asset", "position"]
    raw_id_fields = ["asset"]
    ordering = ["position"]


@admin.register(EditorialRecommendation)
class EditorialRecommendationAdmin(AuditedModelAdmin):
    list_display = ["id", "title", "is_active", "starts_at", "ends_at", "assets_count", "created_at"]
    list_filter = ["is_active"]
    search_fields = ["title_en", "title_ar", "description_en", "description_ar"]
    readonly_fields = ["created_at", "updated_at"]
    inlines = [EditorialRecommendationAssetInline]

    fieldsets = (
        (
            "Basic Information",
            {"fields": ("title_en", "title_ar", "description_en", "description_ar", "is_active")},
        ),
        ("Active Window", {"fields": ("starts_at", "ends_at")}),
        (
            "Timestamps",
            {"fields": ("created_at", "updated_at"), "classes": ("collapse",)},
        ),
    )

    @admin.display(description="Assets")
    def assets_count(self, obj: EditorialRecommendation) -> int:
        return obj.recommendation_assets.count() if obj.pk else 0


@admin.register(AssetLanguage)
class AssetLanguageAdmin(AuditedModelAdmin):
    list_display = ["asset", "language", "is_source", "status", "created_at"]
    search_fields = ["asset__name", "language"]
    list_filter = ["is_source", "status"]
    raw_id_fields = ["asset"]


class PipelineQuranTextAdmin(AuditedModelAdmin):
    """Read-only AuditedModelAdmin for automated Quran pipeline artifacts.

    Preserves full audit trail inspection while disallowing manual additions,
    edits, and deletions in Django Admin to protect canonical text integrity.
    """

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(AssetVersionEntry)
class AssetVersionEntryAdmin(PipelineQuranTextAdmin):
    list_display = ["version", "surah", "ayah", "order", "created_at"]
    search_fields = ["version__name"]
    list_filter = ["surah"]
    raw_id_fields = ["version"]


@admin.register(AssetVersionChange)
class AssetVersionChangeAdmin(PipelineQuranTextAdmin):
    list_display = ["version", "change_type", "surah", "ayah", "order", "created_at"]
    search_fields = ["version__name"]
    list_filter = ["change_type", "surah"]
    raw_id_fields = ["version"]


@admin.register(AssetVersionChangeReview)
class AssetVersionChangeReviewAdmin(PipelineQuranTextAdmin):
    list_display = ["change", "state", "reviewed_by", "reviewed_at", "created_at"]
    search_fields = ["comment", "reviewed_by__email", "reviewed_by__name"]
    list_filter = ["state"]
    raw_id_fields = ["change", "reviewed_by"]


@admin.register(EditorialRecommendationAsset)
class EditorialRecommendationAssetAdmin(AuditedModelAdmin):
    list_display = ["recommendation", "asset", "position", "created_at"]
    search_fields = ["recommendation__title_en", "recommendation__title_ar", "asset__name"]
    raw_id_fields = ["recommendation", "asset"]


@admin.register(AssetColumn)
class AssetColumnAdmin(AuditedModelAdmin):
    list_display = ["asset", "key", "label", "order", "created_at"]
    search_fields = ["asset__name", "key", "label"]
    raw_id_fields = ["asset"]
