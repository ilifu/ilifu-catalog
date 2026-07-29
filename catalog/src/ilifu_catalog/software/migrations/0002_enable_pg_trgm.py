"""Enable the `pg_trgm` Postgres extension.

Trigram search itself lands in a later milestone (`search.py`), but the
extension is a database concern that belongs with the schema — and CI's
Postgres instance needs it available from the start so a later migration
that adds a `GinIndex`/`TrigramSimilarity` doesn't also have to teach CI
how to enable extensions.
"""

from django.contrib.postgres.operations import TrigramExtension
from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ('software', '0001_initial'),
    ]

    operations = [
        TrigramExtension(),
    ]
