from django import forms
from django.conf import settings
from django.contrib import admin

from .models import AIDLUser, InternalTestOrganization, Item, OAuthState, Organization, PolicyRequest, RewardOffer


@admin.register(Item)
class ItemAdmin(admin.ModelAdmin):
    list_display = ("name", "is_active", "created_at", "updated_at")
    list_filter = ("is_active",)
    search_fields = ("name", "description")


@admin.register(AIDLUser)
class AIDLUserAdmin(admin.ModelAdmin):
    list_display = (
        "email",
        "full_name",
        "enroll_as",
        "provider",
        "country",
        "is_active",
        "last_login_at",
        "created_at",
    )
    list_filter = ("enroll_as", "provider", "is_active")
    search_fields = ("email", "full_name", "first_name", "last_name", "mobile_number", "microsoft_id")


@admin.register(OAuthState)
class OAuthStateAdmin(admin.ModelAdmin):
    list_display = ("state", "enroll_as", "expires_at", "created_at")

@admin.register(InternalTestOrganization)
class InternalTestOrganizationAdmin(admin.ModelAdmin):
    """Switch our own Slack test organizations between Trial and Advanced (no payment)."""

    PLANS = [("trial", "Trial"), ("enterprise", "Advanced")]
    list_display = ("name", "slack_team_id", "plan")
    list_editable = ("plan",)
    fields = ("name", "slack_team_id", "plan")
    readonly_fields = ("name", "slack_team_id")

    def get_queryset(self, request):
        return super().get_queryset(request).filter(slack_team_id__in=sorted(settings.INTERNAL_SLACK_TEAMS))

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        if db_field.name == "plan":
            return forms.ChoiceField(choices=self.PLANS, label="Plan")
        return super().formfield_for_dbfield(db_field, request, **kwargs)

    def save_model(self, request, obj, form, change):
        if "plan" in form.changed_data:  # the same activation as a promo code, never a plain save
            from .billing import set_internal_plan

            set_internal_plan(Organization.objects.get(pk=obj.pk), obj.plan, request.user.get_username())

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(PolicyRequest)
class PolicyRequestAdmin(admin.ModelAdmin):
    """Website "Build my AI policy" requests. Tick `handled` once the team has answered."""

    list_display = ("created_at", "company", "name", "email", "employees", "country", "handled")
    list_filter = ("handled",)
    search_fields = ("company", "name", "email")
    readonly_fields = ("created_at",)


@admin.register(RewardOffer)
class RewardOfferAdmin(admin.ModelAdmin):
    """Rewards for licence holders (api/rewards.py): one shared code per offer, shown on the website's
    rewards page to everyone with an active licence."""

    list_display = ("brand", "title", "code", "is_active", "starts_at", "ends_at", "sort_order")
    list_filter = ("is_active",)
    list_editable = ("is_active", "sort_order")
    search_fields = ("brand", "title", "code")
    fields = ("brand", "title", "description", "code", "link", "is_active", "starts_at", "ends_at", "sort_order")
