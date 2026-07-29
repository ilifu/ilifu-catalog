"""Shared pytest fixtures for the ilifu_catalog test suite."""

import pytest
from django.test import Client


@pytest.fixture
def api_client() -> Client:
    """A Django test client for exercising HTTP endpoints without touching the database."""
    return Client()
