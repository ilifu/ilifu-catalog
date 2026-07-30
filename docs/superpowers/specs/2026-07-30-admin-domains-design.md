# Managing domains from the admin screen

*2026-07-30*

## Why

A `Domain` — the top-level grouping packages are browsed by — can only be created by a data
migration. `0003_seed_default_domains` seeds the design's six from
`models.DEFAULT_DOMAINS`, and nothing else in the codebase creates one: `grep` for
`Domain.objects.create` outside `migrations/` returns nothing. `django.contrib.admin` is in
`INSTALLED_APPS` but never mounted, and no `admin.py` exists, so there is no fallback admin
either.

The consequence is that adding a domain means a `manage.py shell` one-liner, and renaming or
removing one means the same. The admin screen already owns the other half of categorisation —
the keyword/regex `CategoryRule` table at `/admin/scan?rules=1` — so an admin can say *which
names land in Bioinformatics* but not *that Bioinformatics exists*. This closes that gap.

Scope: create, edit (name and position) and delete, for every domain including the seeded
five. `Uncategorised` is delete-protected.

## Constraints discovered

These shape the design and are the reason several obvious approaches are wrong:

- **`Uncategorised`'s slug is load-bearing, by literal string.** `ingest.py`,
  `recategorise.py` and `views_public.py` each do
  `Domain.objects.get(slug=UNCATEGORISED_DOMAIN_SLUG)`. Deleting that row makes the next
  scan raise `DoesNotExist`, and nothing outside the seed migration recreates it.
- **`Package.domain` is `on_delete=PROTECT`.** A domain holding packages cannot be deleted
  at all until they are moved out.
- **`CategoryRule.domain` is `on_delete=CASCADE`.** Deleting a domain silently takes its
  mapping rules with it. This is acceptable — a rule pointing at a domain that no longer
  exists is meaningless — but it must be stated in the summary the screen reports.
- **`Domain.name` and `Domain.slug` are both `unique`.** `display_order` is not, and
  `Meta.ordering = ['display_order', 'name']` already breaks ties by name.
- **The public list cache is not invalidated by data changes.** Only the nightly beat job
  (02:00) and `PUBLIC_LIST_CACHE_TIMEOUT_SECONDS` (25h) refresh it. A new package has the
  same latency today, so domains inherit it rather than introducing it. **Deliberately not
  changed here** — see "Known consequences".

## Architecture

Three admin-gated POST routes, mirroring the scan-roots `create` + `update` pair rather than
one route switching on an `action` field. That is the pattern this screen already uses, and
it lets each route carry its own `@require_POST` gate:

```
POST /admin/domains                          admin_domain_create
POST /admin/domains/<int:domain_id>          admin_domain_update
POST /admin/domains/<int:domain_id>/delete   admin_domain_delete
```

All three live in `software/views_admin.py` beside the rule routes, and all three render
`software/partials/admin/rules_response.html` — the panel as the primary swap plus
`_mapping_card.html` out of band. That is required rather than tidy:

- a delete moves packages into `Uncategorised`, so the card's uncategorised count changes;
- any domain change alters what the add-rule form's domain `<select>` offers.

One swap target is what stops the domains table and the rules table disagreeing about what
exists — the same argument `_roots_section.html` makes for keeping its two tables in one
target.

### Placement

A **Domains** table inside the existing Category mapping panel, above the mapping-rules
table. The two are halves of one idea: the rules table already renders each rule's domain,
and the panel's heading is already `Category mapping`.

```
/admin/scan?rules=1

┌─ Category mapping ────────────────┐
│ Domains                           │
│ name           order  pkgs        │
│ Radio astro.     0      0  [save] │
│ Bioinformatics   1     23  [save] │
│ Uncategorised    5     55         │   ← no remove control
│ [___________] [0] (add domain)    │
│                                   │
│ Mapping rules                     │
│ pattern  type   domain  priority  │
│ ^casa\b  regex  Radio     100  [x]│
│ [_____] [kw v] [dom v] [100]  (+) │
│ (re-apply rules to every package) │
└───────────────────────────────────┘
```

### Data flow

`_rules_context` gains two keys:

- `domains` — a `DomainRow` per domain (`id`, `name`, `display_order`, `package_count`,
  `deletable`), built from one `Domain.objects.annotate(Count('packages'))` so the table
  costs one query whatever its size.
- `domain_error` — a plain string, rendered inline above the table.

Each route renders with `{**_rules_context(...), **_mapping_context()}`, as
`admin_category_rules` and `admin_category_rule_delete` already do — the panel needs the
rules context and the out-of-band card needs `uncategorised_label` from the mapping context.

`deletable` is `slug != UNCATEGORISED_DOMAIN_SLUG`. It decides whether the row renders a
remove control; it is **not** the gate — `admin_domain_delete` refuses independently, on the
same "marker, never a gate" contract as `header_admin_links` and the catalog screen's
categorise control.

## Decisions

### The slug is derived, never edited

`slugify(name)` on create. Renaming a domain changes `name` only; its slug is fixed for
life.

