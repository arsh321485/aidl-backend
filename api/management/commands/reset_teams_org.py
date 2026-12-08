"""Start one TEST Microsoft Teams organization's AIDL users from nothing (the Teams twin of reset_org_users).

    python manage.py reset_teams_org --tenant <ms-tenant-id>            # preview: changes nothing
    python manage.py reset_teams_org --tenant <ms-tenant-id> --confirm  # does it. There's no undo.

Deleted and kept: exactly what reset_org_users does (every AIDL user of the organization and what hangs on them,
policy answers and cards, approvals, deliveries, cached images, onboarding / setup progress including the saved
Teams app install status and the record of posted channel cards, the owner; the Trial clock restarts on Trial).
The organization record, plan, billing, logo and its Microsoft tenant / Team / channel ids stay.

Microsoft Teams itself is never changed: nobody is removed from the Team, the Team and channel stay, and no
message is deleted. Because the record of posted cards is cleared, the next dispatch posts the "Open AIDL" card
again: delete the old posts by hand (or delete the Team) if you don't want two.

Safety: only a Microsoft tenant listed in settings.INTERNAL_MS_TENANTS (ours) is accepted, and a Slack
organization is refused (use reset_org_users). The first eligible person who then signs in becomes Master Admin.
"""

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from api.management.commands.reset_org_users import counts, reset
from api.models import Organization


def find_org(tenant: str) -> Organization:
    """The one Teams test organization for this Microsoft tenant id, or a CommandError (nothing is touched)."""
    tenant = (tenant or "").strip().lower()
    if not tenant:
        raise CommandError("Give the Microsoft tenant id with --tenant.")
    if tenant not in settings.INTERNAL_MS_TENANTS:
        raise CommandError(f"{tenant} is not one of our internal test tenants (settings.INTERNAL_MS_TENANTS). "
                           "This command only resets test organizations.")
    orgs = [o for o in Organization.objects.filter(ms_tenant_id__iexact=tenant)]
    if not orgs:
        raise CommandError(f"No organization belongs to Microsoft tenant {tenant}.")
    if len(orgs) > 1:
        raise CommandError(f"{len(orgs)} organizations claim Microsoft tenant {tenant}; check them by hand first.")
    org = orgs[0]
    if org.slack_team_id:
        raise CommandError(f"{org.name} is connected to Slack workspace {org.slack_team_id}: "
                           "use reset_org_users for it. Nothing was changed.")
    return org


class Command(BaseCommand):
    help = "Delete one TEST Teams organization's AIDL users and progress; keep the organization record. No undo."

    def add_arguments(self, parser):
        parser.add_argument("--tenant", required=True, help="Microsoft tenant id of an internal test organization")
        parser.add_argument("--confirm", action="store_true", help="really do it; without this it only shows a preview")

    def handle(self, *args, **options):
        org = find_org(options["tenant"])
        found = counts(org)
        out = self.stdout.write

        admins = found.pop("_admins", 0)
        listed = [f"{n} {k}" + (f" ({admins} admin{'s' if admins != 1 else ''})" if k == "people" else "")
                  for k, n in found.items()]
        out(f"{org.name} (tenant {org.ms_tenant_id}) | plan {org.plan} | internal test organization")
        out("  WILL BE DELETED: " + (", ".join(listed) or "nothing"))
        out("  WILL BE CLEARED: owner (Master Admin), setup and onboarding progress (incl. Teams app install status), "
            "AUP answers and policy cards" + (", the Trial clock" if org.plan == "trial" else ""))
        out("  KEPT: the organization record, plan and billing, logo, Microsoft tenant / Team / channel ids. "
            "Teams itself is not touched: nobody is removed, the Team stays, no message is deleted "
            "(the Open AIDL card will be posted again).")
        if not options["confirm"]:
            out("Preview only: nothing changed. Add --confirm to do it.")
            return

        result = reset(org)
        out(f"Done. Deleted {result['people_deleted']} people and their records. "
            "The next eligible person to sign in becomes Master Admin.")
