"""Rally adapter skeletons. Replace methods capability-by-capability; do not change orchestration."""

from src.integrations.stubs import (
    NotImplementedEventAdapter,
    NotImplementedSourceControlAdapter,
    NotImplementedTestManagementAdapter,
    NotImplementedWorkTrackingAdapter,
)
from src.integrations.factories import ProviderRegistration

PROVIDER = "rally"


class RallyWorkTrackingAdapter(NotImplementedWorkTrackingAdapter):
    def __init__(self, *, connection_id: str = "rally-work") -> None:
        super().__init__(provider=PROVIDER, connection_id=connection_id)


class RallySourceControlAdapter(NotImplementedSourceControlAdapter):
    def __init__(self, *, connection_id: str = "rally-source") -> None:
        super().__init__(provider=PROVIDER, connection_id=connection_id)


class RallyTestManagementAdapter(NotImplementedTestManagementAdapter):
    def __init__(self, *, connection_id: str = "rally-test") -> None:
        super().__init__(provider=PROVIDER, connection_id=connection_id)


class RallyEventAdapter(NotImplementedEventAdapter):
    def __init__(self, *, connection_id: str = "rally-events") -> None:
        super().__init__(provider=PROVIDER, connection_id=connection_id)


REGISTRATION = ProviderRegistration(provider=PROVIDER)
