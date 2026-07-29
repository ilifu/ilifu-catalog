"""The triggers and trigram indexes behind full-text search.

The `SearchVectorField`s and their GIN indexes are created by `0001_initial`
alongside the models that carry them; what cannot be expressed as a model
field lives here — the functions that populate those vectors, the triggers
that call them, and two expression indexes Django cannot emit.

Three vectors: `Package.search_vector` (name weight A, blurb weight B, the
text of all of the package's man pages weight C — man page text is
deliberately the lowest weight, so an incidental mention there never
outranks a real name or blurb match), `Binary.search_vector` (name only,
weight A) and `Library.search_vector` (name only, weight A).

# NOTE: kept in sync by a database trigger, not by application code (Django
# signals or a hook in `ingest.py`). `ingest.py`'s `_sync_binaries` and
# `_sync_manpages` write via `bulk_create`, and Django deliberately does not
# send `post_save` for bulk-created rows — a signal-based approach would
# silently stop indexing every binary and man page a scan ever adds. Ingest
# is also, today, the *only* writer, which is exactly what makes a trigger
# the simpler choice here rather than the more defensive one: there is no
# second write path a trigger needs to guard that a well-placed call in
# ingest wouldn't already cover, and ingest.py is not this migration's file to
# touch in this change. A trigger fires on the SQL statement itself
# regardless of which write path produced it (`bulk_create`, `save()`, a raw
# `UPDATE`, a future admin action, `loaddata`), so it stays correct without
# needing every future writer to remember to call anything.

`Binary.search_vector` and `Library.search_vector` each depend only on
their own row, so both use Postgres' built-in `tsvector_update_trigger`
helper. `Package.search_vector` also
depends on `ManPage` rows two joins away (manpage -> version -> package), so
it needs a real function: `software_refresh_package_search_vector` recomputes
one package's vector from scratch, called by a row-level trigger on
`software_package` itself (name/blurb changes) and by *statement*-level
triggers on `software_manpage` (insert, update, delete — resolving the
affected packages from the statement's transition table). The row/statement
asymmetry is deliberate and load-bearing; see the comment above
`_CREATE_MANPAGE_TRIGGER_FUNCTIONS`.

Man page text is indexed from `rendered_html` with tags stripped by a plain
regex, falling back to the raw `roff_source` when rendering has failed (empty
`rendered_html`) — imperfect (roff control sequences leak through in that
fallback case), but every word a man page reader would actually see is
covered in the common case, which is what "man page text is searchable" asks
for.

Backfilled once for any pre-existing rows (there are none yet in a fresh
install, but a migration should not depend on that): the forward SQL both
creates the trigger machinery and calls it once per existing row.

The three `gin_trgm_ops` trigram indexes on `lower(name)` (backing
`search.check_name_exists`'s fuzzy lookup) are hand-written SQL below rather
than `GinIndex(OpClass(Lower('name'), name='gin_trgm_ops'))` on the models,
and the reason is *ordering*, not expressiveness. Django 6 emits correct SQL
for that form — verified: `USING gin ((LOWER("name")) gin_trgm_ops)`. But a
model-declared index is created by `0001_initial`, and `gin_trgm_ops` does
not exist until `TrigramExtension()` has run in `0002`; Postgres rejects the
index outright (`operator class "gin_trgm_ops" does not exist for access
method "gin"`). Declaring them on the models would mean hand-editing a
generated migration to hoist the extension into it — and a hand-edited
generated migration is exactly what let a superseded trigger survive in a
development database that had already applied an earlier version of this
file. Creating them here, after the extension, keeps `0001_initial` purely
generated and regenerable.
"""

from django.db import migrations

