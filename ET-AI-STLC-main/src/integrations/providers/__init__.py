"""Shared registration catalog for implemented providers and declared skeletons."""

from src.integrations.factories import ProviderRegistration
from src.integrations.providers.azure_devops import REGISTRATION as AZURE_DEVOPS_REGISTRATION

from src.integrations.providers.bitbucket import (
    BitbucketEventAdapter,
    BitbucketSourceControlAdapter,
    BitbucketTestManagementAdapter,
    BitbucketWorkTrackingAdapter,
    REGISTRATION as BITBUCKET_REGISTRATION,
)
from src.integrations.providers.github import REGISTRATION as GITHUB_REGISTRATION
from src.integrations.providers.none import REGISTRATIONS as DISABLED_REGISTRATIONS
from src.integrations.providers.gitlab import (
    GitLabSourceControlAdapter,
    GitLabTestManagementAdapter,
    GitLabWorkTrackingAdapter,
    REGISTRATION as GITLAB_REGISTRATION,
)
from src.integrations.providers.jira import (
    JiraEventAdapter,
    JiraSourceControlAdapter,
    JiraTestManagementAdapter,
    JiraWorkTrackingAdapter,
    REGISTRATION as JIRA_REGISTRATION,
)
from src.integrations.providers.rally import (
    RallyEventAdapter,
    RallySourceControlAdapter,
    RallyTestManagementAdapter,
    RallyWorkTrackingAdapter,
    REGISTRATION as RALLY_REGISTRATION,
)


PROVIDER_ADAPTER_STUBS = {
    "rally": {
        "work_tracking": RallyWorkTrackingAdapter,
        "source_control": RallySourceControlAdapter,
        "test_management": RallyTestManagementAdapter,
        "event": RallyEventAdapter,
    },
    "bitbucket": {
        "work_tracking": BitbucketWorkTrackingAdapter,
        "source_control": BitbucketSourceControlAdapter,
        "test_management": BitbucketTestManagementAdapter,
        "event": BitbucketEventAdapter,
    },
}

PROVIDER_REGISTRATIONS: dict[str, ProviderRegistration] = {
    registration.provider: registration
    for registration in (
        AZURE_DEVOPS_REGISTRATION,
        JIRA_REGISTRATION,
        RALLY_REGISTRATION,
        GITLAB_REGISTRATION,
        GITHUB_REGISTRATION,
        BITBUCKET_REGISTRATION,
        *DISABLED_REGISTRATIONS,
    )
}

__all__ = ["PROVIDER_ADAPTER_STUBS", "PROVIDER_REGISTRATIONS"]
