from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as DjangoUserAdmin
from django.utils.translation import gettext_lazy as _

from accounts.models import User


@admin.register(User)
class UserAdmin(DjangoUserAdmin):
    list_display = (
        "username",
        "email",
        "role",
        "city",
        "alert_channel",
        "is_verified",
        "is_staff",
        "is_active",
    )
    list_filter = ("role", "alert_channel", "is_verified", "is_staff", "is_superuser", "is_active")
    search_fields = ("username", "email", "first_name", "last_name", "organization_name", "city")
    ordering = ("-date_joined",)
    readonly_fields = ("date_joined", "last_login", "updated_at")

    fieldsets = DjangoUserAdmin.fieldsets + (
        (
            _("HeartAnchor"),
            {
                "fields": (
                    "role",
                    "is_verified",
                    "phone_number",
                    "organization_name",
                )
            },
        ),
        (
            _("Alerts and location"),
            {
                "fields": (
                    "alerts_opt_in",
                    "alert_channel",
                    "city",
                    "country",
                    "latitude",
                    "longitude",
                )
            },
        ),
    )
    add_fieldsets = DjangoUserAdmin.add_fieldsets + (
        (
            _("HeartAnchor"),
            {
                "classes": ("wide",),
                "fields": ("email", "role", "is_verified"),
            },
        ),
    )
