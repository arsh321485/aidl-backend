"""Slack interactivity endpoint — button clicks on the Admin cards in #aidl.

Slack app → Interactivity & Shortcuts → Request URL must point here
(<backend>/api/slack/interactions/). Every tab click answers with an
ephemeral copy of that card, visible only to the admin who clicked, so
admins can browse the Admin Center without changing the shared message.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import threading
import time

import requests
from django.conf import settings
from django.http import HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from .auth_jwt import create_access_token
from .models import AIDLUser
from . import billing, org_deletion, org_deletion_slack, slack_promo
from . import (admin_home, admin_setup, app_requests, aup_slack, aup_store, aup_upload, aup_upload_slack, card_ack, card_approval,
               card_review_slack, editions, employee_flow, policy_cards_slack, problem_reports, programme, quick_checks, slack_client, slack_modals,
               slack_programme, slack_team)
from .org_service import get_organization_for_user
from .slack_blocks import admin_card_blocks, admin_card_text, highway_code_full_view, publish_admin_center, rating_blocks
from .slack_cards import build_admin_cards_context, light_admin_context

logger = logging.getLogger(__name__)


def verify_slack_signature(request) -> bool:
    secret = settings.SLACK_SIGNING_SECRET
    timestamp = request.headers.get("X-Slack-Request-Timestamp", "")
    signature = request.headers.get("X-Slack-Signature", "")
    if not (secret and timestamp.isdigit() and signature):
        return False
    if abs(time.time() - int(timestamp)) > 60 * 5:
        return False  # replay protection
    base = f"v0:{timestamp}:".encode() + request.body
    expected = "v0=" + hmac.new(secret.encode(), base, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def _from_home(payload: dict) -> dict:
    """A click on AIDL's Home tab. It has no channel and no response_url, and its "view" is the Home page,
    not a popup. Without that view the handlers open popups with views.open (not views.push), and replies
    that would have been private messages in the channel go to the admin by direct message instead."""
    team = (payload.get("team") or {}).get("id") or (payload.get("user") or {}).get("team_id", "")
    user = (payload.get("user") or {}).get("id", "")
    out = {k: v for k, v in payload.items() if k != "view"}
    out["channel"] = {"id": admin_home.HOME_CHANNEL}
    out["response_url"] = f"{admin_home.DM_REPLY}{team}|{user}"
    return out


def _dm_reply(target: str, body: dict) -> None:
    from .models import Organization

    team, _, user = target[len(admin_home.DM_REPLY):].partition("|")
    org = Organization.objects.filter(slack_team_id=team, is_active=True).first() if team else None
    if org is None or not user:
        return
    blocks = body.get("blocks") or [{"type": "section", "text": {"type": "mrkdwn", "text": body.get("text", "")}}]
    slack_client.send_dm(slack_client.bot_token(org), org, user, text=body.get("text", "AIDL"), blocks=blocks)


def _post_reply(response_url: str, body: dict) -> None:
    from .slack_blocks import has_images, text_fallback

    if response_url.startswith(admin_home.DM_REPLY):
        _dm_reply(response_url, body)
        return
    try:
        resp = requests.post(response_url, json=body, timeout=10)
        failed = resp.status_code != 200 or '"ok":false' in resp.text.replace(" ", "")
        if failed and body.get("blocks") and has_images(body["blocks"]):
            # Slack couldn't load an image (e.g. the backend isn't reachable) —
            # send the same card as plain text.
            resp = requests.post(response_url, json={**body, "blocks": text_fallback(body["blocks"])}, timeout=10)
        if resp.status_code != 200:
            logger.warning("slack response_url -> %s %s", resp.status_code, resp.text[:200])
    except Exception as exc:  # noqa: BLE001
        logger.warning("slack response_url post failed: %s", exc)


def _reply(response_url: str, *, text: str, blocks: list | None = None, replace: bool = False) -> None:
    """Send the ephemeral card through response_url in the background, so the
    click is acknowledged well inside Slack's 3-second limit (a late answer
    is what makes Slack show the warning icon next to the button)."""
    body = {"response_type": "ephemeral", "replace_original": replace, "text": text}
    if blocks:
        body["blocks"] = blocks
    if not response_url:
        return
    if settings.SLACK_REPLY_SYNC:
        _post_reply(response_url, body)
    else:
        threading.Thread(target=_post_reply, args=(response_url, body), daemon=True).start()


def _private_link(request, user: AIDLUser, tab: str) -> str:
    base = request.build_absolute_uri("/").rstrip("/")
    token = create_access_token(user)
    if tab == "record":  # the audit record; a department lead's holds only their department
        return f"{base}/api/slack/cards/admin/coverage.csv?file=audit&token={token}"
    if tab == "csv":
        return f"{base}/api/slack/cards/admin/coverage.csv?token={token}"
    if tab == "home":
        return f"{base}/api/slack/cards/admin/coverage/?token={token}"
    return f"{base}/api/slack/cards/admin/?token={token}#{tab}"


def _admin_for(payload: dict) -> AIDLUser | None:
    team_id = (payload.get("team") or {}).get("id") or (payload.get("user") or {}).get("team_id", "")
    slack_user = (payload.get("user") or {}).get("id", "")
    return AIDLUser.objects.filter(microsoft_id=f"slack:{team_id}:{slack_user}", is_active=True).first()


def _person_here(payload: dict) -> tuple:
    """(organization, person) from Slack's signed payload: the workspace's organization and who pressed, or
    (None, None) unless that person belongs to it."""
    org, person = _org_for_team(payload), _admin_for(payload)
    if org is None or person is None or str(person.organization_id) != str(org.pk):
        return None, None
    return org, person


# Slack drops a popup opened more than 3 seconds after the click, and building
# the Admin Center data can take longer. Popup buttons therefore open a
# "Loading…" popup at once (_preopen); _open_modal then fills that popup in.
_PREOPENED: dict[str, str] = {}
_PREOPEN_LOCK = threading.Lock()
_POPUP_TITLES = {
    "aidl_policy_open": "Your AI policy", "aidl_policy_topic": "Policy card", "aidl_aup_view": "Your AI policy",
    "aidl_regulators_open": "Your regulators", "aidl_laws_open": "Your regulators",
    "aidl_company_open": "About your company",
    "aidl_add_people": "Add your team", "aidl_logo_open": "Company logo", "aidl_admin_edit": "Edit permissions", "aidl_team_manage": "Remove people", "aidl_team_progress": "Remove people",
    "aidl_card_view": "Card",
    "aidl_card_new": "Approve cards", "aidl_open_home": "Coverage", "aidl_open_add-admin": "Add admin",
    "aidl_open_cards": "Approve cards", "aidl_crv_assign": "Ask an admin", "aidl_open_ai-apps": "Add AI application", "aidl_open_it-apps": "Add IT application",
    "aidl_cards_review": "Approve cards", "aidl_crv_preview": "Preview", "aidl_ack_alerts": "Acknowledgement alerts",
    "aidl_appreq_reject": "Reject app", "aidl_appreq_info": "Ask for more info",
    "aidl_aup_upload_open": "Upload your AUP", "aidl_aup_upload_review": "Your AUP cards",
    "aidl_promo_schedule": "Change schedule",
    "aidl_delete_request": "Remove AIDL",
    "aidl_team_open": "Your team", "aidl_person_open": "Edit person", "aidl_times_open": "Card times",
    "aidl_departments_open": "Departments", "aidl_tl_open": "Traffic Light Check", "aidl_plan_cards_open": "Awareness cards",
    "aidl_library_open": "Card library", "aidl_progress_open": "Progress", "aidl_stage_open": "Progress",
}


def _on_top(view: dict | None) -> bool | str:
    """How the next popup opens: False = there is none yet, True = on top of this one, or this popup's id when three
    are open already (Slack's limit): the new one then takes its place."""
    view = view or {}
    below = view.get("previous_view_id")
    if below and below != view.get("root_view_id"):
        return view.get("id", "")
    return bool(view.get("id"))


def _show_popup(org, trigger_id: str, view: dict, push: bool | str) -> dict:
    """views.open, views.push or views.update (see _on_top)."""
    where = {"view_id": push} if isinstance(push, str) and push else {"trigger_id": trigger_id}
    method = "views.update" if "view_id" in where else "views.push" if push else "views.open"
    result = slack_client.slack_api(method, slack_client.bot_token(org), json={**where, "view": view})
    if not result.get("ok"):
        logger.warning("slack %s failed: %s %s", method, result.get("error"), result.get("response_metadata"))
    return result


def _preopen(org, trigger_id: str, title: str, push: bool | str) -> None:
    view = {"type": "modal", "callback_id": "aidl_loading", "title": {"type": "plain_text", "text": title[:24]},
            "close": {"type": "plain_text", "text": "Close"},
            "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": "⏳ Loading…"}}]}
    result = _show_popup(org, trigger_id, view, push)
    view_id = (result.get("view") or {}).get("id", "")
    if view_id:
        with _PREOPEN_LOCK:
            _PREOPENED[trigger_id] = view_id


