from django.contrib import admin

from apps.core.admin import AuditedModelAdmin
from apps.package_manager.models import Shelf
from apps.package_manager.services.shelf import ShelfService


@admin.register(Shelf)
class ShelfAdmin(AuditedModelAdmin):
    """Itqan staff review shelves here and take them down.

    To suspend a shelf, write the reason consumers will see in ``suspension_reason``,
    save, then run "Suspend selected shelves"."""

    list_display = ["address", "name", "publisher", "suspended_at", "created_at"]
    list_filter = [("suspended_at", admin.EmptyFieldListFilter), "publisher"]
    search_fields = ["owner", "slug", "name", "publisher__name"]
    raw_id_fields = ["publisher"]
    readonly_fields = ["owner", "suspended_at", "suspended_asset_ids", "created_at", "updated_at"]
    actions = ["suspend_shelves", "reinstate_shelves"]

    @admin.display(description="Address")
    def address(self, obj: Shelf) -> str:
        return obj.address

    def get_readonly_fields(self, request, obj=None):
        # The address is fixed once manifests can name it.
        return [*self.readonly_fields, "slug"] if obj else self.readonly_fields

    @admin.action(description="Suspend selected shelves (takedown)")
    def suspend_shelves(self, request, queryset):
        service = ShelfService()
        done, skipped = 0, []
        for shelf in queryset.filter(suspended_at__isnull=True):
            if not shelf.suspension_reason.strip():
                skipped.append(shelf.address)
                continue
            service.suspend(shelf, reason=shelf.suspension_reason)
            done += 1
        if skipped:
            self.message_user(request, f"Write a suspension reason first: {', '.join(skipped)}", level="ERROR")
        self.message_user(request, f"Suspended {done} shelves.")

    @admin.action(description="Reinstate selected shelves")
    def reinstate_shelves(self, request, queryset):
        service = ShelfService()
        shelves = list(queryset.filter(suspended_at__isnull=False))
        for shelf in shelves:
            service.reinstate(shelf)
        self.message_user(request, f"Reinstated {len(shelves)} shelves.")
