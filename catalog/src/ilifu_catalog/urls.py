"""URL configuration for the ilifu Software Catalog."""

from django.urls import URLPattern, URLResolver, path

from ilifu_catalog.software.api import api
from ilifu_catalog.views import healthz

# `api.urls` resolves to an `include()`-style tuple whose pattern list holds
# `URLResolver` entries (one per ninja router), not bare `URLPattern`s, so the
# list as a whole has to be typed widely enough to hold both.
urlpatterns: list[URLPattern | URLResolver] = [
    path('healthz', healthz, name='healthz'),
    path('api/', api.urls),
]
