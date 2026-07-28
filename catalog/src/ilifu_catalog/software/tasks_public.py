"""The nightly Celery task that regenerates the public list's cache.

The handoff calls the public list "a cacheable static page ... regenerated
nightly" (`design_handoff_ilifu_software_catalog/README.md`, "Public list
(anonymous)"). `views_public.public_list` serves that cache and only renders
inline as a cold-cache fallback; this module is the primary path that keeps
the cache warm, and it is registered against Celery beat in
`settings.base.django_settings_from`'s `CELERY_BEAT_SCHEDULE`.

Regenerates every theme, not just the default one — `views_public` caches
one rendered HTML document per theme (see its module docstring), so a
regeneration that only warmed `dark` would leave `idia`/`amber` visitors
always hitting the render-on-miss fallback instead of the cache.
"""

from __future__ import annotations

from django.core.cache import cache

from ilifu_catalog.celery import app
from ilifu_catalog.software.views_public import (
    PUBLIC_LIST_CACHE_TIMEOUT_SECONDS,
    public_list_cache_key,
    render_public_list_html,
)
from ilifu_catalog.theming import VALID_THEMES


# `# type: ignore[untyped-decorator]`: celery ships no `py.typed` marker —
# see the identical caveat on `software.tasks.apply_pending_snapshot`, which
# this task mirrors: bound to `ilifu_catalog.celery.app` directly (not
# `@shared_task`) so it is always bound to the one Celery app this project
# has, both in production and under pytest's eager-mode settings.
@app.task(  # type: ignore[untyped-decorator]
    name='ilifu_catalog.software.regenerate_public_list_cache'
)
def regenerate_public_list_cache() -> list[str]:
    """Re-render the public list for every theme and overwrite its cache entry.

    Returns the themes regenerated, so a task result (visible in Flower, the
    worker log, or a test asserting on the eager return value) says exactly
    what happened rather than nothing.
    """
    themes = sorted(VALID_THEMES)
    for theme in themes:
        html = render_public_list_html(theme=theme)
        cache.set(public_list_cache_key(theme), html, PUBLIC_LIST_CACHE_TIMEOUT_SECONDS)
    return themes
