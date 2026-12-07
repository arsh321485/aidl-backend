# AIDL (dev): a separate Slack app for development testing

Why: one Slack app can send its buttons and events to only one backend. Production (Contabo) already owns the real app,
so the dev backend (Render) gets its own app and its own Slack workspace. Neither can disturb the other.

What you need: one new free Slack workspace (for example "AIDL Dev"), a Render login and a Vercel login.

## 1. Create the dev workspace
slack.com/get-started → create a new workspace. Do not reuse the Secureitlab workspace: an AIDL organization stores one bot
token per workspace, so the same workspace can't belong to both apps.

## 2. Create the app from the manifest
1. api.slack.com/apps → **Create New App** → **From an app manifest**.
2. Pick the **new** dev workspace.
3. Paste `manifest.json` (this folder) → **Next** → **Create**. Slack says "Verifying" for the events address; it turns green
   once Render is awake (open https://aidl-backend.onrender.com/api/ first, it takes up to a minute).
4. **Basic Information** → copy the **Client ID**, **Client Secret** and **Signing Secret**.
5. Do not press "Install to Workspace". AIDL's own **Add to Slack** button does that, with the right permissions.

## 3. Point the Render backend at it (Render → Environment)
| Variable | Value |
|---|---|
| `SLACK_CLIENT_ID` | the dev app's Client ID |
| `SLACK_CLIENT_SECRET` | the dev app's Client Secret |
| `SLACK_SIGNING_SECRET` | the dev app's Signing Secret |
| `SLACK_REDIRECT_URI` | `https://aidl-backend.onrender.com/api/auth/slack/callback/` |
| `INTERNAL_SLACK_TEAMS` | the dev workspace id (Slack → workspace menu → **Settings** → the id starts with `T`), comma separated if you keep more than one |
| `DB_NAME` | a database that only dev uses, for example `Aidl-dev` (see the next section) |

Save → Render redeploys. Contabo keeps the real app's values, nothing there changes.

## 4. A database only dev uses
Production and dev must not share one. Set `DB_NAME` on Render to a new name on the same cluster. MongoDB creates it on first
use. The first deploy runs the migrations (`python manage.py migrate`; if Render doesn't run it for you, run it once in the
Render shell). The dev database starts empty: sign up again on the dev website.

## 5. Point the dev website at Render (Vercel → Project → Settings → Environment Variables)
`VITE_API_BASE` = `https://aidl-backend.onrender.com` (Production + Preview) → redeploy. The committed `.env` points at
`https://api.aidrivinglicence.ai`, so without this override the dev website talks to production.

## 6. Test
Open the dev website → Organization → Slack → **Add to Slack** → choose the dev workspace → Allow. The first person
becomes the Master Admin. Check **api.slack.com → your dev app → Event Subscriptions** shows "Verified".

## Keep in step
`api/tests_slack_dev_app.py` fails if this manifest's scopes, events or addresses drift from what the code needs.
When a new bot scope or event is added in `config/settings.py` / `slack_onboarding.py`, add it here too.
