"""
Single workspace root for agent filesystem tools, ADO download paths, and trace artifacts.

Set ``ET_AI_STLC_WORKSPACE`` to an absolute path (e.g. your container mount). When unset, defaults
to the ``src/`` package directory (sibling of ``tools/``), matching the historical layout.

Execution traces from the ADO webhook runner are stored under ``<workspace>/_trace_store/`` so they
stay outside per-work-item agent directories (see ``get_internal_trace_store_dir``).
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Optional

from andromeda.utils.confined_filesystem import ConfinedFilesystem
from src.security import positive_int

_ENV_VAR = "ET_AI_STLC_WORKSPACE"
_INTERNAL_TRACE_DIRNAME = "_trace_store"
_runtime_workspace: ContextVar[Optional[Path]] = ContextVar("stlc_runtime_workspace", default=None)


def workspace_filesystem(root: Optional[Path] = None) -> ConfinedFilesystem:
    """Use descriptor-relative I/O, retaining the trusted root's lexical path.

    Resolving a mutable root here would authorize a symlink replacement. The
    filesystem walks both the root and every child without following links.
    """
    outer = get_workspace_base()
    anchor = Path(root).absolute() if root is not None else outer
    _require_under_root(outer, anchor, str(anchor))
    return ConfinedFilesystem(
        [anchor], allow_symlinks=False,
        max_read_bytes=positive_int("STLC_ATTACHMENT_MAX_BYTES", 64 * 1024 * 1024),
    )


@contextmanager
def workspace_base_scope(root: Optional[Path]):
    """Select a managed invocation's root without mutating process environment."""
    token = _runtime_workspace.set(root.resolve() if root is not None else None)
    try:
        yield
    finally:
        _runtime_workspace.reset(token)


def get_workspace_base() -> Path:
    """
    Return the resolved workspace root. Relative paths in ADO file tools resolve under this directory.
    """
    runtime_root = _runtime_workspace.get()
    if runtime_root is not None:
        return runtime_root
    raw = os.environ.get(_ENV_VAR, "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    return _default_workspace_base()


def _default_workspace_base() -> Path:
    return Path(__file__).resolve().parent.parent


def get_internal_trace_store_dir() -> Path:
    """
    Directory for webhook-written execution traces (not visible to agent filesystem tools when each
    run uses a scoped root under ``workitems/<id>/``).
    """
    d = get_workspace_base().resolve() / _INTERNAL_TRACE_DIRNAME
    d.mkdir(parents=True, exist_ok=True)
    return d


def resolve_path_under_workspace(user_path: str, *, root: Optional[Path] = None) -> Path:
    """
    Resolve a user-provided path for creating directories and writing files under the workspace.

    Relative paths are joined to ``root`` when given (typically the current run's agent directory),
    otherwise to :func:`get_workspace_base`. Resolved paths must lie inside ``root`` when ``root``
    is set, and always inside :func:`get_workspace_base` (after resolving ``..`` where supported).
    """
    if not user_path or not str(user_path).strip():
        raise ValueError("output_path is required")
    outer = get_workspace_base().resolve()
    anchor = outer if root is None else Path(root).expanduser().resolve()
    try:
        anchor.relative_to(outer)
    except ValueError as exc:
        raise ValueError(f"path anchor must be under workspace {outer}, got {anchor}") from exc

    raw = str(user_path).strip()
    p = Path(raw).expanduser()
    if root is not None and p.is_absolute():
        try:
            p = anchor / p.relative_to("/workspace")
        except ValueError:
            pass
    if p.is_absolute():
        resolved = p.resolve()
    else:
        resolved = (anchor / p).resolve()

    _require_under_root(outer, resolved, raw)
    _require_under_root(anchor, resolved, raw)
    return resolved


def _require_under_root(root: Path, candidate: Path, display: str) -> None:
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise ValueError(
            f"Path must be under workspace {root} (set {_ENV_VAR} if needed), got: {display!r}"
        ) from exc
