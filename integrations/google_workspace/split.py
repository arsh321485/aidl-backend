"""Run the Workspace / Classroom split (migration 0005) once, even where deploys don't run `migrate`.

Production (Render) has no shell and may not run `migrate` on deploy. So the first Google Workspace
sign-in / panel request runs the same split the migration does, then leaves a marker row
(WorkspaceDomain SPLIT_DONE) so it never runs again. Where `migrate` did run, the marker is already
there and this does nothing.
"""

from __future__ import annotations

import logging
from importlib import import_module

log = logging.getLogger(__name__)

_migration = import_module("integrations.google_workspace.migrations.0005_split_from_classroom")
SPLIT_DONE = _migration.SPLIT_DONE
_done = False


def ensure() -> None:
    global _done
    if _done:
        return
    from django.apps import apps

    from .models import WorkspaceDomain

    if not WorkspaceDomain.objects.filter(domain=SPLIT_DONE).exists():
        log.warning("Google Workspace: splitting from Google Classroom (migration 0005 wasn't run)")
        _migration.split(apps, None)
    _done = True