_CREATE_PACKAGE_VECTOR_FUNCTION = """
CREATE OR REPLACE FUNCTION software_refresh_package_search_vector(target_package_id bigint)
RETURNS void AS $$
BEGIN
    UPDATE software_package SET search_vector =
        setweight(to_tsvector('english', coalesce(name, '')), 'A') ||
        setweight(to_tsvector('english', coalesce(blurb, '')), 'B') ||
        setweight(
            to_tsvector(
                'english',
                coalesce(
                    (
                        SELECT string_agg(
                            m.name || ' ' ||
                            regexp_replace(
                                coalesce(nullif(m.rendered_html, ''), m.roff_source),
                                '<[^>]*>', ' ', 'g'
                            ),
                            ' '
                        )
                        FROM software_manpage m
                        JOIN software_version v ON v.id = m.version_id
                        WHERE v.package_id = target_package_id
                    ),
                    ''
                )
            ),
            'C'
        )
    WHERE id = target_package_id;
END;
$$ LANGUAGE plpgsql;
"""

_CREATE_PACKAGE_ROW_TRIGGER_FUNCTION = """
CREATE OR REPLACE FUNCTION software_package_search_vector_trigger() RETURNS trigger AS $$
BEGIN
    PERFORM software_refresh_package_search_vector(NEW.id);
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
"""

_CREATE_PACKAGE_TRIGGER = """
CREATE TRIGGER package_search_vector_trigger
AFTER INSERT OR UPDATE OF name, blurb ON software_package
FOR EACH ROW EXECUTE FUNCTION software_package_search_vector_trigger();
"""

# Statement-level, not row-level, and this is the whole point of the pair of
# functions below. `software_refresh_package_search_vector` recomputes a
# package's vector from *every* man page of *every* one of its versions, so its
# cost scales with the package, not with the row that triggered it. Fired per
# row while ingest wrote man pages one at a time, indexing a package cost
# O(pages^2) document reads. Fired per statement — against ingest's batched
# insert/update/delete (see `ingest.py`'s `_sync_manpages`) — it collapses to
# one refresh per affected package per statement.
#
# Two functions rather than one because Postgres allows a transition table
# only on a single-event trigger, and names OLD TABLE / NEW TABLE separately.
# The UPDATE trigger reads NEW TABLE alone: `ManPage.version_id` is never
# reassigned (a page belongs to the version it was scanned from for life), so
# the old and new rows always resolve to the same package.
_CREATE_MANPAGE_TRIGGER_FUNCTIONS = """
CREATE OR REPLACE FUNCTION software_manpage_search_vector_inserted() RETURNS trigger AS $$
BEGIN
    PERFORM software_refresh_package_search_vector(package_id)
    FROM (
        SELECT DISTINCT v.package_id
        FROM new_manpages n
        JOIN software_version v ON v.id = n.version_id
    ) AS affected;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION software_manpage_search_vector_deleted() RETURNS trigger AS $$
BEGIN
    PERFORM software_refresh_package_search_vector(package_id)
    FROM (
        SELECT DISTINCT v.package_id
        FROM old_manpages o
        JOIN software_version v ON v.id = o.version_id
    ) AS affected;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;
"""

_CREATE_MANPAGE_TRIGGERS = """
CREATE TRIGGER manpage_search_vector_insert_trigger
AFTER INSERT ON software_manpage
REFERENCING NEW TABLE AS new_manpages
FOR EACH STATEMENT EXECUTE FUNCTION software_manpage_search_vector_inserted();

CREATE TRIGGER manpage_search_vector_update_trigger
AFTER UPDATE ON software_manpage
REFERENCING NEW TABLE AS new_manpages
FOR EACH STATEMENT EXECUTE FUNCTION software_manpage_search_vector_inserted();

CREATE TRIGGER manpage_search_vector_delete_trigger
AFTER DELETE ON software_manpage
REFERENCING OLD TABLE AS old_manpages
FOR EACH STATEMENT EXECUTE FUNCTION software_manpage_search_vector_deleted();
"""

_CREATE_BINARY_TRIGGER = """
CREATE TRIGGER binary_search_vector_trigger
BEFORE INSERT OR UPDATE OF name ON software_binary
FOR EACH ROW EXECUTE FUNCTION
tsvector_update_trigger(search_vector, 'pg_catalog.english', name);
"""

