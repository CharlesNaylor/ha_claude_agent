"""Run with pytest-homeassistant-custom-component from the repository root."""
import pytest


@pytest.fixture(autouse=True)
def _custom_integrations(enable_custom_integrations):
    """Load custom_components/ from this repository."""
