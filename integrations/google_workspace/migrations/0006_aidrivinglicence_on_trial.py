"""Our own company aidrivinglicence.ai uses Google Workspace on the Trial plan, not Enterprise.

0005 kept Enterprise for it (the plan its shared Classroom company had). Now:
  - no Workspace company yet: forget the saved Enterprise, so the first sign-up creates a Trial company;
  - Workspace company already there: put it on Trial. If its programme has already started, the 7-day
    Trial clock starts now (an Enterprise company never had one).
"""

import json
from datetime import timedelta

from django.db import migrations
from django.utils import timezone

DOMAIN = "aidrivinglicence.ai"
TRIAL_DAYS = 7


def to_trial(apps, schema_editor):
    WorkspaceDomain = apps.get_model("google_workspace", "WorkspaceDomain")
    Organization = apps.get_model("api", "Organization")

    row = WorkspaceDomain.objects.filter(domain=DOMAIN).first()
    if row is None:
        return
    if not row.organization_id:
        row.start_plan = ""
        row.save(update_fields=["start_plan"])
        return

    org = Organization.objects.filter(pk=row.organization_id).first()
    if org is None:
        return
    org.plan = "trial"
    try:
        billing = json.loads(org.billing or "{}")
    except ValueError:
        billing = {}
    try:
        started = bool(json.loads(org.setup_state or "{}").get("flow_started"))
    except ValueError:
        started = False
    if started and not (billing.get("trial") or {}).get("started_at"):
        now = timezone.now()
        billing["trial"] = {"started_at": now.isoformat(), "ends_at": (now + timedelta(days=TRIAL_DAYS)).isoformat()}
        org.billing = json.dumps(billing, ensure_ascii=False)
    org.save(update_fields=["plan", "billing", "updated_at"])


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0039_teams_bot'),
        ('google_workspace', '0005_split_from_classroom'),
    ]

    operations = [
        migrations.RunPython(to_trial, migrations.RunPython.noop),
    ]
