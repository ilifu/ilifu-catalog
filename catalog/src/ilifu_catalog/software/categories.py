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
from typing import Final

from ilifu_catalog.software.models import CategoryRule, CategoryRuleType, Domain

#: Priority of a rule written by the catalog screen's per-package "categorise
#: as" control. Zero — the floor of `CategoryRule.priority`, a
#: `PositiveIntegerField` — so an override outranks every seeded rule
#: (migration 0005 bands them 100–500) and no band a future migration adds can
#: be slipped underneath it. Outranking the seed table is the point, not a side
#: effect: the control works on already-categorised packages too, so without
#: this, re-categorising `casa` would be silently undone by `^casa\b` at
#: priority 100 the next time `recategorise` ran.
OVERRIDE_RULE_PRIORITY: Final[int] = 0

#: Priority of the per-package pins *shipped* by migration 0005 — an admin's
#: hand triage of a real cluster scan, seeded so a fresh database reproduces
#: it instead of starting again from 55 packages in Uncategorised.
#:
#: Between the two existing bands, and both boundaries carry weight. Below
#: 100–500, so a pin beats the broad rule it was written to correct. Above
#: `OVERRIDE_RULE_PRIORITY`, so a live `categorise as` click still overrules
#: anything shipped here — a seeded pin is a default, not a verdict, and
#: seeding into the override band would have made the two indistinguishable.
#:
#: Lives here rather than in the migration because the ordering *between*
#: these two numbers is the whole invariant, and a reader checking it should
#: not have to open a file they cannot import (`0005_…` is not a valid module
#: name).
HAND_TRIAGE_PRIORITY: Final[int] = 50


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


def override_pattern(package_name: str) -> str:
    r"""A `REGEX` pattern matching exactly the package called `package_name`.

    For the catalog screen's per-package "categorise as" control. Nothing is
    inferred here: the admin states the domain, and only the *spelling* of the
    pattern is generated — generated to be as narrow as the rule table can
    express, which is the opposite of guessing at a domain.

    `_searchable_text` builds the haystack as the name, then a single space
    and the blurb when there is one. So a package's own name is always at the
    start, and the only thing that can follow it is one literal space or the
    end of the string — which is what this anchors on. Neither obvious
    alternative works, and both fail silently:

    - A `KEYWORD` rule is a plain substring test (`_matches`), so a rule for
      `R` would claim every package with an "r" anywhere in its name or blurb,
      and one for `python` would claim `python-ml`.
    - `^{name}\b`, the shape migration 0005 uses for ambiguous prefixes, is a
      word boundary — and `-` is a non-word character, so `^python\b` matches
      `python-ml` too. Right for "the package whose name starts with python",
      wrong for "the package named python".
    - `$` alone cannot be used at all: a package with a blurb has text after
      its name.

    `re.escape` is not defensive tidying. Real package names carry `+`
    (`g++`), `.` (`py3.11-numpy`) and `-`, and each means something else
    unescaped — `^g++` compiles as a possessive quantifier and never matches a
    literal `g++`.

    Two limitations, both inherent to `resolve_domain` seeing only a name and
    a blurb, and both better documented than engineered around:

    - A module and a container may share a name (`package_slug` encodes the
      kind, the name does not), and no rule can tell them apart. The package
      the admin clicked is written directly, so it is right immediately; a
      later `recategorise` pulls its same-named sibling along.
    - A package whose name contains a space could be claimed by a shorter
      name's override. lmod names cannot contain spaces, and the escape hatch
      is the admin screen's existing `remove` control.
    """
    return f'^{re.escape(package_name)}(?: |$)'


def _searchable_text(package_name: str, blurb: str | None) -> str:
    combined = package_name if not blurb else f'{package_name} {blurb}'
    return combined.lower()


def _matches(rule: CategoryRule, haystack: str) -> bool:
    if rule.rule_type == CategoryRuleType.REGEX:
        return re.search(rule.pattern, haystack, re.IGNORECASE) is not None
    return rule.pattern.lower() in haystack
