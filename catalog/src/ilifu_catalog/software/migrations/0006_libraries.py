"""`Library` — the R libraries and Python distributions inside a version's prefix.

The model itself is ordinary; the two pieces of raw SQL at the end are not, and
both mirror what 0004 already does for `Binary`.

**A trigger, not `post_save`.** Ingest writes libraries with `bulk_create`
(`ingest._sync_libraries`), and `bulk_create` sends no `post_save` signal — so
a Python-side hook would leave every row's `search_vector` null while the
detail pane went on rendering them perfectly. The search index would simply be
missing a couple of thousand rows, silently. Only the database sees every
write.

**Row-level, unlike the man page triggers.** `Package.search_vector`
re-aggregates every man page of every version, so its cost scales with the
package and 0004 fires it per *statement*. A library's vector is its own
`name` and nothing else, so `BEFORE INSERT OR UPDATE OF name ... FOR EACH ROW`
is both correct and free — identical to `Binary`.

**The trigram index is hand-written** for the reason 0004's docstring sets out
at length: this Django version's `IndexExpression` wraps the whole
`expression opclass` pair in one set of parentheses, which Postgres rejects.
The doubled parentheses below are the shape it accepts.

The backfill is a no-op on a fresh install, and is included for the same
reason 0004's is: a migration must not assume the table it is altering is
empty.
"""

import django.contrib.postgres.indexes
import django.contrib.postgres.search
import django.db.models.deletion
from django.db import migrations, models

_CREATE_LIBRARY_TRIGGER = """
CREATE TRIGGER library_search_vector_trigger
BEFORE INSERT OR UPDATE OF name ON software_library
FOR EACH ROW EXECUTE FUNCTION
tsvector_update_trigger(search_vector, 'pg_catalog.english', name);
"""

_BACKFILL_LIBRARY_VECTORS = """
UPDATE software_library SET search_vector = to_tsvector('english', coalesce(name, ''));
"""

_CREATE_LIBRARY_NAME_TRIGRAM_INDEX = """
CREATE INDEX lib_name_lower_trgm_gin ON software_library
USING gin ((lower(name)) gin_trgm_ops);
"""

_FORWARD_SQL = '\n'.join(
    [
        _CREATE_LIBRARY_TRIGGER,
        _BACKFILL_LIBRARY_VECTORS,
        _CREATE_LIBRARY_NAME_TRIGRAM_INDEX,
    ]
)

_REVERSE_SQL = """
DROP INDEX IF EXISTS lib_name_lower_trgm_gin;
DROP TRIGGER IF EXISTS library_search_vector_trigger ON software_library;
"""


class Migration(migrations.Migration):
    dependencies = [
        ('software', '0005_seed_starting_category_rules'),
    ]

    operations = [
        migrations.CreateModel(
            name='Library',
            fields=[
                (
                    'id',
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name='ID'
                    ),
                ),
                (
                    'ecosystem',
                    models.CharField(
                        choices=[('r', 'R libraries'), ('python', 'Python packages')],
                        max_length=10,
                    ),
                ),
                ('name', models.CharField(max_length=200)),
                ('library_version', models.CharField(max_length=100)),
                (
                    'search_vector',
                    django.contrib.postgres.search.SearchVectorField(editable=False, null=True),
                ),
                (
                    'version',
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name='libraries',
                        to='software.version',
                    ),
                ),
            ],
            options={
                'ordering': ['ecosystem', 'name'],
                'indexes': [
                    models.Index(fields=['name'], name='software_li_name_df6474_idx'),
                    django.contrib.postgres.indexes.GinIndex(
                        fields=['search_vector'], name='lib_search_vector_gin'
                    ),
                ],
                'constraints': [
                    models.UniqueConstraint(
                        fields=('version', 'ecosystem', 'name'), name='unique_version_library'
                    )
                ],
            },
        ),
        migrations.RunSQL(sql=_FORWARD_SQL, reverse_sql=_REVERSE_SQL),
    ]
