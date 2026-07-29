"""Celery application for the ilifu Software Catalog."""

import os

from celery import Celery  # type: ignore[import-untyped]  # celery ships no py.typed marker

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'ilifu_catalog.settings.dev')

app = Celery('ilifu_catalog')
app.config_from_object('django.conf:settings', namespace='CELERY')
app.autodiscover_tasks()
# `autodiscover_tasks()` above only ever imports each installed app's
# `tasks.py` (its `related_name` defaults to `'tasks'`). `software/
# tasks_public.py` is deliberately a second, purpose-named module rather
# than being folded into `software/tasks.py` — it is the nightly public-list
# cache job (see its module docstring), a different trigger and a different
# owner from the ingest-driven tasks in `tasks.py` — so it needs its own
# discovery call, or `@app.task` inside it never runs in a worker process
# that never happens to import it another way.
app.autodiscover_tasks(related_name='tasks_public')
