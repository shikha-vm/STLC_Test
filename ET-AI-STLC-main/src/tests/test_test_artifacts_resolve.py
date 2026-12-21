"""Tests for artifact path resolution (workspace-relative and .publish.json fallback)."""

from __future__ import annotations

import pytest

from src.tools.test_artifacts import resolve_artifact_path


def test_resolve_artifact_path_fallback_publish_json_to_json(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv("ET_AI_STLC_WORKSPACE", str(tmp_path))
    target = tmp_path / "artifacts" / "test-designs"
    target.mkdir(parents=True)
    real = target / "US10322_foo_test-design.json"
    real.write_text("{}", encoding="utf-8")

    got = resolve_artifact_path("artifacts/test-designs/US10322_foo_test-design.publish.json")

    assert got.resolve() == real.resolve()


def test_resolve_artifact_path_exact_name_wins_over_fallback(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv("ET_AI_STLC_WORKSPACE", str(tmp_path))
    d = tmp_path / "artifacts" / "test-designs"
    d.mkdir(parents=True)
    publish = d / "a.publish.json"
    plain = d / "a.json"
    publish.write_text('{"x":1}', encoding="utf-8")
    plain.write_text('{"x":2}', encoding="utf-8")

    got = resolve_artifact_path("artifacts/test-designs/a.publish.json")

    assert got.resolve() == publish.resolve()
