"""Seed the six domains from the design, `Uncategorised` last.

Domains cannot be inferred (see `categories.py`), so every package needs
somewhere to land before an admin has written a `CategoryRule` for it — this
migration is what guarantees `Uncategorised` (and its five siblings) exist
from the very first deploy, not just after someone remembers to run a
fixture by hand.

`get_or_create` (keyed on `slug`, the field this migration and
`categories.UNCATEGORISED_DOMAIN_SLUG` treat as the stable identity) makes
this safe to run more than once, e.g. against a database that already has
these rows from a fixture loaded some other way.
"""

from django.db import migrations

from ilifu_catalog.software.models import DEFAULT_DOMAINS


def seed_default_domains(apps: object, schema_editor: object) -> None:
    Domain = apps.get_model('software', 'Domain')  # type: ignore[attr-defined]
    for display_order, (name, slug) in enumerate(DEFAULT_DOMAINS):
        Domain.objects.get_or_create(
            slug=slug, defaults={'name': name, 'display_order': display_order}
        )


def remove_default_domains(apps: object, schema_editor: object) -> None:
    Domain = apps.get_model('software', 'Domain')  # type: ignore[attr-defined]
    seeded_slugs = [slug for _name, slug in DEFAULT_DOMAINS]
    Domain.objects.filter(slug__in=seeded_slugs).delete()


class Migration(migrations.Migration):
    dependencies = [
        ('software', '0002_enable_pg_trgm'),
    ]

    operations = [
        migrations.RunPython(seed_default_domains, remove_default_domains),
    ]
