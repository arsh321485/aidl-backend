from django.db import models


class Item(models.Model):
    """Sample MongoDB-backed model."""

    name = models.CharField(max_length=200)
    description = models.TextField(blank=True, default="")
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return self.name


class Organization(models.Model):
    """Tenant / company running AIDL Admin Center."""

    name = models.CharField(max_length=255)
    slug = models.CharField(max_length=128, blank=True, default="", unique=True)
    teams_team_id = models.CharField(max_length=128, blank=True, default="")
    # Microsoft tenant id — one tenant always maps to one organization.
    ms_tenant_id = models.CharField(max_length=64, blank=True, default="", db_index=True)
    # Slack workspace (team) id — set on the first Slack organization login so
    # the same workspace always maps to the same organization.
    slack_team_id = models.CharField(max_length=32, blank=True, default="", db_index=True)
    # "Add to Slack" install: bot token (encrypted, see slack_client.py), the
    # #aidl channel and the Admin Center message posted in it.
    slack_bot_token = models.TextField(blank=True, default="")
    slack_bot_user_id = models.CharField(max_length=32, blank=True, default="")
    slack_channel_id = models.CharField(max_length=32, blank=True, default="")
    slack_home_message_ts = models.CharField(max_length=32, blank=True, default="")
    # The 8 policy answers from signup (JSON: question id → chosen option),
    # see org_policy.py. Empty until the questions are answered.
    policy_answers = models.TextField(blank=True, default="")
    teams_welcome_channel_id = models.CharField(max_length=255, blank=True, default="")
    teams_welcome_message_id = models.CharField(max_length=255, blank=True, default="")
    # Captured from the bot's conversationUpdate/installationUpdate activity
    # once it's added to this org's Team — lets the backend post the Admin
    # Center card via the Bot Framework Connector (a real bot conversation)
    # instead of Graph, so Action.Execute/task-fetch invokes on it work.
    bot_service_url = models.CharField(max_length=255, blank=True, default="")
    bot_tenant_id = models.CharField(max_length=128, blank=True, default="")
    seats_purchased = models.IntegerField(default=50)
    # AIDL plan (plans.py): "trial" = Default package, 5 users; "basic" =
    # Basic package, seats_purchased users.
    plan = models.CharField(max_length=16, default="trial")
    # The admin who connected AIDL (first Slack sign-in) — the "first admin":
    # only they see Add Admin and can remove admins. Empty → oldest admin.
    owner_user_id = models.CharField(max_length=64, blank=True, default="")
    # Step-by-step setup progress (admin_setup.py), JSON: which learning cards
    # were sent, skipped steps, who was asked to create the AUP.
    setup_state = models.TextField(blank=True, default="")
    # The AUP built from the question bank (aup_store.py): draft + published.
    aup_data = models.TextField(blank=True, default="")
    # Plan choices (plans.py / billing.py), JSON: topics picked per plan,
    # Advanced delivery schedule, a pending upgrade and the history.
    billing = models.TextField(blank=True, default="")
    # Company logo (PNG, base64) uploaded in the Slack Admin Center — shown on
    # the licence image as the header logo and a faint watermark.
    logo_data = models.TextField(blank=True, default="")
    # Which edition this customer uses (editions.py): "company", "hospital" or "school".
    sector = models.CharField(max_length=16, default="company")
    # Programme settings (programme.py), JSON: departments, shift times, the Traffic Light Check's own data types.
    programme = models.TextField(blank=True, default="")
    seats_renews_on = models.DateField(null=True, blank=True)
    admin_seat_limit = models.IntegerField(default=3)
    rollout_steps_done = models.IntegerField(default=3)
    rollout_steps_total = models.IntegerField(default=4)
    policy_title = models.CharField(
        max_length=255,
        blank=True,
        default="Acceptable Use of Technology Policy",
    )
    policy_url = models.URLField(blank=True, default="")
    logo_url = models.URLField(blank=True, default="")
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class AIDLUser(models.Model):
    """App user created via website signup or Teams / Microsoft OAuth."""

    class EnrollAs(models.TextChoices):
        INDIVIDUAL = "individual", "Individual"
        ORGANIZATION = "organization", "Organization"

    class Role(models.TextChoices):
        ADMIN = "admin", "Admin"
        LEARNER = "learner", "Learner"


    microsoft_id = models.CharField(max_length=255, unique=True)
    email = models.EmailField(blank=True, default="")
    password_hash = models.CharField(max_length=128, blank=True, default="")
    first_name = models.CharField(max_length=100, blank=True, default="")
    last_name = models.CharField(max_length=100, blank=True, default="")
    full_name = models.CharField(max_length=255, blank=True, default="")
    mobile_number = models.CharField(max_length=32, blank=True, default="")
    country = models.CharField(max_length=100, blank=True, default="")
    state = models.CharField(max_length=100, blank=True, default="")
    city = models.CharField(max_length=100, blank=True, default="")
    enroll_as = models.CharField(
        max_length=32,
        choices=EnrollAs.choices,
        default=EnrollAs.INDIVIDUAL,
    )
    role = models.CharField(
        max_length=32,
        choices=Role.choices,
        default=Role.LEARNER,
    )
    organization_id = models.CharField(max_length=64, blank=True, default="")
    organization_name = models.CharField(max_length=255, blank=True, default="")
    provider = models.CharField(max_length=32, default="teams")
    avatar_url = models.URLField(blank=True, default="")
    # The avatar picked for the licence (website avatar builder or the Slack
    # photo): PNG, base64; avatar_config is the builder's JSON so it can be edited.
    avatar_data = models.TextField(blank=True, default="")
    avatar_config = models.TextField(blank=True, default="")
    # Slack employees may change their avatar once (avatar.py): set when they do.
    avatar_changed_at = models.DateTimeField(null=True, blank=True)
    teams_team_id = models.CharField(max_length=128, blank=True, default="")
    teams_channel_id = models.CharField(max_length=255, blank=True, default="")
    teams_channel_name = models.CharField(max_length=128, blank=True, default="")
    licence_issued = models.BooleanField(default=False)
    licence_number = models.CharField(max_length=32, blank=True, default="")
    licence_issued_at = models.DateTimeField(null=True, blank=True)
    licence_expires_at = models.DateTimeField(null=True, blank=True)
    licence_renewed_at = models.DateTimeField(null=True, blank=True)
    aup_signed = models.BooleanField(default=False)
    aup_signed_at = models.DateTimeField(null=True, blank=True)
    # Admin Center "Add Admin" permission chips — set when an admin is
    # promoted/invited, only meaningful for role=admin. Default True so
    # existing admins (promoted before these chips existed) keep working
    # exactly as before instead of silently losing access.
    perm_approve_apps = models.BooleanField(default=True)
    perm_access_cards = models.BooleanField(default=True)
    perm_create_card = models.BooleanField(default=True)
    # Delegated to create the AI policy (AUP) only — setup step 1.
    perm_policy = models.BooleanField(default=False)
    # Granted by the master admin (admin_perms.py): add / edit / remove admins,
    # and upgrade the plan.
    perm_manage_admins = models.BooleanField(default=False)
    perm_billing = models.BooleanField(default=False)
    # Approve the cards AIDL sends to the team (card_approval.py).
    perm_approve_cards = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    last_login_at = models.DateTimeField(null=True, blank=True)
    # Microsoft OAuth refresh token (requires the "offline_access" scope), so
    # the backend can mint a fresh Graph access token on demand — e.g. to add
    # an invited teammate to the Team — without needing this user's browser
    # open. Only stored for users who have logged in since offline_access was
    # added to MS_SCOPES; older sessions must re-login once to populate it.
    ms_refresh_token = models.TextField(blank=True, default="")
    # Slack: this admin's DM with the AIDL bot and their Admin Center card in
    # it (admin cards are private — never posted in the shared channel).
    slack_dm_channel_id = models.CharField(max_length=32, blank=True, default="")
    slack_admin_card_ts = models.CharField(max_length=32, blank=True, default="")
    # When AIDL auto-onboarded this person after they joined the AIDL channel.
    slack_onboarded_at = models.DateTimeField(null=True, blank=True)
    # Removed from / left the AIDL channel: not part of the team, licence
    # suspended, card package paused. Cleared when they're added back.
    slack_left_at = models.DateTimeField(null=True, blank=True)
    # Where this person works (editions.py, programme.py). job: hospital staff only; shift: "d", "e" or "n".
    job = models.CharField(max_length=64, blank=True, default="")
    department = models.CharField(max_length=64, blank=True, default="")
    shift = models.CharField(max_length=1, blank=True, default="")
    # A department lead sees and manages only their own department. They are still a learner.
    leads_department = models.BooleanField(default=False)
    # Quick checks answered (quick_checks.py), JSON: item -> {"first": right first time, "at": ISO time}.
    quick_checks = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

    @property
    def is_authenticated(self):
        return True

    @property
    def is_anonymous(self):
        return False

    def set_password(self, raw_password: str) -> None:
        from django.contrib.auth.hashers import make_password

        self.password_hash = make_password(raw_password)

    def check_password(self, raw_password: str) -> bool:
        from django.contrib.auth.hashers import check_password

        if not self.password_hash or not raw_password:
            return False
        return check_password(raw_password, self.password_hash)

    def __str__(self):
        return self.email or self.microsoft_id


