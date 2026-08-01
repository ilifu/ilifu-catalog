from django.db import migrations
from django.db.models import F


def stamp_rows_the_synchronous_code_notified(apps, schema_editor):
    """Stamp every un-stamped row with its own `created_at`.

    Rows that predate 0002 were notified synchronously — the pre-Celery code
    emailed support inside the request cycle, before the response went out —
    so their NULL stamp is an artefact of the column arriving later, not a
    fact about support. Left NULL, each would wear the admin queue's
    "support not notified" marker forever, a permanent false alarm on the
    one screen where the marker is meant to prompt action. `created_at` is
    an approximation and looks like one: it is visibly older than any send
    the Celery task will ever record.

    Runs on whatever rows exist at migration time, which on a fresh install
    is none — the marker's real semantics start with the first row created
    after this deploy.
    """
    software_request_model = apps.get_model('requests_app', 'SoftwareRequest')
    software_request_model.objects.filter(support_notified_at__isnull=True).update(
        support_notified_at=F('created_at')
    )


class Migration(migrations.Migration):
    dependencies = [
        ('requests_app', '0002_softwarerequest_support_notified_at'),
    ]

    operations = [
        # Reverse is a no-op rather than re-NULLing: rolling back the *code*
        # to the synchronous version makes the column unread, and un-stamping
        # rows would destroy real send records if the migration is ever
        # reversed after the task has run.
        migrations.RunPython(stamp_rows_the_synchronous_code_notified, migrations.RunPython.noop),
    ]
