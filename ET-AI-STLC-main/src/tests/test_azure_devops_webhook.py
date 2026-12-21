from __future__ import annotations

import pytest

from src.webhooks.azure_devops_webhook import (
    AgentIdentity,
    WebhookConfig,
    assignee_matches_agent,
    build_webhook_summary,
    classify_event,
    detect_assigned_to_agent_event,
    detect_comment_mention_event,
)


def _cfg(**kwargs: object) -> WebhookConfig:
    base = {
        "shared_secret": None,
        "mention_handle": None,
        "agent_identity": AgentIdentity(),
        "max_payload_bytes": 1024 * 1024,
    }
    base.update(kwargs)
    return WebhookConfig(**base)


def test_detect_assigned_to_agent_matches_unique_name_string() -> None:
    identity = AgentIdentity(unique_names=frozenset({"agent@org.com"}))
    payload = {
        "eventType": "workitem.updated",
        "resource": {
            "fields": {
                "System.AssignedTo": {
                    "oldValue": "other@org.com",
                    "newValue": "agent@org.com",
                }
            }
        },
    }
    assert detect_assigned_to_agent_event(payload, identity) is True


def test_detect_assigned_to_agent_matches_identity_object() -> None:
    identity = AgentIdentity(unique_names=frozenset({"agent@org.com"}))
    payload = {
        "eventType": "workitem.updated",
        "resource": {
            "fields": {
                "System.AssignedTo": {
                    "oldValue": None,
                    "newValue": {
                        "displayName": "QE Agent",
                        "uniqueName": "agent@org.com",
                        "id": "abc-123",
                    },
                }
            }
        },
    }
    assert detect_assigned_to_agent_event(payload, identity) is True


def test_detect_assigned_to_agent_false_when_assignee_is_someone_else() -> None:
    identity = AgentIdentity(unique_names=frozenset({"agent@org.com"}))
    payload = {
        "eventType": "workitem.updated",
        "resource": {
            "fields": {
                "System.AssignedTo": {
                    "oldValue": "a@contoso.com",
                    "newValue": "b@contoso.com",
                }
            }
        },
    }
    assert detect_assigned_to_agent_event(payload, identity) is False


def test_detect_assigned_to_agent_false_without_identity_config() -> None:
    payload = {
        "eventType": "workitem.updated",
        "resource": {
            "fields": {
                "System.AssignedTo": {
                    "oldValue": "a@contoso.com",
                    "newValue": "b@contoso.com",
                }
            }
        },
    }
    assert detect_assigned_to_agent_event(payload, AgentIdentity()) is False


def test_detect_assigned_to_agent_false_when_assignee_field_not_changed() -> None:
    identity = AgentIdentity(unique_names=frozenset({"b@contoso.com"}))
    payload = {
        "eventType": "workitem.updated",
        "resource": {"fields": {"System.State": {"oldValue": "New", "newValue": "Active"}}},
    }
    assert detect_assigned_to_agent_event(payload, identity) is False


def test_assignee_matches_agent_display_name() -> None:
    identity = AgentIdentity(display_names=frozenset({"qe bot"}))
    assert (
        assignee_matches_agent(
            {"displayName": "QE Bot", "uniqueName": "other@x.com"},
            identity,
        )
        is True
    )


def test_detect_comment_mention_event_for_workitem_commented_with_specific_handle() -> None:
    payload = {
        "eventType": "workitem.commented",
        "resource": {"comment": "Please review this @qa-bot"},
    }
    assert detect_comment_mention_event(payload, mention_handle="@qa-bot") is True
    assert detect_comment_mention_event(payload, mention_handle="@other-bot") is False


def test_detect_comment_mention_requires_handle_no_generic_mentions() -> None:
    payload = {
        "eventType": "workitem.commented",
        "resource": {"comment": "Can @alice verify?"},
    }
    assert detect_comment_mention_event(payload, mention_handle=None) is False


def test_detect_comment_mention_event_matches_identity_token_in_system_history() -> None:
    payload = {
        "eventType": "workitem.commented",
        "resource": {
            "fields": {
                "System.History": "@<AADFB0CA-518B-6DDF-82D4-9DF9A6C2C1B6> can you try to attach now?",
            },
        },
        "detailedMessage": {
            "html": "@<AADFB0CA-518B-6DDF-82D4-9DF9A6C2C1B6> can you try to attach now?",
        },
    }
    identity = AgentIdentity(ids=frozenset({"aadfb0ca-518b-6ddf-82d4-9df9a6c2c1b6"}))
    assert detect_comment_mention_event(payload, mention_handle="@qa-team", identity=identity) is True


def test_detect_comment_mention_event_ignores_workitem_updated() -> None:
    payload = {
        "eventType": "workitem.updated",
        "resource": {
            "fields": {"System.History": {"oldValue": "", "newValue": "hey @qa-team"}},
            "revision": {"fields": {"System.History": {"newValue": "hey @qa-team"}}},
        },
    }
    assert detect_comment_mention_event(payload, mention_handle="@qa-team") is False


