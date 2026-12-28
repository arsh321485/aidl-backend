"""Start one TEST organization's AIDL users from nothing. It keeps the organization and its Slack connection.

    python manage.py reset_org_users --team T0123            # preview: shows what would go, changes nothing
    python manage.py reset_org_users --team T0123 --confirm  # does it. There's no undo.

Deleted: every AIDL user of the organization (admins and learners, their licences, avatars and roles), the
acknowledgements, policy answers and policy cards, card approvals, uploads, requests and votes, the approved-apps
list (the defaults come back at the next admin sign-in), deliveries, cached card images, onboarding / setup
progress and the previous master admin's ownership. A Trial-plan organization also gets its Trial clock back.

Kept: the organization record (name, plan, billing history, logo, seats), the Slack workspace id, the encrypted bot
token, the channel ids and the Slack app connection. Slack itself is never changed: nobody is removed from the
workspace or channel, the app stays installed and no message is deleted.

Safety: only a workspace listed in settings.INTERNAL_SLACK_TEAMS (our own test workspaces) is accepted. The messages
waiting in Slack's schedule are cancelled FIRST; if Slack can't list or cancel them, or the bot token can't be
read, nothing is deleted. Run it where the bot token can be read (the Render shell, not a different computer).
The first eligible person who then signs in becomes the Master Admin.
"""

import json

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from api import slack_client, trial
from api.admin_setup import state
from api.management.commands.reset_slack_progress import BY_ORG, _call, image_rows, scheduled_messages
from api.models import (AIDLUser, AuthChallenge, Invitation, Organization, TeamsBotConversation, TeamsBotMessage,
                        TeamsPost)

# Also keyed by organization. For a Slack organization these are normally empty; they're cleared for completeness.
EXTRA_BY_ORG = (Invitation, TeamsBotConversation, TeamsBotMessage, TeamsPost)
# What the Slack app connection needs from setup_state. Everything else there is onboarding / setup progress or
# a list of people ("home_users", "card_assign", "ack_alerts", ...).
KEEP_IN_SETUP_STATE = ("slack_app_id", "app_home_at")


def find_org(team: str) -> Organization:
    """The one Slack test organization for this workspace id, or a CommandError (nothing is touched)."""
    team = (team or "").strip()
    if not team:
        raise CommandError("Give the Slack workspace id with --team.")
    if team not in settings.INTERNAL_SLACK_TEAMS:
        raise CommandError(f"{team} is not one of our internal test workspaces (settings.INTERNAL_SLACK_TEAMS). "
                           "This command only resets test organizations.")
    orgs = list(Organization.objects.filter(slack_team_id=team))
    if not orgs:
        raise CommandError(f"No organization is connected to Slack workspace {team}.")
    if len(orgs) > 1:
        raise CommandError(f"{len(orgs)} organizations claim Slack workspace {team}; check them by hand first.")
    return orgs[0]


def bot_token_or_refuse(org: Organization) -> str:
    """The decrypted token, "" if the organization never had one. A token that exists but can't be read means the
    scheduled messages couldn't be cancelled, so the reset must not go on."""
    if not org.slack_bot_token:
        return ""
    token = slack_client.bot_token(org)
    if not token:
        raise CommandError("The saved Slack bot token can't be read here (a different secret key?). Run this where "
                           "the app's own settings are, such as the Render shell. Nothing was changed.")
    return token


def waiting_in_slack(token: str) -> list[dict]:
    if not token:
        return []
    try:
        return scheduled_messages(token)
    except RuntimeError as exc:
        raise CommandError(f"Slack didn't list the scheduled messages ({exc}), so they can't be cancelled. "
                           "Nothing was changed.")


def cancel_scheduled(token: str, waiting: list[dict]) -> int:
    """Cancel every scheduled message; stop at the end if any couldn't be cancelled."""
    failed = 0
    for message in waiting:
        result = _call("chat.deleteScheduledMessage", token,
                       json={"channel": message.get("channel_id"), "scheduled_message_id": message.get("id")})
        if not (result.get("ok") or result.get("error") == "invalid_scheduled_message_id"):  # gone already = fine
            failed += 1
    if failed:
        raise CommandError(f"{failed} scheduled message(s) couldn't be cancelled in Slack. Nothing was deleted; "
                           "run it again.")
    return len(waiting)


