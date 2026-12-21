"""Low-level GitHub Issues, repository, and pull-request operations."""

from __future__ import annotations

import base64
import json
import mimetypes
import os
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from threading import Lock
from typing import Any
from urllib import error, parse, request

from andromeda.tools import tool

from src.integrations.models import ExternalId
from src.tools.authenticated_http import https_origin, open_authenticated_request
from src.tools.test_artifacts import (
    load_json_artifact,
    normalize_test_design_artifact,
    normalize_test_plan_artifact,
)
from src.tools.workspace import resolve_path_under_workspace, workspace_filesystem
from src.tools.downloads import AttachmentBudget, read_bounded_response
from src.security import actor_identifiers

DEFAULT_API_URL = "https://api.github.com"
DEFAULT_SERVER_URL = "https://github.com"
DEFAULT_API_VERSION = "2026-03-10"
_REPOSITORY_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_PRIORITY_LABEL_RE = re.compile(r"^p[0-4]$", re.IGNORECASE)
_IMAGE_URL_RE = re.compile(
    r"!\[[^\]]*\]\((https://[^)\s]+)\)|<img\b[^>]*\bsrc=[\"'](https://[^\"']+)",
    re.IGNORECASE,
)
_ATTACHMENT_URL_RE = re.compile(
    r"\[[^\]]+\]\((https://[^)\s]+/user-attachments/assets/[^)\s]+)\)",
    re.IGNORECASE,
)
_TEST_PLAN_LABEL = "stlc:test-plan"
_TEST_SUITE_LABEL = "stlc:test-suite"
_TEST_CASE_LABEL = "stlc:test-case"
_TEST_STATE_PREFIX = "stlc:state:"
_TEST_RESULT_PREFIX = "stlc:result:"


class GitHubError(RuntimeError):
    pass


class _MediaRedirectHandler(request.HTTPRedirectHandler):
    def __init__(self, validate_url: Callable[[str], str]) -> None:
        self.validate_url = validate_url

    def redirect_request(
        self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str
    ) -> request.Request | None:
        self.validate_url(newurl)
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None and https_origin(req.full_url) == https_origin(newurl):
            authorization = req.get_header("Authorization")
            if authorization:
                redirected.add_unredirected_header("Authorization", authorization)
        return redirected


def normalize_repository(value: str) -> str:
    repository = (value or "").strip().strip("/")
    repository = repository.removesuffix(".git")
    if not _REPOSITORY_RE.fullmatch(repository):
        raise ValueError("GitHub repository must be in owner/repo format")
    return repository


def _parse_csv(value: str | None) -> list[str] | None:
    return (
        [item.strip() for item in value.split(",") if item.strip()] if value else None
    )


def _normalize_private_key(raw: str) -> str:
    value = (raw or "").strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
        value = value[1:-1].strip()
    if "\\n" in value and "-----BEGIN" in value:
        value = value.replace("\\n", "\n")
    if value.lower().startswith("base64:"):
        value = value.split(":", 1)[1].strip()
    if "-----BEGIN" not in value:
        try:
            decoded = base64.b64decode(value, validate=True).decode("utf-8").strip()
            if "-----BEGIN" in decoded:
                return decoded
        except (ValueError, UnicodeDecodeError):
            pass
    return value


def _json_request(
    method: str,
    url: str,
    *,
    authorization: str,
    body: Mapping[str, Any] | None = None,
    timeout_seconds: int = 30,
) -> Any:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = request.Request(url, method=method, data=data)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("Authorization", authorization)
    req.add_header("X-GitHub-Api-Version", DEFAULT_API_VERSION)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with open_authenticated_request(req, timeout=timeout_seconds) as response:
            raw = response.read()
    except error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise GitHubError(f"GitHub API error {exc.code}: {detail[:400]}") from exc
    except error.URLError as exc:
        raise GitHubError(f"Network error calling GitHub: {exc}") from exc
    return {} if not raw else json.loads(raw.decode("utf-8"))


@dataclass
class GitHubAuthentication:
    """PAT or refreshable GitHub App installation authentication."""

    access_token: str | None = field(default=None, repr=False)
    app_id: str | None = None
    private_key: str | None = field(default=None, repr=False)
    api_url: str = DEFAULT_API_URL
    timeout_seconds: int = 30
    _tokens: dict[str, tuple[str, float]] = field(
        default_factory=dict, init=False, repr=False
    )
    _lock: Lock = field(default_factory=Lock, init=False, repr=False)

    @classmethod
    def from_env(cls) -> GitHubAuthentication:
        token = (
            os.getenv("GITHUB_TOKEN") or os.getenv("ET_GITHUB_ACCESS_TOKEN") or ""
        ).strip()
        app_id = (
            os.getenv("GITHUB_APP_ID") or os.getenv("ET_GITHUB_APP_ID") or ""
        ).strip()
        private_key = (
            os.getenv("GITHUB_PRIVATE_KEY") or os.getenv("ET_GITHUB_PRIVATE_KEY") or ""
        ).strip()
        if not token and not (app_id and private_key):
            raise ValueError(
                "GitHub authentication requires GITHUB_TOKEN or both "
                "GITHUB_APP_ID and GITHUB_PRIVATE_KEY"
            )
        return cls(
            access_token=token or None,
            app_id=app_id or None,
            private_key=_normalize_private_key(private_key) if private_key else None,
            api_url=(os.getenv("GITHUB_API_URL") or DEFAULT_API_URL)
            .strip()
            .rstrip("/"),
        )

    def token_for_repository(self, repository: str) -> str:
        if self.access_token:
            return self.access_token
        repository = normalize_repository(repository)
        with self._lock:
            cached = self._tokens.get(repository.lower())
            if cached and cached[1] > time.time() + 60:
                return cached[0]
            if not self.app_id or not self.private_key:
                raise GitHubError("GitHub App credentials are incomplete")
            try:
                import jwt
            except ImportError as exc:
                raise GitHubError(
                    "GitHub App authentication requires PyJWT[crypto]"
                ) from exc
            now = int(time.time())
            app_jwt = jwt.encode(
                {"iat": now - 60, "exp": now + 540, "iss": self.app_id},
                self.private_key,
                algorithm="RS256",
            )
            installation = _json_request(
                "GET",
                f"{self.api_url}/repos/{repository}/installation",
                authorization=f"Bearer {app_jwt}",
                timeout_seconds=self.timeout_seconds,
            )
            installation_id = installation.get("id")
            if not installation_id:
                raise GitHubError(f"No GitHub App installation found for {repository}")
            issued = _json_request(
                "POST",
                f"{self.api_url}/app/installations/{installation_id}/access_tokens",
                authorization=f"Bearer {app_jwt}",
                body={},
                timeout_seconds=self.timeout_seconds,
            )
            token = str(issued.get("token") or "")
            if not token:
                raise GitHubError(
                    "GitHub installation token response did not contain a token"
                )
            expires_at = str(issued.get("expires_at") or "")
            try:
                expiry = datetime.fromisoformat(
                    expires_at.replace("Z", "+00:00")
                ).timestamp()
            except ValueError:
                expiry = time.time() + 300
            self._tokens[repository.lower()] = (token, expiry)
            return token

    def authorization_header(self, repository: str) -> str:
        return f"Bearer {self.token_for_repository(repository)}"


