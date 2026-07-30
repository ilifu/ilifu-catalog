"""Routes for the software request screen.

Mounted at the root by `ilifu_catalog.urls`, so these resolve to
`/request` and `/request/name-check` — no trailing slash, matching every
other screen route this project exposes (e.g. `/results`, `/detail`).
"""

from __future__ import annotations

from django.urls import URLPattern, path

from . import views

urlpatterns: list[URLPattern] = [
    path('request', views.request_form, name='software_request'),
    path('request/name-check', views.request_name_check, name='software_request_name_check'),
]