def _cards_in(org: Organization) -> int:
    try:
        return len((json.loads(org.aup_data).get("cards") or {}) if org.aup_data else {})
    except ValueError:
        return 0


def counts(org: Organization) -> dict:
    oid = str(org.pk)
    people = AIDLUser.objects.filter(organization_id=oid)
    admins = people.filter(role=AIDLUser.Role.ADMIN).count()
    out = {"people": people.count(), "licences": people.filter(licence_issued=True).count(),
           "avatars": people.exclude(avatar_data="").count()}
    for model in (*BY_ORG, *EXTRA_BY_ORG):
        out[model.__name__] = model.objects.filter(organization_id=oid).count()
    out["CardImage"] = image_rows(org).count()
    out["policy cards"] = _cards_in(org)
    out = {k: v for k, v in out.items() if v}
    if out.get("people"):
        out["_admins"] = admins  # shown inside "people", not as its own item
    return out


def reset(org: Organization) -> dict:
    """Delete the people and what hangs on them; keep the organization and its Slack connection.
    Dependent records first, the organization's own fields last, so an interrupted run can simply be run again."""
    oid = str(org.pk)
    people = list(AIDLUser.objects.filter(organization_id=oid))
    user_ids = [str(p.pk) for p in people]
    image_rows(org).delete()  # before the users go: licence images are found by licence number
    for model in (*BY_ORG, *EXTRA_BY_ORG):
        model.objects.filter(organization_id=oid).delete()
    TeamsBotConversation.objects.filter(user_id__in=user_ids).delete()
    TeamsBotMessage.objects.filter(user_id__in=user_ids).delete()
    AuthChallenge.objects.filter(user_id__in=user_ids).delete()
    AIDLUser.objects.filter(organization_id=oid).delete()

    kept = {k: v for k, v in state(org).items() if k in KEEP_IN_SETUP_STATE}
    org.setup_state = json.dumps(kept) if kept else ""
    org.policy_answers = ""
    org.aup_data = ""
    org.programme = ""  # departments, card times and the company's own Traffic Light data types
    org.owner_user_id = ""  # the next eligible person to sign in becomes Master Admin
    org.save(update_fields=["setup_state", "policy_answers", "aup_data", "programme", "owner_user_id", "updated_at"])
    if org.plan == "trial":
        trial.restart(org)  # a new test starts a new Trial; plan and the rest of billing stay
    from api.slack_onboarding import forget_primary_admin

    forget_primary_admin(org)
    return {"people_deleted": len(people)}


class Command(BaseCommand):
    help = "Delete one TEST organization's AIDL users and progress; keep the organization and its Slack connection."

    def add_arguments(self, parser):
        parser.add_argument("--team", required=True, help="Slack workspace id of an internal test workspace")
        parser.add_argument("--confirm", action="store_true", help="really do it; without this it only shows a preview")

    def handle(self, *args, **options):
        org = find_org(options["team"])
        token = bot_token_or_refuse(org)
        waiting = waiting_in_slack(token)
        found = counts(org)
        out = self.stdout.write

        admins = found.pop("_admins", 0)
        listed = [f"{n} {k}" + (f" ({admins} admin{'s' if admins != 1 else ''})" if k == "people" else "")
                  for k, n in found.items()]
        out(f"{org.name} ({org.slack_team_id}) | plan {org.plan} | internal test workspace")
        out(f"  Slack: bot token {'readable' if token else 'none saved'} | channel {'set' if org.slack_channel_id else 'not set'}"
            f" | {len(waiting)} scheduled message(s) waiting (cancelled first)")
        out("  WILL BE DELETED: " + (", ".join(listed) or "nothing"))
        out("  WILL BE CLEARED: owner (Master Admin), setup and onboarding progress, AUP answers and policy cards"
            + (", the Trial clock" if org.plan == "trial" else ""))
        out("  KEPT: the organization record, plan and billing, logo, Slack workspace id, bot token, channel ids and "
            "app connection. Slack itself is not touched: nobody is removed, the app stays installed, no message is deleted.")
        if not options["confirm"]:
            out("Preview only: nothing changed. Add --confirm to do it.")
            return

        cancelled = cancel_scheduled(token, waiting)  # Slack first: if it fails, nothing below runs
        result = reset(org)
        out(f"Done. Cancelled {cancelled} scheduled message(s); deleted {result['people_deleted']} people and their records. "
            "The next eligible person to sign in becomes Master Admin.")