def _finish_preopen(org, trigger_id: str, words: str = "Your admin permissions don't include this.") -> None:
    """The click didn't open a popup after all (e.g. no permission)."""
    with _PREOPEN_LOCK:
        view_id = _PREOPENED.pop(trigger_id, "")
    if view_id:
        slack_client.slack_api("views.update", slack_client.bot_token(org), json={"view_id": view_id, "view": {
            "type": "modal", "title": {"type": "plain_text", "text": "AIDL"}, "close": {"type": "plain_text", "text": "Close"},
            "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": words}}]}})


def _open_modal(org, trigger_id: str, view: dict, push: bool | str = False) -> str:
    """Opens (or pushes) a modal; returns its view id. If a "Loading…" popup
    was already opened for this click, it is filled in instead."""
    with _PREOPEN_LOCK:
        preopened = _PREOPENED.pop(trigger_id, "") if trigger_id else ""
    if preopened:
        result = slack_client.slack_api("views.update", slack_client.bot_token(org),
                                        json={"view_id": preopened, "view": view})
        if not result.get("ok"):
            logger.warning("slack views.update failed: %s %s", result.get("error"), result.get("response_metadata"))
        return (result.get("view") or {}).get("id", "") or preopened
    result = _show_popup(org, trigger_id, view, push)
    return (result.get("view") or {}).get("id", "")


def _notify(org, channel_id: str, slack_user: str, text: str, admin: AIDLUser) -> None:
    """After a modal is submitted: a private confirmation in the channel and a
    refreshed Home card (the numbers changed)."""
    token = slack_client.bot_token(org)
    if channel_id == admin_home.HOME_CHANNEL:  # opened from the Home tab, which redraws itself
        if text:
            slack_client.send_dm(token, org, slack_user, text=text,
                                 blocks=[{"type": "section", "text": {"type": "mrkdwn", "text": text}}])
    elif channel_id:
        slack_client.slack_api("chat.postEphemeral", token, json={"channel": channel_id, "user": slack_user, "text": text})
    publish_admin_center(org, admin)


# Which tab a modal belongs to, for the permission check on submit.
_SUBMIT_TAB = {
    slack_promo.SCHEDULE: "home",
    "aidl_add_admin": "add-admin",
    "aidl_card_request": "cards",
    "aidl_card_send": "cards",
    "aidl_add_app": "ai-apps",
    "aidl_add_people": "home",
    policy_cards_slack.CARD: "home",
    policy_cards_slack.COMPANY: "home",
    card_review_slack.ASSIGN: "home",
    "aidl_aup_upload": "home",
    "aidl_aup_upload_review": "home",
    "aidl_logo": "home",
    "aidl_admin_perms": "add-admin",
    app_requests.REJECT: "ai-apps",
    app_requests.INFO: "ai-apps",
    "aidl_ack_alerts": "home",
    "aidl_delete_confirm": "home",
    **{c: "home" for c in (slack_team.TEAM, slack_team.PERSON, slack_team.TIMES, slack_team.DEPARTMENTS,
                           slack_programme.LIGHTS, slack_programme.LIBRARY)},
}
# Popups a department lead may submit too; each checks that the people are in their own department.
_LEAD_SUBMITS = (slack_team.TEAM, slack_team.PERSON, "aidl_add_people")


def _handle_submission(payload: dict):
    view = payload.get("view") or {}
    callback = view.get("callback_id", "")
    if callback == app_requests.CALLBACK:  # an employee's app request — any AIDL account
        org, member = _person_here(payload)
        if member is None:
            return JsonResponse(slack_modals.errors(name="Join the AIDL programme first."))
        return JsonResponse(app_requests.submit(member, org, view))
    tab = _SUBMIT_TAB.get(callback)
    if tab is None:
        return HttpResponse(status=200)
    org, admin = _person_here(payload)
    lead = callback in _LEAD_SUBMITS and slack_team.may_open(org, admin)
    if admin is None or (admin.role != AIDLUser.Role.ADMIN and not lead):
        return JsonResponse(slack_modals.errors(**{_first_block(view): "Only AIDL admins can do this."}))
    d = light_admin_context(admin)  # quick: Slack needs the answer within 3 seconds
    allowed = tab in d["tabs"]
    if callback in _LEAD_SUBMITS:
        allowed = lead
    elif callback in (slack_team.TIMES, slack_team.DEPARTMENTS):
        allowed = d["can_team"]
    elif callback == slack_programme.LIGHTS:
        allowed = d["can_approve_cards"]
    elif callback in ("aidl_card_request", "aidl_card_send"):
        allowed = d["can_manage_cards"]
    elif callback in (policy_cards_slack.CARD, policy_cards_slack.COMPANY, aup_upload_slack.UPLOAD,
                      aup_upload_slack.REVIEW):
        allowed = d["can_policy"]
    elif callback == "aidl_logo":
        allowed = d["can_admins"]
    elif callback == slack_promo.SCHEDULE:
        allowed = d["can_billing"]
    elif callback == card_review_slack.ASSIGN:
        allowed = d["can_approve_cards"]
    elif callback in (app_requests.REJECT, app_requests.INFO):
        allowed = d["can_apps"]
    elif callback == "aidl_delete_confirm":
        allowed = d.get("is_primary", False)
    if not allowed:
        return JsonResponse(slack_modals.errors(**{_first_block(view): "Your admin permissions don't include this."}))

    team_id = org.slack_team_id
    handlers = {
        "aidl_add_admin": lambda: slack_modals.submit_add_admin(admin, org, team_id, view),
        "aidl_card_request": lambda: slack_modals.submit_card_request(admin, org, view),
        "aidl_card_send": lambda: slack_modals.submit_card_send(admin, org, view),
        "aidl_add_app": lambda: slack_modals.submit_add_app(admin, org, view),
        "aidl_add_people": lambda: slack_modals.submit_add_people(admin, org, view),
        policy_cards_slack.CARD: lambda: _submit_policy(admin, org, view),
        policy_cards_slack.COMPANY: lambda: policy_cards_slack.submit_company(admin, org, view),
        card_review_slack.ASSIGN: lambda: card_review_slack.submit_assign(admin, org, view),
        aup_upload_slack.UPLOAD: lambda: aup_upload_slack.submit_upload(admin, org, view),
        aup_upload_slack.REVIEW: lambda: _submit_policy(admin, org, view),
        "aidl_logo": lambda: slack_modals.submit_logo(org, view),
        "aidl_admin_perms": lambda: slack_modals.submit_edit_admin(admin, org, view),
        "aidl_ack_alerts": lambda: card_ack.save_alerts(org, admin, view),
        app_requests.REJECT: lambda: app_requests.submit_reason(admin, org, view),
        app_requests.INFO: lambda: app_requests.submit_reason(admin, org, view),
        slack_promo.SCHEDULE: lambda: slack_promo.submit_schedule(admin, org, view),
        "aidl_delete_confirm": lambda: _submit_delete(admin, org, view),
        slack_team.TEAM: lambda: slack_team.submit_search(org, admin, view),
        slack_team.PERSON: lambda: slack_team.submit_person(org, admin, view),
        slack_team.TIMES: lambda: slack_team.submit_times(org, view),
        slack_team.DEPARTMENTS: lambda: slack_team.submit_departments(org, view),
        slack_programme.LIGHTS: lambda: slack_programme.submit_lights(org, admin, view),
        slack_programme.LIBRARY: lambda: slack_programme.submit_library(org, view),
    }
    result = handlers[callback]() or {}
    if "response_action" in result:
        return JsonResponse(result)
    meta = json.loads(view.get("private_metadata") or "{}")
    notice = result.get("notice", "")
    below = view.get("previous_view_id") or ""
    if result.get("back") and below:  # close this popup only; the Team popup under it shows the change
        slack_modals.in_background(_redraw_team, org, admin, below, meta, notice)
        return HttpResponse(status=200)
    if result.get("approved"):
        slack_modals.in_background(card_approval.after_change, org, admin, result["approved"])
    slack_modals.in_background(_notify, org, meta.get("channel_id", ""), payload["user"]["id"], notice, admin)
    if "view" in result:  # show a result page instead of closing (policy answers report)
        return JsonResponse({"response_action": "update", "view": result["view"]})
    # Close every stacked modal (e.g. Send Cards list → card detail).
    return JsonResponse({"response_action": "clear"})


