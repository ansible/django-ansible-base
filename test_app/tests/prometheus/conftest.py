import pytest
from prometheus_client import CollectorRegistry


@pytest.fixture
def prometheus_registry():
    """An isolated CollectorRegistry for test-scoped metrics."""
    return CollectorRegistry()


@pytest.fixture
def admin_user(django_user_model):
    return django_user_model.objects.create_superuser(username='prometheus_admin', password='pass', email='prometheus_admin@example.com')
