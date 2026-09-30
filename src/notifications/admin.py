from django.contrib import admin
from django.utils.translation import gettext_lazy as _

from notifications.models import NotificationDelivery


@admin.register(NotificationDelivery)
class NotificationDeliveryAdmin(admin.ModelAdmin):
    list_display = ("request", "volunteer", "channel", "status", "attempts", "created_at")
    list_filter = ("status", "channel", "created_at")
    search_fields = ("volunteer__username", "request__title", "provider_sid")
    date_hierarchy = "created_at"
    list_select_related = ("request", "volunteer")

    # The ledger is evidence of what was sent to whom. Read it, don't rewrite
    # it: editing a delivery would make the audit trail lie.
    readonly_fields = (
        "request",
        "volunteer",
        "channel",
        "status",
        "provider_sid",
        "error",
        "attempts",
        "created_at",
        "updated_at",
        "sent_at",
    )

    fieldsets = (
        (None, {"fields": ("request", "volunteer", "channel", "status")}),
        (_("Outcome"), {"fields": ("provider_sid", "error", "attempts", "sent_at")}),
        (_("Timestamps"), {"fields": ("created_at", "updated_at")}),
    )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