def _submit_policy(admin, org, view: dict) -> dict:
    """Approve & send on a policy card, or "Use these cards" on an uploaded
    AUP's review."""
    if view.get("callback_id") == aup_upload_slack.REVIEW:
        result = aup_upload_slack.submit_review(admin, org, view)
    else:
        result = policy_cards_slack.submit_card(admin, org, view)
    if result.pop("published", False):
        slack_modals.in_background(_after_aup_published, org, admin)
    return result


def _submit_delete(admin, org, view: dict) -> dict:
    values = (view.get("state") or {}).get("values") or {}
    reason = ((values.get("reason") or {}).get("reason_input") or {}).get("value", "")
    req = org_deletion.request_deletion(org, admin, reason)
    org_deletion.notify_team(req)
    return {"view": org_deletion_slack.confirmed_view(req)}


def _after_aup_published(org, admin) -> None:
    """Refresh the Admin Center; tell the owner if another admin sent a
    policy card."""
    from .slack_onboarding import primary_admin

    publish_admin_center(org, admin)
    owner = primary_admin(org)
    if owner is not None and owner.pk != admin.pk and owner.microsoft_id.startswith("slack:"):
        slack_client.send_dm(
            slack_client.bot_token(org), org, owner.microsoft_id.split(":")[-1], text="A policy card was approved",
            blocks=[{"type": "section", "text": {"type": "mrkdwn", "text":
                f"✅ *{admin.full_name or admin.email}* approved a policy card for *{org.name}*. "
                "See it in *Your AI policy* in the AIDL Admin Center."}}])


def _redraw_team(org, viewer, view_id: str, meta: dict, notice: str) -> None:
    from .admin_home import refresh

    slack_client.slack_api("views.update", slack_client.bot_token(org), json={
        "view_id": view_id, "view": slack_team.team_view(org, viewer, meta, notice)})
    refresh(org)


def _people_changed(payload: dict, action: dict) -> None:
    org, user = _person_here(payload)
    if not slack_team.may_open(org, user):
        return
    view = payload.get("view") or {}
    selected = [o.get("value") for o in action.get("selected_options") or []]
    new = slack_modals.people_changed(org, user, view, selected)
    if new is not None:
        result = slack_client.slack_api("views.update", slack_client.bot_token(org),
                                        json={"view_id": view.get("id", ""), "hash": view.get("hash", ""), "view": new})
        if not result.get("ok"):
            logger.info("add people redraw: %s", result.get("error"))


def _policy_action(payload: dict, action: dict) -> None:
    """Inside a policy-card popup: pick a topic, an answer changed (redraw —
    follow-ups and "Your team will see"), add pasted tools, back to topics."""
    org, user = _person_here(payload)
    if org is None or user.role != AIDLUser.Role.ADMIN or not light_admin_context(user)["can_policy"]:
        return
    view = payload.get("view") or {}
    new = policy_cards_slack.action(org, view, action.get("action_id", ""), action.get("value", ""),
                                    action.get("block_id") or "", _plans_url(user), admin=user)
    if new is None:
        return
    if action.get("action_id") == "aidl_pc_all":
        slack_modals.in_background(_after_aup_published, org, user)
    result = slack_client.slack_api("views.update", slack_client.bot_token(org),
                                    json={"view_id": view.get("id", ""), "hash": view.get("hash", ""), "view": new})
    if not result.get("ok"):
        logger.info("policy card redraw: %s", result.get("error"))


def _send_coverage(org, slack_user: str, view_id: str, download_url: str) -> None:
    """Also DM the CSV file. The popup's Download CSV button works either
    way; if the DM copy fails, the popup says why."""
    result = slack_modals.send_coverage_csv(org, slack_user)
    if result.get("ok") or not view_id:
        return
    if result.get("error") == "missing_scope":
        note = ("📎 *aidl-coverage.csv* — the DM copy needs the *files:write* bot scope in the Slack app "
                "(then sign in with Slack again). The Download CSV button works without it.")
    else:
        reason = slack_client.DM_BLOCKED.get(result.get("error"), result.get("error"))
        note = f"📎 *aidl-coverage.csv* — couldn't send the DM copy ({reason}). The Download CSV button works."
    view = slack_modals.coverage_view(org, download_url=download_url, note=note)
    slack_client.slack_api("views.update", slack_client.bot_token(org), json={"view_id": view_id, "view": view})


def _open_coverage(org, trigger_id: str, slack_user: str, download_url: str) -> None:
    view_id = _open_modal(org, trigger_id, slack_modals.coverage_view(org, download_url=download_url))
    _send_coverage(org, slack_user, view_id, download_url)


def _switch_user_tab(org, member, payload: dict, tab: str) -> None:
    from .slack_blocks import user_dashboard_blocks

    container = payload.get("container") or {}
    channel = container.get("channel_id") or (payload.get("channel") or {}).get("id", "")
    ts = container.get("message_ts") or (payload.get("message") or {}).get("ts", "")
    if not (channel and ts):
        return
    slack_client.slack_api("chat.update", slack_client.bot_token(org), json={
        "channel": channel, "ts": ts, "text": "AIDL dashboard", "blocks": user_dashboard_blocks(member, org, tab)})


def _send_aup_reminders(org, admin, response_url: str) -> None:
    """Home card 'Send reminders': DM every member who hasn't signed the AUP."""
    token = slack_client.bot_token(org)
    members = AIDLUser.objects.filter(organization_id=str(org.pk), is_active=True, aup_signed=False,
                                      microsoft_id__startswith=f"slack:{org.slack_team_id}:").exclude(
                                      role=AIDLUser.Role.ADMIN)
    sent = 0
    for member in members:
        result = slack_client.send_dm(token, org, member.microsoft_id.split(":")[-1],
                                      text="Reminder: please sign your organization's AI Acceptable Use Policy",
                                      blocks=[
                                          _ctx_line(org.name),
                                          {"type": "section", "text": {"type": "mrkdwn", "text": (
                                              f"📄 *Reminder from {admin.full_name or 'your AIDL admin'}*\n"
                                              f"Please read and sign {org.name}'s AI Acceptable Use Policy. "
                                              "Until you do, the ethics gate blocks your license upgrade.")}},
                                      ])
        sent += 1 if result.get("ok") or result.get("fallback_ok") else 0
    _reply(response_url, text=f"✓ AUP reminder sent to {sent} of {members.count()} unsigned user(s).")


def _send_aup_to_team(org, response_url: str) -> None:
    """Admin 'Send AUP to team' (older buttons): same as setup step 4."""
    sent, total = admin_setup.send_item(org, "aup")
    _reply(response_url, text=f"✓ AUP sent to {sent} of {total} team member(s).")


def _send_or_remind(org, admin, item: str, *, remind: bool, response_url: str, view_id: str) -> None:
    """The last setup step: send a learning card to the team (once — later joiners
    get it automatically) or remind the people who haven't accepted it."""
    if not remind and not admin_setup.can_start(org):
        todo = ([] if card_approval.onboarding_ready(org) else
                ["Approve the onboarding cards (the Traffic Light Check and the Highway Code)"])
        todo += [need["text"] for need in admin_setup.needs(org)]
        text = "⏳ The programme can start once this is done:\n" + "\n".join(f"•  {t}" for t in todo)
        if response_url:
            _reply(response_url, text=text)
        return
    if remind:
        sent, total = admin_setup.remind_item(org, item)
        text = f"🔔 Reminder sent to {sent} of {total} people who haven't finished yet."
    else:
        sent, total = admin_setup.send_item(org, "flow")
        text = (f"✓ Programme started — the Welcome card went to {sent} of {total} team member(s). "
                "People who join later start automatically.")
    if response_url:
        _reply(response_url, text=text)
    publish_admin_center(org, admin)  # the step moves on


def _ctx_line(org_name: str) -> dict:
    return {"type": "context", "elements": [{"type": "mrkdwn", "text": f"*AIDL* · APP  for {org_name}"}]}


_ACK_TAB = {"highway_code": "highway-code", "traffic_light": "traffic-light"}


