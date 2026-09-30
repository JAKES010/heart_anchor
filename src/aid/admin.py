from django.contrib import admin
from django.utils.translation import gettext_lazy as _

from aid.models import Donation, RequestForHelp, VolunteerTask


@admin.register(RequestForHelp)
class RequestForHelpAdmin(admin.ModelAdmin):
    list_display = ("title", "requester", "city", "urgency", "status", "created_at")
    list_filter = ("status", "urgency", "country", "created_at")
    search_fields = ("title", "description", "city", "postal_code", "requester__username")
    autocomplete_fields = ("requester",)
    date_hierarchy = "created_at"
    readonly_fields = ("created_at", "updated_at")
    list_select_related = ("requester",)


@admin.register(Donation)
class DonationAdmin(admin.ModelAdmin):
    list_display = ("summary", "donor", "request", "provider", "status", "created_at")
    list_filter = ("status", "provider", "currency", "created_at")
    search_fields = ("provider_reference", "donor__username", "donor__email")
    autocomplete_fields = ("donor", "request")
    date_hierarchy = "created_at"
    list_select_related = ("donor", "request")

    # Financial records are auditable evidence: they may be created and read
    # here, but not edited or deleted through the admin.
    readonly_fields = (
        "idempotency_key",
        "provider_reference",
        "payment_token",
        "created_at",
        "updated_at",
        "completed_at",
    )

    def has_delete_permission(self, request, obj=None):
        return False

    @admin.display(description=_("donation"), ordering="amount")
    def summary(self, obj):
        return str(obj)


@admin.register(VolunteerTask)
class VolunteerTaskAdmin(admin.ModelAdmin):
    list_display = ("title", "request", "volunteer", "status", "scheduled_for")
    list_filter = ("status", "scheduled_for", "created_at")
    search_fields = ("title", "description", "volunteer__username", "request__title")
    autocomplete_fields = ("request", "volunteer")
    readonly_fields = ("created_at", "updated_at")
    list_select_related = ("request", "volunteer")
