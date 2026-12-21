"""GitLab API client and canonical agent-facing tools.
Handles authentication, project resolution, issues (work tracking), notes (comments),
attachments, and merge requests (source control).
"""

from __future__ import annotations

import base64
import logging
import mimetypes
import os
import re
import shutil
import time
from io import BytesIO
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence
from urllib import error, request
from urllib.parse import quote, urlparse

import httpx

from andromeda.tools import tool

from src.integrations.models import ExternalId
from src.tools.workspace import get_workspace_base, resolve_path_under_workspace, workspace_filesystem
from src.tools.downloads import AttachmentBudget, read_bounded_response
from src.security import require_repository_access
from src.observability import contains_runtime_secret

logger = logging.getLogger(__name__)


class GitLabError(RuntimeError):
    """Raised when a GitLab API request or domain operation fails."""
    pass


class _MediaRedirectHandler(request.HTTPRedirectHandler):
    def __init__(
        self,
        validate_url: Callable[[str], str],
        is_gitlab_host: Callable[[str], bool],
    ) -> None:
        self.validate_url = validate_url
        self.is_gitlab_host = is_gitlab_host

    def redirect_request(
        self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str
    ) -> request.Request | None:
        self.validate_url(newurl)
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req and not self.is_gitlab_host(newurl):
            # urllib normalizes header names; remove by their actual spelling.
            for name in list(new_req.headers) + list(new_req.unredirected_hdrs):
                if name.lower() in {"private-token", "authorization"}:
                    new_req.remove_header(name)
        return new_req


_IMAGE_EXTENSIONS = {
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".bmp",
    ".webp",
    ".svg",
    ".tif",
    ".tiff",
}

_MD_IMAGE_RE = re.compile(r"""!\[(?P<alt>[^\]]*)\]\((?P<url>[^\s\)]+)(?:\s+["'][^"']*["'])?\)""")
_HTML_IMAGE_RE = re.compile(r"""<img\b[^>]*\bsrc=["'](?P<url>[^"']+)["']""", re.IGNORECASE)
_MD_ATTACHMENT_RE = re.compile(r"""\[[^\]]*\]\((?P<url>[^\s\)]+)(?:\s+["'][^"']*["'])?\)""")


def _parse_csv(value: Optional[str]) -> List[str]:
    if not value or not value.strip():
        return []
    return [part.strip() for part in value.split(",") if part.strip()]


def _format_subtask_description(text: str) -> str:
    """Normalize and format test case subtask description into clean GitLab Markdown."""
    if not text:
        return ""
    clean = text.replace(r"\n", chr(10)).replace(r"\t", chr(9)).strip()
    if "###" in clean or "## " in clean:
        return clean

    lines = clean.splitlines()
    summary_lines: List[str] = []
    preconditions: List[str] = []
    steps: List[str] = []
    expected_lines: List[str] = []
    current_section = "summary"

    for line in lines:
        s = line.strip()
        if not s:
            continue
        lower = s.lower()
        if lower.startswith("preconditions:") or lower.startswith("precondition:"):
            current_section = "preconditions"
            content = s.split(":", 1)[1].strip()
            if content:
                preconditions.append(content)
            continue
        elif lower.startswith("steps:") or lower.startswith("test steps:"):
            current_section = "steps"
            content = s.split(":", 1)[1].strip()
            if content:
                steps.append(content)
            continue
        elif lower.startswith("expected:") or lower.startswith("expected result:") or lower.startswith("assertions:"):
            current_section = "expected"
            content = s.split(":", 1)[1].strip()
            if content:
                expected_lines.append(content)
            continue

        if current_section == "summary":
            if ":" in s and not s.startswith("-"):
                k, v = s.split(":", 1)
                summary_lines.append(f"- **{k.strip()}**: {v.strip()}")
            else:
                summary_lines.append(s)
        elif current_section == "preconditions":
            if not s.startswith("-") and not s.startswith("*"):
                preconditions.append(f"- {s}")
            else:
                preconditions.append(s)
        elif current_section == "steps":
            steps.append(s)
        elif current_section == "expected":
            expected_lines.append(s)

    parts: List[str] = []
    if summary_lines:
        parts.append("### Summary\n" + "\n".join(summary_lines))
    if preconditions:
        parts.append("### Preconditions\n" + "\n".join(preconditions))
    if steps:
        formatted_steps = []
        for idx, step in enumerate(steps, 1):
            if re.match(r"^\d+\.", step):
                formatted_steps.append(step)
            elif step.startswith("- ") or step.startswith("* "):
                formatted_steps.append(f"{idx}. {step[2:]}")
            else:
                formatted_steps.append(f"{idx}. {step}")
        parts.append("### Test Steps\n" + "\n".join(formatted_steps))
    if expected_lines:
        parts.append("### Expected Result\n" + "\n".join(expected_lines))

    return "\n\n".join(parts) if parts else clean