def _acknowledge(org, member, payload: dict, item: str) -> None:
    """Record the acknowledgement; once both are done the licence is
    issued automatically and the message flips to the License tab."""
    from .licensing import acknowledge, issue_licence_if_ready
    from .slack_blocks import user_dashboard_blocks

    from .aup_store import is_point_item, required_points

    if is_point_item(item):
        # A policy card from the older dashboard; a card not sent yet just refreshes.
        ver = required_points(org).get(int(item[4:]))
        if ver:
            if not quick_checks.passed(member, org, item):  # it has a question now: send the card that asks it
                employee_flow.post(org, member, employee_flow.policy_card(member, org, int(item[4:])))
                return
            acknowledge(member, item, ver)
        tab = "aup"
    elif item in _ACK_TAB:
        if not quick_checks.passed(member, org, item):
            employee_flow.post(org, member, employee_flow.traffic(member, org))
            return
        acknowledge(member, item)
        tab = _ACK_TAB[item]
    elif item == "aup":  # button on an old single-card AUP message
        tab = "aup"
    else:
        return
    result = issue_licence_if_ready(member, org)
    member.refresh_from_db()
    if result in ("issued", "no_seats"):
        tab = "license"
    container = payload.get("container") or {}
    channel = container.get("channel_id") or (payload.get("channel") or {}).get("id", "")
    ts = container.get("message_ts") or (payload.get("message") or {}).get("ts", "")
    token = slack_client.bot_token(org)
    if channel and ts:
        slack_client.slack_api("chat.update", token, json={
            "channel": channel, "ts": ts, "text": "AIDL dashboard", "blocks": user_dashboard_blocks(member, org, tab)})
    slack_user = (payload.get("user") or {}).get("id", "")
    if result == "issued":
        slack_client.send_dm(token, org, slack_user, text="🎉 Your AI Driving Licence is ready!", blocks=[
            {"type": "section", "text": {"type": "mrkdwn", "text":
                f"🎉 *Your AI Driving Licence is ready!*  `{member.licence_number}`\nOpen the *License* tab above to download or share it."}}])
        from .package_delivery import sync_package

        sync_package(org, member)  # card 1 now, the rest of the plan's package scheduled
    elif result == "no_seats":
        from .plans import user_limit
        from .slack_onboarding import primary_admin

        admin = primary_admin(org)
        if admin is not None:
            slack_client.send_dm(token, org, admin.microsoft_id.split(":")[-1],
                                 text="AIDL: no free license seats", blocks=[
                {"type": "section", "text": {"type": "mrkdwn", "text":
                    f"⏳ *{member.full_name or member.email}* accepted the AUP, the Highway Code and the Traffic Light Check, "
                    f"but all {user_limit(org)} licenses on your plan are used. Their license is waiting for a free seat."}}])
    if result in ("issued", "no_seats"):
        from .admin_home import refresh

        refresh(org)


def _remove_person(org, admin, action_id: str, user_id: str, view_id: str, meta: str) -> None:
    """Remove an admin / team member, then redraw the popup with the result."""
    from .admin_people import remove_admin, remove_member

    if action_id == "aidl_admin_remove":
        done, message = remove_admin(org, admin, user_id)
        d = build_admin_cards_context(admin)
        d["notice"] = message if done else f"⚠️ {message}"
        view = slack_modals.add_admin_view(d, json.loads(meta))
    else:
        done, message = remove_member(org, admin, user_id)
        view = slack_modals.team_remove_view(org, notice=message if done else f"⚠️ {message}")
    if view_id:
        slack_client.slack_api("views.update", slack_client.bot_token(org), json={"view_id": view_id, "view": view})
    if done:
        publish_admin_center(org, admin)  # numbers on Home changed


def _slash_command(form) -> JsonResponse:
    """/aidl: redraw the person's Home tab (Admin Center for admins, licence progress for learners)
    and answer privately with a button that opens AIDL. Slack wants an answer within 3 seconds,
    so the Home tab is drawn in the background."""
    from .models import Organization

    team_id, slack_user, app_id = form.get("team_id", ""), form.get("user_id", ""), form.get("api_app_id", "")
    org = Organization.objects.filter(slack_team_id=team_id, is_active=True).first() if team_id else None
    if org is None:
        return JsonResponse({"response_type": "ephemeral",
                             "text": "AIDL isn't set up in this workspace yet. Ask your admin to add AIDL from "
                                     "the AI Driving Licence website."})
    user = AIDLUser.objects.filter(microsoft_id=f"slack:{team_id}:{slack_user}", is_active=True).first()
    if user is not None:
        slack_modals.in_background(admin_home.publish_for, org, user)
    admin = admin_home._is_admin_of(user, org)
    text = ("Your *Admin Center* is on the AIDL app's *Home* tab." if admin
            else "Your licence progress is on the AIDL app's *Home* tab. Your cards arrive by direct message.")
    link = (f"https://slack.com/app_redirect?app={app_id}&team={team_id}" if app_id else admin_home.app_link(org))
    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": text + (" Open AIDL, then choose *Home*." if link else
                                                                          " Open *AIDL* in your sidebar and choose *Home*.")}}]
    if link:
        blocks.append({"type": "actions", "elements": [{
            "type": "button", "action_id": "aidl_link_open", "style": "primary", "url": link,
            "text": {"type": "plain_text", "text": "Open the Admin Center" if admin else "Open AIDL"}}]})
    return JsonResponse({"response_type": "ephemeral", "text": text, "blocks": blocks})


def _org_for_team(payload: dict):
    from .models import Organization

    team_id = (payload.get("team") or {}).get("id") or (payload.get("user") or {}).get("team_id", "")
    return Organization.objects.filter(slack_team_id=team_id, is_active=True).first() if team_id else None


def _rate_traffic_light(org, payload: dict, response_url: str) -> None:
    """Guide 10.4 — 👍/👎: count +1, 'Thanks for the feedback', one vote per
    person. The card's counts are updated for everyone in the conversation."""
    from django.db import IntegrityError

    from .models import TrafficLightRating, TrafficLightVote

    vote = "like" if payload["actions"][0]["action_id"] == "aidl_rate_like" else "dislike"
    message = payload.get("message") or {}
    message_ts = message.get("ts") or (payload.get("container") or {}).get("message_ts", "")
    slack_user = (payload.get("user") or {}).get("id", "")
    try:
        TrafficLightVote.objects.create(organization_id=str(org.pk), message_ts=message_ts,
                                        slack_user_id=slack_user, vote=vote)
    except IntegrityError:
        _reply(response_url, text="You've already rated this card — thanks!")
        return

    rating = TrafficLightRating.objects.first() or TrafficLightRating.objects.create()
    if vote == "like":
        rating.likes += 1
    else:
        rating.dislikes += 1
    rating.save()

    blocks = message.get("blocks") or []
    for block in blocks:
        if block.get("block_id") == "aidl_rate":
            block["elements"] = rating_blocks(rating.likes, rating.dislikes)[1]["elements"]
    channel = (payload.get("channel") or {}).get("id") or (payload.get("container") or {}).get("channel_id", "")
    if blocks and channel and message_ts:
        slack_client.slack_api("chat.update", slack_client.bot_token(org), json={
            "channel": channel, "ts": message_ts, "blocks": blocks, "text": message.get("text", "Traffic Light Check")})
    _reply(response_url, text="✓ Thanks for the feedback!" if vote == "like" else "✓ Feedback noted, thank you")


def _first_block(view: dict) -> str:
    for block in view.get("blocks") or []:
        if block.get("type") == "input":
            return block["block_id"]
    return "name"


