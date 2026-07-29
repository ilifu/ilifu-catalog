"""Package → `Domain` categorisation.

Domains cannot be inferred reliably from a package's name or description —
an explicit product decision (see the handoff README and `CLAUDE.md`). This
module instead applies an ordered, editable list of `CategoryRule`s against
a package's name and blurb, falling back to the `Uncategorised` domain when
none match.

`resolve_domain` is a pure function: it takes the rules and the fallback
domain as arguments rather than querying the database itself. The caller —
typically a view or the ingest pipeline — owns
`CategoryRule.objects.select_related('domain').order_by('priority')`; this
module never touches the database, which is what keeps it exhaustively
testable with plain in-memory model instances under the 100%-coverage gate.

# NOTE: a `CategoryRule` with `rule_type=REGEX` and an uncompilable pattern
# is rejected at the point of entry by `CategoryRule.clean()` (models.py),
# not here. `resolve_domain` trusts the rules it is given to already be
# valid, so a broken pattern raises `re.error` rather than being silently
# treated as a non-match — surfacing a data-integrity bug immediately
# instead of quietly miscategorising every package after it in rule order.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from ilifu_catalog.software.models import CategoryRule, CategoryRuleType, Domain


def resolve_domain(
    package_name: str,
    blurb: str | None,
    rules: Iterable[CategoryRule],
    uncategorised: Domain,
) -> Domain:
    """Return the domain of the first rule in `rules` that matches, else `uncategorised`.

    `rules` must already be given in ascending-priority order; the first
    match wins, so the lowest-priority-number matching rule takes it.
    """
    haystack = _searchable_text(package_name, blurb)
    for rule in rules:
        if _matches(rule, haystack):
            return rule.domain
    return uncategorised


def _searchable_text(package_name: str, blurb: str | None) -> str:
    combined = package_name if not blurb else f'{package_name} {blurb}'
    return combined.lower()


def _matches(rule: CategoryRule, haystack: str) -> bool:
    if rule.rule_type == CategoryRuleType.REGEX:
        return re.search(rule.pattern, haystack, re.IGNORECASE) is not None
    return rule.pattern.lower() in haystack
