from __future__ import annotations

import base64
import mimetypes
from pathlib import Path
from typing import Any

from andromeda.tools import tool


def _resolve_under_agent_root(user_path: str, agent_root: Path) -> Path:
    """Resolve a path to a file under ``agent_root`` (same boundary as ``allowed_dirs`` for fs tools)."""
    raw = user_path.strip()
    if not raw:
        raise ValueError("file_path is required")
    anchor = agent_root.expanduser().resolve()
    p = Path(raw).expanduser()
    candidate = (anchor / p).resolve() if not p.is_absolute() else p.resolve()
    try:
        candidate.relative_to(anchor)
    except ValueError as exc:
        raise ValueError(
            f"Image path must resolve under the agent workspace {anchor}, got {raw!r}",
        ) from exc
    return candidate


def _guess_mime_type(file_path: Path) -> str:
    guessed, _ = mimetypes.guess_type(str(file_path))
    return guessed or "application/octet-stream"


def make_view_image_tool(agent_workspace: Path | str):
    """Factory: ``view_image`` scoped to ``agent_workspace`` (same root as shell / ``read_file``)."""
    anchor = Path(agent_workspace).expanduser().resolve()

    @tool
    def view_image(file_path: str) -> list[dict[str, Any]]:
        """Open a workspace image so you can see it in your own context (multimodal tool result).

        Use this when pixel content matters—screenshots, UI captures, diagrams, or extracted
        attachments—after you have a real file path (for example ``artifacts/foo.png`` from
        Playwright, or paths under ``workitems/.../attachments``).

        Pass ``file_path`` like ``read_file``: relative paths are under your **agent workspace**,
        not the Python process cwd. Absolute paths are allowed only if they still resolve inside
        that same workspace.

        After the tool returns, treat the image as visible to you in the next turn; reason from it
        directly instead of assuming file paths alone are enough.
        """
        if not file_path or not file_path.strip():
            raise ValueError("file_path is required")

        image_path = _resolve_under_agent_root(file_path, anchor)

        if not image_path.is_file():
            raise FileNotFoundError(f"Image file not found: {image_path}")

        image_bytes = image_path.read_bytes()
        media_type = _guess_mime_type(image_path)
        data_url = f"data:{media_type};base64,{base64.b64encode(image_bytes).decode('ascii')}"
        return [{"type": "image_url", "image_url": {"url": data_url}}]

    return view_image


__all__ = ["make_view_image_tool"]