@csrf_exempt
@require_POST
def slack_interactions(request):
    if not verify_slack_signature(request):
        return HttpResponse("invalid signature", status=401)
    if request.POST.get("command"):  # a slash command (/aidl) sent to this same Request URL
        return _slash_command(request.POST)
    try:
        payload = json.loads(request.POST.get("payload", "{}"))
    except ValueError:
        return HttpResponse(status=400)
    if payload.get("type") == "view_submission":
        return _handle_submission(payload)
    if payload.get("type") == "block_suggestion":  # the People search in Add your team (lists over 99)
        org, person = _person_here(payload)
        return JsonResponse({"options": slack_modals.people_options(org, payload.get("value", ""))
                             if slack_team.may_open(org, person) else []})
    if payload.get("type") != "block_actions":
        return HttpResponse(status=200)
    if (payload.get("view") or {}).get("type") == "home":
        payload = _from_home(payload)

    action = (payload.get("actions") or [{}])[0]
    if action.get("action_id") == admin_home.MORE:  # the Home tab's "More" menu stands for one of the buttons
        target, _, value = ((action.get("selected_option") or {}).get("value") or "").partition("|")
        if not target.startswith("aidl_"):
            return HttpResponse(status=200)
        action = {"action_id": target, "value": value}
        payload = {**payload, "actions": [action]}
    action_id = action.get("action_id", "")
    if action_id.startswith("aidl_link_"):
        return HttpResponse(status=200)  # plain link button — Slack opened the URL

    tab = action.get("value") or "home"
    response_url = payload.get("response_url", "")
    is_ephemeral = bool((payload.get("container") or {}).get("is_ephemeral"))

    # "I've read and accept" on the Highway Code / Traffic Light Check.
    if action_id.startswith("aidl_ack_"):
        org, member = _person_here(payload)
        if org is not None and member is not None:
            slack_modals.in_background(_acknowledge, org, member, payload, action.get("value", ""))
        return HttpResponse(status=200)

    # ☰ Menu on an employee's licence and awareness cards, and Share under the
    # licence. aidl_my_cards = My cards buttons on messages already sent or
    # scheduled (its value is the card's number, or "0").
    if action_id in ("aidl_employee_menu", "aidl_my_cards", "aidl_licence_share"):
        org, member = _person_here(payload)
        if org is not None and member is not None:
            value = action.get("value", "")
            if action_id == "aidl_licence_share":
                popup = employee_flow.share_view(member, org) if member.licence_number else None
            elif action_id == "aidl_my_cards":
                popup = employee_flow.menu_view(member, f"card|{value}" if value != "0" else "")
            else:
                popup = employee_flow.menu_view(member, value)
            if popup:
                slack_modals.in_background(_open_modal, org, payload.get("trigger_id", ""), popup)
        return HttpResponse(status=200)

    # "🛣 Request an app" in the employee's Menu (on top of it, so Cancel goes
    # back), or on an older message.
    if action_id == "aidl_app_request_open":
        org, _person = _person_here(payload)
        if org is not None:
            value = action.get("value", "")
            title = card_ack.card_title(value[5:]) if value.startswith("card|") else ""
            slack_modals.in_background(_open_modal, org, payload.get("trigger_id", ""), app_requests.request_view(title),
                                       push=_on_top(payload.get("view")))
        return HttpResponse(status=200)

    # ✅ Got it (card_ack.py) — on the cards and the reminder.
    if action_id == "aidl_card_ack":
        org, member = _person_here(payload)
        if org is not None and member is not None:
            slack_modals.in_background(_card_ack, org, member, payload, action)
        return HttpResponse(status=200)

    # The employee card flow (employee_flow.py): Let's go / I agree / Got it.
    # "Got it" on an awareness card from the AI policy (policy_awareness.py).
    if action_id == "aidl_paw_ack":
        org, member = _person_here(payload)
        if org is not None and member is not None:
            from .policy_awareness import acknowledge as paw_acknowledge

            container = payload.get("container") or {}
            slack_modals.in_background(paw_acknowledge, org, member, action.get("value", ""),
                                       container.get("channel_id", ""), container.get("message_ts", ""))
        return HttpResponse(status=200)

    # "Report a problem" and "Approved tools", on every employee card and in ☰ Menu.
    if action_id in ("aidl_report_open", "aidl_report_send", "aidl_tools_open"):
        org, member = _person_here(payload)
        if org is not None:
            slack_modals.in_background(_help_action, org, member, payload, action_id, action.get("value", ""))
        return HttpResponse(status=200)

    if action_id.startswith("aidl_flow_") or action_id == "aidl_quick_check":
        org, member = _person_here(payload)
        if org is not None and member is not None:
            container = payload.get("container") or {}
            channel = container.get("channel_id") or (payload.get("channel") or {}).get("id", "")
            ts = container.get("message_ts") or (payload.get("message") or {}).get("ts", "")
            slack_modals.in_background(employee_flow.advance, org, member, action_id, action.get("value", ""),
                                       channel, ts)
        return HttpResponse(status=200)

    # Add your team: the People selection changed ("Select all people").
    if ((payload.get("view") or {}).get("callback_id") == "aidl_add_people"
            and (action.get("block_id") or "").startswith("people")):
        slack_modals.in_background(_people_changed, payload, action)
        return HttpResponse(status=200)

    # Inside the policy-card popups: pick a topic, an answer changed, add
    # pasted tools, back to the topics.
    callback = (payload.get("view") or {}).get("callback_id")
    if callback in (policy_cards_slack.TOPICS, policy_cards_slack.CARD, policy_cards_slack.SENT) and (
            action_id.startswith("aidl_pc_") or callback == policy_cards_slack.CARD):
        slack_modals.in_background(_policy_action, payload, action)
        return HttpResponse(status=200)

    # User dashboard tabs (guide 10): swap the card shown in that message.
    if action_id.startswith("aidl_utab_"):
        org, member = _person_here(payload)
        if org is not None and member is not None:
            slack_modals.in_background(_switch_user_tab, org, member, payload, action.get("value") or "license")
        return HttpResponse(status=200)

    # User cards (guide 10.3 / 10.4) — for everyone in the workspace, not only admins.
    if action_id in ("aidl_hc_full", "aidl_rate_like", "aidl_rate_dislike"):
        org = _org_for_team(payload)
        if org is not None:
            if action_id == "aidl_hc_full":
                slack_modals.in_background(_open_modal, org, payload.get("trigger_id", ""),
                                           highway_code_full_view(org))
            else:
                slack_modals.in_background(_rate_traffic_light, org, payload, response_url)
        return HttpResponse(status=200)

    # Your team, Progress and the other programme popups (slack_team.py, slack_programme.py): admins, and for some of
    # them the department leads.
    if action_id in _PROGRAMME or action_id == "aidl_add_people" or (
            action_id == "aidl_member_remove" and callback in (slack_team.TEAM, slack_team.PERSON)):
        slack_modals.in_background(_programme_action, _BaseUrl(request.build_absolute_uri("/")), payload, action,
                                   action_id)
        return HttpResponse(status=200)

    # Admin buttons: answer Slack at once (it allows 3 seconds, and building
    # the Admin Center from the database can take longer), then do the work.
    slack_modals.in_background(_admin_action, _BaseUrl(request.build_absolute_uri("/")), payload, action,
                               action_id, tab, response_url, is_ephemeral)
    return HttpResponse(status=200)


def _help_action(org, member, payload: dict, action_id: str, value: str) -> None:
    view_id = (payload.get("view") or {}).get("id", "")
    if action_id != "aidl_report_send":
        popup = employee_flow.tools_view(org) if action_id == "aidl_tools_open" else employee_flow.report_view(org)
        _open_modal(org, payload.get("trigger_id", ""), popup, push=_on_top(payload.get("view")))
        return
    try:
        problem_reports.report(org, member, value)
    except ValueError:
        return
    if view_id:
        slack_client.slack_api("views.update", slack_client.bot_token(org), json={
            "view_id": view_id, "view": employee_flow.report_view(org, value)})
    admin_home.refresh_homes(org)


# Who may use each programme button: "team" = manages the team or leads a department, "progress" = any admin or a
# lead, "admin" = any admin, else the permission's name in light_admin_context().
_PROGRAMME = {
    **dict.fromkeys(("aidl_team_open", "aidl_team_dept", "aidl_team_clear", "aidl_team_prev", "aidl_team_next",
                     "aidl_person_open"), "team"),
    **dict.fromkeys(("aidl_progress_open", "aidl_progress_dept", "aidl_stage_open", "aidl_stage_prev", "aidl_stage_next",
                     "aidl_report_close"), "progress"),
    "aidl_team_remind": "remind",
    "aidl_times_open": "can_team", "aidl_departments_open": "can_team",
    "aidl_edition": "can_policy", "aidl_tl_open": "can_approve_cards",
    "aidl_plan_cards_open": "admin", "aidl_cards_job": "admin", "aidl_library_open": "admin",
}


def _may_use(org, user, need: str) -> bool:
    if user.role != AIDLUser.Role.ADMIN:
        return need in ("team", "progress", "remind") and bool(programme.leads(user))
    if need in ("admin", "progress"):
        return True
    if need == "team":
        return slack_team.may_open(org, user)
    return light_admin_context(user)["can_send" if need == "remind" else need]


def _programme_action(request, payload: dict, action: dict, action_id: str) -> None:
    """A button of the programme popups (run after Slack has had its 200)."""
    org, user = _person_here(payload)
    response_url = payload.get("response_url", "")
    if user is None:
        _reply(response_url, text=f"Sign in to AIDL with Slack first: {settings.FRONTEND_URL.rstrip('/')}/home")
        return
    trigger_id = payload.get("trigger_id", "")
    view = payload.get("view") or {}
    if not _may_use(org, user, _PROGRAMME.get(action_id, "team")):
        if user.role != AIDLUser.Role.ADMIN:
            _reply(response_url, text="The AIDL Admin Center is only available to AIDL admins.")
        elif trigger_id:
            _preopen(org, trigger_id, _POPUP_TITLES.get(action_id, "AIDL"), push=_on_top(view))
            _finish_preopen(org, trigger_id)
        return
    title = _POPUP_TITLES.get(action_id)
    if trigger_id and title:
        _preopen(org, trigger_id, title, push=_on_top(view))
    try:
        _programme_popup(request, org, user, payload, action, action_id, view)
    finally:
        if trigger_id:
            _finish_preopen(org, trigger_id, "AIDL couldn't open this. Please try again.")


