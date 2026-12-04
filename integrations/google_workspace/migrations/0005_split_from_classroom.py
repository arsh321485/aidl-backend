"""Google Workspace and Google Classroom become separate AIDL spaces.

Until now a domain had ONE AIDL organization for both (google_classroom.GoogleWorkspace "domain:<d>"),
and both used the person id "google:<sub>". From now on Workspace has its own domain link
(WorkspaceDomain) and its own person id ("gworkspace:<sub>"):

  - An organization Google Classroom uses (classes, school setup, Classroom accounts) stays Classroom's.
    Workspace starts fresh for that domain: its Workspace-only records go, and people who joined it
    through Workspace leave it (with their progress), so the next Workspace sign-up creates a new
    company where the admin approves, chooses the AI policy and starts again.
  - A Workspace-only organization keeps everything; its domain link moves to WorkspaceDomain.
"""

from django.db import migrations

PROGRESS_FIELDS = {
    "slack_onboarded_at": None, "licence_issued": False, "licence_number": "", "licence_issued_at": None,
    "licence_expires_at": None, "avatar_data": "", "avatar_config": "", "avatar_url": "", "avatar_changed_at": None,
    "aup_signed": False, "aup_signed_at": None,
}


def split(apps, schema_editor):
    User = apps.get_model("api", "AIDLUser")
    Acknowledgement = apps.get_model("api", "Acknowledgement")
    ClassroomDomain = apps.get_model("google_classroom", "GoogleWorkspace")
    WorkspaceDomain = apps.get_model("google_workspace", "WorkspaceDomain")
    WorkspaceMember = apps.get_model("google_workspace", "WorkspaceMember")
    WorkspaceInvite = apps.get_model("google_workspace", "WorkspaceInvite")

    classroom = set(User.objects.filter(provider="google_classroom").exclude(organization_id="")
                    .values_list("organization_id", flat=True))
    for name in ("GoogleCourse", "AidlClass", "SchoolSetup", "SchoolDirectory"):
        classroom |= set(apps.get_model("google_classroom", name).objects.values_list("organization_id", flat=True))

    Organization = apps.get_model("api", "Organization")
    used_by_workspace = (set(WorkspaceMember.objects.values_list("organization_id", flat=True))
                         | set(WorkspaceInvite.objects.values_list("organization_id", flat=True))
                         | set(User.objects.filter(provider="google_workspace").values_list("organization_id", flat=True)))

    for row in list(ClassroomDomain.objects.filter(key__startswith="domain:")):
        domain = row.key.removeprefix("domain:")
        if row.organization_id in classroom:
            # Classroom's company; Workspace starts a new one, on the plan the shared company had.
            shared = Organization.objects.filter(pk=row.organization_id).first()
            if row.organization_id in used_by_workspace and shared is not None and shared.plan != "trial":
                WorkspaceDomain.objects.get_or_create(domain=domain, defaults={"start_plan": shared.plan})
            continue
        WorkspaceDomain.objects.update_or_create(domain=domain, defaults={"organization_id": row.organization_id})
        row.delete()

    for user in list(User.objects.filter(provider="google_workspace", microsoft_id__startswith="google:")):
        user.microsoft_id = "gworkspace:" + user.microsoft_id.removeprefix("google:")
        if user.organization_id in classroom:
            Acknowledgement.objects.filter(user_id=str(user.pk), organization_id=user.organization_id).delete()
            user.organization_id, user.organization_name, user.role = "", "", "learner"
            for field, value in PROGRESS_FIELDS.items():
                setattr(user, field, value)
        user.save()

    WorkspaceMember.objects.filter(organization_id__in=classroom).delete()
    WorkspaceInvite.objects.filter(organization_id__in=classroom).delete()
    WorkspaceDomain.objects.get_or_create(domain=SPLIT_DONE)  # split.ensure() won't run it again


SPLIT_DONE = "#split-from-classroom"  # marker row: not a real domain, never looked up by sign-in


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0039_teams_bot'),
        ('google_classroom', '0010_schoolsetup'),
        ('google_workspace', '0004_workspace_domain_apart_from_classroom'),
    ]

    operations = [
        migrations.RunPython(split, migrations.RunPython.noop),
    ]
