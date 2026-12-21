from __future__ import annotations

from pathlib import Path

import pytest

from src.tools.azure_devops import AzureDevOpsClient
from src.tools.workspace import get_workspace_base, resolve_path_under_workspace


def test_get_workspace_base_defaults_to_src_package(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ET_AI_STLC_WORKSPACE", raising=False)
    base = get_workspace_base()
    assert (base / "tools" / "workspace.py").is_file()


def test_get_workspace_base_respects_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("ET_AI_STLC_WORKSPACE", str(tmp_path))
    assert get_workspace_base() == tmp_path.resolve()


def test_resolve_path_under_workspace_relative(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("ET_AI_STLC_WORKSPACE", str(tmp_path))
    assert resolve_path_under_workspace("workitems/99/attachments") == tmp_path / "workitems" / "99" / "attachments"


def test_resolve_path_under_workspace_absolute_inside_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("ET_AI_STLC_WORKSPACE", str(tmp_path))
    sub = tmp_path / "out"
    assert resolve_path_under_workspace(str(sub)) == sub.resolve()


def test_resolve_path_under_workspace_rejects_escape(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("ET_AI_STLC_WORKSPACE", str(tmp_path))
    with pytest.raises(ValueError, match="must be under workspace"):
        resolve_path_under_workspace(str(tmp_path.parent / "outside"))


def test_resolve_path_under_workspace_with_root_relative(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("ET_AI_STLC_WORKSPACE", str(tmp_path))
    anchor = tmp_path / "workitems" / "7"
    anchor.mkdir(parents=True)
    got = resolve_path_under_workspace("attachments", root=anchor)
    assert got == anchor / "attachments"


def test_resolve_path_under_workspace_maps_sandbox_alias(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("ET_AI_STLC_WORKSPACE", str(tmp_path))
    anchor = tmp_path / "workitems" / "7"
    anchor.mkdir(parents=True)
    assert resolve_path_under_workspace("/workspace/artifacts/plan.json", root=anchor) == (
        anchor / "artifacts" / "plan.json"
    )


def test_resolve_path_under_workspace_with_root_rejects_parent_escape(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("ET_AI_STLC_WORKSPACE", str(tmp_path))
    anchor = tmp_path / "workitems" / "7"
    anchor.mkdir(parents=True)
    with pytest.raises(ValueError, match="must be under workspace"):
        resolve_path_under_workspace("../secrets", root=anchor)


def test_resolve_path_under_workspace_rejects_anchor_outside_workspace(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("ET_AI_STLC_WORKSPACE", str(tmp_path))
    outside = tmp_path.parent / "other_workspace_subdir"
    outside.mkdir(parents=True)
    with pytest.raises(ValueError, match="path anchor must be under workspace"):
        resolve_path_under_workspace("x", root=outside)


def test_workitem_download_attachments_rejects_output_outside_workspace(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("ET_AI_STLC_WORKSPACE", str(tmp_path))
    client = AzureDevOpsClient(org_url="https://dev.azure.com/o", project="P", pat="x")
    with pytest.raises(ValueError, match="must be under workspace"):
        client.workitem_download_attachments(work_item_id=1, output_path="/etc")


def test_workitem_download_attachments_accepts_relative_under_workspace(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("ET_AI_STLC_WORKSPACE", str(tmp_path))
    client = AzureDevOpsClient(org_url="https://dev.azure.com/o", project="P", pat="x")
    monkeypatch.setattr(client, "get_work_item", lambda **_: {"attachments": []})

    res = client.workitem_download_attachments(work_item_id=42, output_path="rel/wi/1/attachments")

    assert Path(res["output_path"]) == tmp_path / "rel" / "wi" / "1" / "attachments"
    assert res["saved_count"] == 0
