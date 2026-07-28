"""Liveness and readiness views for the ilifu Software Catalog."""

from django.http import HttpRequest, JsonResponse


def healthz(request: HttpRequest) -> JsonResponse:
    """Report that the process is alive.

    This is a liveness probe, not a readiness probe: it must not touch the
    database, cache, or any other external dependency, so that an unhealthy
    downstream service never causes an orchestrator to kill a process that is
    otherwise able to serve traffic.
    """
    return JsonResponse({'status': 'ok'})
