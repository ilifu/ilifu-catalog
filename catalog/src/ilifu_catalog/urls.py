"""URL configuration for the ilifu Software Catalog."""

from django.urls import URLPattern, path

from ilifu_catalog.views import healthz

urlpatterns: list[URLPattern] = [
    path('healthz', healthz, name='healthz'),
]