def _programme_popup(request, org, user, payload: dict, action: dict, action_id: str, view: dict) -> None:
    value = action.get("value") or (action.get("selected_option") or {}).get("value", "")
    meta = {"channel_id": (payload.get("channel") or {}).get("id") or org.slack_channel_id,
            **slack_programme.meta_of(view)}
    trigger_id, view_id = payload.get("trigger_id", ""), view.get("id", "")

    def show(popup: dict) -> None:
        _open_modal(org, trigger_id, popup, push=_on_top(payload.get("view")))

    def redraw(popup: dict, target: str = "") -> None:
        result = slack_client.slack_api("views.update", slack_client.bot_token(org),
                                        json={"view_id": target or view_id, "view": popup})
        if not result.get("ok"):
            logger.warning("views.update %s: %s %s", action_id, result.get("error"), result.get("response_metadata"))

    def progress(settings_: dict, notice: str = "") -> dict:
        return slack_programme.progress_view(org, user, settings_, notice=notice, can_remind=_may_use(org, user, "remind"),
                                             record_url=_private_link(request, user, "record"))

    if action_id == "aidl_team_open":
        show(slack_team.team_view(org, user, meta))
    elif action_id in ("aidl_team_dept", "aidl_team_clear", "aidl_team_prev", "aidl_team_next"):
        redraw(slack_team.team_view(org, user, slack_team.turn(meta, action_id, value)))
    elif action_id == "aidl_person_open":
        person = slack_team.find(org, user, value)
        if person is None:
            redraw(slack_team.team_view(org, user, meta, "This person isn't on your team any more."))
            _finish_preopen(org, trigger_id, "This person isn't on your team any more.")
        else:
            show(slack_team.person_view(org, user, person, meta))
    elif action_id == "aidl_member_remove":
        from .admin_people import remove_member

        done, message = remove_member(org, user, value)
        redraw(slack_team.message_view(message if done else f"⚠️ {message}", meta))
        if done:
            if view.get("previous_view_id"):
                redraw(slack_team.team_view(org, user, meta), view["previous_view_id"])
            admin_home.refresh(org)
    elif action_id == "aidl_add_people":
        from .plans import usage

        show(slack_modals.add_people_view({"channel_id": meta["channel_id"]}, {"plan": usage(org)},
                                          slack_modals.workspace_members(org)))
    elif action_id == "aidl_times_open":
        show(slack_team.times_view(org, meta))
    elif action_id == "aidl_departments_open":
        show(slack_team.departments_view(org, meta))
    elif action_id == "aidl_tl_open":
        show(slack_programme.lights_view(org, meta, _plans_url(user)))
    elif action_id == "aidl_plan_cards_open":
        show(slack_programme.cards_view(org, meta))
    elif action_id == "aidl_cards_job":
        redraw(slack_programme.cards_view(org, meta, value))
    elif action_id == "aidl_library_open":
        show(slack_programme.library_view(org, meta))
    elif action_id == "aidl_progress_open":
        show(progress(meta))
    elif action_id == "aidl_progress_dept":
        redraw(progress({**meta, "dept": "" if value == slack_programme.ALL else value}))
    elif action_id == "aidl_stage_open":
        show(slack_programme.stage_view(org, user, value, meta))
    elif action_id in ("aidl_stage_prev", "aidl_stage_next"):
        key, page = slack_programme.meta_page(value)
        redraw(slack_programme.stage_view(org, user, key, meta, page))
    elif action_id == "aidl_report_close":
        problem_reports.close(org, user, value)
        redraw(progress(meta))
        admin_home.refresh_homes(org)
    elif action_id == "aidl_team_remind":
        redraw(progress(meta, "⏳ Sending the reminders…"))
        sent, total = employee_flow.remind_everyone(org, slack_programme.to_remind(org, user, meta))
        redraw(progress(meta, f"🔔 Reminder sent to {sent} of {total} people who haven't finished yet."))
    elif action_id == "aidl_edition":
        try:
            if value not in (editions.COMPANY, editions.HOSPITAL):
                raise ValueError("Choose an edition from the list.")
            editions.set_sector(org, value)
        except ValueError as exc:
            _reply(payload.get("response_url", ""), text=str(exc))
        publish_admin_center(org, user)


def _plans_url(user) -> str:
    """This admin's private link to the plans page; "" when they can't change the plan."""
    if not light_admin_context(user)["can_billing"] or billing.on_promo(get_organization_for_user(user)):
        return ""
    return f"{settings.FRONTEND_URL.rstrip('/')}/plans?token={create_access_token(user)}"


def _may_review_assigned(org, user, action: dict, action_id: str) -> bool:
    """Without the Approve cards permission: only the cards another admin
    asked this admin to approve (approve / skip / preview them)."""
    keys = card_approval.assigned_keys(org, user)
    if not keys:
        return False
    value = action.get("value") or (action.get("selected_option") or {}).get("value", "")
    if action_id == "aidl_cards_review" or action_id == "aidl_crv_preview":
        return True
    if action_id == "aidl_crv_approve_paw" or (action_id == "aidl_crv_preview_approve" and value.startswith("paw|")):
        return f"paw:{value.split('|', 1)[-1]}" in keys
    if action_id in ("aidl_crv_card", "aidl_crv_preview_approve"):
        act, no = value.split("|", 1) if "|" in value else ("approve", value)
        return act in ("approve", "skip", "preview") and f"pkg:{no}" in keys
    return False