`?domain=<slug>` is URL state that `HX-Push-Url` publishes, and
`views_catalog._resolve_domain_slug` *silently drops* a slug that no longer exists. So a
slug rename would quietly degrade every shared or bookmarked catalog link into "nothing
selected", with no error raised anywhere and nothing in the response saying why. Freezing
the slug also removes a field from the form.

Two refusals follow from deriving it:

- `slugify(name)` collides with an existing slug → refuse. (`name` is unique too, but
  `Radio Astronomy` and `radio astronomy` are distinct names with the same slug.)
- `slugify(name)` is empty → refuse. `slugify('C++')` is `'c'`, but `slugify('数学')` is
  `''`, and a blank slug would be unusable as URL state.

### `display_order` is a plain number input

Like the mapping-rules table's `priority` input. No up/down buttons and no drag handles: no
reordering control exists anywhere in this design, and `Meta.ordering` already falls back to
`name`, so two domains sharing an order is harmless rather than something to validate.

### `Uncategorised` is delete-protected only

Its name and order stay editable. All three code lookups go by slug, and the slug is never
editable, so renaming it to `Needs triage` is safe. The protection only has to cover
deletion, which keeps the special case to one condition in one place.

### Delete reassigns rather than refusing

One transaction:

```python
moved = Package.objects.filter(domain=domain).update(domain=uncategorised)
domain.delete()  # CASCADEs its CategoryRule rows
```

Reported in the panel the way `recategorise` already reports its own summary line:
`removed Statistics; 4 packages moved to Uncategorised`.

Reassigning first is what avoids `PROTECT` entirely, rather than surfacing it as an error the
admin then has to work around by hand. The packages land in the triage bucket, which is what
it is for — and the catalog screen's `categorise as` control is now the way to re-home them.

## Error handling

Follows the panel's existing convention exactly:

- validation by hand from `request.POST.get(...)`, returning a plain error string — no
  `Form` class, matching `_create_rule`;
- the string goes into `domain_error` and renders inline above the table; no
  `django.contrib.messages`;
- a POST without the `HX-Request` header ends in
  `_redirect_to_screen(error=..., rules_open=True)`, so the panel reopens with the message;
- an unknown `domain_id` re-renders the panel unchanged rather than 404ing, matching
  `admin_scan_root_update`.

Messages: `A domain needs a name.` · `<name> already exists.` ·
`<name> cannot be used as a URL slug.` · `Uncategorised cannot be removed.`

## Testing

The three routes go into `test_admin_screen.ADMIN_ROUTES`, which supplies the
anonymous-redirect, non-admin-403 and GET-405-with-nothing-changed gates through the existing
parametrised tests. Behaviour tests sit beside the existing rule tests in
`test_admin_screen.py`:

- creates a domain, deriving its slug from the name
- refuses a name whose slug collides with an existing domain
- refuses a name that slugifies to empty
- refuses a blank name
- renames a domain without changing its slug
- repositions a domain via `display_order`
- reassigns a domain's packages to `Uncategorised` and deletes it
- deletes the domain's mapping rules along with it
- reports the moved-package count in the panel summary
- refuses to delete `Uncategorised`
- renders no remove control on the `Uncategorised` row
- re-renders the panel unchanged for an unknown `domain_id`
- offers a newly created domain in the add-rule form's select
- offers a newly created domain in the catalog screen's `categorise as` control

`views_admin.py` is not on the 100%-coverage list, but the 95% project gate means the
refusal branches need the tests above. No migration: `Domain` is unchanged.

## Known consequences

1. **A new domain does not appear on the public list until 02:00.** The anonymous page is a
   per-theme cached render with no invalidation on data change; a newly ingested *package*
   has exactly the same latency today. Left consistent rather than special-cased for
   domains. If this becomes annoying, the fix is one `regenerate_public_list_cache.delay()`
   call shared by ingest and these routes — a separate change, not this one.
2. **An empty domain renders as `Statistics 0 packages`** in the catalog accordion and on the
   public list. That is already true of the seeded empty domains, so it is not hidden.
3. **Deleting a domain deletes its mapping rules.** Unavoidable given `CASCADE`, and correct
   — but it means a delete-then-recreate is not a round trip, and the summary line says so.
   Because of that, `remove` is the one control in the project that asks first: it carries an
   `hx-confirm` naming the domain and its package count. A summary line explains a loss after
   it has happened; this is the only place that is not good enough, since nothing here can put
   the rules back. `hx-confirm` is a native `confirm()`, so it adds no dependency and no
   animation.
4. **Both domain forms validate before they write.** An over-long name and a negative display
   order are refused in words, not as a `DataError`/`IntegrityError` 500 — under htmx a 500
   swaps nothing, so the form would appear simply not to work. On a *rename* the slug is not
   checked at all: it is frozen, so a slug collision cannot occur, and checking anyway refused
   legitimate renames with a message that was untrue.

## Out of scope

- Reordering by drag or by up/down controls.
- Editing a slug, or any redirect for an old one.
- Merging two domains.
- A domain description or colour: `Domain` has no such field and the design shows none.
- Invalidating the public list cache (consequence 1).