class Invitation(models.Model):
    """Pending invite for a new (not-yet-signed-in) user to join an
    organisation's AIDL Team as a Learner, sent by an existing admin."""

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        ACCEPTED = "accepted", "Accepted"
        EXPIRED = "expired", "Expired"

    token = models.CharField(max_length=64, unique=True)
    email = models.EmailField()
    full_name = models.CharField(max_length=255, blank=True, default="")
    role = models.CharField(
        max_length=32,
        choices=AIDLUser.Role.choices,
        default=AIDLUser.Role.LEARNER,
    )
    organization_id = models.CharField(max_length=64, db_index=True)
    organization_name = models.CharField(max_length=255, blank=True, default="")
    invited_by_email = models.EmailField(blank=True, default="")
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.PENDING,
    )
    team_member_added = models.BooleanField(default=False)
    error = models.CharField(max_length=255, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    accepted_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField()

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.email} -> {self.organization_name or self.organization_id} ({self.status})"


class RegisteredApp(models.Model):
    """AI / IT application in an organisation registry."""

    class AppType(models.TextChoices):
        AI = "ai", "AI"
        IT = "it", "IT"

    class Status(models.TextChoices):
        APPROVED = "approved", "Approved"
        PENDING = "pending", "Pending"
        REJECTED = "rejected", "Rejected"

    class DataAllowed(models.TextChoices):
        PUBLIC_ONLY = "public_only", "Public only"
        INTERNAL = "internal", "Internal"
        INTERNAL_CONFIDENTIAL = "internal_confidential", "Internal + Confidential"
        NONE = "none", "None"

    organization_id = models.CharField(max_length=64, db_index=True)
    name = models.CharField(max_length=255)
    app_type = models.CharField(max_length=16, choices=AppType.choices)
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.PENDING,
    )
    category = models.CharField(max_length=100, blank=True, default="")
    data_allowed = models.CharField(
        max_length=32,
        choices=DataAllowed.choices,
        blank=True,
        default="",
    )
    description = models.TextField(blank=True, default="")
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class PolicyVersion(models.Model):
    """One uploaded version of an organisation's Acceptable Use Policy PDF.

    The file itself is stored as base64 in Mongo (not on local disk) so it
    survives Render's ephemeral filesystem across deploys/restarts with no
    extra storage service to configure."""

    organization_id = models.CharField(max_length=64, db_index=True)
    file_name = models.CharField(max_length=255)
    file_content_type = models.CharField(max_length=100, default="application/pdf")
    file_base64 = models.TextField()
    version = models.CharField(max_length=32, blank=True, default="")
    effective_date = models.DateField(null=True, blank=True)
    uploaded_by_email = models.EmailField(blank=True, default="")
    uploaded_by_name = models.CharField(max_length=255, blank=True, default="")
    is_live = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.organization_id} · {self.file_name} ({self.version})"