def _card_review_action(org, user, payload: dict, action: dict, action_id: str, *, full: bool = True) -> None:
    """Review & approve cards popup (card_review_slack.py). `full` = has the
    Approve cards permission; otherwise only the cards assigned to them."""
    view = payload.get("view") or {}
    meta = json.loads(view.get("private_metadata") or "{}") if view.get("callback_id") == card_review_slack.CALLBACK else {}
    month = int(meta.get("month") or 1)
    value = action.get("value") or (action.get("selected_option") or {}).get("value", "")
    token = slack_client.bot_token(org)
    mine = bool(meta.get("mine")) or not full

    def popup(notice: str = "", at_month: int | None = None) -> dict:
        if mine:
            return card_review_slack.mine_view(org, user, notice)
        return card_review_slack.review_view(org, at_month or month, notice)

    def redraw(notice: str = "", view_id: str = "", at_month: int | None = None) -> None:
        target = view_id or (view.get("id") if view.get("callback_id") == card_review_slack.CALLBACK else "")
        if target:
            result = slack_client.slack_api("views.update", token, json={"view_id": target,
                                                                          "view": popup(notice, at_month)})
            if not result.get("ok"):
                logger.warning("Approve cards views.update failed: %s %s", result.get("error"),
                               result.get("response_metadata"))

    if action_id == "aidl_cards_review":
        from .card_image import onboarding_kinds, warm

        warm(org, [k for item in card_approval.ONBOARDING for k in onboarding_kinds(org, item)])  # fast previews
        mine = mine or value == "mine"
        _open_modal(org, payload.get("trigger_id", ""), popup(at_month=int(value) if str(value).isdigit() else 1),
                    push=_on_top(view))
        return
    if full and (action_id == "aidl_crv_assign" or (action_id == "aidl_crv_card" and value.startswith("assign|"))):
        what = value.split("|", 1)[1] if value.startswith("assign|") else value
        _open_modal(org, payload.get("trigger_id", ""), card_review_slack.assign_view(org, user, what), push=_on_top(view))
        return
    if action_id.startswith("aidl_crv_month"):  # aidl_crv_month = popups opened before the buttons got their own ids
        redraw(at_month=int(value))
        return
    if action_id == "aidl_crv_preview" or (action_id == "aidl_crv_card" and value.startswith("preview|")):
        what = value if action_id == "aidl_crv_preview" else value.split("|", 1)[1]
        _open_modal(org, payload.get("trigger_id", ""), card_review_slack.preview_view(org, what), push=_on_top(view))
        return

    summary, notice, onboarding_item = "", "", ""
    if action_id == "aidl_crv_approve_paw" or (action_id == "aidl_crv_preview_approve" and value.startswith("paw|")):
        from .policy_awareness import by_id, send_to_licensed

        card_id = value.split("|", 1)[-1]
        if card_approval.approve_policy_awareness(org, card_id, user):
            title = (by_id(card_id) or {}).get("title", card_id)
            summary, notice = f"approved the awareness card *{title}*.", f"✅ *{title}* approved."
            slack_modals.in_background(send_to_licensed, org.pk)
    elif action_id == "aidl_crv_approve_onb" or (action_id == "aidl_crv_preview_approve" and value.startswith("onb|")):
        onboarding_item = value.split("|", 1)[-1]
        if card_approval.approve_onboarding(org, onboarding_item, user):
            label = card_approval.ONBOARDING_LABEL[onboarding_item]
            summary, notice = f"approved {label}.", f"✅ {label} approved."
    elif action_id == "aidl_crv_approve_all":
        n = card_approval.approve_waiting(org, user)
        summary, notice = f"approved {n} awareness cards.", f"✅ {n} cards approved."
    elif action_id == "aidl_crv_approve_month":
        n = card_approval.approve_waiting(org, user, month=int(value))
        summary, notice = f"approved {n} awareness cards (month {value}).", f"✅ {n} cards approved."
    elif action_id == "aidl_crv_approve_list":
        n = card_approval.approve(org, [no for no in value.split(",") if no], user)
        summary, notice = f"approved {n} awareness cards.", f"✅ {n} cards approved."
    elif action_id in ("aidl_crv_card", "aidl_crv_preview_approve"):
        act, no = value.split("|", 1) if "|" in value else ("approve", value)
        from .plans import card_by_no

        title = (card_by_no(no) or {}).get("title", no)
        if act == "approve":
            card_approval.approve(org, [no], user)
            summary, notice = f"approved the card *{title}*.", f"✅ *{title}* approved."
        elif act == "skip":
            card_approval.skip(org, no, user)
            summary, notice = f"skipped the card *{title}*.", f"⏭ *{title}* skipped — it won't be sent."
        elif act == "unskip":
            card_approval.unskip(org, no, user)
            notice = f"↩️ *{title}* is waiting for approval again."
        elif act == "swap":
            new = card_approval.swap(org, no, user)
            if new is None:
                notice = f"⚠️ No other unused card in *{title}*'s topic — skip it instead."
            else:
                summary = f"swapped *{title}* for *{new['title']}*."
                notice = f"🔄 *{title}* swapped for *{new['title']}* — approve the new card."
    else:
        return

    if action_id == "aidl_crv_preview_approve":  # inside the preview popup: refresh it and the list under it
        slack_client.slack_api("views.update", token, json={
            "view_id": view.get("id", ""), "view": card_review_slack.preview_view(org, value)})
        redraw(notice, view_id=view.get("previous_view_id") or "")
    elif action_id == "aidl_crv_approve_list" and not view.get("id"):  # from the reminder DM
        _reply(payload.get("response_url", ""), text=notice)
    else:
        redraw(notice)
    if onboarding_item and summary:
        employee_flow.post_waiting_cards(org, onboarding_item)
    if summary:
        card_approval.after_change(org, user, summary)


def _card_ack(org, member, payload: dict, action: dict) -> None:
    container = payload.get("container") or {}
    card_ack.acknowledge(org, member, action.get("value", ""),
                         container.get("channel_id") or (payload.get("channel") or {}).get("id", ""),
                         container.get("message_ts") or (payload.get("message") or {}).get("ts", ""),
                         from_reminder=action.get("block_id") == "aidl_nudge")


class _BaseUrl:
    """Stands in for the request in the background: _private_link only needs
    the site's base URL."""

    def __init__(self, base: str):
        self.base = base

    def build_absolute_uri(self, path: str = "/") -> str:
        return self.base.rstrip("/") + path


def _admin_action(request, payload: dict, action: dict, action_id: str, tab: str,
                  response_url: str, is_ephemeral: bool) -> None:
    """Admin Center button clicks (run after Slack has had its 200)."""
    user = _admin_for(payload)
    if user is None:
        _reply(
            response_url,
            text=f"Sign in to AIDL with Slack first: {settings.FRONTEND_URL.rstrip('/')}/home",
        )
        return HttpResponse(status=200)
    if user.role != AIDLUser.Role.ADMIN:
        _reply(response_url, text="The AIDL Admin Center is only available to AIDL admins.")
        return HttpResponse(status=200)

    trigger_id = payload.get("trigger_id", "")
    org = get_organization_for_user(user)
    if org is not None and org.slack_team_id and not user.microsoft_id.startswith(f"slack:{org.slack_team_id}:"):
        _reply(response_url, text="Your AIDL account belongs to another workspace.")
        return HttpResponse(status=200)
    picked = (action.get("selected_option") or {}).get("value", "")
    title = _POPUP_TITLES.get(action_id) or ("Preview" if action_id == "aidl_crv_card" and picked.startswith("preview|")
                                             else "")
    if org is not None and trigger_id and title:
        _preopen(org, trigger_id, title, push=_on_top(payload.get("view")))
    try:
        _admin_action_body(request, payload, action, action_id, tab, response_url, is_ephemeral, user, org)
    finally:
        if org is not None and trigger_id:
            _finish_preopen(org, trigger_id)