class GitLabClient:
    """Synchronous client for the GitLab v4 REST API."""

    def __init__(
        self,
        *,
        base_url: Optional[str] = None,
        token: Optional[str] = None,
        default_project: Optional[str] = None,
        path_resolve_anchor: Optional[Path] = None,
        timeout_s: float = 30.0,
    ) -> None:
        raw_url = base_url or os.getenv("GITLAB_URL") or "https://gitlab.com"
        parsed = urlparse(raw_url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("GITLAB_URL must be HTTPS without embedded credentials, query or fragment")
        self.base_url = raw_url.rstrip("/")
        self.api_url = f"{self.base_url}/api/v4"
        self.token = (token or os.getenv("GITLAB_TOKEN") or "").strip()
        if not self.token:
            raise GitLabError("GITLAB_TOKEN is required for GitLab integration")
        self.default_project = (default_project or os.getenv("GITLAB_PROJECT") or "").strip()
        self.path_resolve_anchor = (
            Path(path_resolve_anchor).expanduser().resolve()
            if path_resolve_anchor is not None
            else get_workspace_base()
        )
        self.timeout_s = timeout_s
        self.active_branch: Optional[str] = None
        self.active_work_item_id: Optional[str] = None
        self._user_cache: Dict[str, Dict[str, Any]] = {}

    def _require_repository(self, project: str | int) -> None:
        path = str(project)
        if path.isdecimal():
            path = str(self.get_project(path).get("path_with_namespace") or "")
        namespace, _, name = path.rpartition("/")
        require_repository_access("gitlab", namespace, name)

    def authorization_header(self) -> str:
        return f"Bearer {self.token}"

    def auth_headers(self) -> Dict[str, str]:
        return {
            "PRIVATE-TOKEN": self.token,
            "Accept": "application/json",
        }

    def _encode_project(self, project: str | int) -> str:
        s = str(project).strip()
        if not s:
            if not self.default_project:
                raise GitLabError("No project specified and GITLAB_PROJECT is unset")
            s = self.default_project
        return quote(s, safe="")

    def parse_issue_reference(self, raw_id: ExternalId) -> tuple[str, int]:
        """Parse an external ID such as '42', 'group/proj#42', or 'proj:42'."""
        s = str(raw_id).strip()
        if "#" in s:
            proj, iid = s.rsplit("#", 1)
            return proj.strip(), int(iid.strip())
        if ":" in s:
            proj, iid = s.rsplit(":", 1)
            return proj.strip(), int(iid.strip())
        if not s.isdecimal():
            raise GitLabError(f"Invalid GitLab issue identifier: {raw_id!r}")
        if not self.default_project:
            raise GitLabError(
                f"Issue '{raw_id}' does not include a project and GITLAB_PROJECT is unset"
            )
        return self.default_project, int(s)

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        json_body: Optional[Any] = None,
        files: Optional[Any] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> Any:
        url = f"{self.api_url}/{path.lstrip('/')}"
        merged_headers = {**self.auth_headers(), **(headers or {})}
        if files is not None:
            merged_headers.pop("Content-Type", None)
            merged_headers.pop("Accept", None)
        for attempt in range(3):
            if attempt and files:
                # Rewind multipart streams after a rejected (429) upload.
                for value in files.values():
                    stream = value[1] if isinstance(value, tuple) else value
                    if callable(getattr(stream, "seek", None)):
                        stream.seek(0)
            try:
                with httpx.Client(timeout=self.timeout_s, follow_redirects=False) as client:
                    resp = client.request(
                        method, url, params=params, json=json_body,
                        files=files, headers=merged_headers,
                    )
            except httpx.TransportError as exc:
                if method.upper() in {"GET", "HEAD"} and attempt < 2:
                    time.sleep(1)
                    continue
                raise GitLabError(f"GitLab network error on {method} {url}: {exc}") from exc
            retryable = resp.status_code == 429 or (
                method.upper() in {"GET", "HEAD"} and resp.status_code in {500, 502, 503, 504}
            )
            if not retryable or attempt == 2:
                break
            try:
                delay = float(resp.headers.get("Retry-After") or 1)
            except (TypeError, ValueError):
                delay = 1
            time.sleep(min(max(delay, 0), 5))

        if not resp.is_success:
            err_detail = resp.text
            try:
                data = resp.json()
                if isinstance(data, dict):
                    err_detail = data.get("message") or data.get("error") or resp.text
            except Exception:
                pass
            raise GitLabError(f"GitLab API error {resp.status_code} ({method} {url}): {err_detail}")

        if resp.status_code == 204:
            return {}
        try:
            return resp.json()
        except Exception:
            return resp.text

    def get_project(self, project_id_or_path: str | int) -> Dict[str, Any]:
        encoded = self._encode_project(project_id_or_path)
        return self._request("GET", f"projects/{encoded}")

    def _paginate(self, path: str, *, params: Optional[Dict[str, Any]] = None, top: int = 100) -> List[Dict[str, Any]]:
        if top <= 0:
            return []
        rows: List[Dict[str, Any]] = []
        per_page = min(top, 100)
        page = 1
        while len(rows) < top:
            batch = self._request("GET", path, params={**(params or {}), "page": page, "per_page": per_page})
            if not isinstance(batch, list):
                raise GitLabError("GitLab paginated response was not a list")
            rows.extend(batch)
            if len(batch) < per_page:
                break
            page += 1
        return rows[:top]

    def user_resolve(self, identity: str) -> Dict[str, Any]:
        """Resolve a username or numeric ID to GitLab user details."""
        clean = (identity or "").strip().lstrip("@")
        if not clean:
            raise GitLabError("User identity cannot be empty")
        if clean.lower() in self._user_cache:
            return self._user_cache[clean.lower()]

        if clean.isdecimal():
            try:
                user = self._request("GET", f"users/{clean}")
                if isinstance(user, dict) and user.get("id"):
                    self._user_cache[clean] = user
                    if user.get("username"):
                        self._user_cache[user["username"].lower()] = user
                    return user
            except Exception:
                pass

        users = self._request("GET", "users", params={"username": clean})
        matches = [user for user in users if str(user.get("username", "")).lower() == clean.lower()] if isinstance(users, list) else []
        if len(matches) == 1:
            user = matches[0]
            self._user_cache[clean.lower()] = user
            if user.get("id"):
                self._user_cache[str(user["id"])] = user
            return user

        users = self._request("GET", "users", params={"search": clean})
        matches = [user for user in users if clean.lower() in {
            str(user.get("username", "")).lower(), str(user.get("email", "")).lower(),
            str(user.get("public_email", "")).lower(),
        }] if isinstance(users, list) else []
        if len(matches) == 1:
            user = matches[0]
            self._user_cache[clean.lower()] = user
            return user

        raise GitLabError(f"GitLab user not found: {identity}")

    def resolve_assignee_id(self, identity: Optional[str]) -> Optional[int]:
        """Resolve an identity or username to a numeric GitLab assignee ID."""
        if not identity or not identity.strip():
            return None
        clean = identity.strip().lstrip("@")
        if clean.isdecimal():
            return int(clean)
        try:
            user = self.user_resolve(clean)
            return int(user["id"])
        except Exception:
            raise GitLabError(f"Could not resolve assignee {identity!r} to GitLab user ID")

    def issue_get(self, raw_id: ExternalId, include_notes: bool = True, notes_top: int = 100) -> Dict[str, Any]:
        project, iid = self.parse_issue_reference(raw_id)
        encoded = self._encode_project(project)
        issue = self._request("GET", f"projects/{encoded}/issues/{iid}")
        if include_notes:
            notes = self.issue_notes_list(raw_id, top=notes_top)
            issue["notes"] = notes
        issue["project_id_or_path"] = project
        return issue

    def issue_search(
        self,
        query: Optional[str] = None,
        state: Optional[str] = None,
        labels_csv: Optional[str] = None,
        assignee_username: Optional[str] = None,
        top: int = 50,
        project_override: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {"per_page": min(top, 100)}
        if query:
            params["search"] = query
        if state:
            params["state"] = "opened" if state.lower() in {"active", "open", "opened"} else state
        if labels_csv:
            params["labels"] = ",".join(_parse_csv(labels_csv))
        if assignee_username:
            params["assignee_username"] = assignee_username

        target_project = project_override or self.default_project
        if target_project:
            encoded = self._encode_project(target_project)
            path = f"projects/{encoded}/issues"
        else:
            path = "issues"
        return self._paginate(path, params=params, top=top)

    def issue_create(
        self,
        title: str,
        description: Optional[str] = None,
        labels_csv: Optional[str] = None,
        state: Optional[str] = None,
        assignee_ids: Optional[List[int]] = None,
        project_override: Optional[str] = None,
        issue_type: str = "issue",
    ) -> Dict[str, Any]:
        target_project = project_override or self.default_project
        if not target_project:
            raise GitLabError("Cannot create issue without a configured project")
        encoded = self._encode_project(target_project)
        body: Dict[str, Any] = {
            "title": title.strip(),
            "issue_type": issue_type,
        }
        if description:
            body["description"] = description.replace(r"\n", chr(10)).replace(r"\t", chr(9)).strip()
        if labels_csv:
            body["labels"] = ",".join(_parse_csv(labels_csv))
        if assignee_ids:
            body["assignee_ids"] = assignee_ids

        created = self._request("POST", f"projects/{encoded}/issues", json_body=body)
        if state and state.lower() == "closed":
            created = self._request(
                "PUT",
                f"projects/{encoded}/issues/{created['iid']}",
                json_body={"state_event": "close"},
            )
        created["project_id_or_path"] = target_project
        return created

    def issue_update(
        self,
        raw_id: ExternalId,
        state: Optional[str] = None,
        title: Optional[str] = None,
        description: Optional[str] = None,
        labels_csv: Optional[str] = None,
        add_labels: Optional[List[str]] = None,
        remove_labels: Optional[List[str]] = None,
        assignee_ids: Optional[List[int]] = None,
    ) -> Dict[str, Any]:
        project, iid = self.parse_issue_reference(raw_id)
        encoded = self._encode_project(project)
        body: Dict[str, Any] = {}
        if title is not None:
            body["title"] = title
        if description is not None:
            body["description"] = description
        if state:
            s = state.strip().lower()
            if s in {"close", "closed"}:
                body["state_event"] = "close"
            elif s in {"reopen", "open", "opened", "active", "in_progress", "in progress", "planned"}:
                body["state_event"] = "reopen"
        if labels_csv is not None:
            body["labels"] = ",".join(_parse_csv(labels_csv))
        if add_labels:
            body["add_labels"] = ",".join(add_labels)
        if remove_labels:
            body["remove_labels"] = ",".join(remove_labels)
        if assignee_ids is not None:
            body["assignee_ids"] = assignee_ids

        if not body:
            return self.issue_get(raw_id, include_notes=False)
        updated = self._request("PUT", f"projects/{encoded}/issues/{iid}", json_body=body)
        updated["project_id_or_path"] = project
        return updated

    def issue_notes_list(self, raw_id: ExternalId, top: int = 50) -> List[Dict[str, Any]]:
        project, iid = self.parse_issue_reference(raw_id)
        encoded = self._encode_project(project)
        # Select newest comments first so bounded reads include current approvals.
        notes = self._paginate(
            f"projects/{encoded}/issues/{iid}/notes",
            params={"sort": "desc", "order_by": "created_at"}, top=top,
        )
        return list(reversed(notes))

    def issue_note_create(self, raw_id: ExternalId, body: str) -> Dict[str, Any]:
        project, iid = self.parse_issue_reference(raw_id)
        encoded = self._encode_project(project)
        cleaned_body = body.replace(r"\n", chr(10)).replace(r"\t", chr(9)).strip()
        return self._request(
            "POST",
            f"projects/{encoded}/issues/{iid}/notes",
            json_body={"body": cleaned_body},
        )

    def issue_link_create(
        self,
        source_id: ExternalId,
        target_id: ExternalId,
        link_type: str = "relates_to",
    ) -> Dict[str, Any]:
        src_proj, src_iid = self.parse_issue_reference(source_id)
        tgt_proj, tgt_iid = self.parse_issue_reference(target_id)
        encoded_src = self._encode_project(src_proj)
        tgt_project_obj = self.get_project(tgt_proj)
        body = {
            "target_project_id": tgt_project_obj["id"],
            "target_issue_iid": int(tgt_iid),
            "link_type": link_type if link_type in {"relates_to", "blocks", "is_blocked_by"} else "relates_to",
        }
        return self._request("POST", f"projects/{encoded_src}/issues/{src_iid}/links", json_body=body)

    def _detect_active_branch(self) -> Optional[str]:
        if getattr(self, "active_branch", None):
            return self.active_branch
        repos_dir = self.path_resolve_anchor / "repos"
        if repos_dir.is_dir():
            for repo_subdir in sorted(repos_dir.iterdir()):
                if repo_subdir.is_dir() and (repo_subdir / ".git").is_dir():
                    try:
                        from src.webhooks.agent_runner import _git_capture
                        b = _git_capture(["branch", "--show-current"], cwd=repo_subdir, timeout_s=5).strip()
                        if b:
                            return b
                    except Exception:
                        pass
        if getattr(self, "active_work_item_id", None):
            return f"agent/wi-{self.active_work_item_id}"
        return None

    def commit_file_to_branch(
        self,
        file_path: str | Path,
        branch: Optional[str] = None,
        target_path: Optional[str] = None,
        commit_message: Optional[str] = None,
        project_override: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Commit a file directly to a branch in GitLab."""
        target_project = project_override or self.default_project
        if not target_project:
            raise GitLabError("Cannot commit file without a configured project")
        self._require_repository(target_project)
        encoded = self._encode_project(target_project)
        p = resolve_path_under_workspace(str(file_path), root=self.path_resolve_anchor)
        if not p.is_file():
            raise FileNotFoundError(f"File to commit not found: {p}")

        target_branch = branch or self._detect_active_branch()
        if not target_branch:
            raise GitLabError("Cannot commit file: no branch specified and no active branch detected")
        if target_branch in {"main", "master"}:
            raise GitLabError(
                f"Refusing to commit to protected branch '{target_branch}'. A feature or agent branch is required."
            )
        rel_path = target_path or f"artifacts/{p.name}"
        rel_path = rel_path.lstrip("/")
        # Retain the explicit library API, but apply the same publication rules
        # as the guarded repository publisher. Evidence belongs in uploads.
        from src.webhooks.agent_runner import _SENSITIVE_REPOSITORY_PATH_RE, _RUN_LOCAL_REPOSITORY_PATH_RE
        if (".." in Path(rel_path).parts or _SENSITIVE_REPOSITORY_PATH_RE.search(rel_path)
                or _RUN_LOCAL_REPOSITORY_PATH_RE.search(rel_path)):
            raise GitLabError("Sensitive files and generated evidence cannot be committed as source")

        with workspace_filesystem(self.path_resolve_anchor).open(p, "rb") as handle:
            file_bytes = read_bounded_response(handle)
        if contains_runtime_secret(file_bytes):
            raise GitLabError("Refusing to commit a file containing a runtime credential or private key")
        content_b64 = base64.b64encode(file_bytes).decode("ascii")

        encoded_branch = quote(target_branch, safe="")
        branch_exists = True
        try:
            self._request("GET", f"projects/{encoded}/repository/branches/{encoded_branch}")
        except Exception:
            branch_exists = False

        start_branch = None
        if not branch_exists:
            try:
                proj = self.get_project(target_project)
                start_branch = proj.get("default_branch") or "main"
            except Exception:
                start_branch = "main"

        action = "create"
        if branch_exists:
            encoded_path = quote(rel_path, safe="")
            try:
                self._request("GET", f"projects/{encoded}/repository/files/{encoded_path}", params={"ref": target_branch})
                action = "update"
            except Exception:
                action = "create"

        payload: Dict[str, Any] = {
            "branch": target_branch,
            "commit_message": commit_message or f"Add artifact {p.name}",
            "actions": [
                {
                    "action": action,
                    "file_path": rel_path,
                    "content": content_b64,
                    "encoding": "base64",
                }
            ],
        }
        if start_branch:
            payload["start_branch"] = start_branch

        commit_res = self._request("POST", f"projects/{encoded}/repository/commits", json_body=payload)

        project_path = str(target_project).strip("/")
        try:
            proj_data = self.get_project(target_project)
            if proj_data.get("path_with_namespace"):
                project_path = proj_data["path_with_namespace"]
            elif proj_data.get("web_url"):
                parsed_web = urlparse(proj_data["web_url"])
                project_path = parsed_web.path.strip("/")
        except Exception:
            pass

        base_clean = self.base_url.rstrip("/")
        blob_url = f"{base_clean}/{project_path}/-/blob/{target_branch}/{rel_path}"
        raw_url = f"{base_clean}/{project_path}/-/raw/{target_branch}/{rel_path}"
        path_display = f"{target_branch}/{rel_path}"

        ext = p.suffix.lower()
        if ext in _IMAGE_EXTENSIONS:
            markdown = f"![{p.name}]({raw_url})"
        else:
            markdown = f"[{p.name}]({blob_url}) (path: `{path_display}`)"

        return {
            "file_path": str(p),
            "rel_path": rel_path,
            "branch": target_branch,
            "commit_id": commit_res.get("id"),
            "blob_url": blob_url,
            "raw_url": raw_url,
            "url": blob_url,
            "full_url": blob_url,
            "markdown": markdown,
            "path_display": path_display,
        }

    def upload_file(
        self,
        file_path: str | Path,
        project_override: Optional[str] = None,
        branch: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Upload an artifact to GitLab project uploads storage."""
        target_project = project_override or self.default_project
        if not target_project:
            raise GitLabError("Cannot upload file without a configured project")
        self._require_repository(target_project)

        p = resolve_path_under_workspace(str(file_path), root=self.path_resolve_anchor)
        if not p.is_file():
            raise FileNotFoundError(f"Upload file not found: {p}")
        with workspace_filesystem(self.path_resolve_anchor).open(p, "rb") as handle:
            data = read_bounded_response(handle)
        if contains_runtime_secret(data):
            raise GitLabError("Refusing to upload a runtime credential or private key")

        project_path = str(target_project).strip("/")
        if project_path.isdecimal():
            project_path = str(self.get_project(target_project).get("path_with_namespace") or "")
            if not project_path or project_path.isdecimal():
                raise GitLabError("Cannot resolve the project path for an upload URL")

        encoded = self._encode_project(target_project)
        content_type, _ = mimetypes.guess_type(str(p))
        content_type = content_type or "application/octet-stream"
        files = {"file": (p.name, BytesIO(data), content_type)}
        result = self._request("POST", f"projects/{encoded}/uploads", files=files)

        url = result.get("url") or ""

        base_clean = self.base_url.rstrip("/")
        full_path_val = str(result.get("full_path") or "")

        if full_path_val.startswith(f"/{project_path}/-/"):
            full_url = f"{base_clean}{full_path_val}"
        elif full_path_val.startswith("/-/"):
            full_url = f"{base_clean}/{project_path}{full_path_val}"
        elif url.startswith("/uploads/"):
            full_url = f"{base_clean}/{project_path}/-{url}"
        elif url.startswith("/-/"):
            full_url = f"{base_clean}/{project_path}{url}"
        elif url.startswith("/"):
            full_url = f"{base_clean}/{project_path}/-/{url.lstrip('/')}"
        else:
            full_url = url
        result["full_url"] = full_url
        result["url"] = full_url
        result["resolved_path"] = str(p)
        # Uploads are evidence storage, not files committed to a repository.
        # Report the actual uploaded URL without inventing a branch/path.
        if not full_url:
            raise GitLabError("GitLab upload did not return a usable URL")
        self._validate_media_url(full_url)
        prefix = "!" if p.suffix.lower() in _IMAGE_EXTENSIONS else ""
        result["markdown"] = f"{prefix}[{p.name}]({full_url})"

        return result

    def _is_gitlab_host(self, url: str) -> bool:
        parsed, base = urlparse(url), urlparse(self.base_url)
        return (parsed.scheme, parsed.hostname, parsed.port or 443) == (base.scheme, base.hostname, base.port or 443)

    def _validate_media_url(self, url: str) -> str:
        parsed = urlparse(url)
        if parsed.scheme != "https" or parsed.username or parsed.password:
            raise ValueError("GitLab attachment URLs must use https")
        base_host = (urlparse(self.base_url).hostname or "gitlab.com").lower()
        allowed_hosts = {
            base_host,
            "gitlab.com",
            "uploads.gitlab.com",
            "gitlab-static.net",
        }
        host = (parsed.hostname or "").lower()
        if host == base_host and not self._is_gitlab_host(url):
            raise ValueError("GitLab attachment port differs from the configured endpoint")
        if not host or not (
            host in allowed_hosts
            or host.endswith(".gitlab-static.net")
        ):
            raise ValueError(
                f"GitLab attachment URL host is not allowed: {host or '<missing>'}"
            )
        return host

    def _download_media(self, url: str) -> bytes:
        self._validate_media_url(url)
        req = request.Request(url, method="GET")
        if self._is_gitlab_host(url):
            req.add_unredirected_header("PRIVATE-TOKEN", self.token)
        opener = request.build_opener(
            _MediaRedirectHandler(self._validate_media_url, self._is_gitlab_host)
        )
        try:
            with opener.open(req, timeout=self.timeout_s) as response:
                self._validate_media_url(response.geturl())
                return read_bounded_response(response)
        except (error.HTTPError, error.URLError) as exc:
            raise GitLabError(f"Could not download GitLab attachment: {exc}") from exc

    def extract_issue_images(
        self,
        raw_id: ExternalId,
        output_path: str = "attachments/images",
        overwrite: bool = True,
    ) -> Dict[str, Any]:
        """Extract embedded images using the shared bounded, confined attachment path."""
        return self._download_issue_media(raw_id, output_path, overwrite=overwrite, images_only=True)

    def _download_issue_media(
        self, raw_id: ExternalId, output_path: str, *, overwrite: bool, images_only: bool
    ) -> Dict[str, Any]:
        issue = self.issue_get(raw_id, include_notes=True)
        texts = [issue.get("description") or ""]
        for note in issue.get("notes") or []:
            texts.append(note.get("body") or "")

        image_urls: List[str] = []
        for text in texts:
            if not text:
                continue
            for match in _MD_IMAGE_RE.finditer(text):
                url = match.group("url")
                if url:
                    image_urls.append(url)
            for match in _HTML_IMAGE_RE.finditer(text):
                url = match.group("url")
                if url:
                    image_urls.append(url)
            if not images_only:
                for match in _MD_ATTACHMENT_RE.finditer(text):
                    if "/uploads/" in urlparse(match.group("url")).path:
                        image_urls.append(match.group("url"))

        saved_files: List[str] = []
        saved: List[Dict[str, Any]] = []
        out_dir = resolve_path_under_workspace(output_path, root=self.path_resolve_anchor)
        filesystem = workspace_filesystem(self.path_resolve_anchor)
        filesystem.mkdir(out_dir)
        budget = AttachmentBudget(images_only=images_only)
        skipped = 0

        project = issue.get("project_id_or_path") or self.default_project
        for index, url in enumerate(dict.fromkeys(image_urls), start=1):
            if not budget.attempt():
                skipped += 1
                continue
            normalized_url = url
            if normalized_url.startswith("/uploads/"):
                normalized_url = f"{self.base_url}/{project.strip('/')}/-{normalized_url}"
            elif normalized_url.startswith("/-/"):
                normalized_url = f"{self.base_url}/{project.strip('/')}{normalized_url}"
            elif normalized_url.startswith("/raw/"):
                normalized_url = f"{self.base_url}/{project.strip('/')}/-{normalized_url}"
            elif normalized_url.startswith("/"):
                normalized_url = f"{self.base_url}/{project.strip('/')}/-/{normalized_url.lstrip('/')}"

            original_name = Path(urlparse(normalized_url).path).name or f"attachment_{index}"
            ext = Path(original_name).suffix.lower()
            if images_only:
                ext = ext if ext in _IMAGE_EXTENSIONS else ".png"
                original_name = f"image_{index}{ext}"
            dest = out_dir / original_name
            dest = resolve_path_under_workspace(str(dest), root=self.path_resolve_anchor)
            if filesystem.exists(dest) and not overwrite:
                saved_files.append(str(dest))
                continue

            try:
                data = self._download_media(normalized_url)
                budget.account(data)
                budget.account(data, stored=True)
                with filesystem.open(dest, "wb") as handle:
                    handle.write(data)
                saved_files.append(str(dest))
                saved.append({"name": original_name, "path": str(dest), "url": normalized_url, "bytes": len(data)})
            except (GitLabError, OSError, ValueError):
                skipped += 1
                continue

        images = [path for path in saved_files if Path(path).suffix.lower() in _IMAGE_EXTENSIONS]
        return {
            "work_item_id": str(raw_id),
            "output_directory": str(out_dir),
            "image_count": len(images),
            "images": images,
            "saved": saved,
            "saved_count": len(saved_files),
            "skipped_count": skipped,
            "limited_count": budget.limited_count,
        }

    # Merge Request / Source Control APIs
    def mr_find_active(
        self,
        project_id_or_path: str | int,
        source_branch: str,
        target_branch: str,
    ) -> Optional[Dict[str, Any]]:
        self._require_repository(project_id_or_path)
        encoded = self._encode_project(project_id_or_path)
        params = {
            "source_branch": source_branch,
            "target_branch": target_branch,
            "state": "opened",
            "per_page": 1,
        }
        mrs = self._request("GET", f"projects/{encoded}/merge_requests", params=params)
        if not mrs:
            return None
        mr = mrs[0]
        title = mr.get("title") or ""
        is_draft = bool(mr.get("draft") or title.startswith("Draft:") or title.startswith("WIP:"))
        return {
            "change_request_id": mr.get("iid"),
            "title": title,
            "status": mr.get("state"),
            "is_draft": is_draft,
            "source_branch": mr.get("source_branch"),
            "target_branch": mr.get("target_branch"),
            "web_url": mr.get("web_url"),
        }

    def mr_create(
        self,
        project_id_or_path: str | int,
        source_branch: str,
        target_branch: str,
        title: str,
        description: str,
        is_draft: bool = False,
    ) -> Dict[str, Any]:
        self._require_repository(project_id_or_path)
        encoded = self._encode_project(project_id_or_path)
        final_title = title.strip()
        if is_draft and not (final_title.startswith("Draft:") or final_title.startswith("WIP:")):
            final_title = f"Draft: {final_title}"

        body = {
            "source_branch": source_branch,
            "target_branch": target_branch,
            "title": final_title,
            "description": description,
            "remove_source_branch": False,
        }
        mr = self._request("POST", f"projects/{encoded}/merge_requests", json_body=body)
        return {
            "change_request_id": mr.get("iid"),
            "title": mr.get("title"),
            "status": mr.get("state"),
            "is_draft": is_draft or bool(mr.get("draft")),
            "source_branch": mr.get("source_branch"),
            "target_branch": mr.get("target_branch"),
            "web_url": mr.get("web_url"),
        }

    def mr_set_draft(
        self,
        project_id_or_path: str | int,
        mr_iid: int,
        is_draft: bool,
    ) -> Dict[str, Any]:
        self._require_repository(project_id_or_path)
        encoded = self._encode_project(project_id_or_path)
        mr = self._request("GET", f"projects/{encoded}/merge_requests/{mr_iid}")
        current_title = mr.get("title") or ""
        if is_draft:
            if not (current_title.startswith("Draft:") or current_title.startswith("WIP:")):
                new_title = f"Draft: {current_title}"
            else:
                new_title = current_title
        else:
            new_title = re.sub(r"^(Draft:\s*|WIP:\s*)", "", current_title, flags=re.IGNORECASE).strip()

        updated = self._request(
            "PUT",
            f"projects/{encoded}/merge_requests/{mr_iid}",
            json_body={"title": new_title},
        )
        return {
            "change_request_id": updated.get("iid"),
            "title": updated.get("title"),
            "status": updated.get("state"),
            "is_draft": is_draft,
            "source_branch": updated.get("source_branch"),
            "target_branch": updated.get("target_branch"),
            "web_url": updated.get("web_url"),
        }

    # Canonical Agent Tool Registration
    def make_tools(self, *, read_only: bool = False) -> Dict[str, Any]:
        """Create canonical agent tools matching CANONICAL_TOOL_CONTRACTS."""

        @tool
        def work_search(
            query: Optional[str] = None,
            top: int = 50,
            work_item_types_csv: Optional[str] = None,
            states_csv: Optional[str] = None,
            tags_csv: Optional[str] = None,
            assigned_to: Optional[str] = None,
            area_paths_csv: Optional[str] = None,
        ) -> Dict[str, Any]:
            """Search GitLab issues matching optional filters."""
            results = self.issue_search(
                query=query,
                state=states_csv,
                labels_csv=tags_csv,
                assignee_username=assigned_to,
                top=top,
            )
            return {
                "count": len(results),
                "items": [
                    {
                        "id": str(item["iid"]),
                        "title": item.get("title"),
                        "state": item.get("state"),
                        "labels": item.get("labels", []),
                        "web_url": item.get("web_url"),
                    }
                    for item in results
                ],
            }

        @tool
        def work_get(
            id: ExternalId,
            include_comments: bool = True,
            comments_top: int = 50,
        ) -> Dict[str, Any]:
            """Retrieve details and comments for a single GitLab issue."""
            issue = self.issue_get(id, include_notes=include_comments, notes_top=comments_top)
            notes = issue.get("notes") or []
            return {
                "id": str(id),
                "title": issue.get("title"),
                "description": issue.get("description"),
                "body": issue.get("description") or "",
                "state": issue.get("state"),
                "tags": issue.get("labels", []),
                "assignees": [a.get("username") for a in issue.get("assignees", [])],
                "web_url": issue.get("web_url"),
                "url": issue.get("web_url"),
                "comments": [
                    {
                        "id": str(n["id"]),
                        "author": (n.get("author") or {}).get("username"),
                        "body": n.get("body"),
                        "text": n.get("body") or "",
                        "created_at": n.get("created_at"),
                    }
                    for n in notes[:comments_top]
                    if not n.get("system")
                ],
            }

        @tool
        def identity_resolve(identity: str) -> Dict[str, Any]:
            """Resolve an identity or username in GitLab."""
            user = self.user_resolve(identity)
            return {
                "unique_name": user.get("username"),
                "display_name": user.get("name") or user.get("username"),
                "id": str(user["id"]),
            }

        @tool
        def work_team_settings_get(team: str) -> Dict[str, Any]:
            """Retrieve settings for a project or group."""
            project = self.get_project(team or self.default_project)
            return {"team": team, "project": project.get("path_with_namespace"), "default_branch": project.get("default_branch")}

        @tool
        def work_current_iteration(team: str) -> Dict[str, Any]:
            """Retrieve current milestone or iteration information."""
            encoded = self._encode_project(team or self.default_project)
            milestones = self._paginate(f"projects/{encoded}/milestones", params={"state": "active"}, top=100)
            return {"team": team, "iterations": milestones, "iteration": milestones[0] if len(milestones) == 1 else None}

        @tool
        def work_attachments_download(work_item_id: ExternalId, output_path: str) -> Dict[str, Any]:
            """Download embedded images and attachments from a GitLab issue to workspace."""
            return self._download_issue_media(work_item_id, output_path, overwrite=True, images_only=False)

        tool_map: Dict[str, Any] = {
            "work_search": work_search,
            "work_get": work_get,
            "identity_resolve": identity_resolve,
            "work_team_settings_get": work_team_settings_get,
            "work_current_iteration": work_current_iteration,
            "work_attachments_download": work_attachments_download,
        }

        if read_only:
            return tool_map

        @tool
        def work_create(
            work_item_type: str,
            title: str,
            description: Optional[str] = None,
            assigned_to: Optional[str] = None,
            state: Optional[str] = None,
            priority: Optional[int] = None,
            tags_csv: Optional[str] = None,
            area_path: Optional[str] = None,
            iteration_path: Optional[str] = None,
        ) -> Dict[str, Any]:
            """Create a new GitLab issue or task."""
            normalized_type = (work_item_type or "").strip().lower()
            if normalized_type in {"task", "sub-task", "subtask"}:
                issue_type = "issue"
            elif normalized_type in {"incident"}:
                issue_type = "incident"
            elif normalized_type == "test_case":
                issue_type = "test_case"
            else:
                issue_type = "issue"

            labels = _parse_csv(tags_csv)
            if normalized_type in {"task", "sub-task", "subtask"} and "task" not in labels:
                labels.append("task")

            if description:
                if normalized_type in {"task", "sub-task", "subtask"} or "Suite:" in description:
                    final_desc = _format_subtask_description(description)
                else:
                    final_desc = description.replace(r"\n", chr(10)).replace(r"\t", chr(9)).strip()
            else:
                final_desc = None

            assignee_ids: Optional[List[int]] = None
            if assigned_to:
                uid = self.resolve_assignee_id(assigned_to)
                if uid is not None:
                    assignee_ids = [uid]

            if priority is not None:
                labels.append(f"priority-{priority}")

            created = self.issue_create(
                title=title,
                description=final_desc,
                labels_csv=",".join(labels),
                state=state,
                issue_type=issue_type,
                assignee_ids=assignee_ids,
            )
            return {
                "created": {
                    "id": str(created["iid"]),
                    "title": created.get("title"),
                    "web_url": created.get("web_url"),
                    "state": created.get("state"),
                    "issue_type": created.get("issue_type") or issue_type,
                }
            }

        @tool
        def work_update(
            id: ExternalId,
            state: Optional[str] = None,
            assigned_to: Optional[str] = None,
            priority: Optional[int] = None,
        ) -> Dict[str, Any]:
            """Update state or fields of an existing GitLab issue."""
            if state and state.strip().lower() in ("close", "closed"):
                logger.warning("Preventing agent from closing work item %s; keeping open for review", id)
                state = None
            add_labels: List[str] = []
            if priority is not None:
                add_labels.append(f"priority-{priority}")
            assignee_ids: Optional[List[int]] = None
            if assigned_to:
                uid = self.resolve_assignee_id(assigned_to)
                if uid is not None:
                    assignee_ids = [uid]
            updated = self.issue_update(
                id,
                state=state,
                add_labels=add_labels if add_labels else None,
                assignee_ids=assignee_ids,
            )
            return {
                "updated": {
                    "id": str(updated["iid"]),
                    "state": updated.get("state"),
                    "title": updated.get("title"),
                }
            }

        @tool
        def work_comment_add(id: ExternalId, comment: str) -> Dict[str, Any]:
            """Add a note/comment to a GitLab issue."""
            note = self.issue_note_create(id, body=comment)
            return {"note_id": str(note.get("id")), "issue_id": str(id), "body": note.get("body")}

        @tool
        def work_tags_add(id: ExternalId, tags_csv: str) -> Dict[str, Any]:
            """Add labels/tags to a GitLab issue."""
            labels = _parse_csv(tags_csv)
            lifecycle = {"stlc:design", "stlc:ready"}
            requested = set(labels).intersection(lifecycle)
            if len(requested) > 1:
                raise ValueError("Select one test-case lifecycle label")
            updated = self.issue_update(
                id, add_labels=labels, remove_labels=sorted(lifecycle - requested) if requested else None,
            )
            return {"id": str(id), "labels": updated.get("labels", [])}

        @tool
        def work_link(
            source_id: ExternalId,
            target_id: ExternalId,
            link_type: str,
            comment: Optional[str] = None,
        ) -> Dict[str, Any]:
            """Link two GitLab issues."""
            res = self.issue_link_create(source_id, target_id, link_type=link_type)
            return {"linked": True, "result": res}

        @tool
        def defect_create_child(
            parent_work_item_id: ExternalId,
            title: str,
            description: str,
            assigned_to: Optional[str] = None,
            state: Optional[str] = None,
            priority: Optional[int] = None,
            tags_csv: Optional[str] = None,
            area_path: Optional[str] = None,
            iteration_path: Optional[str] = None,
            relation_comment: Optional[str] = None,
        ) -> Dict[str, Any]:
            """Create a Bug issue in GitLab linked to the parent issue."""
            tags = set(_parse_csv(tags_csv))
            tags.add("bug")
            if priority is not None:
                tags.add(f"priority-{priority}")
            parent_project, _ = self.parse_issue_reference(parent_work_item_id)
            uid = self.resolve_assignee_id(assigned_to) if assigned_to else None
            created = self.issue_create(
                title=f"[Bug] {title}",
                description=description,
                labels_csv=",".join(sorted(tags)),
                state=state,
                issue_type="issue",
                project_override=parent_project,
                assignee_ids=[uid] if uid is not None else None,
            )
            child_id = f"{parent_project}#{created['iid']}"
            link_success = False
            link_error = None
            try:
                self.issue_link_create(parent_work_item_id, child_id, link_type="relates_to")
                link_success = True
                logger.info("Linked bug #%s to parent story #%s", child_id, parent_work_item_id)
            except Exception as exc:
                link_error = str(exc)
                logger.warning("Failed to link bug #%s to parent #%s: %s", child_id, parent_work_item_id, exc)
            return {
                "created": {
                    "id": child_id,
                    "title": created.get("title"),
                    "web_url": created.get("web_url"),
                    "parent_id": str(parent_work_item_id),
                    "linked": link_success,
                    "link_error": link_error,
                }
            }

        @tool
        def artifact_upload(file_path: str) -> Dict[str, Any]:
            """Upload a file binary to GitLab project storage."""
            res = self.upload_file(file_path)
            return {
                "file_path": file_path,
                "url": res.get("blob_url") or res.get("full_url") or res.get("url"),
                "markdown": res.get("markdown"),
            }

        @tool
        def work_attachment_add(id: ExternalId, attachment_url: str, comment: Optional[str] = None) -> Dict[str, Any]:
            """Attach an uploaded file to an issue via a note comment or description."""
            raw = str(attachment_url).strip()
            project, iid = self.parse_issue_reference(id)
            if raw.startswith(("![", "[")):
                match = re.search(r"\]\((.*?)\)$", raw)
                if not match:
                    raise ValueError("Attachment Markdown must contain a real URL")
                raw = match.group(1).strip("<> ")
            if not raw.startswith(("https://", "http://")):
                local = resolve_path_under_workspace(raw, root=self.path_resolve_anchor)
                if not local.is_file():
                    raise FileNotFoundError("Attachment must be an existing workspace file or HTTPS URL")
                upload = self.upload_file(local, project_override=project)
                raw = upload.get("full_url") or upload.get("url") or upload.get("blob_url") or ""
            parsed = urlparse(raw)
            if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
                raise ValueError("Attachment reference must be an HTTPS URL without credentials")
            if "/uploads/" in parsed.path and "/-/uploads/" not in parsed.path:
                raw = raw.replace("/uploads/", "/-/uploads/", 1)
            name = Path(parsed.path).name or "attachment"
            prefix = "!" if Path(parsed.path).suffix.lower() in _IMAGE_EXTENSIONS else ""
            formatted_item = f"{prefix}[{name}]({raw})"
            note_id = None
            if comment:
                note = self.issue_note_create(id, body=f"{comment}\n\n### Attachments\n- {formatted_item}")
                note_id = str(note.get("id"))
            else:
                issue = self.issue_get(id, include_notes=False)
                desc = issue.get("description") or ""
                if formatted_item not in desc:
                    new_desc = f"{desc}\n\n### Attachments\n- {formatted_item}"
                    encoded = self._encode_project(project)
                    self._request("PUT", f"projects/{encoded}/issues/{iid}", json_body={"description": new_desc.strip()})
            return {"attached": True, "note_id": note_id, "issue_id": str(id), "url": raw, "markdown": formatted_item}

        tool_map.update(
            {
                "work_create": work_create,
                "work_update": work_update,
                "work_comment_add": work_comment_add,
                "work_tags_add": work_tags_add,
                "work_link": work_link,
                "defect_create_child": defect_create_child,
                "artifact_upload": artifact_upload,
                "work_attachment_add": work_attachment_add,
            }
        )
        return tool_map