class CardRequest(models.Model):
    """Per-organisation state of one reference card from the (static) Cards
    catalogue — requested / sent / scheduled — powering the quota + Send
    Cards flow on the Admin Center Cards tab."""

    class Status(models.TextChoices):
        REQUESTED = "requested", "Requested"
        SENT = "sent", "Sent"
        SCHEDULED = "scheduled", "Scheduled"
        FAILED = "failed", "Failed"

    organization_id = models.CharField(max_length=64, db_index=True)
    card_id = models.CharField(max_length=64)
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.REQUESTED,
    )
    requested_by_email = models.EmailField(blank=True, default="")
    requested_at = models.DateTimeField(auto_now_add=True)
    scheduled_at = models.DateTimeField(null=True, blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    error = models.CharField(max_length=255, blank=True, default="")
    # Traffic Light Check only: the lights the admin chose, e.g. "green,red".
    lights = models.CharField(max_length=32, blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-requested_at"]

    def __str__(self):
        return f"{self.organization_id} · {self.card_id} ({self.status})"


class CardCustomRequest(models.Model):
    """A "Request a New Card" submission — not a card in the catalogue yet,
    just a request for the AIDL team to review."""

    organization_id = models.CharField(max_length=64, db_index=True)
    requested_by_email = models.EmailField(blank=True, default="")
    title = models.CharField(max_length=255)
    description = models.TextField(blank=True, default="")
    status = models.CharField(max_length=32, default="submitted")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.organization_id} · {self.title}"


class Acknowledgement(models.Model):
    """A user accepted a piece of learning content (Highway Code, Traffic
    Light Check, ...) at a given content version — the audit trail behind
    licence issuing (see licensing.py)."""

    organization_id = models.CharField(max_length=64, db_index=True)
    user_id = models.CharField(max_length=64, db_index=True)
    item = models.CharField(max_length=32)
    version = models.CharField(max_length=16)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("user_id", "item", "version")

    def __str__(self):
        return f"{self.user_id} acknowledged {self.item} {self.version}"


class CardApproval(models.Model):
    """An admin's decision on one card before the team gets it
    (card_approval.py). No row = waiting for approval. Keys:
    "traffic_light", "highway_code", "aup:<version>", "pkg:<card no>"."""

    class Status(models.TextChoices):
        APPROVED = "approved", "Approved"
        SKIPPED = "skipped", "Skipped"

    organization_id = models.CharField(max_length=64, db_index=True)
    card_key = models.CharField(max_length=64)
    status = models.CharField(max_length=16, choices=Status.choices)
    replacement_no = models.CharField(max_length=8, blank=True, default="")  # swapped for this card
    decided_by_id = models.CharField(max_length=64, blank=True, default="")
    decided_by_name = models.CharField(max_length=255, blank=True, default="")
    decided_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ("organization_id", "card_key")

    def __str__(self):
        return f"{self.organization_id} {self.card_key} {self.status}"


class CardImage(models.Model):
    """A rendered card / licence PNG (image_cache.py), so Slack gets it at
    once instead of waiting for it to be drawn. Keys include every version
    that changes the picture (design, logo, AUP, avatar)."""

    key = models.CharField(max_length=200, unique=True)
    png = models.BinaryField()
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.key


class AppRequest(models.Model):
    """An employee asked for an app to be approved (app_requests.py)."""

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"

    organization_id = models.CharField(max_length=64, db_index=True)
    name = models.CharField(max_length=255)
    name_key = models.CharField(max_length=255, db_index=True)  # lower-case name, to spot repeats
    website = models.CharField(max_length=500, blank=True, default="")
    purpose = models.TextField(blank=True, default="")
    data_class = models.CharField(max_length=8, default="green")  # green / amber / red
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    requester_ids = models.TextField(default="[]")  # JSON list of AIDLUser ids
    admin_messages = models.TextField(default="[]")  # JSON [{channel, ts}] to update after the decision
    decided_by_name = models.CharField(max_length=255, blank=True, default="")
    decided_at = models.DateTimeField(null=True, blank=True)
    reason = models.TextField(blank=True, default="")
    from_card = models.CharField(max_length=255, blank=True, default="")  # title of the card it was asked from
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.name} ({self.status})"