def _admin_action_body(request, payload: dict, action: dict, action_id: str, tab: str,
                       response_url: str, is_ephemeral: bool, user, org) -> None:
    d = build_admin_cards_context(user)

    # Button inside an open modal: view one card.
    if action_id == "aidl_card_view" and org is not None:
        meta = json.loads((payload.get("view") or {}).get("private_metadata") or "{}")
        card = next((c for c in d["cards"] if c["id"] == action.get("value")), None)
        if card is not None:
            _open_modal(org, payload.get("trigger_id", ""),
                                       slack_modals.card_view(d, card, meta), push=_on_top(payload.get("view")))
        return HttpResponse(status=200)

    # Remove buttons in the Add Admin and Remove people popups.
    if action_id in ("aidl_admin_remove", "aidl_member_remove") and org is not None:
        view = payload.get("view") or {}
        slack_modals.in_background(_remove_person, org, user, action_id, action.get("value", ""),
                                   view.get("id", ""), view.get("private_metadata") or "{}")
        return HttpResponse(status=200)

    # Upload your own AUP (Advanced): the file popup, and the cards' review.
    if org is not None and d["can_policy"] and action_id in ("aidl_aup_upload_open", "aidl_aup_upload_review"):
        in_modal = _on_top(payload.get("view"))
        meta = {"channel_id": (payload.get("channel") or {}).get("id") or org.slack_channel_id}
        if action_id == "aidl_aup_upload_open":
            view = aup_upload_slack.upload_view(org, meta) if aup_upload.can_upload(org) else \
                aup_upload_slack.review_view(org, None, notice="Uploading your own AUP is part of the Basic and Advanced plans.")
        else:
            view = aup_upload_slack.review_view(org, aup_upload.latest(org))
        _open_modal(org, payload.get("trigger_id", ""), view, push=in_modal)
        return HttpResponse(status=200)

    # Your AI policy: add a policy card (the company questions the first
    # time), your regulators, change country / industry.
    if org is not None and d["can_policy"] and (
            action_id in ("aidl_policy_open", "aidl_policy_topic", "aidl_regulators_open", "aidl_laws_open", "aidl_company_open")
            or (action_id in ("aidl_aup_view", "aidl_aup_send") and not aup_store.is_complete(org))):
        meta = {"channel_id": (payload.get("channel") or {}).get("id") or org.slack_channel_id}
        in_modal = _on_top(payload.get("view"))
        if action_id == "aidl_company_open":
            view = policy_cards_slack.company_view(org, meta, then="regulators")
        elif action_id in ("aidl_regulators_open", "aidl_laws_open"):  # laws: older messages
            view = (policy_cards_slack.regulators_view(org, meta) if aup_store.company(org)
                    else policy_cards_slack.company_view(org, meta, then="regulators"))
        elif action_id == "aidl_policy_topic":  # straight to the card that needs something
            view = policy_cards_slack.action(org, {"private_metadata": json.dumps(meta)}, "aidl_pc_pick",
                                             action.get("value", ""), "", _plans_url(user))
        else:
            view = policy_cards_slack.open_view(org, meta)
        _open_modal(org, payload.get("trigger_id", ""), view, push=in_modal)
        return HttpResponse(status=200)

    in_modal = _on_top(payload.get("view"))
    if action_id == "aidl_aup_view":
        if org is not None:  # from the AUP-ready popup it opens on top of it
            _open_modal(org, payload.get("trigger_id", ""), aup_slack.view_modal(org), push=in_modal)
        return HttpResponse(status=200)

    # Setup steps (admin_setup.py).
    if org is not None and action_id in ("aidl_aup_send", "aidl_send_item", "aidl_remind_item"):
        item = "flow" if action_id == "aidl_aup_send" else action.get("value", "")
        item = "flow" if item == "aup" else item  # older buttons: the policy now goes card by card
        if item in admin_setup.ITEMS + ("flow",) and d["can_send"]:
            _send_or_remind(org, user, item, remind=action_id == "aidl_remind_item",
                            response_url=response_url, view_id=(payload.get("view") or {}).get("id", ""))
        return HttpResponse(status=200)

    # Internal testing access: once a code is redeemed (plans page only), its schedule is changed here.
    if org is not None and action_id == "aidl_promo_schedule" and d["can_billing"]:
        _open_modal(org, payload.get("trigger_id", ""),
                    slack_promo.schedule_view(org) if billing.on_promo(org) else slack_promo.closed_view())
        return HttpResponse(status=200)

    # Upgrade plan: a private link (only this admin sees it) to the plans page
    # on the website, signed in with a short-lived AIDL token.
    if org is not None and action_id == "aidl_upgrade":
        if not d["can_billing"]:
            _reply(response_url, text="Only the master admin, or admins allowed to manage the plan, can upgrade.")
            return HttpResponse(status=200)
        if billing.on_promo(org):  # an Admin Center card from before the code was entered
            _reply(response_url, text="This organization has internal testing access, so no payment is needed. "
                                      "Use ⚙️ Change schedule in the Admin Center.")
            return HttpResponse(status=200)
        url = f"{settings.FRONTEND_URL.rstrip('/')}/plans?token={create_access_token(user)}"
        _reply(response_url, text="Open the plans page to upgrade", blocks=[
            {"type": "section", "text": {"type": "mrkdwn", "text":
                "⬆️ *Upgrade your AIDL plan* — compare plans, pick your topics and preview the cards you'll get. "
                "This link is only for you and expires soon."},
             "accessory": {"type": "button", "text": {"type": "plain_text", "text": "Open plans page"},
                           "url": url, "action_id": "aidl_link_plans", "style": "primary"}}])
        return HttpResponse(status=200)

    if org is not None and action_id == "aidl_delete_request":
        if not d.get("is_primary"):
            _reply(response_url, text="Only the master admin can remove AIDL.")
            return HttpResponse(status=200)
        _open_modal(org, payload.get("trigger_id", ""), org_deletion_slack.confirm_view(org))
        return HttpResponse(status=200)

    if org is not None and action_id == "aidl_delete_cancel":
        if not d.get("is_primary"):
            _reply(response_url, text="Only the master admin can cancel the removal.")
            return HttpResponse(status=200)
        req = org_deletion.cancel_deletion(org, user)
        if req:
            org_deletion.notify_cancel(req)
            view_id = (payload.get("view") or {}).get("id", "")
            if view_id:
                slack_client.slack_api("views.update", slack_client.bot_token(org),
                                       json={"view_id": view_id, "view": org_deletion_slack.cancelled_view()})
            publish_admin_center(org, user)
        return HttpResponse(status=200)

    if org is not None and action_id == "aidl_admin_edit" and d["can_admins"]:
        target = next((a for a in d.get("admins") or [] if a["id"] == action.get("value") and not a["primary"]), None)
        if target is not None:
            _open_modal(org, payload.get("trigger_id", ""), slack_modals.edit_admin_view(d, target, {}),
                        push=_on_top(payload.get("view")))
        return HttpResponse(status=200)

    if org is not None and action_id == "aidl_logo_open" and d["can_admins"] and org.plan == "trial":
        _reply(response_url, text="🖼️ The company logo on cards and licences comes with the Basic and Advanced "
                                  "plans — use ⬆️ Upgrade plan.")
        return HttpResponse(status=200)

    if org is not None and action_id == "aidl_logo_open" and d["can_admins"]:
        meta = {"channel_id": (payload.get("channel") or {}).get("id") or org.slack_channel_id}
        _open_modal(org, payload.get("trigger_id", ""), slack_modals.logo_view(org, meta))
        return HttpResponse(status=200)

    if org is not None and action_id == "aidl_setup_skip" and d["can_admins"]:
        admin_setup.update(org, **{f"{action.get('value', 'admins')}_step": "skipped"})
        publish_admin_center(org, user)
        if is_ephemeral:
            _reply(response_url, text=admin_card_text(d),
                   blocks=admin_card_blocks(build_admin_cards_context(user), "home"), replace=True)
        return HttpResponse(status=200)

    if action_id in ("aidl_team_manage", "aidl_team_progress"):  # the second: Admin Center messages sent before
        if org is not None:
            _open_modal(org, payload.get("trigger_id", ""), slack_modals.team_remove_view(org), push=in_modal)
        return HttpResponse(status=200)

    if action_id == "aidl_aup_remind":
        if org is not None:
            slack_modals.in_background(_send_aup_reminders, org, user, response_url)
        return HttpResponse(status=200)

    # The paid extra reference cards and card requests are gone; older buttons open Card approval.
    if action_id in ("aidl_open_cards", "aidl_tab_cards", "aidl_card_new"):
        action_id, action = "aidl_cards_review", {**action, "value": "1"}
    if org is not None and (action_id == "aidl_cards_review" or action_id.startswith("aidl_crv_")):
        if not d.get("can_approve_cards") and not _may_review_assigned(org, user, action, action_id):
            _reply(response_url, text="Approving cards needs the *Approve cards* permission — ask your master admin.")
            return HttpResponse(status=200)
        _card_review_action(org, user, payload, action, action_id, full=bool(d.get("can_approve_cards")))
        return HttpResponse(status=200)

    if org is not None and action_id == "aidl_ack_alerts":
        meta = {"channel_id": (payload.get("channel") or {}).get("id") or org.slack_channel_id}
        _open_modal(org, payload.get("trigger_id", ""), card_ack.alerts_view(org, user, meta))
        return HttpResponse(status=200)

    if org is not None and action_id == "aidl_ack_remind":
        done = card_ack.remind_person(org, user, action.get("value", ""))
        _reply(response_url, text="⏰ Reminder sent." if done else "They've caught up — nothing to remind.")
        publish_admin_center(org, user)
        return HttpResponse(status=200)

    if org is not None and action_id.startswith("aidl_appreq_"):
        if not d.get("can_apps"):
            _reply(response_url, text="Approving apps needs the *Approve Apps* permission.")
            return HttpResponse(status=200)
        req = app_requests.get(org, action.get("value", ""))
        if req is None:
            return HttpResponse(status=200)
        if action_id == "aidl_appreq_approve":
            app_requests.approve(org, req, user)
        elif req.status == req.Status.PENDING:
            kind = app_requests.REJECT if action_id == "aidl_appreq_reject" else app_requests.INFO
            _open_modal(org, payload.get("trigger_id", ""), app_requests.reason_view(req, kind))
        return HttpResponse(status=200)

    if tab not in d["tabs"]:
        _reply(response_url, text="Your admin permissions don't include that tab.")
        return HttpResponse(status=200)

    # Export Coverage CSV: report in a modal + the CSV file by DM (guide 8.1).
    if action_id == "aidl_open_home" and org is not None:
        download_url = _private_link(request, user, "csv")
        _open_coverage(org, payload.get("trigger_id", ""),
                                   (payload.get("user") or {}).get("id", ""), download_url)
        return HttpResponse(status=200)

    # Card form buttons ("Send Admin Invite", "Issue License", ...) open a modal.
    if action_id.startswith("aidl_open_") and tab != "home" and org is not None:
        meta = {"channel_id": (payload.get("channel") or {}).get("id") or org.slack_channel_id}
        view = slack_modals.view_for_tab(tab, d, meta)
        if view is not None:
            _open_modal(org, payload.get("trigger_id", ""), view, push=in_modal)
        return HttpResponse(status=200)

    if tab == "home":
        # Old messages still have a Home button. Private copies of the Admin
        # Center never update, so point to the live message instead (and
        # replace a stale copy if the click came from one).
        publish_admin_center(org, user)
        if org is not None and admin_home.home_confirmed(org):
            where = "on the AIDL app's *Home* tab (AIDL in your Slack sidebar → Home)"
        else:
            where = "the *AIDL Admin Center* message from AIDL in this channel"
        _reply(response_url, replace=is_ephemeral,
               text=f"👆 Your Admin Center is {where} — it's kept up to date as you complete each step.")
        return HttpResponse(status=200)
    blocks = admin_card_blocks(d, tab, open_url=_private_link(request, user, tab))
    _reply(response_url, text=admin_card_text(d), blocks=blocks, replace=is_ephemeral)
    return HttpResponse(status=200)