def test_classify_event_reports_both_flags() -> None:
    payload = {
        "eventType": "workitem.commented",
        "resource": {
            "fields": {
                "System.History": "@<AADFB0CA-518B-6DDF-82D4-9DF9A6C2C1B6> check",
            },
        },
    }
    cfg = _cfg(
        mention_handle="@qa-bot",
        agent_identity=AgentIdentity(ids=frozenset({"aadfb0ca-518b-6ddf-82d4-9df9a6c2c1b6"})),
    )
    out = classify_event(payload, cfg)
    assert out["assigned_to_work_item"] is False
    assert out["mentioned_in_comment"] is True
    assert out["matched"] is True


@pytest.mark.parametrize(
    "author",
    [
        {"createdBy": {"uniqueName": "agent@org.com"}},
        {"revisedBy": {"id": "agent-id"}},
        {"fields": {"System.ChangedBy": {"newValue": {"uniqueName": "agent@org.com"}}}},
        {"revision": {"fields": {"System.ChangedBy": {"uniqueName": "agent@org.com"}}}},
    ],
)
def test_classify_event_drops_self_authored_comment(author: dict[str, object]) -> None:
    resource = {
        **author,
        "comment": "Please review @qa-bot",
    }
    out = classify_event(
        {"eventType": "workitem.commented", "resource": resource},
        _cfg(
            mention_handle="@qa-bot",
            agent_identity=AgentIdentity(
                unique_names=frozenset({"agent@org.com"}),
                ids=frozenset({"agent-id"}),
            ),
        ),
    )
    assert out["matched"] is False
    assert out["mentioned_in_comment"] is False


def test_classify_event_does_not_treat_original_creator_as_update_author() -> None:
    cfg = _cfg(agent_identity=AgentIdentity(unique_names=frozenset({"agent@org.com"})))
    out = classify_event(
        {
            "eventType": "workitem.updated",
            "resource": {
                "createdBy": {"uniqueName": "agent@org.com"},
                "fields": {
                    "System.AssignedTo": {
                        "oldValue": "other@org.com",
                        "newValue": "agent@org.com",
                    },
                },
            },
        },
        cfg,
    )
    assert out["assigned_to_work_item"] is True
    assert out["matched"] is True


def test_classify_event_uses_comment_author_not_stale_work_item_revised_by() -> None:
    config = _cfg(
        mention_handle="@qa-bot",
        agent_identity=AgentIdentity(unique_names=frozenset({"agent@org.com"})),
    )
    self_authored = classify_event(
        {
            "eventType": "workitem.commented",
            "resource": {
                "comment": {
                    "text": "Please review @qa-bot",
                    "createdBy": {"uniqueName": "agent@org.com"},
                },
                "revisedBy": {"uniqueName": "human@org.com"},
            },
        },
        config,
    )
    human_authored = classify_event(
        {
            "eventType": "workitem.commented",
            "resource": {
                "comment": {
                    "text": "Please review @qa-bot",
                    "createdBy": {"uniqueName": "human@org.com"},
                },
                "revisedBy": {"uniqueName": "agent@org.com"},
            },
        },
        config,
    )

    assert self_authored["matched"] is False
    assert human_authored["matched"] is True


def test_webhook_config_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STLC_EVENT_PROVIDER", "azure_devops")
    for key in (
        "ADO_WEBHOOK_SHARED_SECRET",
        "ADO_WEBHOOK_MENTION_HANDLE",
        "ADO_WEBHOOK_MAX_PAYLOAD_BYTES",
        "ADO_AGENT_IDENTITY_UNIQUE_NAMES",
        "ADO_AGENT_IDENTITY_DISPLAY_NAMES",
        "ADO_AGENT_IDENTITY_IDS",
    ):
        monkeypatch.delenv(key, raising=False)
    with pytest.raises(ValueError, match="ADO_WEBHOOK_SHARED_SECRET"):
        WebhookConfig.from_env()
    monkeypatch.setenv("ADO_WEBHOOK_SHARED_SECRET", "test-secret")
    cfg = WebhookConfig.from_env()
    assert cfg.max_payload_bytes == 1024 * 1024
    assert cfg.mention_handle is None
    assert cfg.agent_identity.is_configured() is False


def test_build_webhook_summary_uses_actual_work_item_id_not_update_id() -> None:
    payload = {
        "eventType": "workitem.updated",
        "resource": {
            "id": 27,
            "workItemId": 10690,
            "fields": {
                "System.AssignedTo": {
                    "oldValue": "a@contoso.com",
                    "newValue": "agent@org.com",
                }
            },
            "revision": {
                "id": 10690,
                "fields": {
                    "System.TeamProject": "Asset Migration - Cognitive",
                },
            },
        },
    }
    cfg = _cfg(agent_identity=AgentIdentity(unique_names=frozenset({"agent@org.com"})))

    summary, prompt = build_webhook_summary(payload, cfg)

    assert summary["work_item_id"] == 10690
    assert summary["project_name"] == "Asset Migration - Cognitive"
    assert prompt is not None
    assert "Azure DevOps" not in prompt
    assert "Resource JSON" not in prompt
    assert "System.AssignedTo" not in prompt