_CREATE_LIBRARY_TRIGGER = """
CREATE TRIGGER library_search_vector_trigger
BEFORE INSERT OR UPDATE OF name ON software_library
FOR EACH ROW EXECUTE FUNCTION
tsvector_update_trigger(search_vector, 'pg_catalog.english', name);
"""

_BACKFILL_PACKAGE_VECTORS = """
SELECT software_refresh_package_search_vector(id) FROM software_package;
"""

_BACKFILL_BINARY_VECTORS = """
UPDATE software_binary SET search_vector = to_tsvector('english', coalesce(name, ''));
"""

# Hand-written in place of `GinIndex(OpClass(...))` — see the module
# docstring. The double parentheses are load-bearing: Postgres' `CREATE
# INDEX` grammar is `{ column_name | ( expression ) } [ opclass ]`, so an
# expression (as opposed to a bare column) needs its own parentheses around
# just the expression, with the opclass name outside them.
_BACKFILL_LIBRARY_VECTORS = """
UPDATE software_library SET search_vector = to_tsvector('english', coalesce(name, ''));
"""

_CREATE_PACKAGE_NAME_TRIGRAM_INDEX = """
CREATE INDEX pkg_name_lower_trgm_gin ON software_package
USING gin ((lower(name)) gin_trgm_ops);
"""

_CREATE_BINARY_NAME_TRIGRAM_INDEX = """
CREATE INDEX bin_name_lower_trgm_gin ON software_binary
USING gin ((lower(name)) gin_trgm_ops);
"""

_CREATE_LIBRARY_NAME_TRIGRAM_INDEX = """
CREATE INDEX lib_name_lower_trgm_gin ON software_library
USING gin ((lower(name)) gin_trgm_ops);
"""

_FORWARD_SQL = '\n'.join(
    [
        _CREATE_PACKAGE_VECTOR_FUNCTION,
        _CREATE_PACKAGE_ROW_TRIGGER_FUNCTION,
        _CREATE_PACKAGE_TRIGGER,
        _CREATE_MANPAGE_TRIGGER_FUNCTIONS,
        _CREATE_MANPAGE_TRIGGERS,
        _CREATE_BINARY_TRIGGER,
        _CREATE_LIBRARY_TRIGGER,
        _BACKFILL_PACKAGE_VECTORS,
        _BACKFILL_BINARY_VECTORS,
        _BACKFILL_LIBRARY_VECTORS,
        _CREATE_PACKAGE_NAME_TRIGRAM_INDEX,
        _CREATE_BINARY_NAME_TRIGRAM_INDEX,
        _CREATE_LIBRARY_NAME_TRIGRAM_INDEX,
    ]
)

_REVERSE_SQL = """
DROP INDEX IF EXISTS lib_name_lower_trgm_gin;
DROP INDEX IF EXISTS bin_name_lower_trgm_gin;
DROP INDEX IF EXISTS pkg_name_lower_trgm_gin;
DROP TRIGGER IF EXISTS library_search_vector_trigger ON software_library;
DROP TRIGGER IF EXISTS binary_search_vector_trigger ON software_binary;
DROP TRIGGER IF EXISTS manpage_search_vector_delete_trigger ON software_manpage;
DROP TRIGGER IF EXISTS manpage_search_vector_update_trigger ON software_manpage;
DROP TRIGGER IF EXISTS manpage_search_vector_insert_trigger ON software_manpage;
DROP FUNCTION IF EXISTS software_manpage_search_vector_deleted();
DROP FUNCTION IF EXISTS software_manpage_search_vector_inserted();
DROP TRIGGER IF EXISTS package_search_vector_trigger ON software_package;
DROP FUNCTION IF EXISTS software_package_search_vector_trigger();
DROP FUNCTION IF EXISTS software_refresh_package_search_vector(bigint);
"""


class Migration(migrations.Migration):
    dependencies = [
        ('software', '0003_seed_default_domains'),
    ]

    operations = [
        migrations.RunSQL(sql=_FORWARD_SQL, reverse_sql=_REVERSE_SQL),
    ]