class AuthChallenge(models.Model):
    """A sign-in captcha or an emailed one-time code (auth_verification.py).
    Only a hash of the answer is stored; each row is single-use."""

    class Kind(models.TextChoices):
        CAPTCHA = "captcha", "Captcha"
        OTP = "otp", "Email code"

    kind = models.CharField(max_length=16, choices=Kind.choices)
    purpose = models.CharField(max_length=16, blank=True, default="")  # signup / signin
    token = models.CharField(max_length=64, unique=True)
    user_id = models.CharField(max_length=64, blank=True, default="")
    answer_hash = models.CharField(max_length=64)
    attempts = models.IntegerField(default=0)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.kind} {self.purpose} ({'used' if self.used_at else 'open'})"


class PackageDelivery(models.Model):
    """One awareness-package card for one user (plans.py), scheduled in
    Slack with chat.scheduleMessage so no cron job is needed."""

    class Status(models.TextChoices):
        SCHEDULED = "scheduled", "Scheduled"
        SENT = "sent", "Sent"
        CANCELLED = "cancelled", "Cancelled"
        FAILED = "failed", "Failed"

    organization_id = models.CharField(max_length=64, db_index=True)
    user_id = models.CharField(max_length=64, db_index=True)
    package = models.CharField(max_length=16)
    card_no = models.CharField(max_length=8)
    post_order = models.IntegerField()
    post_at = models.DateTimeField()
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.SCHEDULED)
    slack_channel_id = models.CharField(max_length=32, blank=True, default="")
    scheduled_message_id = models.CharField(max_length=64, blank=True, default="")
    error = models.CharField(max_length=255, blank=True, default="")
    # ✅ Got it (card_ack.py): the posted message (to edit it in place), when
    # the learner acknowledged it, and the one reminder in its thread.
    message_ts = models.CharField(max_length=32, blank=True, default="")
    acked_at = models.DateTimeField(null=True, blank=True)
    reminded_at = models.DateTimeField(null=True, blank=True)
    reminder_ts = models.CharField(max_length=32, blank=True, default="")
    reminded_by = models.CharField(max_length=255, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["post_at"]
        unique_together = ("user_id", "card_no")

    def __str__(self):
        return f"{self.user_id} · card {self.card_no} ({self.status})"


class NuggetDelivery(models.Model):
    """One "nugget" for one person (nuggets.py): a short, single-idea follow-up to a card they acknowledged
    (a Traffic Light, a Highway Code rule, a line of a policy card). Rows are made when the card is
    acknowledged and sent by nuggets.dispatch(): at most two a day, weekdays, local time. No button, no reply."""

    class Status(models.TextChoices):
        PENDING = "pending", "Waiting"
        SENT = "sent", "Sent"
        CANCELLED = "cancelled", "Cancelled"

    organization_id = models.CharField(max_length=64, db_index=True)
    user_id = models.CharField(max_length=64, db_index=True)
    source = models.CharField(max_length=24)  # "traffic_light", "highway_code" or "aup_<n>"
    version = models.CharField(max_length=24, blank=True, default="")  # the card version they acknowledged
    idx = models.IntegerField()  # 1-based place in the card's series
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    not_before = models.DateTimeField()
    sent_at = models.DateTimeField(null=True, blank=True)
    note = models.CharField(max_length=120, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["not_before", "created_at", "idx"]
        unique_together = ("user_id", "source", "version", "idx")

    def __str__(self):
        return f"{self.user_id} · {self.source}#{self.idx} ({self.status})"


class TrafficLightVote(models.Model):
    """Who already rated a Traffic Light Check card posted in Slack (guide
    10.4: one vote per user). The totals live in TrafficLightRating."""

    organization_id = models.CharField(max_length=64, db_index=True)
    message_ts = models.CharField(max_length=32)
    slack_user_id = models.CharField(max_length=32)
    vote = models.CharField(max_length=8)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("organization_id", "message_ts", "slack_user_id")

    def __str__(self):
        return f"{self.slack_user_id} {self.vote} @ {self.message_ts}"


class TrafficLightRating(models.Model):
    """Single global like/dislike counter for the Traffic Light Check card's
    feedback widget — one row total, created on first vote."""

    likes = models.IntegerField(default=128)
    dislikes = models.IntegerField(default=6)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.likes} likes / {self.dislikes} dislikes"


class OAuthState(models.Model):
    """Short-lived CSRF state for Microsoft OAuth."""

    state = models.CharField(max_length=128, unique=True)
    enroll_as = models.CharField(max_length=32, default="individual")
    # Extra data carried through the OAuth round trip (Slack org signup sends
    # the policy answers here, since the admin isn't logged in yet).
    payload = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return self.state


class InternalTestOrganization(Organization):
    """Django Admin's view of our own Slack test organizations (switch Trial / Advanced)."""

    class Meta:
        proxy = True
        verbose_name = "internal test organization"


class WaitlistEntry(models.Model):
    """Someone who isn't a company and wants AIDL later — the "Not a
    company? Join the waitlist" box on the website (waitlist_views.py)."""

    email = models.EmailField(unique=True)
    source = models.CharField(max_length=40, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return self.email


class PolicyRequest(models.Model):
    """"AI policy, built for you": the "Build my AI policy" form on the companies page
    (policy_request_views.py). `needs` is the ticked boxes, one per line."""

    name = models.CharField(max_length=120)
    email = models.EmailField()
    role = models.CharField(max_length=80, blank=True, default="")
    company = models.CharField(max_length=160)
    country = models.CharField(max_length=80, blank=True, default="")
    employees = models.CharField(max_length=40, blank=True, default="")
    needs = models.TextField(blank=True, default="")
    source = models.CharField(max_length=40, blank=True, default="")
    handled = models.BooleanField(default=False)  # the team has answered them
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.company} - {self.name}"


class PartnerApplication(models.Model):
    """Partner programme application from the /partners page (partner_views.py).

    Fields match the JSON schema in docs/application.schema.json.
    ``products`` is a JSON array of product keys; ``business_type`` is an enum key."""

    name = models.CharField(max_length=120)
    email = models.EmailField()
    job_title = models.CharField(max_length=120, blank=True, default="")
    phone = models.CharField(max_length=40, blank=True, default="")
    company = models.CharField(max_length=160)
    website = models.URLField(blank=True, default="")
    country_code = models.CharField(max_length=2, blank=True, default="")
    country = models.CharField(max_length=80, blank=True, default="")
    business_type = models.CharField(max_length=20, blank=True, default="")
    business_type_label = models.CharField(max_length=80, blank=True, default="")
    active_customers = models.CharField(max_length=20, blank=True, default="")
    territory = models.CharField(max_length=200, blank=True, default="")
    products = models.JSONField(default=list)
    product_names = models.JSONField(default=list)
    expected_year_one_licences = models.CharField(max_length=20, blank=True, default="")
    message = models.TextField(blank=True, default="")
    language = models.CharField(max_length=2, default="en")
    source = models.CharField(max_length=200, blank=True, default="")
    consent = models.BooleanField(default=True)
    honeypot = models.BooleanField(default=False)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    handled = models.BooleanField(default=False)
    submitted_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.company} - {self.name} ({self.email})"


