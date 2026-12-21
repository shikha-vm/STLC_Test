"""Bitbucket adapter skeletons. Replace methods capability-by-capability; do not change orchestration."""

from src.integrations.stubs import (
    NotImplementedEventAdapter,
    NotImplementedSourceControlAdapter,
    NotImplementedTestManagementAdapter,
    NotImplementedWorkTrackingAdapter,
)
from src.integrations.factories import ProviderRegistration

PROVIDER = "bitbucket"


class BitbucketWorkTrackingAdapter(NotImplementedWorkTrackingAdapter):
    def __init__(self, *, connection_id: str = "bitbucket-work") -> None:
        super().__init__(provider=PROVIDER, connection_id=connection_id)


class BitbucketSourceControlAdapter(NotImplementedSourceControlAdapter):
    def __init__(self, *, connection_id: str = "bitbucket-source") -> None:
        super().__init__(provider=PROVIDER, connection_id=connection_id)


class BitbucketTestManagementAdapter(NotImplementedTestManagementAdapter):
    def __init__(self, *, connection_id: str = "bitbucket-test") -> None:
        super().__init__(provider=PROVIDER, connection_id=connection_id)


class BitbucketEventAdapter(NotImplementedEventAdapter):
    def __init__(self, *, connection_id: str = "bitbucket-events") -> None:
        super().__init__(provider=PROVIDER, connection_id=connection_id)


REGISTRATION = ProviderRegistration(provider=PROVIDER)
