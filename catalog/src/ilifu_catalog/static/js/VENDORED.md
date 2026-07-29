# Vendored frontend libraries

Vendored locally rather than loaded from a CDN so the app works without
external network access (a hard requirement for the ilifu cluster
environment). Update in place by re-downloading the same file names.

| file | library | version | source | licence |
|---|---|---|---|---|
| `htmx.min.js` | [htmx](https://htmx.org/) | 2.0.4 | https://unpkg.com/htmx.org@2.0.4/dist/htmx.min.js | 0BSD |
| `alpine.min.js` | [Alpine.js](https://alpinejs.dev/) | 3.14.9 (`cdn.min.js` bundle) | https://unpkg.com/alpinejs@3.14.9/dist/cdn.min.js | MIT |