class AupUpload(models.Model):
    """An organization's own AUP, uploaded by an admin and turned into the 14
    point cards by the OpenAI model (aup_upload.py). The text stays here (not
    in Organization.aup_data, which is read on every card) so the cards can
    be regenerated; publishing copies the cards into aup_data["published"]."""

    class Status(models.TextChoices):
        PROCESSING = "processing", "Processing"
        READY = "ready", "Ready for review"
        FAILED = "failed", "Failed"
        PUBLISHED = "published", "Published"

    organization_id = models.CharField(max_length=64, db_index=True)
    organization_name = models.CharField(max_length=255, blank=True, default="")
    file_name = models.CharField(max_length=255)
    file_type = models.CharField(max_length=10)
    file_size = models.IntegerField(default=0)
    text = models.TextField(blank=True, default="")
    text_truncated = models.BooleanField(default=False)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PROCESSING)
    cards = models.TextField(blank=True, default="")  # JSON: 14 cards
    error = models.TextField(blank=True, default="")
    model = models.CharField(max_length=200, blank=True, default="")
    uploaded_by_id = models.CharField(max_length=64, blank=True, default="")
    uploaded_by_email = models.EmailField(blank=True, default="")
    slack_view_id = models.CharField(max_length=64, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    published_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.organization_name}: {self.file_name} ({self.status})"


