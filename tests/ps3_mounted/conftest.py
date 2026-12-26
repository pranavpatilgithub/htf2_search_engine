"""Run project A's own test suite, unchanged, against the engine mounted at /ps3."""
import pytest

from tests.integration.conftest import engine  # noqa: F401
from tests.ps3.conftest import api, page  # noqa: F401


@pytest.fixture(scope="session")
def base_url(engine):  # noqa: F811
    return engine + "/ps3"