@dataclass
class GitHubClient:
    repository: str
    authentication: GitHubAuthentication = field(repr=False)
    api_url: str = DEFAULT_API_URL
    server_url: str = DEFAULT_SERVER_URL
    graphql_url: str | None = None
    api_version: str = DEFAULT_API_VERSION
    timeout_seconds: int = 30
    max_retries: int = 2
    path_resolve_anchor: Path | None = None

    def __post_init__(self) -> None:
        self.repository = normalize_repository(self.repository)
        self.owner, self.name = self.repository.split("/", 1)
        self.api_url = self.api_url.strip().rstrip("/")
        self.server_url = self.server_url.strip().rstrip("/")
        if not self.api_url.startswith("https://") or not self.server_url.startswith(
            "https://"
        ):
            raise ValueError("GitHub API and server URLs must use https")
        if not self.graphql_url:
            self.graphql_url = (
                f"{self.api_url}/graphql"
                if self.api_url == DEFAULT_API_URL
                else f"{self.server_url}/api/graphql"
            )

    @property
    def repo_path(self) -> str:
        return f"/repos/{self.repository}"

    def _request(
        self,
        method: str,
        path: str,
        *,
        query: Mapping[str, Any] | None = None,
        body: Mapping[str, Any] | None = None,
    ) -> Any:
        url = (
            path
            if path.startswith("https://")
            else f"{self.api_url}/{path.lstrip('/')}"
        )
        if query:
            url = f"{url}?{parse.urlencode(query, doseq=True)}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        # A lost response after a successful create/comment is ambiguous. Retry reads
        # only; replaying a write here can create duplicate issues or results.
        retry_limit = self.max_retries if method.upper() in {"GET", "HEAD"} else 0
        for attempt in range(retry_limit + 1):
            req = request.Request(url, method=method.upper(), data=data)
            req.add_header("Accept", "application/vnd.github+json")
            req.add_header(
                "Authorization",
                self.authentication.authorization_header(self.repository),
            )
            req.add_header("X-GitHub-Api-Version", self.api_version)
            if data is not None:
                req.add_header("Content-Type", "application/json")
            try:
                with open_authenticated_request(req, timeout=self.timeout_seconds) as response:
                    raw = response.read()
                return {} if not raw else json.loads(raw.decode("utf-8"))
            except error.HTTPError as exc:
                retryable = exc.code in {429, 502, 503, 504} or (
                    exc.code == 403 and exc.headers.get("X-RateLimit-Remaining") == "0"
                )
                if retryable and attempt < retry_limit:
                    delay = min(float(exc.headers.get("Retry-After") or 1), 5)
                    time.sleep(delay)
                    continue
                detail = exc.read().decode("utf-8", errors="replace")
                raise GitHubError(
                    f"GitHub API error {exc.code} for {method.upper()} {parse.urlparse(url).path}: "
                    f"{detail[:400]}"
                ) from exc
            except error.URLError as exc:
                if attempt < retry_limit:
                    time.sleep(1)
                    continue
                raise GitHubError(f"Network error calling GitHub: {exc}") from exc
        raise AssertionError("unreachable")

    def _paginate(
        self,
        path: str,
        *,
        query: Mapping[str, Any] | None = None,
        top: int = 100,
        result_key: str | None = None,
    ) -> list[dict[str, Any]]:
        if top <= 0:
            return []
        values: list[dict[str, Any]] = []
        page = 1
        per_page = min(100, top)
        while len(values) < top:
            payload = self._request(
                "GET",
                path,
                query={**(query or {}), "page": page, "per_page": per_page},
            )
            batch = payload.get(result_key, []) if result_key else payload
            if not isinstance(batch, list):
                raise GitHubError("GitHub pagination response was not a list")
            values.extend(item for item in batch if isinstance(item, dict))
            if len(batch) < per_page:
                break
            page += 1
        return values[:top]

    @staticmethod
    def _issue_number(value: ExternalId) -> int:
        try:
            number = int(str(value))
        except ValueError as exc:
            raise ValueError(
                "GitHub issue identifiers must be positive integers"
            ) from exc
        if number <= 0:
            raise ValueError("GitHub issue identifiers must be positive integers")
        return number

    @staticmethod
    def _state(value: str) -> str:
        state = value.strip().lower()
        if state in {"new", "active", "open", "reopened", "in progress"}:
            return "open"
        if state in {"closed", "done", "resolved", "completed"}:
            return "closed"
        raise ValueError(f"Unsupported GitHub issue state: {value}")

    @staticmethod
    def _labels(issue: Mapping[str, Any]) -> list[str]:
        return [
            str(value.get("name") if isinstance(value, Mapping) else value)
            for value in issue.get("labels", []) or []
        ]

    def _compact_issue(
        self, issue: Mapping[str, Any], *, comments: list[dict[str, Any]] | None = None
    ) -> dict[str, Any]:
        labels = self._labels(issue)
        assignees = [
            str(value.get("login") or "")
            for value in issue.get("assignees", []) or []
            if isinstance(value, Mapping) and value.get("login")
        ]
        return {
            "id": issue.get("number"),
            "url": issue.get("html_url"),
            "type": next(
                (
                    label
                    for label in labels
                    if label.lower() in {"bug", "feature", "task"}
                ),
                "Issue",
            ),
            "title": issue.get("title"),
            "state": issue.get("state"),
            "assigned_to": assignees[0] if assignees else None,
            "assignees": assignees,
            "changed_date": issue.get("updated_at"),
            "area_path": None,
            "iteration_path": (issue.get("milestone") or {}).get("title"),
            "tags": labels,
            "body": issue.get("body") or "",
            "attachments": self._media_urls(str(issue.get("body") or "")),
            "comments": comments or [],
        }

    def get_issue(
        self,
        id: ExternalId,
        *,
        include_comments: bool = True,
        comments_top: int = 30,
    ) -> dict[str, Any]:
        number = self._issue_number(id)
        issue = self._request("GET", f"{self.repo_path}/issues/{number}")
        if issue.get("pull_request"):
            raise GitHubError(f"GitHub item #{number} is a pull request, not an issue")
        comments: list[dict[str, Any]] = []
        if include_comments:
            count = issue.get("comments")
            if comments_top > 0 and isinstance(count, int) and count > comments_top:
                per_page = min(100, comments_top)
                first_page = (count - comments_top) // per_page + 1
                last_page = (count + per_page - 1) // per_page
                raw_comments = []
                for page in range(first_page, last_page + 1):
                    raw_comments.extend(self._request("GET", f"{self.repo_path}/issues/{number}/comments", query={"per_page": per_page, "page": page}))
                raw_comments = raw_comments[-comments_top:]
            else:
                raw_comments = self._paginate(
                    f"{self.repo_path}/issues/{number}/comments", top=max(0, comments_top)
                )
            comments = [
                {
                    "id": comment.get("id"),
                    "author_ids": actor_identifiers(comment.get("user")),
                    "created_by": (comment.get("user") or {}).get("login"),
                    "created_date": comment.get("created_at"),
                    "modified_date": comment.get("updated_at"),
                    "text": comment.get("body") or "",
                }
                for comment in raw_comments
            ]
        return self._compact_issue(issue, comments=comments)

    def search_issues(
        self,
        *,
        query: str | None = None,
        top: int = 20,
        work_item_types: Sequence[str] | None = None,
        states: Sequence[str] | None = None,
        tags: Sequence[str] | None = None,
        assigned_to: str | None = None,
        area_paths: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        if area_paths:
            raise ValueError("GitHub Issues does not support area paths")
        terms = [f"repo:{self.repository}", "is:issue"]
        if query and query.strip():
            terms.append(query.strip())
        normalized_states = {
            self._state(value) for value in states or [] if value.strip()
        }
        if len(normalized_states) == 1:
            terms.append(f"is:{next(iter(normalized_states))}")
        for label in [*(work_item_types or []), *(tags or [])]:
            if label.strip() and label.strip().lower() != "issue":
                terms.append(f'label:"{label.strip()}"')
        if assigned_to and assigned_to.strip():
            terms.append(f"assignee:{assigned_to.strip().lstrip('@')}")
        search = " ".join(terms)
        items = self._paginate(
            "/search/issues",
            query={"q": search, "sort": "updated", "order": "desc"},
            top=max(1, top),
            result_key="items",
        )
        normalized = [
            self._compact_issue(item) for item in items if not item.get("pull_request")
        ]
        return {"count": len(normalized), "items": normalized, "query": search}

    def ensure_label(self, name: str) -> None:
        label = name.strip()
        if not label:
            return
        try:
            self._request(
                "GET", f"{self.repo_path}/labels/{parse.quote(label, safe='')}"
            )
        except GitHubError as exc:
            if "error 404" not in str(exc):
                raise
            self._request(
                "POST",
                f"{self.repo_path}/labels",
                body={"name": label, "color": "ededed"},
            )

    def _milestone_number(self, title: str) -> int:
        name = title.strip()
        if not name:
            raise ValueError("iteration_path cannot be empty")
        matches = [
            milestone
            for milestone in self._paginate(
                f"{self.repo_path}/milestones",
                query={"state": "all"},
                top=100,
            )
            if str(milestone.get("title") or "").strip().casefold() == name.casefold()
        ]
        if len(matches) != 1:
            raise ValueError(
                f"GitHub milestone {name!r} was "
                + ("not found" if not matches else "ambiguous")
            )
        return int(matches[0]["number"])

    def create_issue(
        self,
        *,
        work_item_type: str,
        title: str,
        description: str | None = None,
        assigned_to: str | None = None,
        state: str | None = None,
        priority: int | None = None,
        tags: Sequence[str] | None = None,
        area_path: str | None = None,
        iteration_path: str | None = None,
        parent_issue_id: int | None = None,
    ) -> dict[str, Any]:
        if not work_item_type.strip() or not title.strip():
            raise ValueError("work_item_type and title are required")
        if area_path:
            raise ValueError(
                "GitHub Issues does not support area paths in this adapter"
            )
        milestone_number = (
            self._milestone_number(iteration_path)
            if iteration_path is not None
            else None
        )
        labels = [label.strip() for label in tags or [] if label.strip()]
        if work_item_type.strip().lower() != "issue":
            labels.append(work_item_type.strip().lower())
        if priority is not None:
            if int(priority) not in range(5):
                raise ValueError("GitHub issue priority must be between 0 and 4")
            labels.append(f"p{int(priority)}")
        labels = list(dict.fromkeys(labels))
        for label in labels:
            self.ensure_label(label)
        body: dict[str, Any] = {
            "title": title.strip(),
            "body": description or "",
            "labels": labels,
        }
        if milestone_number is not None:
            body["milestone"] = milestone_number
        if assigned_to and assigned_to.strip():
            body["assignees"] = [assigned_to.strip().lstrip("@")]
        if parent_issue_id is not None:
            body["parent_issue_id"] = parent_issue_id
        created = self._request("POST", f"{self.repo_path}/issues", body=body)
        if state and self._state(state) == "closed":
            created = self._request(
                "PATCH",
                f"{self.repo_path}/issues/{created['number']}",
                body={"state": "closed"},
            )
        return {"created": self._compact_issue(created)}

    def update_issue(
        self,
        id: ExternalId,
        *,
        state: str | None = None,
        assigned_to: str | None = None,
        priority: int | None = None,
    ) -> dict[str, Any]:
        number = self._issue_number(id)
        body: dict[str, Any] = {}
        if state and state.strip():
            body["state"] = self._state(state)
        if assigned_to and assigned_to.strip():
            body["assignees"] = [assigned_to.strip().lstrip("@")]
        if priority is not None:
            if int(priority) not in range(5):
                raise ValueError("GitHub issue priority must be between 0 and 4")
            current = self.get_issue(number, include_comments=False)
            label = f"p{int(priority)}"
            self.ensure_label(label)
            body["labels"] = [
                value
                for value in current["tags"]
                if not _PRIORITY_LABEL_RE.fullmatch(value)
            ] + [label]
        if not body:
            raise ValueError(
                "At least one of state, assigned_to, or priority is required"
            )
        updated = self._request("PATCH", f"{self.repo_path}/issues/{number}", body=body)
        return {"updated": self._compact_issue(updated)}

    def add_comment(self, id: ExternalId, comment: str) -> dict[str, Any]:
        number = self._issue_number(id)
        if not comment.strip():
            raise ValueError("comment is required")
        created = self._request(
            "POST",
            f"{self.repo_path}/issues/{number}/comments",
            body={"body": comment.strip()},
        )
        return {
            "id": created.get("id"),
            "url": created.get("html_url"),
            "text": created.get("body"),
        }

    def add_labels(self, id: ExternalId, labels: Sequence[str]) -> dict[str, Any]:
        number = self._issue_number(id)
        cleaned = list(
            dict.fromkeys(label.strip() for label in labels if label.strip())
        )
        if not cleaned:
            raise ValueError("At least one label is required")
        for label in cleaned:
            self.ensure_label(label)
        result = self._request(
            "POST", f"{self.repo_path}/issues/{number}/labels", body={"labels": cleaned}
        )
        return {"id": number, "tags": self._labels({"labels": result})}

    def link_issues(
        self,
        source_id: ExternalId,
        target_id: ExternalId,
        *,
        link_type: str,
        comment: str | None = None,
    ) -> dict[str, Any]:
        source = self._issue_number(source_id)
        target = self._issue_number(target_id)
        relation = link_type.strip().lower()
        if relation in {"child", "hierarchy-forward", "parent-child"}:
            target_issue = self._request("GET", f"{self.repo_path}/issues/{target}")
            result = self._request(
                "POST",
                f"{self.repo_path}/issues/{source}/sub_issues",
                body={"sub_issue_id": target_issue["id"]},
            )
        elif relation in {"parent", "hierarchy-reverse"}:
            source_issue = self._request("GET", f"{self.repo_path}/issues/{source}")
            result = self._request(
                "POST",
                f"{self.repo_path}/issues/{target}/sub_issues",
                body={"sub_issue_id": source_issue["id"]},
            )
        else:
            text = (
                comment.strip()
                if comment and comment.strip()
                else f"Related to #{target}."
            )
            return self.add_comment(source, text)
        if comment and comment.strip():
            self.add_comment(source, comment)
        return {
            "source_id": source,
            "target_id": target,
            "link_type": relation,
            "linked": bool(result),
        }

    def create_child_defect(
        self,
        *,
        parent_work_item_id: ExternalId,
        title: str,
        description: str,
        assigned_to: str | None = None,
        state: str | None = None,
        priority: int | None = None,
        tags: Sequence[str] | None = None,
        area_path: str | None = None,
        iteration_path: str | None = None,
        relation_comment: str | None = None,
    ) -> dict[str, Any]:
        parent = self._request(
            "GET", f"{self.repo_path}/issues/{self._issue_number(parent_work_item_id)}"
        )
        body = description
        if relation_comment and relation_comment.strip():
            body = f"{description.rstrip()}\n\n{relation_comment.strip()}"
        return self.create_issue(
            work_item_type="bug",
            title=title,
            description=body,
            assigned_to=assigned_to,
            state=state,
            priority=priority,
            tags=tags,
            area_path=area_path,
            iteration_path=iteration_path,
            parent_issue_id=int(parent["id"]),
        )

    def resolve_identity(self, identity: str) -> dict[str, Any]:
        login = identity.strip().lstrip("@")
        if not login:
            raise ValueError("identity is required")
        user = self._request("GET", f"/users/{parse.quote(login, safe='')}")
        return {
            "id": str(user.get("id")),
            "login": user.get("login"),
            "display_name": user.get("name"),
            "url": user.get("html_url"),
        }

    def repository_metadata(self) -> dict[str, Any]:
        return self._request("GET", self.repo_path)

    def teamsettings_get(self, team: str) -> dict[str, Any]:
        repository = self.repository_metadata()
        return {
            "team": team,
            "repository": repository.get("full_name") or self.repository,
            "default_branch": repository.get("default_branch"),
            "owner": (repository.get("owner") or {}).get("login"),
        }

    def iteration_current(self, team: str) -> dict[str, Any]:
        milestones = self._paginate(
            f"{self.repo_path}/milestones",
            query={"state": "open", "sort": "due_on", "direction": "asc"},
            top=100,
        )
        current = milestones[:1]
        return {
            "team": team,
            "count": len(current),
            "iterations": [
                {
                    "id": item.get("number"),
                    "name": item.get("title"),
                    "state": item.get("state"),
                    "attributes": {
                        "startDate": None,
                        "finishDate": item.get("due_on"),
                    },
                }
                for item in current
            ],
        }

    def find_active_pull_request(
        self, source_branch: str, target_branch: str
    ) -> dict[str, Any] | None:
        pulls = self._paginate(
            f"{self.repo_path}/pulls",
            query={
                "state": "open",
                "head": f"{self.owner}:{source_branch}",
                "base": target_branch,
            },
            top=2,
        )
        return pulls[0] if pulls else None

    def create_pull_request(
        self,
        *,
        source_branch: str,
        target_branch: str,
        title: str,
        description: str,
        is_draft: bool,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            f"{self.repo_path}/pulls",
            body={
                "head": source_branch,
                "base": target_branch,
                "title": title,
                "body": description,
                "draft": bool(is_draft),
            },
        )

    def set_pull_request_draft(
        self, pull_request_id: ExternalId, is_draft: bool
    ) -> dict[str, Any]:
        number = self._issue_number(pull_request_id)
        pull = self._request("GET", f"{self.repo_path}/pulls/{number}")
        if bool(pull.get("draft")) != bool(is_draft):
            mutation = (
                "convertPullRequestToDraft"
                if is_draft
                else "markPullRequestReadyForReview"
            )
            field = "pullRequest"
            query = (
                f"mutation($id: ID!) {{ {mutation}(input: {{pullRequestId: $id}}) "
                f"{{ {field} {{ id number isDraft }} }} }}"
            )
            self._graphql(query, {"id": pull["node_id"]})
            pull = self._request("GET", f"{self.repo_path}/pulls/{number}")
        return pull

    def _graphql(self, query: str, variables: Mapping[str, Any]) -> dict[str, Any]:
        assert self.graphql_url is not None
        result = self._request(
            "POST",
            self.graphql_url,
            body={"query": query, "variables": dict(variables)},
        )
        if result.get("errors"):
            raise GitHubError(f"GitHub GraphQL error: {str(result['errors'])[:400]}")
        return result.get("data") or {}

    def git_auth_environment(self) -> Mapping[str, str]:
        token = self.authentication.token_for_repository(self.repository)
        host = parse.urlparse(self.server_url).netloc
        credential = base64.b64encode(f"x-access-token:{token}".encode()).decode(
            "ascii"
        )
        return {
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_COUNT": "2",
            "GIT_CONFIG_KEY_0": "credential.helper",
            "GIT_CONFIG_VALUE_0": "",
            "GIT_CONFIG_KEY_1": f"http.https://{host}/.extraheader",
            "GIT_CONFIG_VALUE_1": f"AUTHORIZATION: basic {credential}",
        }

    @staticmethod
    def _image_urls(text: str) -> list[str]:
        return list(
            dict.fromkeys(
                match.group(1) or match.group(2)
                for match in _IMAGE_URL_RE.finditer(text or "")
            )
        )

    @classmethod
    def _media_urls(cls, text: str) -> list[str]:
        return list(
            dict.fromkeys(
                [
                    *cls._image_urls(text),
                    *(
                        match.group(1)
                        for match in _ATTACHMENT_URL_RE.finditer(text or "")
                    ),
                ]
            )
        )

    def _resolve_output_path(self, output_path: str) -> Path:
        return resolve_path_under_workspace(output_path, root=self.path_resolve_anchor)

    def _validate_media_url(self, url: str) -> str:
        https_origin(url)
        parsed = parse.urlparse(url)
        if parsed.scheme != "https":
            raise ValueError("GitHub attachment URLs must use https")
        allowed_hosts = {
            parse.urlparse(self.server_url).hostname,
            parse.urlparse(self.api_url).hostname,
            "githubusercontent.com",
        }
        host = (parsed.hostname or "").lower()
        if host not in allowed_hosts and not host.endswith(".githubusercontent.com"):
            raise ValueError(
                f"GitHub attachment URL host is not allowed: {host or '<missing>'}"
            )
        return host

    def _download_media(self, url: str) -> bytes:
        self._validate_media_url(url)
        req = request.Request(url, method="GET")
        if https_origin(url) in {https_origin(self.api_url), https_origin(self.server_url)}:
            req.add_unredirected_header(
                "Authorization",
                self.authentication.authorization_header(self.repository),
            )
        opener = request.build_opener(_MediaRedirectHandler(self._validate_media_url))
        try:
            with opener.open(req, timeout=self.timeout_seconds) as response:
                self._validate_media_url(response.geturl())
                return read_bounded_response(response)
        except (error.HTTPError, error.URLError) as exc:
            raise GitHubError(f"Could not download GitHub attachment: {exc}") from exc

    def download_attachments(
        self,
        work_item_id: ExternalId,
        output_path: str,
        *,
        overwrite: bool = False,
        images_only: bool = False,
    ) -> dict[str, Any]:
        issue = self.get_issue(work_item_id, include_comments=True, comments_top=100)
        texts = [
            str(issue.get("body") or ""),
            *(str(c.get("text") or "") for c in issue["comments"]),
        ]
        extractor = self._image_urls if images_only else self._media_urls
        urls = list(dict.fromkeys(url for text in texts for url in extractor(text)))
        destination = self._resolve_output_path(output_path)
        filesystem = workspace_filesystem(self.path_resolve_anchor)
        filesystem.mkdir(destination)
        budget = AttachmentBudget(images_only=images_only)
        saved: list[dict[str, Any]] = []
        skipped = 0
        for index, url in enumerate(urls, 1):
            if not budget.attempt():
                skipped += 1
                continue
            name = Path(parse.urlparse(url).path).name or f"attachment_{index}.bin"
            if not Path(name).suffix:
                guessed = mimetypes.guess_extension(mimetypes.guess_type(url)[0] or "")
                name += guessed or ".bin"
            target = destination / name
            if filesystem.exists(target) and not overwrite:
                stem, suffix, n = target.stem, target.suffix, 1
                while filesystem.exists(target):
                    target = destination / f"{stem}_{n}{suffix}"
                    n += 1
            try:
                data = self._download_media(url)
                budget.account(data)
                budget.account(data, stored=True)
                with filesystem.open(target, "wb") as handle:
                    handle.write(data)
                saved.append(
                    {
                        "name": target.name,
                        "path": str(target),
                        "url": url,
                        "bytes": len(data),
                    }
                )
            except (GitHubError, OSError, ValueError):
                skipped += 1
        return {
            "work_item_id": str(work_item_id),
            "output_path": str(destination),
            "attachments_found": len(urls),
            "saved_count": len(saved),
            "skipped_count": skipped,
            "limited_count": budget.limited_count,
            "saved": saved,
        }

    def set_agent_status(self, work_item_id: ExternalId, status: str) -> None:
        issue = self.get_issue(work_item_id, include_comments=False)
        status_label = f"agent-status:{status.strip().lower()}"
        self.ensure_label(status_label)
        labels = [
            label
            for label in issue["tags"]
            if not label.lower().startswith("agent-status:")
        ] + [status_label]
        self._request(
            "PATCH",
            f"{self.repo_path}/issues/{self._issue_number(work_item_id)}",
            body={"labels": labels},
        )

    @staticmethod
    def _test_priority(value: Any) -> int | None:
        if value is None or value == "":
            return None
        normalized = str(value).strip().lower().removeprefix("p")
        try:
            priority = int(normalized)
        except ValueError as exc:
            raise ValueError("Test-case priority must be P0-P4 or 0-4") from exc
        if priority not in range(5):
            raise ValueError("Test-case priority must be P0-P4 or 0-4")
        return priority

    @staticmethod
    def _test_state(value: str | None) -> str:
        normalized = (value or "Design").strip().lower()
        if normalized not in {"design", "ready", "closed"}:
            raise ValueError("Test-case state must be Design, Ready, or Closed")
        return normalized

    @staticmethod
    def _test_case_body(
        description: str | None, steps: Sequence[Mapping[str, str]] | None
    ) -> str:
        parts = [description.strip()] if description and description.strip() else []
        if steps:
            parts.append("## Steps")
            for index, step in enumerate(steps, 1):
                action = str(step.get("action") or "").strip()
                expected = str(step.get("expected") or "").strip()
                if action:
                    parts.append(
                        f"{index}. {action}"
                        + (f"\n   - Expected: {expected}" if expected else "")
                    )
        return "\n\n".join(parts)

    def _replace_test_label(
        self, issue_id: ExternalId, prefix: str, value: str
    ) -> dict[str, Any]:
        issue = self.get_issue(issue_id, include_comments=False)
        label = f"{prefix}{value.strip().lower()}"
        self.ensure_label(label)
        labels = [item for item in issue["tags"] if not item.startswith(prefix)]
        updated = self._request(
            "PATCH",
            f"{self.repo_path}/issues/{self._issue_number(issue_id)}",
            body={"labels": [*labels, label]},
        )
        return self._compact_issue(updated)

    def testplan_list(self, top: int = 100) -> dict[str, Any]:
        result = self.search_issues(top=top, tags=[_TEST_PLAN_LABEL])
        return {"count": result["count"], "plans": result["items"]}

    def testplan_create(
        self,
        name: str,
        area_path: str | None = None,
        iteration: str | None = None,
        description: str | None = None,
    ) -> dict[str, Any]:
        if area_path:
            raise ValueError(
                "GitHub test plans use the configured repository, not area_path"
            )
        created = self.create_issue(
            work_item_type="Issue",
            title=name,
            description=(description or "STLC test plan")
            + (f"\n\nIteration: {iteration}" if iteration else ""),
            tags=[_TEST_PLAN_LABEL],
        )["created"]
        root_suite = {
            "id": created["id"],
            "name": created["title"],
            "suite_type": "StaticTestSuite",
        }
        return {
            "id": created["id"],
            "name": created["title"],
            "state": created["state"],
            "root_suite": root_suite,
        }

    def testplan_update(
        self,
        plan_id: ExternalId,
        name: str | None = None,
        area_path: str | None = None,
        iteration: str | None = None,
        description: str | None = None,
    ) -> dict[str, Any]:
        if area_path:
            raise ValueError(
                "GitHub test plans use the configured repository, not area_path"
            )
        body: dict[str, Any] = {}
        if name and name.strip():
            body["title"] = name.strip()
        if description is not None:
            body["body"] = description
        if iteration and iteration.strip():
            if "body" not in body:
                body["body"] = self.get_issue(plan_id, include_comments=False)["body"]
            body["body"] = f"{body['body'].rstrip()}\n\nIteration: {iteration.strip()}"
        if body:
            updated = self._request(
                "PATCH",
                f"{self.repo_path}/issues/{self._issue_number(plan_id)}",
                body=body,
            )
            return self._compact_issue(updated)
        return self.get_issue(plan_id, include_comments=False)

    def testsuite_create(
        self,
        plan_id: ExternalId,
        name: str,
        suite_type: str = "StaticTestSuite",
        parent_suite_id: ExternalId | None = None,
    ) -> dict[str, Any]:
        parent_number = self._issue_number(parent_suite_id or plan_id)
        parent = self._request("GET", f"{self.repo_path}/issues/{parent_number}")
        created = self.create_issue(
            work_item_type="Issue",
            title=name,
            description=f"{suite_type} under test plan #{self._issue_number(plan_id)}.",
            tags=[_TEST_SUITE_LABEL],
            parent_issue_id=int(parent["id"]),
        )["created"]
        return {"id": created["id"], "name": created["title"], "suite_type": suite_type}

    def testsuite_update(
        self,
        plan_id: ExternalId,
        suite_id: ExternalId,
        name: str | None = None,
    ) -> dict[str, Any]:
        self._issue_number(plan_id)
        if name and name.strip():
            updated = self._request(
                "PATCH",
                f"{self.repo_path}/issues/{self._issue_number(suite_id)}",
                body={"title": name.strip()},
            )
            return self._compact_issue(updated)
        return self.get_issue(suite_id, include_comments=False)

    def testcase_add_to_suite(
        self,
        plan_id: ExternalId,
        suite_id: ExternalId,
        test_case_id: ExternalId,
    ) -> dict[str, Any]:
        self._issue_number(plan_id)
        return self.link_issues(suite_id, test_case_id, link_type="child")

    def testcase_create(
        self,
        *,
        title: str,
        steps: Sequence[Mapping[str, str]] | None = None,
        description: str | None = None,
        priority: Any = None,
        assigned_to: str | None = None,
        state: str | None = "Design",
        tags: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        normalized_state = self._test_state(state)
        return self.create_issue(
            work_item_type="Issue",
            title=title,
            description=self._test_case_body(description, steps),
            assigned_to=assigned_to,
            state="closed" if normalized_state == "closed" else None,
            priority=self._test_priority(priority),
            tags=[
                *(tags or []),
                _TEST_CASE_LABEL,
                f"{_TEST_STATE_PREFIX}{normalized_state}",
            ],
        )

    def testcase_update(
        self,
        id: ExternalId,
        *,
        title: str | None = None,
        steps: Sequence[Mapping[str, str]] | None = None,
        description: str | None = None,
        priority: Any = None,
        assigned_to: str | None = None,
        state: str | None = None,
    ) -> dict[str, Any]:
        current = self.get_issue(id, include_comments=False)
        body: dict[str, Any] = {}
        if title and title.strip():
            body["title"] = title.strip()
        if description is not None or steps is not None:
            existing_description, marker, existing_steps = str(
                current["body"]
            ).partition("\n\n## Steps")
            if steps is None:
                body["body"] = (description or "").strip() + (
                    f"{marker}{existing_steps}" if marker else ""
                )
            else:
                body["body"] = self._test_case_body(
                    description if description is not None else existing_description,
                    steps,
                )
        if assigned_to and assigned_to.strip():
            body["assignees"] = [assigned_to.strip().lstrip("@")]
        labels = list(current["tags"])
        normalized_priority = self._test_priority(priority)
        if normalized_priority is not None:
            priority_label = f"p{normalized_priority}"
            self.ensure_label(priority_label)
            labels = [item for item in labels if not _PRIORITY_LABEL_RE.fullmatch(item)]
            labels.append(priority_label)
        if state is not None:
            normalized_state = self._test_state(state)
            state_label = f"{_TEST_STATE_PREFIX}{normalized_state}"
            self.ensure_label(state_label)
            labels = [
                item for item in labels if not item.startswith(_TEST_STATE_PREFIX)
            ]
            labels.append(state_label)
            body["state"] = "closed" if normalized_state == "closed" else "open"
        if labels != current["tags"]:
            body["labels"] = labels
        if not body:
            return {"updated": current}
        updated = self._request(
            "PATCH",
            f"{self.repo_path}/issues/{self._issue_number(id)}",
            body=body,
        )
        return {"updated": self._compact_issue(updated)}

    def testresult_publish(
        self,
        *,
        outcome: str,
        test_case_id: ExternalId,
        test_point_id: ExternalId | None = None,
        run_id: ExternalId | None = None,
        run_name: str = "Agent Execution Run",
        plan_id: ExternalId | None = None,
        duration_ms: int | None = None,
        comment: str | None = None,
        attachment_file_paths: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        clean_outcome = outcome.strip()
        if not clean_outcome:
            raise ValueError("outcome is required")
        label_value = re.sub(r"[^a-z0-9]+", "-", clean_outcome.lower()).strip("-")
        if not label_value:
            raise ValueError("outcome must contain a letter or number")
        label_value = label_value[: 50 - len(_TEST_RESULT_PREFIX)]
        self._replace_test_label(test_case_id, _TEST_RESULT_PREFIX, label_value)
        lines = [
            f"## Test result: {clean_outcome}",
            f"- Run: {run_name}",
        ]
        if plan_id is not None:
            lines.append(f"- Test plan: #{self._issue_number(plan_id)}")
        if test_point_id is not None:
            lines.append(f"- Test point: {test_point_id}")
        if duration_ms is not None:
            lines.append(f"- Duration: {duration_ms} ms")
        if comment and comment.strip():
            lines.extend(["", comment.strip()])
        evidence = [Path(item).name for item in attachment_file_paths or [] if item]
        if evidence:
            lines.extend(["", "Evidence files: " + ", ".join(evidence)])
        created_comment = self.add_comment(test_case_id, "\n".join(lines))
        effective_run_id = str(run_id or f"github-{created_comment['id']}")
        result = {
            "run_id": effective_run_id,
            "result_id": str(test_case_id),
            "comment_id": created_comment["id"],
            "outcome": clean_outcome,
            "attachments_added": 0,
        }
        if evidence:
            result["warnings"] = [
                "GitHub Issues cannot upload local result attachments; filenames were recorded in the result comment."
            ]
        return result

    def testcase_record_outcome(self, **kwargs: Any) -> dict[str, Any]:
        test_case_id = kwargs["test_case_id"]
        result = self.testresult_publish(**kwargs)
        state_update = None
        if str(kwargs["outcome"]).strip().lower() == "passed":
            state_update = self.testcase_update(test_case_id, state="Ready")
        return {
            "test_case_id": str(test_case_id),
            "result": result,
            "state_update": state_update,
        }

    def testresult_link_bug(
        self, run_id: ExternalId, result_id: ExternalId, bug_id: ExternalId
    ) -> dict[str, Any]:
        self.link_issues(
            result_id,
            bug_id,
            link_type="related",
            comment=f"Test run {run_id} result is associated with defect #{self._issue_number(bug_id)}.",
        )
        return {
            "run_id": str(run_id),
            "result_id": str(result_id),
            "bug_id": str(bug_id),
            "linked": True,
        }

    def _load_test_artifact(self, file_path: str) -> tuple[Path, dict[str, Any]]:
        return load_json_artifact(str(self._resolve_output_path(file_path)))

    def publish_test_plan_artifact(
        self,
        *,
        work_item_id: ExternalId,
        file_path: str,
        plan_name: str | None = None,
        suite_name: str | None = None,
        plan_id: ExternalId | None = None,
    ) -> dict[str, Any]:
        resolved, payload = self._load_test_artifact(file_path)
        artifact = normalize_test_plan_artifact(payload)
        description_sections = [
            f"## Objective\n\n{artifact['objective']}",
            artifact["summary_markdown"],
        ]
        for heading, artifact_field in (
            ("In scope", "scope_in"),
            ("Out of scope", "scope_out"),
            ("Assumptions", "assumptions"),
            ("Risks", "risks"),
            ("Dependencies", "dependencies"),
            ("Entry criteria", "entry_criteria"),
            ("Exit criteria", "exit_criteria"),
        ):
            if artifact[artifact_field]:
                description_sections.append(
                    f"## {heading}\n\n"
                    + "\n".join(f"- {item}" for item in artifact[artifact_field])
                )
        plan_description = "\n\n".join(
            section for section in description_sections if section
        )
        selected_plan_id = plan_id or artifact.get("external_plan_id")
        if selected_plan_id is None:
            plan = self.testplan_create(
                plan_name or artifact["title"], description=plan_description
            )
            action = "created"
        else:
            updated = self.testplan_update(
                selected_plan_id,
                name=plan_name or artifact["title"],
                description=plan_description,
            )
            plan = {
                "id": updated["id"],
                "name": updated["title"],
                "state": updated["state"],
                "root_suite": {
                    "id": updated["id"],
                    "name": updated["title"],
                    "suite_type": "StaticTestSuite",
                },
            }
            action = "updated"
        root_suite = plan["root_suite"]
        created_suites = []
        updated_suites = []
        reused_suites = []
        for suite in artifact["suites"]:
            if suite["name"].strip() == str(root_suite["name"]).strip():
                reused_suites.append(root_suite)
            elif suite.get("external_suite_id"):
                updated_suites.append(
                    self.testsuite_update(
                        plan["id"], suite["external_suite_id"], suite["name"]
                    )
                )
            else:
                created_suites.append(
                    self.testsuite_create(
                        plan["id"],
                        suite_name
                        if suite_name and len(artifact["suites"]) == 1
                        else suite["name"],
                    )
                )
        self.add_comment(
            work_item_id, f"Test plan #{plan['id']} published from `{resolved.name}`."
        )
        return {
            "work_item_id": str(work_item_id),
            "plan": plan,
            "plan_action": action,
            "root_suite": root_suite,
            "created_suites": created_suites,
            "updated_suites": updated_suites,
            "reused_suites": reused_suites,
            "source_file_path": str(resolved),
            "planned_scenarios": sum(
                len(suite["scenarios"]) for suite in artifact["suites"]
            ),
        }

    def publish_test_cases_from_artifact(
        self,
        *,
        work_item_id: ExternalId,
        file_path: str,
        plan_id: ExternalId | None = None,
        suite_id: ExternalId | None = None,
        state: str = "Design",
        tags: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        resolved, payload = self._load_test_artifact(file_path)
        artifact = normalize_test_design_artifact(payload)
        created_cases = []
        updated_cases = []
        suite_map: dict[str, ExternalId | None] = {}
        for suite in artifact["suites"]:
            effective_suite_id = suite_id
            if plan_id is not None and suite_id is None:
                effective_suite_id = self.testsuite_create(plan_id, suite["name"])["id"]
            suite_map[suite["name"]] = effective_suite_id
            for test_case in suite["test_cases"]:
                title_prefix = f"{test_case['id']} - " if test_case.get("id") else ""
                description_parts = []
                if test_case.get("purpose"):
                    description_parts.append(f"**Purpose:** {test_case['purpose']}")
                if test_case.get("preconditions"):
                    description_parts.append(
                        "**Preconditions:**\n"
                        + "\n".join(f"- {item}" for item in test_case["preconditions"])
                    )
                if test_case.get("expected"):
                    description_parts.append(
                        "**Expected Results:**\n"
                        + "\n".join(f"- {item}" for item in test_case["expected"])
                    )
                values = {
                    "title": f"{title_prefix}{test_case['title']}",
                    "steps": test_case["steps"],
                    "description": "\n\n".join(description_parts),
                    "priority": test_case.get("priority"),
                    "state": state,
                }
                existing_id = test_case.get("external_test_case_id")
                if existing_id:
                    case = self.testcase_update(existing_id, **values)["updated"]
                    case_id = existing_id
                    updated_cases.append(case)
                else:
                    created = self.testcase_create(
                        **values,
                        tags=sorted({*(tags or []), *test_case.get("tags", [])}),
                    )["created"]
                    case_id = created["id"]
                    created_cases.append(created)
                    self.link_issues(
                        work_item_id,
                        case_id,
                        link_type="tests",
                        comment=f"Test case #{case_id} was generated from `{resolved.name}`.",
                    )
                if effective_suite_id is not None:
                    self.testcase_add_to_suite(
                        plan_id or effective_suite_id,
                        effective_suite_id,
                        case_id,
                    )
        return {
            "work_item_id": str(work_item_id),
            "source_file_path": str(resolved),
            "artifact_title": artifact["title"],
            "created_count": len(created_cases),
            "updated_count": len(updated_cases),
            "created_test_cases": created_cases,
            "updated_test_cases": updated_cases,
            "linked_plan_id": str(plan_id) if plan_id is not None else None,
            "linked_suite_ids": sorted(
                {str(value) for value in suite_map.values() if value is not None}
            ),
        }

    def make_tools(self, *, read_only: bool = True) -> dict[str, Any]:
        @tool
        def work_search(
            query: str | None = None,
            top: int = 20,
            work_item_types_csv: str | None = None,
            states_csv: str | None = None,
            tags_csv: str | None = None,
            assigned_to: str | None = None,
            area_paths_csv: str | None = None,
        ) -> dict[str, Any]:
            """Search work items in the configured work-tracking integration."""
            return self.search_issues(
                query=query,
                top=top,
                work_item_types=_parse_csv(work_item_types_csv),
                states=_parse_csv(states_csv),
                tags=_parse_csv(tags_csv),
                assigned_to=assigned_to,
                area_paths=_parse_csv(area_paths_csv),
            )

        @tool
        def work_get(
            id: ExternalId, include_comments: bool = True, comments_top: int = 30
        ) -> dict[str, Any]:
            """Get a work item from the configured work-tracking integration."""
            return self.get_issue(
                id, include_comments=include_comments, comments_top=comments_top
            )

        @tool
        def identity_resolve(identity: str) -> dict[str, Any]:
            """Resolve an identity from the configured work-tracking integration."""
            return self.resolve_identity(identity)

        @tool
        def work_team_settings_get(team: str) -> dict[str, Any]:
            """Get repository-backed team settings."""
            return self.teamsettings_get(team)

        @tool
        def work_current_iteration(team: str) -> dict[str, Any]:
            """Get the nearest open GitHub milestone as the current iteration."""
            return self.iteration_current(team)

        @tool
        def work_attachments_download(
            work_item_id: ExternalId, output_path: str
        ) -> dict[str, Any]:
            """Download work-item attachments into the current workspace."""
            return self.download_attachments(work_item_id, output_path)

        tools: dict[str, Any] = {
            "work_search": work_search,
            "work_get": work_get,
            "identity_resolve": identity_resolve,
            "work_team_settings_get": work_team_settings_get,
            "work_current_iteration": work_current_iteration,
            "work_attachments_download": work_attachments_download,
        }
        if read_only:
            return tools

        @tool
        def work_create(
            work_item_type: str,
            title: str,
            description: str | None = None,
            assigned_to: str | None = None,
            state: str | None = None,
            priority: int | None = None,
            tags_csv: str | None = None,
            area_path: str | None = None,
            iteration_path: str | None = None,
        ) -> dict[str, Any]:
            """Create a work item in the configured integration."""
            return self.create_issue(
                work_item_type=work_item_type,
                title=title,
                description=description,
                assigned_to=assigned_to,
                state=state,
                priority=priority,
                tags=_parse_csv(tags_csv),
                area_path=area_path,
                iteration_path=iteration_path,
            )

        @tool
        def work_update(
            id: ExternalId,
            state: str | None = None,
            assigned_to: str | None = None,
            priority: int | None = None,
        ) -> dict[str, Any]:
            """Update a work item's state, assignee, or priority."""
            return self.update_issue(
                id, state=state, assigned_to=assigned_to, priority=priority
            )

        @tool
        def work_comment_add(id: ExternalId, comment: str) -> dict[str, Any]:
            """Add a comment to a work item."""
            return self.add_comment(id, comment)

        @tool
        def work_tags_add(id: ExternalId, tags_csv: str) -> dict[str, Any]:
            """Add comma-separated tags to a work item."""
            return self.add_labels(id, _parse_csv(tags_csv) or [])

        @tool
        def work_link(
            source_id: ExternalId,
            target_id: ExternalId,
            link_type: str,
            comment: str | None = None,
        ) -> dict[str, Any]:
            """Link two work items using a GitHub sub-issue or cross-reference relation."""
            return self.link_issues(
                source_id, target_id, link_type=link_type, comment=comment
            )

        @tool
        def defect_create_child(
            parent_work_item_id: ExternalId,
            title: str,
            description: str,
            assigned_to: str | None = None,
            state: str | None = None,
            priority: int | None = None,
            tags_csv: str | None = None,
            area_path: str | None = None,
            iteration_path: str | None = None,
            relation_comment: str | None = None,
        ) -> dict[str, Any]:
            """Create a child defect under an existing GitHub issue."""
            return self.create_child_defect(
                parent_work_item_id=parent_work_item_id,
                title=title,
                description=description,
                assigned_to=assigned_to,
                state=state,
                priority=priority,
                tags=_parse_csv(tags_csv),
                area_path=area_path,
                iteration_path=iteration_path,
                relation_comment=relation_comment,
            )

        @tool
        def test_plan_list(top: int = 100) -> dict[str, Any]:
            """List issue-backed test plans."""
            return self.testplan_list(top=top)

        @tool
        def test_plan_create(
            name: str,
            area_path: str | None = None,
            iteration: str | None = None,
        ) -> dict[str, Any]:
            """Create an issue-backed test plan."""
            return self.testplan_create(name, area_path=area_path, iteration=iteration)

        @tool
        def test_plan_update(
            plan_id: ExternalId,
            name: str | None = None,
            area_path: str | None = None,
            iteration: str | None = None,
        ) -> dict[str, Any]:
            """Update an issue-backed test plan."""
            return self.testplan_update(
                plan_id, name=name, area_path=area_path, iteration=iteration
            )

        @tool
        def test_suite_create(
            plan_id: ExternalId,
            name: str,
            suite_type: str = "StaticTestSuite",
            parent_suite_id: ExternalId | None = None,
        ) -> dict[str, Any]:
            """Create a sub-issue-backed test suite."""
            return self.testsuite_create(
                plan_id,
                name,
                suite_type=suite_type,
                parent_suite_id=parent_suite_id,
            )

        @tool
        def test_suite_update(
            plan_id: ExternalId,
            suite_id: ExternalId,
            name: str | None = None,
        ) -> dict[str, Any]:
            """Update an issue-backed test suite."""
            return self.testsuite_update(plan_id, suite_id, name=name)

        @tool
        def test_case_add_to_suite(
            plan_id: ExternalId,
            suite_id: ExternalId,
            test_case_id: ExternalId,
        ) -> dict[str, Any]:
            """Add a test-case issue as a suite sub-issue."""
            return self.testcase_add_to_suite(plan_id, suite_id, test_case_id)

        @tool
        def test_case_create(
            title: str,
            steps: Sequence[dict[str, str]] | None = None,
            description: str | None = None,
            priority: Any = None,
            assigned_to: str | None = None,
            state: str | None = "Design",
            tags_csv: str | None = None,
        ) -> dict[str, Any]:
            """Create an issue-backed test case."""
            return self.testcase_create(
                title=title,
                steps=steps,
                description=description,
                priority=priority,
                assigned_to=assigned_to,
                state=state,
                tags=_parse_csv(tags_csv),
            )

        @tool
        def test_case_update(
            id: ExternalId,
            title: str | None = None,
            steps: Sequence[dict[str, str]] | None = None,
            description: str | None = None,
            priority: Any = None,
            assigned_to: str | None = None,
            state: str | None = None,
        ) -> dict[str, Any]:
            """Update an issue-backed test case."""
            return self.testcase_update(
                id,
                title=title,
                steps=steps,
                description=description,
                priority=priority,
                assigned_to=assigned_to,
                state=state,
            )

        @tool
        def test_plan_publish_artifact(
            work_item_id: ExternalId,
            file_path: str,
            plan_name: str | None = None,
            suite_name: str | None = None,
            plan_id: ExternalId | None = None,
        ) -> dict[str, Any]:
            """Publish a planner artifact as GitHub test-plan and suite issues."""
            return self.publish_test_plan_artifact(
                work_item_id=work_item_id,
                file_path=file_path,
                plan_name=plan_name,
                suite_name=suite_name,
                plan_id=plan_id,
            )

        @tool
        def test_cases_publish_artifact(
            work_item_id: ExternalId,
            file_path: str,
            plan_id: ExternalId | None = None,
            suite_id: ExternalId | None = None,
            state: str = "Design",
            tags_csv: str | None = None,
        ) -> dict[str, Any]:
            """Publish a designer artifact as GitHub test-case issues."""
            return self.publish_test_cases_from_artifact(
                work_item_id=work_item_id,
                file_path=file_path,
                plan_id=plan_id,
                suite_id=suite_id,
                state=state,
                tags=_parse_csv(tags_csv),
            )

        @tool
        def test_result_publish(
            outcome: str,
            test_case_id: ExternalId,
            test_point_id: ExternalId | None = None,
            run_id: ExternalId | None = None,
            run_name: str = "Agent Execution Run",
            plan_id: ExternalId | None = None,
            duration_ms: int | None = None,
            comment: str | None = None,
            attachment_paths_csv: str | None = None,
        ) -> dict[str, Any]:
            """Record a test outcome as a label and comment on a test-case issue."""
            return self.testresult_publish(
                outcome=outcome,
                test_case_id=test_case_id,
                test_point_id=test_point_id,
                run_id=run_id,
                run_name=run_name,
                plan_id=plan_id,
                duration_ms=duration_ms,
                comment=comment,
                attachment_file_paths=_parse_csv(attachment_paths_csv),
            )

        @tool
        def test_case_record_outcome(
            test_case_id: ExternalId,
            outcome: str,
            test_point_id: ExternalId | None = None,
            run_id: ExternalId | None = None,
            run_name: str = "Agent Execution Run",
            plan_id: ExternalId | None = None,
            duration_ms: int | None = None,
            comment: str | None = None,
            attachment_paths_csv: str | None = None,
        ) -> dict[str, Any]:
            """Record an outcome and promote a passed test case to Ready."""
            return self.testcase_record_outcome(
                test_case_id=test_case_id,
                outcome=outcome,
                test_point_id=test_point_id,
                run_id=run_id,
                run_name=run_name,
                plan_id=plan_id,
                duration_ms=duration_ms,
                comment=comment,
                attachment_file_paths=_parse_csv(attachment_paths_csv),
            )

        @tool
        def test_result_link_defect(
            run_id: ExternalId,
            result_id: ExternalId,
            bug_id: ExternalId,
        ) -> dict[str, Any]:
            """Associate a test-case result with a defect issue."""
            return self.testresult_link_bug(run_id, result_id, bug_id)

        tools.update(
            {
                "work_create": work_create,
                "work_update": work_update,
                "work_comment_add": work_comment_add,
                "work_tags_add": work_tags_add,
                "work_link": work_link,
                "defect_create_child": defect_create_child,
                "test_plan_list": test_plan_list,
                "test_plan_create": test_plan_create,
                "test_plan_update": test_plan_update,
                "test_suite_create": test_suite_create,
                "test_suite_update": test_suite_update,
                "test_case_add_to_suite": test_case_add_to_suite,
                "test_case_create": test_case_create,
                "test_case_update": test_case_update,
                "test_plan_publish_artifact": test_plan_publish_artifact,
                "test_cases_publish_artifact": test_cases_publish_artifact,
                "test_result_publish": test_result_publish,
                "test_case_record_outcome": test_case_record_outcome,
                "test_result_link_defect": test_result_link_defect,
            }
        )
        return tools


__all__ = [
    "GitHubAuthentication",
    "GitHubClient",
    "GitHubError",
    "normalize_repository",
]