class TeamsBotConversation(models.Model):
    """A learner's private chat with the AIDL bot (teams_bot.py). It exists only after the person
    installed or opened the bot in Teams: Microsoft allows a bot to message someone privately only then."""

    user_id = models.CharField(max_length=64, unique=True)
    organization_id = models.CharField(max_length=64, db_index=True)
    aad_object_id = models.CharField(max_length=64, blank=True, default="")
    tenant_id = models.CharField(max_length=64, blank=True, default="")
    service_url = models.CharField(max_length=255)
    conversation_id = models.CharField(max_length=255)
    active = models.BooleanField(default=True)  # False once they uninstall / block the bot
    updated_at = models.DateTimeField(auto_now=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.user_id} ({'active' if self.active else 'inactive'})"


class TeamsBotMessage(models.Model):
    """One private card for one learner. The unique (user, key) means it's sent once, however often a
    job runs; `payload` is kept so a failed send can be tried again without the caller."""

    class Status(models.TextChoices):
        PENDING = "pending", "Sending"
        SENT = "sent", "Sent"
        FAILED = "failed", "Failed, will retry"
        BLOCKED = "blocked", "Not reachable"
        GAVE_UP = "gave_up", "Gave up"

    organization_id = models.CharField(max_length=64, db_index=True)
    user_id = models.CharField(max_length=64, db_index=True)
    key = models.CharField(max_length=128)
    payload = models.TextField(blank=True, default="")
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    attempts = models.IntegerField(default=0)
    next_try_at = models.DateTimeField(null=True, blank=True)
    activity_id = models.CharField(max_length=255, blank=True, default="")
    last_error = models.CharField(max_length=255, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ("user_id", "key")

    def __str__(self):
        return f"{self.user_id} · {self.key} ({self.status})"


class TeamsPost(models.Model):
    """A card AIDL posted in an organization's Teams channel. The unique key
    means a card is only posted once, however often the hourly job runs."""

    organization_id = models.CharField(max_length=64)
    key = models.CharField(max_length=128)
    message_id = models.CharField(max_length=128, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("organization_id", "key")


class RewardOffer(models.Model):
    """A reward for licence holders (rewards.py): a free partner or affiliate code, the same code for
    everyone (e.g. "AIDL2027 for 20% off"). Added by the AIDL team in the staff admin; shown on the
    website's rewards page to every person whose licence is ACTIVE, in every organization, who is in
    one of its countries (or to everyone when it has none)."""

    brand = models.CharField(max_length=80)  # "Canva"
    title = models.CharField(max_length=120)  # "3 months of Canva Pro free"
    description = models.TextField(blank=True, default="")  # how to use it, conditions
    code = models.CharField(max_length=64)  # the code people copy
    link = models.URLField(blank=True, default="")  # where to use it (optional)
    # Who sees it: country codes from deal_sites.COUNTRIES, comma-separated ("IN,AE"); empty = every country.
    countries = models.CharField(max_length=400, blank=True, default="")
    # The title on each country's website, when the agent finds the same code in several ({"BH": "BHD 5 off",
    # "QA": "QAR 48 off"}): people see their own country's. A country that isn't here gets `title`.
    titles = models.JSONField(blank=True, default=dict)
    is_active = models.BooleanField(default=True)
    starts_at = models.DateTimeField(null=True, blank=True)  # empty = straight away
    ends_at = models.DateTimeField(null=True, blank=True)  # empty = no end date
    sort_order = models.IntegerField(default=0)  # lower comes first
    # Codes the daily agent collects (reward_sources.py, `manage.py fetch_reward_codes`): the coupon
    # website it came from ("GrabOn"), the page, and when the agent last saw it there. Empty source =
    # added by hand in the admin; the agent never changes those.
    source = models.CharField(max_length=40, blank=True, default="")
    source_url = models.URLField(max_length=500, blank=True, default="")
    last_seen_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["sort_order", "-created_at"]

    def __str__(self):
        return f"{self.brand}: {self.title}"


class DeletionRequest(models.Model):
    """An organization's master admin requested that AIDL be removed.

    The deletion is scheduled 30 days out. During the grace period the admin
    can cancel. After 30 days the daily job (process_deletions) executes
    the removal: revokes tokens, voids licences, deletes all org data."""

    class Status(models.TextChoices):
        PENDING = "pending", "Scheduled"
        CANCELLED = "cancelled", "Cancelled"
        COMPLETED = "completed", "Deleted"

    organization_id = models.CharField(max_length=64, db_index=True)
    organization_name = models.CharField(max_length=255, blank=True, default="")
    requested_by_id = models.CharField(max_length=64)
    requested_by_email = models.EmailField(blank=True, default="")
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    reason = models.TextField(blank=True, default="")
    scheduled_at = models.DateTimeField()
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancelled_by_id = models.CharField(max_length=64, blank=True, default="")
    completed_at = models.DateTimeField(null=True, blank=True)
    log = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.organization_name} ({self.status}) — {self.scheduled_at:%Y-%m-%d}"


class ProblemReport(models.Model):
    """Someone pressed "Report a problem" (problem_reports.py): what happened, in one tap, never any free text."""

    organization_id = models.CharField(max_length=64, db_index=True)
    user_id = models.CharField(max_length=64, db_index=True)
    kind = models.CharField(max_length=16)
    closed_at = models.DateTimeField(null=True, blank=True)
    closed_by_id = models.CharField(max_length=64, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.organization_id} {self.kind} {self.created_at:%Y-%m-%d}"
