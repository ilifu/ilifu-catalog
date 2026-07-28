"""Re-apply the current `CategoryRule` table to every existing `Package`.

Ingest only assigns a domain once, the moment a package is first seen
(`ingest.py`'s `_apply_package` NOTE explains why: re-running the rules on
every scan would silently clobber an admin's manual triage of an
`Uncategorised` package). That leaves a gap: an admin edits the rule table —
tightens a pattern, adds a missed package, retires a bad rule — and nothing
in the catalogue reflects it until the next full rescan happens to touch
those packages. This command is the explicit, on-demand alternative: it
walks every `Package` and recomputes its domain from the rules as they stand
right now, using the same `categories.resolve_domain` ingest uses so the two
never disagree about what a rule matches.

Idempotent: a package whose recomputed domain matches its current one is
left alone (not even a redundant `save()`), so running this twice in a row
with no rule changes in between reports zero moves the second time.
"""

from __future__ import annotations

from django.core.management.base import BaseCommand, CommandParser
from django.db import transaction

from ilifu_catalog.software.categories import resolve_domain
from ilifu_catalog.software.models import UNCATEGORISED_DOMAIN_SLUG, CategoryRule, Domain, Package


class Command(BaseCommand):
    help = (
        "Re-apply the current CategoryRule table to every existing package's domain. "
        'Use this after editing rules in the admin so the catalogue reflects the change '
        'without waiting for a full rescan.'
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Report what would change without writing anything.',
        )

    def handle(self, *args: object, dry_run: bool = False, **options: object) -> None:
        rules = list(CategoryRule.objects.select_related('domain').order_by('priority', 'pattern'))
        uncategorised = Domain.objects.get(slug=UNCATEGORISED_DOMAIN_SLUG)

        moved = 0
        total = 0
        with transaction.atomic():
            for package in Package.objects.select_related('domain').order_by('name').iterator():
                total += 1
                new_domain = resolve_domain(package.name, package.blurb, rules, uncategorised)
                if new_domain.id == package.domain_id:
                    continue

                moved += 1
                self.stdout.write(f'{package.name}: {package.domain.name} -> {new_domain.name}')
                if not dry_run:
                    package.domain = new_domain
                    package.save(update_fields=['domain'])

            if dry_run:
                # NOTE: roll back even the read-only work of this transaction block so a
                # --dry-run can never leave a write behind, however this command evolves.
                transaction.set_rollback(True)

        verb = 'would recategorise' if dry_run else 'recategorised'
        self.stdout.write(f'{verb} {moved} of {total} packages')
