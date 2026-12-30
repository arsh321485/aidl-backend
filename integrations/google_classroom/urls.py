from django.urls import path

from . import admin_views, driving_views, policy_views, school_views, setup_views, views

urlpatterns = [
    # step 1: sign up / sign in
    path("login/", views.login, name="google-classroom-login"),
    path("callback/", views.callback, name="google-classroom-callback"),
    path("open/", views.open_classroom, name="google-classroom-open"),
    # the school's short setup after sign-up: details (approx. students) → AI policy → done
    path("admin/setup/", setup_views.details, name="google-classroom-setup"),
    path("admin/setup/policy/", setup_views.policy, name="google-classroom-setup-policy"),
    path("admin/setup/done/", setup_views.done, name="google-classroom-setup-done"),
    # step 2: classes + students
    path("classes/", views.classes_page, name="google-classroom-classes"),
    path("classes/roster/", views.classes_roster, name="google-classroom-classes-roster"),
    path("classes/connect/", views.classes_connect, name="google-classroom-classes-connect"),
    path("classes/sync/", views.classes_sync, name="google-classroom-classes-sync"),
    path("classes/choose/", views.classes_choose, name="google-classroom-classes-choose"),
    path("classes/invite/", views.classes_invite, name="google-classroom-classes-invite"),
    path("classes/invite-emails/", views.classes_invite_emails, name="google-classroom-classes-invite-emails"),
    path("classes/setup/", views.classes_setup, name="google-classroom-classes-setup"),
    path("classes/signout/", views.classes_signout, name="google-classroom-classes-signout"),
    path("api/classes/", views.api_classes, name="google-classroom-api-classes"),
    path("api/classes/sync/", views.api_classes_sync, name="google-classroom-api-classes-sync"),
    path("api/classes/choose/", views.api_classes_choose, name="google-classroom-api-classes-choose"),
    # step 4: learners
    path("licence/", views.licence, name="google-classroom-licence"),
    path("licence/go/", views.licence_go, name="google-classroom-licence-go"),
    path("learn/", views.learn, name="google-classroom-learn"),
    path("learn/status/", views.learn_status, name="google-classroom-learn-status"),
    path("learn/action/", views.learn_action, name="google-classroom-learn-action"),
    # the 5 driving stops in teachers' own classes: grades, consent, cards
    path("driving/", driving_views.classes_page, name="google-classroom-driving"),
    path("driving/sync/", driving_views.sync, name="google-classroom-driving-sync"),
    path("driving/settings/", driving_views.save_settings, name="google-classroom-driving-settings"),
    path("driving/<str:course_id>/", driving_views.class_page, name="google-classroom-driving-class"),
    path("driving/<str:course_id>/grade/", driving_views.grade, name="google-classroom-driving-grade"),
    path("driving/<str:course_id>/consent/", driving_views.consent, name="google-classroom-driving-consent"),
    path("driving/<str:course_id>/cards/", driving_views.cards, name="google-classroom-driving-cards"),
    # ... and the student who opens a card
    path("d/<str:link_id>/", driving_views.open_card, name="google-classroom-drive-card"),
    path("d/<str:link_id>/signin/", driving_views.student_sign_in, name="google-classroom-drive-signin"),
    path("drive/", driving_views.drive_page, name="google-classroom-drive"),
    path("drive/signout/", driving_views.drive_sign_out, name="google-classroom-drive-signout"),
    path("drive/<int:stop>/", driving_views.drive_stop, name="google-classroom-drive-stop"),
    # step 5: Admin Center
    path("admin/", admin_views.home, name="google-classroom-admin"),
    path("admin/signin/", views.admin_sign_in, name="google-classroom-admin-signin"),
    path("admin/step/<int:n>/", admin_views.step, name="google-classroom-admin-step"),
    path("admin/action/", admin_views.action, name="google-classroom-admin-action"),
    path("admin/team/", admin_views.team, name="google-classroom-admin-team"),
    path("admin/admins/", admin_views.admins, name="google-classroom-admin-admins"),
    path("admin/admins/action/", admin_views.admins_action, name="google-classroom-admin-admins-action"),
    path("admin/upgrade/", admin_views.upgrade, name="google-classroom-admin-upgrade"),
    path("admin/plans/", admin_views.plans, name="google-classroom-admin-plans"),
    path("admin/coverage.csv", admin_views.coverage, name="google-classroom-admin-coverage"),
    # Advanced: the whole school (every student is invited)
    path("admin/school/", school_views.page, name="google-classroom-admin-school"),
    path("admin/school/action/", school_views.action, name="google-classroom-admin-school-action"),
    path("admin/school/connect/", school_views.connect, name="google-classroom-admin-school-connect"),
    path("school/it-admin/", school_views.it_admin, name="google-classroom-school-it-admin"),
    path("school/it-admin/go/", school_views.it_admin_go, name="google-classroom-school-it-admin-go"),
    # step 6: Admin Center, AI policy
    path("admin/policy/", policy_views.policy, name="google-classroom-admin-policy"),
    path("admin/policy/<int:n>/", policy_views.policy_card, name="google-classroom-admin-policy-card"),
    path("admin/regulators/", policy_views.regulators_page, name="google-classroom-admin-regulators"),
    path("admin/upload/", policy_views.upload, name="google-classroom-admin-upload"),
    path("admin/upload/publish/", policy_views.upload_publish, name="google-classroom-admin-upload-publish"),
    path("admin/logo/", policy_views.logo, name="google-classroom-admin-logo"),
    path("admin/apps/", policy_views.apps, name="google-classroom-admin-apps"),
]
