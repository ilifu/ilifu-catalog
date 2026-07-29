"""Routes for the software request screen.

Mounted by `ilifu_catalog.urls` under the `software/` prefix, so these
resolve to `/software/request` and `/software/request/name-check` — no
trailing slash, matching every other route this project's `catalog`
screen exposes under `/software/...` (e.g. `software/results`,
`software/detail`).
"""

from __future__ import annotations

from django.urls import URLPattern, path

from . import views

urlpatterns: list[URLPattern] = [
    path('request', views.request_form, name='software_request'),
    path('request/name-check', views.request_name_check, name='software_request_name_check'),
]
