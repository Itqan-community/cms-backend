from django.contrib import admin
from django.db.models import Count
from django.urls import reverse
from django.utils.html import format_html

from apps.core.admin import AuditedModelAdmin

from .models import (
    Domain,
    MemberLanguage,
    Publisher,
    PublisherGroup,
    PublisherInquiry,
    PublisherMember,
    PublisherMemberInvitation,
)


class PublisherMemberInline(admin.TabularInline):
    model = PublisherMember
    extra = 0
    fields = ["user", "group"]
    raw_id_fields = ["user"]


class MemberLanguageInline(admin.TabularInline):
    """The languages this membership works in — both editing and reviewing."""

    model = MemberLanguage
    extra = 0
    fields = ["language"]


@admin.register(Publisher)
class PublisherAdmin(AuditedModelAdmin):
    list_display = [
        "name",
        "slug",
        "icon_url",
        "member_count",
        "asset_count",
        "created_at",
    ]
    list_filter = ["created_at", "updated_at"]
    search_fields = ["name", "slug", "description"]
    prepopulated_fields = {"slug": ("name_en",)}
    inlines = [PublisherMemberInline]

    fieldsets = (
        (
            "Basic Information",
            {
                "fields": ("name_en", "name_ar", "slug", "icon_url"),
            },
        ),
        (
            "Content",
            {
                "fields": (
                    "description_en",
                    "description_ar",
                ),
            },
        ),
        (
            "Additional Information",
            {
                "fields": (
                    "contact_email",
                    "website",
                    "address",
                    "country",
                    "foundation_year",
                    "is_verified",
                    "auto_accept_access_requests",
                )
            },
        ),
        (
            "Timestamps",
            {
                "fields": ("created_at", "updated_at"),
                "classes": ("collapse",),
                "description": "Automatically managed timestamps",
            },
        ),
    )
    readonly_fields = ["created_at", "updated_at"]

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .annotate(
                member_count=Count("members"),
                asset_count=Count("assets", distinct=True),
            )
        )

    @admin.display(description="Members", ordering="member_count")
    def member_count(self, obj):
        return obj.member_count

    @admin.display(description="Assets", ordering="asset_count")
    def asset_count(self, obj):
        return obj.asset_count or 0

    @admin.display(description="Assets")
    def view_assets(self, obj):
        """Link to view publisher's assets"""
        url = reverse("admin:content_asset_changelist")
        return format_html(
            '<a href="{}?publisher__id__exact={}">View Assets ({})</a>',
            url,
            obj.pk,
            obj.asset_count or 0,
        )


@admin.register(PublisherMember)
class PublisherMemberAdmin(AuditedModelAdmin):
    list_display = ["user", "publisher", "group", "created_at"]
    list_filter = ["group", "created_at"]
    search_fields = ["user__email", "publisher__name"]
    raw_id_fields = ["user", "publisher"]
    inlines = [MemberLanguageInline]


@admin.register(PublisherMemberInvitation)
class PublisherMemberInvitationAdmin(AuditedModelAdmin):
    list_display = [
        "email",
        "publisher",
        "group_name",
        "status",
        "invited_by",
        "expires_at",
        "accepted_at",
        "created_at",
    ]
    list_filter = ["status", "created_at", "expires_at"]
    search_fields = [
        "member__user__email",
        "publisher__name",
        "invited_by__email",
    ]
    raw_id_fields = ["publisher", "member", "invited_by", "cancelled_by"]
    readonly_fields = [
        "token_hash",
        "accepted_at",
        "cancelled_at",
        "created_at",
        "updated_at",
    ]

    @admin.display(description="Email")
    def email(self, obj):
        return obj.email

    @admin.display(description="Group")
    def group_name(self, obj):
        return obj.group_name


@admin.register(PublisherGroup)
class PublisherGroupAdmin(admin.ModelAdmin):
    list_display = ["name_en", "name_ar", "publisher", "group"]
    list_filter = ["publisher"]
    search_fields = ["name_en", "name_ar", "publisher__name"]
    fields = ["publisher", "group", "name_en", "name_ar"]
    raw_id_fields = ["group", "publisher"]


@admin.register(MemberLanguage)
class MemberLanguageAdmin(AuditedModelAdmin):
    list_display = ("member", "language")
    list_filter = ("language",)
    search_fields = ("member__user__email", "member__user__name", "member__publisher__name", "language")
    autocomplete_fields = ("member",)


@admin.register(Domain)
class DomainAdmin(AuditedModelAdmin):
    list_display = ["domain", "publisher", "is_active", "created_at"]
    list_filter = ["is_active", "created_at"]
    search_fields = ["domain", "publisher__name"]
    raw_id_fields = ["publisher"]


@admin.register(PublisherInquiry)
class PublisherInquiryAdmin(admin.ModelAdmin):
    """Landing-page "contact us to join" requests; read-only, they come from the public form."""

    list_display = ["organization", "name", "email", "content_kind", "language", "created_at", "emailed_at"]
    list_filter = ["content_kind", "language", "created_at"]
    search_fields = ["organization", "name", "email", "message"]
    readonly_fields = [
        "name",
        "organization",
        "email",
        "content_kind",
        "message",
        "language",
        "created_at",
        "emailed_at",
    ]
    fields = readonly_fields
    date_hierarchy = "created_at"

    def has_add_permission(self, request) -> bool:
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        return False

    def has_delete_permission(self, request, obj=None) -> bool:
        return False
