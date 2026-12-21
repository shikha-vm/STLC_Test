"""
Azure DevOps client with high-level work item and test management operations.

- One class owns API transport + business operations.
- Tool factory is exposed as a class instance method.
- CLI uses the same class methods for direct testing.
"""

from __future__ import annotations

import base64
import html
import json
import mimetypes
import os
import re
import tempfile
import time
from dataclasses import dataclass, field
from html.parser import HTMLParser
from io import BytesIO
from pathlib import Path
from typing import Any, Dict, Iterable, List, Literal, Optional, Sequence
from urllib import error, parse, request
from xml.etree import ElementTree

from typing_extensions import TypedDict

from andromeda.tools import tool
from src.integrations.models import ExternalId
from src.tools.authenticated_http import open_authenticated_request
from src.tools.azure_devops_auth import AdoAuthentication, PatAuthentication, authentication_from_env, open_with_auth_retry

from src.tools.test_artifacts import (
    format_agent_artifact_fix_retry_guidance,
    load_json_artifact,
    normalize_test_design_artifact,
    normalize_test_plan_artifact,
)
from src.tools.workspace import get_workspace_base, resolve_path_under_workspace, workspace_filesystem
from src.tools.downloads import AttachmentBudget, read_bounded_response
from src.security import SecurityPolicyError, positive_int

DEFAULT_API_VERSION = "7.1"
DEFAULT_COMMENTS_API_VERSION = "7.1-preview.4"
DEFAULT_AGENT_STATUS_FIELD = "Custom.AgentState"
DEFAULT_WORK_ITEM_UPDATE_RETRIES = 3
DEFAULT_SUMMARY_FIELDS: Sequence[str] = (
    "System.Id",
    "System.WorkItemType",
    "System.Title",
    "System.State",
    "System.AssignedTo",
    "System.AreaPath",
    "System.IterationPath",
    "System.Tags",
    "System.ChangedDate",
)


class AzureDevOpsError(RuntimeError):
    pass


def _is_revision_conflict_error(exc: Exception) -> bool:
    text = str(exc).lower()
    return (
        "api error 409" in text
        or "tf26071" in text
        or "workitemrevisionmismatchexception" in text
        or "revisionmismatch" in text
    )


def _redact_outbound(value: Any) -> Any:
    from src.observability import redact

    return redact(value, redact_pii=False)


def _sensitive_attachment_filename(file_name: str) -> bool:
    return re.search(
        r"(?:^|[._-])(?:env|auth(?:entication)?[-_.]?state|storage[-_.]?state|"
        r"credential|secret|token|id_rsa|id_ed25519|private[-_.]?key)(?:$|[._-])",
        Path(file_name).name.lower(),
    ) is not None


def _validate_outbound_attachment(file_name: str, content: bytes) -> None:
    if _sensitive_attachment_filename(file_name):
        raise SecurityPolicyError(
            f"Uploading sensitive or authentication state file '{Path(file_name).name}' is prohibited by security policy"
        )
    maximum = positive_int("STLC_ATTACHMENT_MAX_BYTES", 64 * 1024 * 1024)
    if len(content) > maximum:
        raise SecurityPolicyError("Attachment exceeds maximum size")
    from src.observability import contains_runtime_secret

    if contains_runtime_secret(content):
        raise SecurityPolicyError(
            f"File '{Path(file_name).name}' contains a detected runtime secret or private key and cannot be uploaded"
        )


class DocumentExtractionError(RuntimeError):
    def __init__(self, reason: str, *, code: str, metadata: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(reason)
        self.code = code
        self.reason = reason
        self.metadata = metadata or {}

class TestStep(TypedDict):
    action: str
    expected: str


_HTML_IMAGE_SRC_RE = re.compile(r"""<img\b[^>]*\bsrc=["']([^"']+)["']""", flags=re.IGNORECASE)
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
_SUPPORTED_ATTACHMENT_TEXT_EXTENSIONS = {".pdf", ".docx", ".xlsx", ".xls", ".pptx", ".ppt"}
_MOJIBAKE_MARKERS = (
    "Ã",
    "Â",
    "â€™",
    "â€œ",
    "â€\x9d",
    "â€“",
    "â€”",
    "â€¢",
    "â€¦",
    "â„",
)

_INLINE_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_INLINE_CODE_RE = re.compile(r"`([^`]+)`")
_TEST_MANAGEMENT_FALLBACK_MARKER = "Fallback:"
_TEST_MANAGEMENT_ACCESS_PATTERNS = (
    "api error 401",
    "api error 403",
    "access denied",
    "permission denied",
    "permission",
    "not authorized",
    "unauthorized",
    "forbidden",
    "tf400813",
    "vs403463",
)

def _sanitize_string(value: str) -> str:
    return value.replace("'", "''").strip()


def is_agent_trace_attachment_name(filename: Optional[str]) -> bool:
    """True if the attachment name looks like an execution trace written by the webhook runner."""
    if not filename or not str(filename).strip():
        return False
    name = Path(str(filename).strip()).name.lower()
    return "agent_trace" in name


def _clause_or(field_name: str, values: Iterable[str]) -> Optional[str]:
    vals = [_sanitize_string(v) for v in values if v and v.strip()]
    if not vals:
        return None
    return "(" + " OR ".join([f"[{field_name}] = '{v}'" for v in vals]) + ")"


def _clause_contains_words(field_name: str, text: str) -> Optional[str]:
    text = _sanitize_string(text)
    if not text:
        return None
    return f"[{field_name}] CONTAINS WORDS '{text}'"


def _trim(value: Any, max_chars: int) -> Any:
    if not isinstance(value, str):
        return value
    if max_chars <= 0 or len(value) <= max_chars:
        return value
    return value[: max_chars - 1] + "…"


def _looks_like_test_management_access_issue(detail: Any) -> bool:
    text = str(detail or "").lower()
    return any(pattern in text for pattern in _TEST_MANAGEMENT_ACCESS_PATTERNS)


def _build_test_management_fallback_guidance(
    *,
    work_item_id: Optional[int] = None,
    file_path: Optional[str] = None,
) -> str:
    steps: List[str] = [
        "Stop retrying the same Azure DevOps test-management tool in this run.",
        "If the failure was due to an invalid JSON artifact or schema mismatch, fix the file on disk, "
        "re-run `validate_test_plan` or `validate_test_design`, then retry the publish call once before using attach-only fallback.",
    ]
    if file_path:
        steps.append(f"Use the existing artifact at `{file_path}` as the deliverable.")
    else:
        steps.append("Write the intended test design or test cases to a JSON or Markdown artifact first.")
    steps.append("Upload it with `artifact_upload(file_path=...)`.")
    if work_item_id is not None:
        steps.append(
            "Attach it to the originating work item with "
            f"`work_attachment_add(id={int(work_item_id)}, attachment_url=<uploaded url>, "
            "comment='Attached fallback test artifact because Azure DevOps test-management tools were unavailable')`."
        )
        steps.append(
            "Then add an HTML work item comment with `work_comment_add(...)` summarizing the artifact, "
            "intermediate results, assumptions, and any precise follow-up needed."
        )
    else:
        steps.append(
            "If you know the originating work item id, attach the artifact there with `work_attachment_add(...)` "
            "and explain the fallback with `work_comment_add(...)`."
        )
    return f"{_TEST_MANAGEMENT_FALLBACK_MARKER} " + " ".join(steps)


def _format_test_management_tool_error(
    operation: str,
    detail: Any,
    *,
    work_item_id: Optional[int] = None,
    file_path: Optional[str] = None,
) -> str:
    text = str(detail or "").strip()
    if _TEST_MANAGEMENT_FALLBACK_MARKER in text:
        return f"{operation} failed. {text}"
    if _looks_like_test_management_access_issue(text):
        prefix = (
            f"{operation} failed because Azure DevOps test-management access appears unavailable or "
            "permission-denied in this environment."
        )
    else:
        prefix = f"{operation} failed. Azure DevOps test-management returned an error."
    return f"{prefix} Details: {text}. {_build_test_management_fallback_guidance(work_item_id=work_item_id, file_path=file_path)}"


def _normalize_assigned_to(raw: Any) -> Optional[str]:
    if raw is None:
        return None
    if isinstance(raw, dict):
        if isinstance(raw.get("displayName"), str):
            return raw["displayName"]
        if isinstance(raw.get("uniqueName"), str):
            return raw["uniqueName"]
    if isinstance(raw, str):
        return raw
    return str(raw)


def _strip_html(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    no_tags = re.sub(r"<[^>]+>", " ", value)
    return " ".join(html.unescape(no_tags).split())


class _TestStepTextParser(HTMLParser):
    """Recognize balanced rich text; ambiguous fragments must retain their source text."""

    _FORMATTING_TAGS = frozenset(
        "a b blockquote body caption code colgroup dd del div dl dt em font h1 h2 h3 h4 h5 h6 "
        "html i ins li ol p pre s small span strike strong sub sup table tbody td tfoot th thead tr u ul".split()
    )
    _VOID_TAGS = frozenset({"br", "col", "hr", "img", "wbr"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: List[str] = []
        self.open_tags: List[str] = []
        self.has_markup = False
        self.balanced = True

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag in self._VOID_TAGS:
            self.has_markup = True
        elif tag in self._FORMATTING_TAGS:
            self.has_markup = True
            self.open_tags.append(tag)
        else:
            self.balanced = False

    def handle_endtag(self, tag: str) -> None:
        if not self.open_tags or self.open_tags[-1] != tag:
            self.balanced = False
        else:
            self.open_tags.pop()

    def handle_startendtag(self, tag: str, attrs: Any) -> None:
        self.handle_starttag(tag, attrs)
        if tag in self._FORMATTING_TAGS:
            self.handle_endtag(tag)

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def _parse_test_steps(value: Any) -> tuple[List[TestStep], bool]:
    """Normalize complete native step lists; never present a partial list as authoritative."""
    if value is None or value == "":
        return [], True
    if not isinstance(value, str) or re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", value, re.IGNORECASE):
        return [], False
    try:
        root = ElementTree.fromstring(value)
    except ElementTree.ParseError:
        return [], False
    if root.tag != "steps":
        return [], False
    steps: List[TestStep] = []
    for step in root:
        parameters = step.findall("parameterizedString")
        # Shared-step references require resolution before a full-list replacement.
        if step.tag != "step" or len(parameters) != 2 or any(
            child.tag not in {"parameterizedString", "description"} for child in step
        ):
            return [], False
        values = []
        for parameter in parameters:
            text = " ".join(parameter.itertext())
            if parameter.get("isformatted", "").lower() != "false":
                parser = _TestStepTextParser()
                parser.feed(text)
                parser.close()
                if parser.has_markup and parser.balanced and not parser.open_tags:
                    text = " ".join(parser.parts)
            values.append(" ".join(text.split()))
        steps.append({"action": values[0], "expected": values[1]})
    return steps, True


def _extract_html_image_sources(value: Any) -> List[str]:
    if not isinstance(value, str):
        return []
    seen: set[str] = set()
    urls: List[str] = []
    for match in _HTML_IMAGE_SRC_RE.finditer(value):
        src = html.unescape(match.group(1)).strip()
        if not src or src in seen:
            continue
        seen.add(src)
        urls.append(src)
    return urls


def _extract_work_item_id_from_relation_url(url: str) -> Optional[int]:
    if not isinstance(url, str):
        return None
    match = re.search(r"/workItems/(\d+)", url, flags=re.IGNORECASE)
    return int(match.group(1)) if match else None


def _json_patch_add_field(path: str, value: Any) -> Dict[str, Any]:
    return {"op": "add", "path": path, "value": value}


def _json_patch_replace_field(path: str, value: Any) -> Dict[str, Any]:
    return {"op": "replace", "path": path, "value": value}


def _compact_test_suite_payload(value: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(value, dict):
        return None
    return {
        "id": value.get("id"),
        "name": value.get("name"),
        "suite_type": value.get("suiteType") or value.get("suite_type"),
    }


def _normalize_test_case_priority(value: Any) -> Optional[int]:
    """
    ADO `Microsoft.VSTS.Common.Priority` is numeric. Artifacts often use labels like P0–P3.
    Returns None to omit the field.
    """
    if value is None or value is False:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float) and value == int(value):
        return int(value)
    if not isinstance(value, str):
        return None
    s = value.strip().upper()
    if not s:
        return None
    p_labels = {"P0": 1, "P1": 2, "P2": 3, "P3": 4, "P4": 4}
    if s in p_labels:
        return p_labels[s]
    if s.isdigit():
        return int(s)
    return None


def _split_tags(raw_tags: Optional[str]) -> List[str]:
    if not raw_tags:
        return []
    return [t.strip() for t in raw_tags.split(";") if t and t.strip()]


def _build_test_steps_xml(steps: Sequence[Dict[str, str]]) -> str:
    def formatted_text(text: str) -> str:
        # Escape plain text for ADO's HTML field, then escape that fragment for XML.
        fragment = "<div>" + html.escape(text, quote=False) + "</div>"
        return html.escape(fragment, quote=False)

    parts = ['<steps id="0" last="{}">'.format(len(steps))]
    for i, step in enumerate(steps, start=1):
        action = formatted_text(step.get("action") or "")
        expected = formatted_text(step.get("expected") or "")
        parts.append(
            f'<step id="{i}" type="ValidateStep"><parameterizedString isformatted="true">{action}</parameterizedString>'
            f'<parameterizedString isformatted="true">{expected}</parameterizedString><description/></step>'
        )
    parts.append("</steps>")
    return "".join(parts)


def _is_image_file_name(name: Optional[str]) -> bool:
    if not name:
        return False
    return Path(str(name)).suffix.lower() in _IMAGE_EXTENSIONS


def _slugify_artifact_name(value: str, fallback: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", (value or "").strip()).strip("._-")
    return cleaned or fallback


def _suggested_filename_from_ado_image_url(url: str, fallback: str) -> str:
    """
    ADO /_apis/wit/attachments/{guid} URLs have no useful extension; the real name is
    often only in the fileName= query param.
    """
    if not (url or "").strip():
        return fallback
    parsed = parse.urlparse(url)
    for key, values in parse.parse_qs(parsed.query, keep_blank_values=True).items():
        if key.lower() == "filename" and values and (values[0] or "").strip():
            base = os.path.basename(parse.unquote((values[0] or "").strip()))
            if base:
                return base
    name = (Path(parsed.path).name or "").strip()
    return name or fallback


def _git_head_ref(branch: str) -> str:
    value = str(branch or "").strip()
    if value.startswith("refs/heads/"):
        value = value[len("refs/heads/") :]
    if not value or value.startswith("-") or ".." in value or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", value):
        raise ValueError(f"Invalid git branch: {branch!r}")
    return f"refs/heads/{value}"


def _parse_csv(text: Optional[str]) -> Optional[List[str]]:
    if not text:
        return None
    vals = [x.strip() for x in text.split(",")]
    vals = [x for x in vals if x]
    return vals or None


def _env_or_raise(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise ValueError(f"Missing required env var: {name}")
    return value


def _stream_info_for_document(filename: str, mime_type: Optional[str]):
    from markitdown import StreamInfo

    return StreamInfo(
        filename=filename,
        mimetype=mime_type or "application/octet-stream",
    )


def _text_from_converter_result(result: Any) -> str:
    text = (
        getattr(result, "text_content", None)
        or getattr(result, "markdown", None)
        or getattr(result, "text", None)
        or ""
    )
    return str(text)


def _mojibake_score(text: str) -> int:
    score = sum(text.count(marker) for marker in _MOJIBAKE_MARKERS)
    score += len(re.findall(r"(?:Ã.|Â.|â.)", text))
    return score


def _repair_common_utf8_mojibake(text: str) -> tuple[str, Dict[str, Any]]:
    base_score = _mojibake_score(text)
    if base_score < 2 or "\ufffd" in text:
        return text, {}

    best_text = text
    best_metadata: Dict[str, Any] = {}
    best_score = base_score
    for source_encoding in ("cp1252", "latin-1"):
        try:
            candidate = text.encode(source_encoding).decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            continue
        candidate_score = _mojibake_score(candidate)
        if "\ufffd" in candidate:
            continue
        if candidate_score + 2 <= best_score:
            best_text = candidate
            best_score = candidate_score
            best_metadata = {
                "mojibake_repaired": True,
                "repair_strategy": f"{source_encoding}->utf-8",
            }
    return best_text, best_metadata


def _validate_extracted_text(text: str) -> Optional[tuple[str, str]]:
    if not text or not text.strip():
        return "empty_output", "No text extracted from document."
    if "\ufffd" in text:
        return (
            "replacement_characters",
            "Extraction introduced replacement characters, so the text was skipped to avoid corrupted content.",
        )
    return None


def _extract_docx_with_mammoth(content: bytes) -> tuple[str, Dict[str, Any]]:
    import mammoth

    result = mammoth.convert_to_markdown(BytesIO(content))
    metadata: Dict[str, Any] = {}
    messages = [
        str(getattr(message, "message", message)).strip()
        for message in (result.messages or [])
        if str(getattr(message, "message", message)).strip()
    ]
    if messages:
        metadata["converter_messages"] = messages[:10]
    return str(result.value or ""), metadata


def _extract_with_specific_converter(
    *,
    filename: str,
    content: bytes,
    mime_type: Optional[str],
    ext: str,
) -> tuple[str, Dict[str, Any]]:
    if ext == ".docx":
        return _extract_docx_with_mammoth(content)

    from markitdown.converters import PdfConverter, PptxConverter, XlsConverter, XlsxConverter

    converter_map = {
        ".pdf": PdfConverter,
        ".pptx": PptxConverter,
        ".xls": XlsConverter,
        ".xlsx": XlsxConverter,
    }
    converter_cls = converter_map.get(ext)
    if converter_cls is None:
        raise ValueError(f"No specific converter configured for {ext}")

    result = converter_cls().convert(
        BytesIO(content),
        _stream_info_for_document(filename, mime_type),
    )
    return _text_from_converter_result(result), {"converter": converter_cls.__name__}


def _extract_with_markitdown(
    *,
    filename: str,
    content: bytes,
    mime_type: Optional[str],
    ext: str,
) -> tuple[str, Dict[str, Any]]:
    from markitdown import MarkItDown

    result = MarkItDown().convert_stream(
        BytesIO(content),
        file_extension=ext,
        mime_type=mime_type,
    )
    return _text_from_converter_result(result), {"converter": "MarkItDown"}


def extract_office_bytes(
    *,
    filename: str,
    content: bytes,
    mime_type: Optional[str] = None,
) -> tuple[str, Dict[str, Any]]:
    ext = Path(filename).suffix.lower()
    if ext not in _SUPPORTED_ATTACHMENT_TEXT_EXTENSIONS:
        raise DocumentExtractionError(
            reason=f"Unsupported file type for extraction: {filename}",
            code="unsupported_file_type",
            metadata={"extension": ext},
        )

    attempts: List[Dict[str, Any]] = []
    strategies = [
        (
            "specific_converter",
            lambda: _extract_with_specific_converter(
                filename=filename,
                content=content,
                mime_type=mime_type,
                ext=ext,
            ),
        ),
        (
            "markitdown_fallback",
            lambda: _extract_with_markitdown(
                filename=filename,
                content=content,
                mime_type=mime_type,
                ext=ext,
            ),
        ),
    ]

    for strategy_name, strategy in strategies:
        try:
            text, strategy_metadata = strategy()
            repaired_text, repair_metadata = _repair_common_utf8_mojibake(text)
            validation = _validate_extracted_text(repaired_text)
            attempt_metadata: Dict[str, Any] = {"strategy": strategy_name}
            attempt_metadata.update(strategy_metadata)
            attempt_metadata.update(repair_metadata)
            if validation is not None:
                code, reason = validation
                attempt_metadata["status"] = "rejected"
                attempt_metadata["reason_code"] = code
                attempt_metadata["reason"] = reason
                attempts.append(attempt_metadata)
                continue
            attempt_metadata["status"] = "ok"
            attempts.append(attempt_metadata)
            return repaired_text, {
                "extension": ext,
                "attempts": attempts,
                **repair_metadata,
            }
        except Exception as exc:
            attempts.append(
                {
                    "strategy": strategy_name,
                    "status": "error",
                    "reason_code": "converter_error",
                    "reason": str(exc),
                }
            )

    last_attempt = attempts[-1] if attempts else {}
    raise DocumentExtractionError(
        str(last_attempt.get("reason") or "Text extraction failed for this file."),
        code=str(last_attempt.get("reason_code") or "converter_error"),
        metadata={"extension": ext, "attempts": attempts},
    )


def _apply_inline_html_formatting(text: str) -> str:
    escaped = html.escape(text, quote=True)
    escaped = _INLINE_BOLD_RE.sub(r"<strong>\1</strong>", escaped)
    escaped = _INLINE_CODE_RE.sub(r"<code>\1</code>", escaped)
    return escaped


def _html_paragraph(text: str) -> str:
    return f"<p style=\"margin:0 0 12px 0;\">{_apply_inline_html_formatting(text.strip())}</p>"


def _html_list(items: Sequence[str], ordered: bool = False) -> str:
    if not items:
        return ""
    tag = "ol" if ordered else "ul"
    style = "margin:0 0 12px 20px;padding:0;"
    items_html = "".join(
        f"<li style=\"margin:0 0 6px 0;\">{_apply_inline_html_formatting(item.strip())}</li>"
        for item in items
        if item and item.strip()
    )
    return f"<{tag} style=\"{style}\">{items_html}</{tag}>"


def _markdownish_to_html(text: str) -> str:
    raw = str(text or "").strip()
    if not raw:
        return ""

    blocks: List[str] = []
    paragraph_lines: List[str] = []
    list_items: List[str] = []
    list_ordered = False

    def flush_paragraph() -> None:
        nonlocal paragraph_lines
        if paragraph_lines:
            blocks.append(_html_paragraph(" ".join(line.strip() for line in paragraph_lines if line.strip())))
            paragraph_lines = []

    def flush_list() -> None:
        nonlocal list_items
        if list_items:
            blocks.append(_html_list(list_items, ordered=list_ordered))
            list_items = []

    for raw_line in raw.splitlines():
        line = raw_line.strip()
        if not line:
            flush_paragraph()
            flush_list()
            continue
        heading_match = re.match(r"^(#{1,6})\s+(.*)$", line)
        if heading_match:
            flush_paragraph()
            flush_list()
            level = min(len(heading_match.group(1)) + 1, 6)
            blocks.append(
                f"<h{level} style=\"margin:16px 0 8px 0;\">{_apply_inline_html_formatting(heading_match.group(2))}</h{level}>"
            )
            continue
        ordered_match = re.match(r"^\d+\.\s+(.*)$", line)
        unordered_match = re.match(r"^[-*]\s+(.*)$", line)
        if ordered_match or unordered_match:
            flush_paragraph()
            current_ordered = bool(ordered_match)
            if list_items and list_ordered != current_ordered:
                flush_list()
            list_ordered = current_ordered
            list_items.append((ordered_match or unordered_match).group(1))
            continue
        flush_list()
        paragraph_lines.append(line)

    flush_paragraph()
    flush_list()
    return "".join(blocks)


def _comment_section_html(title: str, items: Sequence[str], extra_html: str = "") -> str:
    parts = [
        "<div style=\"font-family:'Segoe UI',Arial,sans-serif;font-size:13px;line-height:1.5;\">",
        f"<h3 style=\"margin:0 0 12px 0;\">{html.escape(title, quote=True)}</h3>",
    ]
    if items:
        parts.append(_html_list(list(items)))
    if extra_html:
        parts.append(extra_html)
    parts.append("</div>")
    return "".join(parts)


@dataclass
class AzureDevOpsClient:
    org_url: str
    project: str
    pat: Optional[str] = field(default=None, repr=False)
    api_version: str = DEFAULT_API_VERSION
    timeout_seconds: int = 30
    # Relative tool paths resolve here when set (must stay inside ET_AI_STLC_WORKSPACE).
    path_resolve_anchor: Optional[Path] = None
    authentication: Optional[AdoAuthentication] = field(default=None, repr=False)

    def __post_init__(self) -> None:
        self.org_url = self.org_url.rstrip("/")
        if not self.org_url.startswith("https://"):
            raise ValueError("org_url must be an https URL")
        if not self.project.strip():
            raise ValueError("project cannot be empty")
        if self.authentication is not None and self.pat is not None:
            raise ValueError("Specify authentication or pat, not both")
        if self.authentication is None:
            self.authentication = (
                PatAuthentication(self.pat) if self.pat is not None else authentication_from_env()
            )
        parts = [p for p in self.org_url.split("/") if p]
        self.organization = parts[-1] if "dev.azure.com" in self.org_url and len(parts) >= 3 else ""

    def _resolve_tool_output_path(self, output_path: str) -> Path:
        """Resolve dirs/files relative to agent workspace anchor (falls back to global workspace root)."""
        return resolve_path_under_workspace(output_path, root=self.path_resolve_anchor)

    def _load_json_tool_artifact(self, file_path: str) -> tuple[Path, Dict[str, Any]]:
        """Load an artifact using the same per-run path contract as other ADO file tools."""
        if self.path_resolve_anchor is None:
            return load_json_artifact(file_path)
        return load_json_artifact(str(self._resolve_tool_output_path(file_path)))

    @staticmethod
    def _save_json_tool_artifact(path: Path, payload: Dict[str, Any]) -> None:
        """Keep returned native IDs durable, including when later publication fails."""
        temporary_path: Optional[Path] = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.",
                suffix=".tmp", delete=False,
            ) as handle:
                temporary_path = Path(handle.name)
                json.dump(payload, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary_path, path)
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)

    def _invalidate_local_test_artifacts(
        self, test_case_id: int, test_case_title: Optional[str] = None,
    ) -> List[str]:
        """A direct native case edit makes matching plan/design claims unsafe to republish."""
        if self.path_resolve_anchor is None:
            return []
        artifact_dir = self.path_resolve_anchor / "artifacts"
        if not artifact_dir.is_dir():
            return []
        invalidated: List[str] = []
        affected_directories: set[Path] = set()
        logical_case = re.match(r"(WI-\d+-TC-\d+)\b", test_case_title or "", re.IGNORECASE)
        for path in artifact_dir.rglob("*.json"):
            try:
                _, payload = load_json_artifact(str(path))
            except (OSError, ValueError, json.JSONDecodeError):
                continue
            if payload.get("artifact_type") != "test_design":
                continue
            suites = payload.get("suites") or [payload]
            cases = (
                case
                for suite in suites
                if isinstance(suite, dict)
                for key in ("test_cases", "cases", "scenarios")
                for case in (suite.get(key) or [])
                if isinstance(case, dict)
            )
            if not any(
                str(case.get("external_test_case_id")) == str(test_case_id)
                or (
                    logical_case is not None
                    and str(case.get("id") or "").casefold() == logical_case.group(1).casefold()
                )
                for case in cases
            ):
                continue
            stale_ids = payload.setdefault("stale_native_case_ids", [])
            if int(test_case_id) not in stale_ids:
                stale_ids.append(int(test_case_id))
                self._save_json_tool_artifact(path, payload)
            invalidated.append(str(path))
            affected_directories.add(path.parent)
        for directory in affected_directories:
            for path in directory.glob("*.json"):
                if str(path) in invalidated:
                    continue
                try:
                    _, payload = load_json_artifact(str(path))
                except (OSError, ValueError, json.JSONDecodeError):
                    continue
                if payload.get("artifact_type") != "test_plan":
                    continue
                stale_ids = payload.setdefault("stale_native_case_ids", [])
                if int(test_case_id) not in stale_ids:
                    stale_ids.append(int(test_case_id))
                    self._save_json_tool_artifact(path, payload)
                invalidated.append(str(path))
        return invalidated

    def _auth_header(self) -> str:
        return self.authorization_header()

    def authorization_header(self) -> str:
        assert self.authentication is not None
        return self.authentication.authorization_header()

    def _project_path_segment(self) -> str:
        return parse.quote(self.project.strip(), safe="")

    def _request(
        self,
        method: str,
        path: str,
        query: Optional[Dict[str, str]] = None,
        body: Optional[Any] = None,
        content_type: Optional[str] = None,
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        if query is None:
            query = {}
        if "api-version" not in query:
            query["api-version"] = self.api_version
        url = f"{self.org_url}/{self._project_path_segment()}{path}"
        if query:
            url = f"{url}?{parse.urlencode(query)}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = request.Request(url=url, method=method.upper(), data=data)
        req.add_header("Authorization", self._auth_header())
        req.add_header("Accept", "application/json")
        if body is not None:
            req.add_header("Content-Type", content_type or "application/json")
        for name, value in (extra_headers or {}).items():
            req.add_header(name, value)
        try:
            with open_with_auth_retry(req, authentication=self.authentication, opener=open_authenticated_request, timeout=self.timeout_seconds) as resp:
                raw = resp.read()
        except error.HTTPError as exc:
            payload = exc.read().decode("utf-8", errors="replace")
            raise AzureDevOpsError(f"Azure DevOps API error {exc.code} for {method.upper()} {path}: {payload[:400]}") from exc
        except error.URLError as exc:
            raise AzureDevOpsError(f"Network error calling Azure DevOps: {exc}") from exc
        return {} if not raw else json.loads(raw.decode("utf-8"))

    def _request_bytes(
        self,
        method: str,
        path: str,
        raw_body: Optional[bytes] = None,
        query: Optional[Dict[str, str]] = None,
        content_type: Optional[str] = None,
    ) -> Dict[str, Any]:
        if query is None:
            query = {}
        if "api-version" not in query:
            query["api-version"] = self.api_version
        url = f"{self.org_url}/{self._project_path_segment()}{path}"
        if query:
            url = f"{url}?{parse.urlencode(query)}"
        req = request.Request(url=url, method=method.upper(), data=raw_body)
        req.add_header("Authorization", self._auth_header())
        req.add_header("Accept", "application/json")
        if raw_body is not None:
            req.add_header("Content-Type", content_type or "application/octet-stream")
        try:
            with open_with_auth_retry(req, authentication=self.authentication, opener=open_authenticated_request, timeout=self.timeout_seconds) as resp:
                raw = resp.read()
        except error.HTTPError as exc:
            payload = exc.read().decode("utf-8", errors="replace")
            raise AzureDevOpsError(f"Azure DevOps API error {exc.code} for {method.upper()} {path}: {payload[:400]}") from exc
        except error.URLError as exc:
            raise AzureDevOpsError(f"Network error calling Azure DevOps: {exc}") from exc
        return {} if not raw else json.loads(raw.decode("utf-8"))

    def _request_vssps(
        self,
        method: str,
        path: str,
        query: Optional[Dict[str, str]] = None,
        body: Optional[Any] = None,
        content_type: Optional[str] = None,
    ) -> Dict[str, Any]:
        if not self.organization:
            raise ValueError("Could not infer Azure DevOps organization from org_url")
        if query is None:
            query = {}
        if "api-version" not in query:
            query["api-version"] = self.api_version
        url = f"https://vssps.dev.azure.com/{self.organization}{path}"
        if query:
            url = f"{url}?{parse.urlencode(query)}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = request.Request(url=url, method=method.upper(), data=data)
        req.add_header("Authorization", self._auth_header())
        req.add_header("Accept", "application/json")
        if body is not None:
            req.add_header("Content-Type", content_type or "application/json")
        try:
            with open_with_auth_retry(req, authentication=self.authentication, opener=open_authenticated_request, timeout=self.timeout_seconds) as resp:
                raw = resp.read()
        except error.HTTPError as exc:
            payload = exc.read().decode("utf-8", errors="replace")
            raise AzureDevOpsError(f"Azure DevOps API error {exc.code} for {method.upper()} {path}: {payload[:400]}") from exc
        except error.URLError as exc:
            raise AzureDevOpsError(f"Network error calling Azure DevOps: {exc}") from exc
        return {} if not raw else json.loads(raw.decode("utf-8"))

    def _compact_work_item_from_raw(self, raw_wi: Dict[str, Any], max_field_chars: int = 4000) -> Dict[str, Any]:
        f = raw_wi.get("fields", {}) or {}
        return {
            "id": raw_wi.get("id"),
            "url": raw_wi.get("url"),
            "type": _trim(f.get("System.WorkItemType"), max_field_chars),
            "title": _trim(f.get("System.Title"), max_field_chars),
            "state": _trim(f.get("System.State"), max_field_chars),
            "assigned_to": _normalize_assigned_to(f.get("System.AssignedTo")),
            "changed_date": _trim(f.get("System.ChangedDate"), max_field_chars),
            "area_path": _trim(f.get("System.AreaPath"), max_field_chars),
            "iteration_path": _trim(f.get("System.IterationPath"), max_field_chars),
            "tags": _trim(f.get("System.Tags"), max_field_chars),
        }

    def resolve_identity(self, identity: str) -> Dict[str, Any]:
        if not identity or not identity.strip():
            raise ValueError("identity is required")
        matches = list(
            self._request_vssps(
                "GET",
                "/_apis/identities",
                query={
                    "searchFilter": "General",
                    "filterValue": identity.strip(),
                    "queryMembership": "None",
                    "api-version": "7.1-preview.1",
                },
            ).get("value", [])
        )
        if not matches:
            raise ValueError(f"Identity not found: {identity}")
        if len(matches) > 1:
            hints = [m.get("providerDisplayName") or m.get("customDisplayName") or m.get("id") for m in matches[:5]]
            raise ValueError(f"Identity is ambiguous: {identity}. Matches: {hints}")
        m = matches[0]
        return {
            "id": m.get("id"),
            "descriptor": m.get("descriptor"),
            "display_name": m.get("providerDisplayName") or m.get("customDisplayName"),
            "unique_name": (m.get("properties", {}) or {}).get("Account", {}).get("$value"),
        }

    def query_wiql(self, wiql: str, top: int = 50) -> List[int]:
        data = self._request("POST", "/_apis/wit/wiql", query={"$top": str(max(1, top))}, body={"query": wiql})
        return [int(x["id"]) for x in data.get("workItems", []) if "id" in x]

    def get_work_item_raw(self, work_item_id: int, fields: Optional[Sequence[str]] = None, expand: str = "Relations") -> Dict[str, Any]:
        query: Dict[str, str] = {}
        if expand:
            query["$expand"] = expand
        if fields and not expand:
            query["fields"] = ",".join(fields)
        return self._request("GET", f"/_apis/wit/workitems/{int(work_item_id)}", query=query)

    def get_work_items_batch(self, ids: Sequence[int], fields: Optional[Sequence[str]] = None) -> List[Dict[str, Any]]:
        body: Dict[str, Any] = {"ids": list(ids)}
        if fields:
            body["fields"] = list(fields)
        data = self._request("POST", "/_apis/wit/workitemsbatch", body=body)
        return list(data.get("value", []))

    def get_work_item_comments(self, work_item_id: int, top: int = 30, include_deleted: bool = False) -> List[Dict[str, Any]]:
        data = self._request(
            "GET",
            f"/_apis/wit/workItems/{int(work_item_id)}/comments",
            query={"$top": str(max(1, top)), "order": "desc", "includeDeleted": str(include_deleted).lower(), "api-version": DEFAULT_COMMENTS_API_VERSION},
        )
        return list(data.get("comments", []))

    def create_work_item_raw(self, work_item_type: str, patch_ops: List[Dict[str, Any]]) -> Dict[str, Any]:
        encoded_type = parse.quote(work_item_type, safe="")
        return self._request(
            "PATCH",
            f"/_apis/wit/workitems/${encoded_type}",
            body=_redact_outbound(patch_ops),
            content_type="application/json-patch+json",
        )

    def update_work_item_raw(self, work_item_id: int, patch_ops: List[Dict[str, Any]]) -> Dict[str, Any]:
        last_exc: Optional[AzureDevOpsError] = None
        for attempt in range(DEFAULT_WORK_ITEM_UPDATE_RETRIES):
            try:
                return self._request(
                    "PATCH",
                    f"/_apis/wit/workitems/{int(work_item_id)}",
                    body=_redact_outbound(patch_ops),
                    content_type="application/json-patch+json",
                    extra_headers={"If-Match": "*"},
                )
            except AzureDevOpsError as exc:
                last_exc = exc
                if not _is_revision_conflict_error(exc) or attempt >= DEFAULT_WORK_ITEM_UPDATE_RETRIES - 1:
                    raise
                time.sleep(0.2 * (attempt + 1))
        assert last_exc is not None
        raise last_exc

    def add_work_item_comment_raw(self, work_item_id: int, comment: str) -> Dict[str, Any]:
        return self._request(
            "POST",
            f"/_apis/wit/workItems/{int(work_item_id)}/comments",
            query={"api-version": DEFAULT_COMMENTS_API_VERSION},
            body={"text": _redact_outbound(comment)},
        )

    def upload_attachment_raw(self, file_name: str, content: bytes) -> Dict[str, Any]:
        _validate_outbound_attachment(file_name, content)
        return self._request_bytes("POST", "/_apis/wit/attachments", raw_body=content, query={"fileName": file_name}, content_type="application/octet-stream")

    def add_relation_raw(self, work_item_id: int, relation_url: str, rel: str, comment: Optional[str] = None) -> Dict[str, Any]:
        rel_obj: Dict[str, Any] = {"rel": rel, "url": relation_url}
        if comment:
            rel_obj["attributes"] = {"comment": _redact_outbound(comment)}
        return self.update_work_item_raw(work_item_id, [{"op": "add", "path": "/relations/-", "value": rel_obj}])

    def list_test_plans_raw(self, top: int = 100) -> List[Dict[str, Any]]:
        return list(self._request("GET", "/_apis/testplan/plans", query={"$top": str(max(1, top))}).get("value", []))

    def create_test_plan_raw(self, name: str, area_path: Optional[str] = None, iteration: Optional[str] = None) -> Dict[str, Any]:
        body: Dict[str, Any] = {"name": name}
        if area_path:
            body["areaPath"] = area_path
        if iteration:
            body["iteration"] = iteration
        return self._request("POST", "/_apis/testplan/plans", body=body)

    def update_test_plan_raw(self, plan_id: int, name: Optional[str] = None, area_path: Optional[str] = None, iteration: Optional[str] = None) -> Dict[str, Any]:
        body: Dict[str, Any] = {}
        if name is not None:
            body["name"] = name
        if area_path is not None:
            body["areaPath"] = area_path
        if iteration is not None:
            body["iteration"] = iteration
        return self._request("PATCH", f"/_apis/testplan/plans/{int(plan_id)}", body=body)

    def get_test_plan_raw(self, plan_id: int) -> Dict[str, Any]:
        return self._request("GET", f"/_apis/testplan/plans/{int(plan_id)}")

    def create_pull_request_raw(
        self,
        repository_id: str,
        *,
        source_branch: str,
        target_branch: str,
        title: str,
        description: str = "",
        work_item_id: Optional[int] = None,
        is_draft: bool = False,
    ) -> Dict[str, Any]:
        if not repository_id or not str(repository_id).strip():
            raise ValueError("repository_id is required")
        if not title or not title.strip():
            raise ValueError("title is required")
        body: Dict[str, Any] = {
            "sourceRefName": _git_head_ref(source_branch),
            "targetRefName": _git_head_ref(target_branch),
            "title": title.strip(),
            "description": description or "",
            "isDraft": bool(is_draft),
        }
        if work_item_id is not None:
            body["workItemRefs"] = [{"id": str(int(work_item_id))}]
        return self._request(
            "POST",
            f"/_apis/git/repositories/{parse.quote(str(repository_id).strip(), safe='')}/pullrequests",
            query={"api-version": "7.1"},
            body=body,
        )

    def update_pull_request_draft_raw(
        self,
        repository_id: str,
        pull_request_id: int,
        *,
        is_draft: bool,
    ) -> Dict[str, Any]:
        return self._request(
            "PATCH",
            (
                f"/_apis/git/repositories/{parse.quote(str(repository_id).strip(), safe='')}"
                f"/pullrequests/{int(pull_request_id)}"
            ),
            query={"api-version": "7.1"},
            body={"isDraft": bool(is_draft)},
        )

    def list_pull_requests_raw(
        self,
        repository_id: str,
        *,
        source_branch: str,
        target_branch: str,
        status: str = "active",
    ) -> List[Dict[str, Any]]:
        data = self._request(
            "GET",
            f"/_apis/git/repositories/{parse.quote(str(repository_id).strip(), safe='')}/pullrequests",
            query={
                "api-version": "7.1",
                "searchCriteria.status": status,
                "searchCriteria.sourceRefName": _git_head_ref(source_branch),
                "searchCriteria.targetRefName": _git_head_ref(target_branch),
            },
        )
        return list(data.get("value") or [])

    def create_test_suite_raw(self, plan_id: int, name: str, suite_type: str = "StaticTestSuite", parent_suite_id: Optional[int] = None) -> Dict[str, Any]:
        body: Dict[str, Any] = {"suiteType": suite_type, "name": name}
        if parent_suite_id is not None:
            body["parentSuite"] = {"id": int(parent_suite_id)}
        return self._request("POST", f"/_apis/testplan/Plans/{int(plan_id)}/suites", body=body)

    def update_test_suite_raw(self, plan_id: int, suite_id: int, name: Optional[str] = None) -> Dict[str, Any]:
        body: Dict[str, Any] = {}
        if name is not None:
            body["name"] = name
        return self._request("PATCH", f"/_apis/testplan/Plans/{int(plan_id)}/suites/{int(suite_id)}", body=body)

    def add_test_case_to_suite_raw(self, plan_id: int, suite_id: int, test_case_id: int) -> Dict[str, Any]:
        return self._request("POST", f"/_apis/test/Plans/{int(plan_id)}/suites/{int(suite_id)}/testcases/{int(test_case_id)}", body={})

    def create_test_run_raw(self, name: str, plan_id: Optional[int] = None, point_ids: Optional[Sequence[int]] = None) -> Dict[str, Any]:
        body: Dict[str, Any] = {"name": name, "isAutomated": False}
        if plan_id is not None:
            body["plan"] = {"id": str(int(plan_id))}
        if point_ids:
            body["pointIds"] = [int(x) for x in point_ids]
        return self._request("POST", "/_apis/test/runs", body=body)

    def add_test_results_raw(self, run_id: int, results: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        data = self._request("POST", f"/_apis/test/Runs/{int(run_id)}/results", body=results)
        return list(data.get("value", []))

    def update_test_result_raw(self, run_id: int, result_id: int, payload: Dict[str, Any]) -> Dict[str, Any]:
        data = self._request(
            "PATCH", f"/_apis/test/Runs/{int(run_id)}/results",
            body=[{**payload, "id": int(result_id)}],
        )
        results = data.get("value") or []
        if not results:
            raise AzureDevOpsError(f"No test result returned updating run {run_id}, result {result_id}")
        return results[0]

    def resolve_test_point(
        self, test_case_id: int, plan_id: Optional[int] = None, test_point_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Resolve one existing manual test point; never guess a suite/configuration or create one."""
        candidates: Dict[tuple[int, int], Dict[str, Any]] = {}
        skip, page_size = 0, 100
        while True:
            # This POST is Azure's read-only point query, with skip/top pagination.
            data = self._request(
                "POST", "/_apis/test/points",
                query={"$skip": str(skip), "$top": str(page_size)},
                body={"pointsFilter": {"testcaseIds": [int(test_case_id)]}},
            )
            points = data.get("points") or []
            for point in points:
                if str((point.get("testCase") or {}).get("id")) != str(test_case_id):
                    continue
                # The query response carries plan/suite identity in the point URL.
                match = re.search(r"/Plans/(\d+)/Suites/(\d+)/Points/(\d+)(?:/|$)",
                                  parse.urlparse(point.get("url") or "").path, re.IGNORECASE)
                if not match:
                    raise AzureDevOpsError("Test point query returned a point without plan/suite identity")
                point_plan, suite_id, point_id = map(int, match.groups())
                if int(point.get("id", -1)) != point_id:
                    raise AzureDevOpsError("Test point query returned inconsistent point identity")
                if plan_id is not None and point_plan != int(plan_id):
                    continue
                if test_point_id is not None and point_id != int(test_point_id):
                    continue
                candidates[(point_plan, point_id)] = {
                    "plan_id": point_plan, "suite_id": suite_id, "test_point_id": point_id,
                    "configuration_id": (point.get("configuration") or {}).get("id"),
                    "configuration_name": (point.get("configuration") or {}).get("name"),
                }
            if len(points) < page_size:
                break
            skip += len(points)
        if len(candidates) != 1:
            raise AzureDevOpsError(
                f"Expected one existing test point for case {test_case_id}, plan {plan_id}; "
                f"found {len(candidates)}. Candidates: {list(candidates.values())}. "
                "Select the intended plan_id/test_point_id when ambiguous. If absent, verify existing suite "
                "membership/configuration; this lookup created no run or test structure."
            )
        return next(iter(candidates.values()))

    def list_test_results_raw(self, run_id: int) -> List[Dict[str, Any]]:
        results: List[Dict[str, Any]] = []
        while True:
            data = self._request(
                "GET", f"/_apis/test/Runs/{int(run_id)}/results",
                query={"$skip": str(len(results)), "$top": "100"},
            )
            page = data.get("value") or []
            results.extend(page)
            if len(page) < 100:
                return results

    def update_test_run_state_raw(self, run_id: int, state: str) -> Dict[str, Any]:
        return self._request("PATCH", f"/_apis/test/runs/{int(run_id)}", body={"state": state})

    def add_test_result_attachment_raw(self, run_id: int, result_id: int, file_name: str, comment: Optional[str], content: bytes) -> Dict[str, Any]:
        _validate_outbound_attachment(file_name, content)
        body = {
            "stream": base64.b64encode(content).decode("ascii"),
            "fileName": file_name,
            "comment": _redact_outbound(comment or ""),
            "attachmentType": "GeneralAttachment",
        }
        return self._request("POST", f"/_apis/test/Runs/{int(run_id)}/Results/{int(result_id)}/attachments", body=body)

    def download_attachment_bytes(self, attachment_url: str) -> bytes:
        return self.download_url_bytes(attachment_url)

    def download_url_bytes(self, url: str) -> bytes:
        from src.tools.downloads import AttachmentDownloader
        try:
            return AttachmentDownloader(
                self.org_url, self._auth_header, timeout=self.timeout_seconds,
                refresh_authorization=getattr(self.authentication, "refresh_authorization_header", None),
            ).download(url)
        except error.HTTPError as exc:
            raise AzureDevOpsError(f"Azure DevOps attachment download failed with HTTP {exc.code}") from exc
        except error.URLError as exc:
            raise AzureDevOpsError(f"Network error downloading URL: {exc}") from exc

    def get_team_settings_raw(self, team: str) -> Dict[str, Any]:
        return self._request("GET", f"/{parse.quote(team, safe='')}/_apis/work/teamsettings")

    def get_current_iteration_raw(self, team: str) -> List[Dict[str, Any]]:
        data = self._request("GET", f"/{parse.quote(team, safe='')}/_apis/work/teamsettings/iterations", query={"$timeframe": "current"})
        return list(data.get("value", []))

    # High-level operations
    def search_work_items(
        self,
        query: Optional[str] = None,
        top: int = 20,
        work_item_types: Optional[Sequence[str]] = None,
        states: Optional[Sequence[str]] = None,
        tags: Optional[Sequence[str]] = None,
        assigned_to: Optional[str] = None,
        area_paths: Optional[Sequence[str]] = None,
        fields: Optional[Sequence[str]] = None,
        max_field_chars: int = 280,
    ) -> Dict[str, Any]:
        where: List[str] = []
        tc = _clause_or("System.WorkItemType", work_item_types or [])
        if tc:
            where.append(tc)
        sc = _clause_or("System.State", states or [])
        if sc:
            where.append(sc)
        ac = _clause_or("System.AreaPath", area_paths or [])
        if ac:
            where.append(ac)
        if assigned_to and assigned_to.strip():
            where.append(f"[System.AssignedTo] = '{_sanitize_string(assigned_to)}'")
        if tags:
            tcs = [f"[System.Tags] CONTAINS '{_sanitize_string(tag)}'" for tag in tags if tag.strip()]
            if tcs:
                where.append("(" + " AND ".join(tcs) + ")")
        if query and query.strip():
            t = _clause_contains_words("System.Title", query)
            d = _clause_contains_words("System.Description", query)
            parts = [x for x in (t, d) if x]
            if parts:
                where.append("(" + " OR ".join(parts) + ")")
        where_sql = " AND ".join(where) if where else "[System.Id] > 0"
        wiql = f"SELECT [System.Id] FROM WorkItems WHERE {where_sql} ORDER BY [System.ChangedDate] DESC"
        ids = self.query_wiql(wiql, top=max(1, top))
        selected_fields = list(fields) if fields else list(DEFAULT_SUMMARY_FIELDS)
        raw_items = self.get_work_items_batch(ids=ids, fields=selected_fields) if ids else []
        items = []
        for wi in raw_items:
            f = wi.get("fields", {}) or {}
            compact = {k: _trim(f.get(k), max_field_chars) for k in selected_fields}
            items.append(
                {
                    "id": wi.get("id"),
                    "type": compact.get("System.WorkItemType"),
                    "title": compact.get("System.Title"),
                    "state": compact.get("System.State"),
                    "assigned_to": _normalize_assigned_to(compact.get("System.AssignedTo")),
                    "changed_date": compact.get("System.ChangedDate"),
                    "area_path": compact.get("System.AreaPath"),
                    "iteration_path": compact.get("System.IterationPath"),
                    "tags": compact.get("System.Tags"),
                }
            )
        by_id = {int(x["id"]): x for x in items if x.get("id") is not None}
        ordered = [by_id[i] for i in ids if i in by_id]
        return {"count": len(ordered), "items": ordered, "query": wiql}

    def get_work_item(
        self,
        id: int,
        include_comments: bool = True,
        comments_top: int = 30,
        max_field_chars: int = 4000,
        max_comment_chars: int = 1500,
    ) -> Dict[str, Any]:
        selected_fields = list(DEFAULT_SUMMARY_FIELDS) + [
            "System.Description",
            "Microsoft.VSTS.Common.AcceptanceCriteria",
            "Microsoft.VSTS.TCM.Steps",
        ]
        wi = self.get_work_item_raw(work_item_id=int(id), fields=selected_fields, expand="Relations")
        wi_fields = wi.get("fields", {}) or {}
        description_html = wi_fields.get("System.Description")
        acceptance_criteria_html = wi_fields.get("Microsoft.VSTS.Common.AcceptanceCriteria")
        steps, steps_complete = _parse_test_steps(wi_fields.get("Microsoft.VSTS.TCM.Steps"))
        description_images = _extract_html_image_sources(description_html)
        relations = wi.get("relations", []) or []
        attachments = []
        linked_ids: List[int] = []
        for rel in relations:
            rel_type = rel.get("rel")
            rel_url = rel.get("url")
            attrs = rel.get("attributes", {}) or {}
            if rel_type == "AttachedFile":
                attachments.append({"name": _trim(attrs.get("name"), max_field_chars), "comment": _trim(attrs.get("comment"), max_field_chars), "url": rel_url})
            else:
                lid = _extract_work_item_id_from_relation_url(rel_url)
                if lid is not None:
                    linked_ids.append(lid)
        linked_items: List[Dict[str, Any]] = []
        if linked_ids:
            for item in self.get_work_items_batch(ids=sorted(set(linked_ids)), fields=["System.Title", "System.WorkItemType"]):
                f = item.get("fields", {}) or {}
                linked_items.append({"id": item.get("id"), "title": _trim(f.get("System.Title"), max_field_chars), "type": _trim(f.get("System.WorkItemType"), max_field_chars)})
            linked_items.sort(key=lambda x: int(x.get("id", 0)))
        comments = []
        if include_comments:
            from src.security import actor_identifiers
            for c in self.get_work_item_comments(work_item_id=int(id), top=comments_top):
                comments.append({"id": c.get("id", c.get("commentId")), "created_by": _normalize_assigned_to(c.get("createdBy")), "author_ids": actor_identifiers(c.get("modifiedBy") or c.get("createdBy")), "created_date": c.get("createdDate"), "modified_date": c.get("modifiedDate"), "text": _trim(c.get("text"), max_comment_chars)})
        compact = {k: _trim(wi_fields.get(k), max_field_chars) for k in selected_fields}
        return {
            "id": wi.get("id"),
            "url": wi.get("url"),
            "type": compact.get("System.WorkItemType"),
            "title": compact.get("System.Title"),
            "state": compact.get("System.State"),
            "assigned_to": _normalize_assigned_to(compact.get("System.AssignedTo")),
            "changed_date": compact.get("System.ChangedDate"),
            "area_path": compact.get("System.AreaPath"),
            "iteration_path": compact.get("System.IterationPath"),
            "tags": compact.get("System.Tags"),
            "body": _strip_html(compact.get("System.Description")),
            "description_html": _trim(description_html, max_field_chars),
            "description_images": description_images,
            # Requirement and step reads must not inherit compact summary limits.
            "acceptance_criteria": _strip_html(acceptance_criteria_html),
            "acceptance_criteria_html": acceptance_criteria_html,
            "steps": steps,
            "steps_complete": steps_complete,
            "steps_warning": (
                None if steps_complete else
                "Native steps contain invalid XML, shared references, or unsupported structure; "
                "do not replace the step list until its complete contents can be read."
            ),
            "attachments": attachments,
            "linked_items": linked_items,
            "comments": comments,
        }

    def workitem_create(
        self,
        work_item_type: str,
        title: str,
        description: Optional[str] = None,
        assigned_to: Optional[str] = None,
        state: Optional[str] = None,
        priority: Optional[int] = None,
        area_path: Optional[str] = None,
        iteration_path: Optional[str] = None,
        tags: Optional[Sequence[str]] = None,
        max_field_chars: int = 4000,
    ) -> Dict[str, Any]:
        if not work_item_type.strip() or not title.strip():
            raise ValueError("work_item_type and title are required")
        from src.observability import redact

        title = redact(title.strip(), redact_pii=False)
        description = redact(description, redact_pii=False) if description is not None else None
        tags = [redact(tag, redact_pii=False) for tag in tags] if tags else tags
        ops = [_json_patch_add_field("/fields/System.Title", title)]
        if description and description.strip():
            ops.append(_json_patch_add_field("/fields/System.Description", description))
        if assigned_to and assigned_to.strip():
            resolved = self.resolve_identity(assigned_to.strip())
            ops.append(_json_patch_add_field("/fields/System.AssignedTo", resolved.get("unique_name") or assigned_to.strip()))
        if state and state.strip():
            ops.append(_json_patch_add_field("/fields/System.State", state.strip()))
        if priority is not None:
            ops.append(_json_patch_add_field("/fields/Microsoft.VSTS.Common.Priority", int(priority)))
        if area_path and area_path.strip():
            ops.append(_json_patch_add_field("/fields/System.AreaPath", area_path.strip()))
        if iteration_path and iteration_path.strip():
            ops.append(_json_patch_add_field("/fields/System.IterationPath", iteration_path.strip()))
        if tags:
            t = [x.strip() for x in tags if x and x.strip()]
            if t:
                ops.append(_json_patch_add_field("/fields/System.Tags", "; ".join(t)))
        created = self.create_work_item_raw(work_item_type.strip(), ops)
        return {"created": self._compact_work_item_from_raw(created, max_field_chars=max_field_chars)}

    def workitem_update_fields(
        self,
        id: int,
        state: Optional[str] = None,
        assigned_to: Optional[str] = None,
        priority: Optional[int] = None,
        max_field_chars: int = 4000,
    ) -> Dict[str, Any]:
        ops: List[Dict[str, Any]] = []
        if state and state.strip():
            ops.append(_json_patch_replace_field("/fields/System.State", state.strip()))
        if assigned_to and assigned_to.strip():
            resolved = self.resolve_identity(assigned_to.strip())
            ops.append(_json_patch_replace_field("/fields/System.AssignedTo", resolved.get("unique_name") or assigned_to.strip()))
        if priority is not None:
            ops.append(_json_patch_replace_field("/fields/Microsoft.VSTS.Common.Priority", int(priority)))
        if not ops:
            raise ValueError("At least one of state, assigned_to, or priority must be provided")
        updated = self.update_work_item_raw(int(id), ops)
        return {"updated": self._compact_work_item_from_raw(updated, max_field_chars=max_field_chars)}

    def workitem_set_field(
        self,
        id: int,
        field_ref_name: str,
        value: Any,
        max_field_chars: int = 4000,
    ) -> Dict[str, Any]:
        field_name = str(field_ref_name or "").strip()
        if not field_name:
            raise ValueError("field_ref_name is required")
        value = _redact_outbound(value)
        updated = self.update_work_item_raw(
            int(id),
            [_json_patch_add_field(f"/fields/{field_name}", value)],
        )
        return {
            "work_item_id": int(id),
            "field": field_name,
            "value": value,
            "updated": self._compact_work_item_from_raw(updated, max_field_chars=max_field_chars),
        }

    def workitem_set_agent_status(
        self,
        id: int,
        status: Literal["Queued", "Running", "Succeeded", "Failed"],
        field_ref_name: str = DEFAULT_AGENT_STATUS_FIELD,
        max_field_chars: int = 4000,
    ) -> Dict[str, Any]:
        return self.workitem_set_field(
            id=int(id),
            field_ref_name=field_ref_name,
            value=status,
            max_field_chars=max_field_chars,
        )

    def workitem_add_comment(self, id: int, comment: str, max_comment_chars: int = 1500) -> Dict[str, Any]:
        if not comment or not comment.strip():
            raise ValueError("comment is required")
        from src.observability import redact

        comment = redact(comment, redact_pii=False)
        created = self.add_work_item_comment_raw(int(id), comment)
        return {
            "work_item_id": int(id),
            "comment_id": created.get("id"),
            "created_date": created.get("createdDate"),
            "created_by": _normalize_assigned_to(created.get("createdBy")),
            "text": _trim(created.get("text"), max_comment_chars),
        }

    def workitem_set_tags(self, id: int, tags: Sequence[str], max_field_chars: int = 4000) -> Dict[str, Any]:
        t = [x.strip() for x in tags if x and x.strip()]
        if not t:
            raise ValueError("tags must include at least one value")
        updated = self.update_work_item_raw(int(id), [_json_patch_replace_field("/fields/System.Tags", "; ".join(t))])
        return {"updated": self._compact_work_item_from_raw(updated, max_field_chars=max_field_chars)}

    def workitem_add_tags(self, id: int, tags: Sequence[str], max_field_chars: int = 4000) -> Dict[str, Any]:
        add = [x.strip() for x in tags if x and x.strip()]
        if not add:
            raise ValueError("tags must include at least one value")
        curr = self.get_work_item(id=int(id), include_comments=False)
        merged = sorted(set(_split_tags(curr.get("tags", [])) + add))
        return self.workitem_set_tags(id=int(id), tags=merged, max_field_chars=max_field_chars)

    def workitem_link(self, source_id: int, target_id: int, link_type: str, comment: Optional[str] = None, max_field_chars: int = 4000) -> Dict[str, Any]:
        rel_map = {
            "parent": "System.LinkTypes.Hierarchy-Reverse",
            "child": "System.LinkTypes.Hierarchy-Forward",
            "related": "System.LinkTypes.Related",
            "tests": "Microsoft.VSTS.Common.TestedBy-Reverse",
            "tested_by": "Microsoft.VSTS.Common.TestedBy-Forward",
        }
        normalized = re.sub(r"[\s-]+", "_", link_type.strip().casefold())
        rel = rel_map.get(normalized)
        if rel is None:
            if link_type in rel_map.values():
                rel = link_type
            else:
                raise ValueError(
                    "Unsupported work-item link type. Use parent, child, related, "
                    "tests, or tested_by. For a User Story pointing to a Test Case, "
                    "use tested_by."
                )
        target_url = f"{self.org_url}/{self._project_path_segment()}/_apis/wit/workItems/{int(target_id)}"
        source = self.get_work_item_raw(int(source_id))
        if rel in {
            "Microsoft.VSTS.Common.TestedBy-Forward",
            "Microsoft.VSTS.Common.TestedBy-Reverse",
        }:
            source_is_case = (source.get("fields") or {}).get("System.WorkItemType") == "Test Case"
            target = self.get_work_item_raw(
                int(target_id), fields=["System.WorkItemType"], expand=""
            )
            target_is_case = (target.get("fields") or {}).get("System.WorkItemType") == "Test Case"
            correct_direction = (
                (rel.endswith("-Forward") and not source_is_case and target_is_case)
                or (rel.endswith("-Reverse") and source_is_case and not target_is_case)
            )
            if not correct_direction:
                raise ValueError(
                    "Test-case link direction is invalid. Use tested_by from a "
                    "non-Test-Case work item to a Test Case, or tests in the reverse direction."
                )
        if any(
            item.get("rel") == rel
            and _extract_work_item_id_from_relation_url(item.get("url")) == int(target_id)
            for item in source.get("relations") or []
        ):
            return {
                "updated": self._compact_work_item_from_raw(source, max_field_chars=max_field_chars),
                "relation": rel,
                "already_linked": True,
            }

        if comment:
            from src.observability import redact

            comment = redact(comment, redact_pii=False)
        updated = self.add_relation_raw(int(source_id), target_url, rel, comment)
        return {"updated": self._compact_work_item_from_raw(updated, max_field_chars=max_field_chars), "relation": rel}

    def bug_create_child(
        self,
        parent_work_item_id: int,
        title: str,
        description: str,
        *,
        assigned_to: Optional[str] = None,
        state: Optional[str] = None,
        priority: Optional[int] = None,
        tags: Optional[Sequence[str]] = None,
        area_path: Optional[str] = None,
        iteration_path: Optional[str] = None,
        relation_comment: Optional[str] = None,
        max_field_chars: int = 4000,
    ) -> Dict[str, Any]:
        """Create agent-authored bug content and reliably link the new bug under its parent."""
        parent = self.get_work_item(id=int(parent_work_item_id), include_comments=False)
        created = self.workitem_create(
            work_item_type="Bug",
            title=title,
            description=description,
            assigned_to=assigned_to,
            state=state,
            priority=priority,
            area_path=area_path or parent.get("area_path"),
            iteration_path=iteration_path or parent.get("iteration_path"),
            tags=tags,
            max_field_chars=max_field_chars,
        )["created"]
        bug_id = int(created["id"])
        relation = self.workitem_link(
            source_id=int(parent_work_item_id),
            target_id=bug_id,
            link_type="child",
            comment=relation_comment,
            max_field_chars=max_field_chars,
        )
        return {
            "parent_work_item_id": int(parent_work_item_id),
            "bug": created,
            "relation": relation["relation"],
        }

    def attachment_upload(self, file_path: str) -> Dict[str, Any]:
        """Upload a local file after resolving paths under ``path_resolve_anchor`` (same as shell cwd)."""
        if not file_path or not str(file_path).strip():
            raise ValueError("file_path is required")
        resolved = self._resolve_tool_output_path(file_path.strip())
        if _sensitive_attachment_filename(resolved.name):
            raise SecurityPolicyError(f"Uploading sensitive or authentication state file '{resolved.name}' is prohibited by security policy")
        if not resolved.is_file():
            anchor = (
                self.path_resolve_anchor.expanduser().resolve()
                if self.path_resolve_anchor is not None
                else get_workspace_base().resolve()
            )
            raise ValueError(
                format_agent_artifact_fix_retry_guidance(
                    f"File does not exist or is not a file: {file_path!r} "
                    f"(resolved: {resolved}). Use the same workspace-relative path as Playwright screenshots "
                    f"and `view_image` (joined to agent root {anchor}), e.g. `artifacts/foo.png` — not `./...` tied "
                    "to process cwd nor duplicate `workitems/<id>/` prefixes unless that path exists under the root."
                )
            )
        with workspace_filesystem(self.path_resolve_anchor).open(resolved, "rb") as f:
            content = read_bounded_response(f)
        _validate_outbound_attachment(resolved.name, content)
        try:
            uploaded = self.upload_attachment_raw(resolved.name, content)
        except AzureDevOpsError as exc:
            raise AzureDevOpsError(
                f"{exc}\n\n"
                "Agent guidance: confirm the file is under the workspace, within size limits, and readable. "
                "For JSON/Markdown artifacts, fix any parse issues (see `load_json_artifact` errors for line/column), "
                "then call `artifact_upload` again once with the same path."
            ) from exc
        return {"name": uploaded.get("name"), "url": uploaded.get("url")}

    def workitem_attach(self, id: int, attachment_url: str, comment: Optional[str] = None, max_field_chars: int = 4000) -> Dict[str, Any]:
        try:
            updated = self.add_relation_raw(int(id), attachment_url, "AttachedFile", comment)
        except AzureDevOpsError as exc:
            raise AzureDevOpsError(
                f"{exc}\n\n"
                "Agent guidance: the work item may have changed in ADO (refresh/re-fetch with `get_work_item`). "
                "Re-upload the file with `artifact_upload` to obtain a new attachment_url, then call "
                "`work_attachment_add` again once with the new URL."
            ) from exc
        return {"updated": self._compact_work_item_from_raw(updated, max_field_chars=max_field_chars)}

    def workitem_download_attachments(self, work_item_id: int, output_path: str) -> Dict[str, Any]:
        if not output_path or not output_path.strip():
            raise ValueError("output_path is required")
        out_dir = self._resolve_tool_output_path(output_path)
        filesystem = workspace_filesystem(self.path_resolve_anchor)
        filesystem.mkdir(out_dir)
        budget = AttachmentBudget()

        wi = self.get_work_item(id=int(work_item_id), include_comments=False)
        attachments = wi.get("attachments", []) or []
        saved: List[Dict[str, Any]] = []
        skipped = 0

        for idx, attachment in enumerate(attachments, start=1):
            try:
                attachment_url = attachment.get("url")
                if not isinstance(attachment_url, str) or not attachment_url.strip():
                    skipped += 1
                    continue
                raw_name = attachment.get("name")
                safe_name = os.path.basename(str(raw_name).strip()) if raw_name else f"attachment_{idx}.bin"
                if not safe_name:
                    safe_name = f"attachment_{idx}.bin"
                if is_agent_trace_attachment_name(safe_name):
                    skipped += 1
                    continue
                if not budget.attempt():
                    skipped += 1
                    continue
                base, ext = os.path.splitext(safe_name)
                if not base:
                    base = f"attachment_{idx}"
                output_ext = ".md" if ext.lower() in _SUPPORTED_ATTACHMENT_TEXT_EXTENSIONS else ext
                final_name = f"{base}{output_ext}"
                n = 1
                while filesystem.exists(out_dir / final_name):
                    final_name = f"{base}_{n}{output_ext}"
                    n += 1
                data = self.download_attachment_bytes(attachment_url)
                budget.account(data)
                mime_type = mimetypes.guess_type(safe_name)[0]
                full_path = os.path.join(out_dir, final_name)
                extraction_metadata: Dict[str, Any] = {}
                saved_kind = "binary"
                if ext.lower() in _SUPPORTED_ATTACHMENT_TEXT_EXTENSIONS:
                    extracted_text, extraction_metadata = extract_office_bytes(
                        filename=safe_name,
                        content=data,
                        mime_type=mime_type,
                    )
                    budget.account(extracted_text.encode("utf-8"), stored=True)
                    with filesystem.open(full_path, "w", encoding="utf-8") as f:
                        f.write(extracted_text)
                    final_name = os.path.basename(full_path)
                    saved_kind = "extracted_text"
                else:
                    budget.account(data, stored=True)
                    with filesystem.open(full_path, "wb") as f:
                        f.write(data)
                saved.append(
                    {
                        "name": final_name,
                        "path": full_path,
                        "url": attachment_url,
                        "bytes": len(data),
                        "saved_kind": saved_kind,
                        "source_name": safe_name,
                        "extraction_metadata": extraction_metadata,
                    }
                )
            except Exception:
                skipped += 1

        return {
            "work_item_id": int(work_item_id),
            "output_path": str(out_dir),
            "attachments_found": len(attachments),
            "limited_count": budget.limited_count,
            "saved_count": len(saved),
            "skipped_count": skipped,
            "saved": saved,
        }

    def workitem_extract_images(
        self,
        work_item_id: int,
        output_path: str,
        *,
        overwrite: bool = False,
    ) -> Dict[str, Any]:
        if not output_path or not output_path.strip():
            raise ValueError("output_path is required")
        out_dir = self._resolve_tool_output_path(output_path)
        filesystem = workspace_filesystem(self.path_resolve_anchor)
        filesystem.mkdir(out_dir)
        budget = AttachmentBudget(images_only=True)

        wi = self.get_work_item(id=int(work_item_id), include_comments=False)
        saved: List[Dict[str, Any]] = []
        skipped = 0

        def _save_bytes(data: bytes, suggested_name: str, source_url: str, source_type: str) -> None:
            nonlocal saved
            base_name = _slugify_artifact_name(suggested_name, "image")
            stem = Path(base_name).stem or "image"
            suffix = Path(base_name).suffix or ".bin"
            final_name = f"{stem}{suffix}"
            if not overwrite:
                n = 1
                while filesystem.exists(out_dir / final_name):
                    final_name = f"{stem}_{n}{suffix}"
                    n += 1
            destination = out_dir / final_name
            budget.account(data)
            budget.account(data, stored=True)
            with filesystem.open(destination, "wb") as handle:
                handle.write(data)
            saved.append(
                {
                    "name": final_name,
                    "path": str(destination),
                    "url": source_url,
                    "source_type": source_type,
                    "bytes": len(data),
                }
            )

        for idx, attachment in enumerate(wi.get("attachments", []) or [], start=1):
            name = attachment.get("name")
            url = attachment.get("url")
            if is_agent_trace_attachment_name(str(name) if name is not None else ""):
                continue
            if not _is_image_file_name(name) or not isinstance(url, str) or not url.strip():
                continue
            if not budget.attempt():
                skipped += 1
                continue
            try:
                _save_bytes(self.download_url_bytes(url), str(name) or f"attachment_image_{idx}.bin", url, "attachment")
            except Exception:
                skipped += 1

        for idx, image_url in enumerate(wi.get("description_images", []) or [], start=1):
            if not budget.attempt():
                skipped += 1
                continue
            try:
                if str(image_url).startswith("/"):
                    org_parts = parse.urlparse(self.org_url)
                    absolute_url = f"{org_parts.scheme}://{org_parts.netloc}{org_parts.path.rstrip('/')}{image_url}"
                else:
                    absolute_url = parse.urljoin(f"{self.org_url.rstrip('/')}/{self.project}/", image_url)
                suggested_name = _suggested_filename_from_ado_image_url(
                    absolute_url, f"description_image_{idx}.bin"
                )
                _save_bytes(self.download_url_bytes(absolute_url), suggested_name, absolute_url, "description")
            except Exception:
                skipped += 1

        return {
            "work_item_id": int(work_item_id),
            "output_path": str(out_dir),
            "saved_count": len(saved),
            "limited_count": budget.limited_count,
            "skipped_count": skipped,
            "saved": saved,
        }

    def testplan_list(self, top: int = 100) -> Dict[str, Any]:
        plans = self.list_test_plans_raw(top=top)
        return {"count": len(plans), "plans": [{"id": p.get("id"), "name": p.get("name"), "state": p.get("state")} for p in plans]}

    def testplan_create(self, name: str, area_path: Optional[str] = None, iteration: Optional[str] = None) -> Dict[str, Any]:
        plan = self.create_test_plan_raw(name=name, area_path=area_path, iteration=iteration)
        return {
            "id": plan.get("id"),
            "name": plan.get("name"),
            "state": plan.get("state"),
            "root_suite": _compact_test_suite_payload(plan.get("rootSuite") or plan.get("root_suite")),
        }

    def testplan_update(self, plan_id: int, name: Optional[str] = None, area_path: Optional[str] = None, iteration: Optional[str] = None) -> Dict[str, Any]:
        plan = self.update_test_plan_raw(plan_id=plan_id, name=name, area_path=area_path, iteration=iteration)
        return {"id": plan.get("id"), "name": plan.get("name"), "state": plan.get("state")}

    def testsuite_create(self, plan_id: int, name: str, suite_type: str = "StaticTestSuite", parent_suite_id: Optional[int] = None) -> Dict[str, Any]:
        if suite_type.strip().lower() == "statictestsuite" and parent_suite_id is None:
            try:
                plan = self.get_test_plan_raw(plan_id=plan_id)
                root_suite = plan.get("rootSuite") or plan.get("root_suite")
                if root_suite and isinstance(root_suite, dict) and root_suite.get("id") is not None:
                    parent_suite_id = int(root_suite["id"])
                else:
                    raise AzureDevOpsError(
                        "test_suite_create requires parent_suite_id for StaticTestSuite. "
                        "Azure DevOps creates the root suite with the test plan; use that root suite id as the parent."
                    )
            except AzureDevOpsError:
                raise
            except Exception as exc:
                raise AzureDevOpsError(
                    f"Failed to fetch test plan {plan_id} to determine root suite: {exc}"
                ) from exc
        try:
            suite = self.create_test_suite_raw(plan_id=plan_id, name=name, suite_type=suite_type, parent_suite_id=parent_suite_id)
        except AzureDevOpsError as exc:
            raise AzureDevOpsError(_format_test_management_tool_error("test_suite_create", exc)) from exc
        return {"id": suite.get("id"), "name": suite.get("name"), "suite_type": suite.get("suiteType")}

    def pullrequest_create(
        self,
        repository_id: str,
        source_branch: str,
        target_branch: str,
        title: str,
        description: str = "",
        work_item_id: Optional[int] = None,
        is_draft: bool = False,
    ) -> Dict[str, Any]:
        created = self.create_pull_request_raw(
            repository_id,
            source_branch=source_branch,
            target_branch=target_branch,
            title=title,
            description=description,
            work_item_id=work_item_id,
            is_draft=is_draft,
        )
        pull_request_id = created.get("pullRequestId") or created.get("pull_request_id")
        web_url = (((created.get("_links") or {}).get("web") or {}).get("href"))
        if not web_url and pull_request_id is not None:
            web_url = (
                f"{self.org_url}/{parse.quote(self.project.strip(), safe='')}/_git/"
                f"{parse.quote(str(repository_id).strip(), safe='')}/pullrequest/{int(pull_request_id)}"
            )
        return {
            "pull_request_id": pull_request_id,
            "title": created.get("title") or title,
            "status": created.get("status"),
            "is_draft": bool(created.get("isDraft", is_draft)),
            "source_branch": str(created.get("sourceRefName") or _git_head_ref(source_branch)).removeprefix("refs/heads/"),
            "target_branch": str(created.get("targetRefName") or _git_head_ref(target_branch)).removeprefix("refs/heads/"),
            "web_url": web_url,
        }

    def pullrequest_set_draft(
        self,
        repository_id: str,
        pull_request_id: int,
        *,
        is_draft: bool,
    ) -> Dict[str, Any]:
        updated = self.update_pull_request_draft_raw(
            repository_id,
            pull_request_id,
            is_draft=is_draft,
        )
        return {
            "pull_request_id": updated.get("pullRequestId") or int(pull_request_id),
            "status": updated.get("status"),
            "is_draft": bool(updated.get("isDraft", is_draft)),
        }

    def pullrequest_find_active(
        self,
        repository_id: str,
        source_branch: str,
        target_branch: str,
    ) -> Optional[Dict[str, Any]]:
        matches = self.list_pull_requests_raw(
            repository_id,
            source_branch=source_branch,
            target_branch=target_branch,
            status="active",
        )
        if not matches:
            return None
        item = matches[0]
        pull_request_id = item.get("pullRequestId") or item.get("pull_request_id")
        web_url = (((item.get("_links") or {}).get("web") or {}).get("href"))
        if not web_url and pull_request_id is not None:
            web_url = (
                f"{self.org_url}/{parse.quote(self.project.strip(), safe='')}/_git/"
                f"{parse.quote(str(repository_id).strip(), safe='')}/pullrequest/{int(pull_request_id)}"
            )
        return {
            "pull_request_id": pull_request_id,
            "title": item.get("title"),
            "status": item.get("status"),
            "is_draft": bool(item.get("isDraft", False)),
            "source_branch": str(item.get("sourceRefName") or _git_head_ref(source_branch)).removeprefix("refs/heads/"),
            "target_branch": str(item.get("targetRefName") or _git_head_ref(target_branch)).removeprefix("refs/heads/"),
            "web_url": web_url,
        }

    def testsuite_update(self, plan_id: int, suite_id: int, name: Optional[str] = None) -> Dict[str, Any]:
        try:
            suite = self.update_test_suite_raw(plan_id=plan_id, suite_id=suite_id, name=name)
        except AzureDevOpsError as exc:
            raise AzureDevOpsError(_format_test_management_tool_error("test_suite_update", exc)) from exc
        return {"id": suite.get("id"), "name": suite.get("name"), "suite_type": suite.get("suiteType")}

    def testcase_add_to_suite(self, plan_id: int, suite_id: int, test_case_id: int) -> Dict[str, Any]:
        try:
            result = self.add_test_case_to_suite_raw(plan_id=plan_id, suite_id=suite_id, test_case_id=test_case_id)
        except AzureDevOpsError as exc:
            raise AzureDevOpsError(_format_test_management_tool_error("test_case_add_to_suite", exc)) from exc
        return {"result": result}

    def testcase_create(
        self,
        title: str,
        steps: Optional[Sequence[Dict[str, str]]] = None,
        description: Optional[str] = None,
        priority: Any = None,
        assigned_to: Optional[str] = None,
        state: Optional[str] = None,
        tags: Optional[Sequence[str]] = None,
        max_field_chars: int = 4000,
    ) -> Dict[str, Any]:
        ops = [_json_patch_add_field("/fields/System.Title", title.strip())]
        if description and description.strip():
            ops.append(_json_patch_add_field("/fields/System.Description", description.strip()))
        if steps:
            ops.append(_json_patch_add_field("/fields/Microsoft.VSTS.TCM.Steps", _build_test_steps_xml(steps)))
        elif not description:
            ops.append(_json_patch_add_field("/fields/System.Description", "Generated test case"))
        norm_priority = _normalize_test_case_priority(priority)
        if norm_priority is not None:
            ops.append(_json_patch_add_field("/fields/Microsoft.VSTS.Common.Priority", norm_priority))
        if assigned_to:
            resolved = self.resolve_identity(assigned_to.strip())
            ops.append(_json_patch_add_field("/fields/System.AssignedTo", resolved.get("unique_name") or assigned_to.strip()))
        if state:
            ops.append(_json_patch_add_field("/fields/System.State", state.strip()))
        if tags:
            t = [x.strip() for x in tags if x and x.strip()]
            if t:
                ops.append(_json_patch_add_field("/fields/System.Tags", "; ".join(t)))
        try:
            created = self.create_work_item_raw("Test Case", ops)
        except AzureDevOpsError as exc:
            raise AzureDevOpsError(_format_test_management_tool_error("test_case_create", exc)) from exc
        return {"created": self._compact_work_item_from_raw(created, max_field_chars=max_field_chars)}

    def testcase_update(
        self,
        id: int,
        title: Optional[str] = None,
        steps: Optional[Sequence[Dict[str, str]]] = None,
        description: Optional[str] = None,
        priority: Any = None,
        assigned_to: Optional[str] = None,
        state: Optional[str] = None,
        max_field_chars: int = 4000,
    ) -> Dict[str, Any]:
        ops: List[Dict[str, Any]] = []
        if title:
            ops.append(_json_patch_replace_field("/fields/System.Title", title.strip()))
        if steps:
            ops.append(_json_patch_replace_field("/fields/Microsoft.VSTS.TCM.Steps", _build_test_steps_xml(steps)))
        if description:
            ops.append(_json_patch_replace_field("/fields/System.Description", description.strip()))
        norm_priority = _normalize_test_case_priority(priority)
        if norm_priority is not None:
            ops.append(_json_patch_replace_field("/fields/Microsoft.VSTS.Common.Priority", norm_priority))
        if assigned_to:
            resolved = self.resolve_identity(assigned_to.strip())
            ops.append(_json_patch_replace_field("/fields/System.AssignedTo", resolved.get("unique_name") or assigned_to.strip()))
        if state:
            ops.append(_json_patch_replace_field("/fields/System.State", state.strip()))
        if not ops:
            raise ValueError("No updates provided")
        try:
            updated = self.update_work_item_raw(int(id), ops)
        except AzureDevOpsError as exc:
            raise AzureDevOpsError(_format_test_management_tool_error("test_case_update", exc)) from exc
        return {"updated": self._compact_work_item_from_raw(updated, max_field_chars=max_field_chars)}

    def testresult_publish(
        self,
        outcome: str,
        test_case_id: int,
        test_point_id: Optional[int] = None,
        run_id: Optional[int] = None,
        run_name: str = "Agent Execution Run",
        plan_id: Optional[int] = None,
        duration_ms: Optional[int] = None,
        comment: Optional[str] = None,
        attachment_file_paths: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        owns_run = run_id is None
        if not owns_run:
            existing_run = self._request("GET", f"/_apis/test/runs/{int(run_id)}")
            if existing_run.get("state") not in {"NotStarted", "InProgress"}:
                raise AzureDevOpsError(f"Run {run_id} is not open; do not append results to a terminal run")
            run_plan = (existing_run.get("plan") or {}).get("id")
            if run_plan is None or (plan_id is not None and int(run_plan) != int(plan_id)):
                raise AzureDevOpsError(f"Run {run_id} does not match the requested test plan")
            plan_id = int(run_plan)
        point = self.resolve_test_point(test_case_id, plan_id, test_point_id)
        plan_id, test_point_id = point["plan_id"], point["test_point_id"]
        if owns_run:
            run = self.create_test_run_raw(
                name=run_name,
                plan_id=plan_id,
                point_ids=[test_point_id],
            )
            run_id = int(run.get("id"))
        payload: Dict[str, Any] = {
            "testCase": {"id": str(int(test_case_id))}, "outcome": outcome, "state": "Completed",
            "testPoint": {"id": str(test_point_id)},
        }
        if duration_ms is not None:
            payload["durationInMs"] = int(duration_ms)
        if comment:
            payload["comment"] = comment
        try:
            matches = [
                result for result in self.list_test_results_raw(int(run_id))
                if str((result.get("testPoint") or {}).get("id")) == str(test_point_id)
                and str((result.get("testCase") or {}).get("id")) == str(test_case_id)
            ]
            if len(matches) > 1 or (owns_run and not matches):
                raise AzureDevOpsError("Could not uniquely identify the run's seeded test result")
            if matches:
                result = self.update_test_result_raw(int(run_id), int(matches[0]["id"]), payload)
            else:
                created = self.add_test_results_raw(int(run_id), [payload])
                if not created:
                    raise AzureDevOpsError("No test result was created")
                result = created[0]
            result_id = int(result["id"])
        except Exception as exc:
            cleanup = "Caller-owned run lifecycle left unchanged."
            if owns_run:
                try:
                    self.update_test_run_state_raw(int(run_id), "Aborted")
                    cleanup = "New run marked Aborted."
                except Exception as cleanup_exc:
                    cleanup = f"Could not abort new run: {cleanup_exc}"
            raise AzureDevOpsError(
                f"Result publication failed in run {run_id}, case {test_case_id}, point {test_point_id}: "
                f"{exc}. {cleanup} Inspect this run before retrying; a write may have reached Azure."
            ) from exc
        attachments_added = 0
        warnings: List[str] = []
        for p in attachment_file_paths or []:
            try:
                resolved = self._resolve_tool_output_path(p)
            except ValueError:
                continue
            if not resolved.is_file():
                continue
            try:
                with workspace_filesystem(self.path_resolve_anchor).open(resolved, "rb") as f:
                    self.add_test_result_attachment_raw(
                        int(run_id), result_id, resolved.name, "Execution evidence", read_bounded_response(f),
                    )
                attachments_added += 1
            except Exception as exc:
                warnings.append(f"Result saved; attachment {resolved.name} failed: {exc}")
        run_state = existing_run.get("state") if not owns_run else "InProgress"
        if owns_run:
            try:
                self.update_test_run_state_raw(int(run_id), "Completed")
                run_state = "Completed"
            except Exception as exc:
                warnings.append(f"Result saved; could not complete run {run_id}: {exc}. Inspect before retrying.")
                run_state = "Unknown"
        response = {
            "run_id": int(run_id), "result_id": result_id, "outcome": result.get("outcome"),
            "attachments_added": attachments_added, "test_point_id": test_point_id, "run_state": run_state,
        }
        if warnings:
            response["warnings"] = warnings
        return response

    def testresult_link_bug(self, run_id: int, result_id: int, bug_id: int) -> Dict[str, Any]:
        updated = self.update_test_result_raw(int(run_id), int(result_id), {"associatedBugs": [{"id": int(bug_id)}]})
        return {"run_id": int(run_id), "result_id": int(result_id), "bug_id": int(bug_id), "updated": updated.get("id")}

    def testcase_record_outcome(
        self,
        test_case_id: int,
        outcome: str,
        *,
        test_point_id: Optional[int] = None,
        run_id: Optional[int] = None,
        run_name: str = "Agent Execution Run",
        plan_id: Optional[int] = None,
        duration_ms: Optional[int] = None,
        comment: Optional[str] = None,
        attachment_file_paths: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        """Publish the chosen outcome and promote only a concretely passed case to Ready."""
        result = self.testresult_publish(
            outcome=outcome,
            test_case_id=int(test_case_id),
            test_point_id=test_point_id,
            run_id=run_id,
            run_name=run_name,
            plan_id=plan_id,
            duration_ms=duration_ms,
            comment=comment,
            attachment_file_paths=attachment_file_paths,
        )
        state_update: Optional[Dict[str, Any]] = None
        if str(outcome).strip().casefold() == "passed":
            state_update = self.testcase_update(id=int(test_case_id), state="Ready")
        return {
            "test_case_id": int(test_case_id),
            "result": result,
            "state_update": state_update,
        }

    def teamsettings_get(self, team: str) -> Dict[str, Any]:
        return self.get_team_settings_raw(team=team)

    def iteration_current(self, team: str) -> Dict[str, Any]:
        items = self.get_current_iteration_raw(team=team)
        return {"count": len(items), "iterations": items}

    def publish_test_plan_artifact(
        self,
        work_item_id: int,
        file_path: str,
        plan_name: Optional[str] = None,
        suite_name: Optional[str] = None,
        plan_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        resolved_path, payload = self._load_json_tool_artifact(file_path)
        if payload.get("stale_native_case_ids"):
            raise ValueError(
                f"Artifact {resolved_path} is stale after native Test Case updates "
                f"{payload['stale_native_case_ids']}. Reconcile it against the current "
                "requirement and native cases, then remove stale_native_case_ids before publication."
            )
        artifact = normalize_test_plan_artifact(payload)
        artifact_title = artifact["title"]
        try:
            wi = self.get_work_item(id=int(work_item_id), include_comments=False)
            selected_plan_id = plan_id or artifact.get("external_plan_id")
            if selected_plan_id is None:
                desired_name = (plan_name or artifact_title).strip()
                same_name = [
                    item for item in self.testplan_list(top=100)["plans"]
                    if str(item.get("name") or "").strip().casefold() == desired_name.casefold()
                ]
                if same_name:
                    ids = ", ".join(str(item["id"]) for item in same_name)
                    raise ValueError(
                        f"Plan artifact {resolved_path} has no external_plan_id, but native plan "
                        f"{ids} has the same name. Verify the current plan and set external_plan_id "
                        "before publishing; creating another plan could duplicate existing work."
                    )
                plan = self.testplan_create(
                    name=desired_name,
                    area_path=wi.get("area_path"),
                    iteration=wi.get("iteration_path"),
                )
                plan_action = "created"
            else:
                raw_plan = self.get_test_plan_raw(int(selected_plan_id))
                updated_plan = self.testplan_update(
                    plan_id=int(selected_plan_id),
                    name=(plan_name or artifact_title).strip(),
                )
                plan = {
                    **updated_plan,
                    "id": int(selected_plan_id),
                    "root_suite": _compact_test_suite_payload(
                        raw_plan.get("rootSuite") or raw_plan.get("root_suite")
                    ),
                }
                plan_action = "updated"
            root_suite = plan.get("root_suite")
            if not isinstance(root_suite, dict) or root_suite.get("id") is None:
                raise AzureDevOpsError(
                    "Azure DevOps did not return a root suite for the selected test plan; cannot manage child suites."
                )
            payload["external_plan_id"] = int(plan["id"])
            self._save_json_tool_artifact(resolved_path, payload)
            suites_created = [root_suite] if plan_action == "created" else []
            suites_updated: List[Dict[str, Any]] = []
            suites_reused: List[Dict[str, Any]] = []
            total_scenarios = 0
            for suite_index, suite in enumerate(artifact["suites"]):
                if str(suite["name"]).strip() == str(root_suite.get("name") or "").strip():
                    suites_reused.append(root_suite)
                    payload["suites"][suite_index]["external_suite_id"] = int(root_suite["id"])
                    self._save_json_tool_artifact(resolved_path, payload)
                    total_scenarios += len(suite["scenarios"])
                    continue
                if suite.get("external_suite_id") is not None:
                    updated_suite = self.testsuite_update(
                        plan_id=int(plan["id"]),
                        suite_id=int(suite["external_suite_id"]),
                        name=suite["name"],
                    )
                    suites_updated.append(updated_suite)
                    selected_suite_id = int(suite["external_suite_id"])
                else:
                    created_suite = self.testsuite_create(
                        plan_id=int(plan["id"]),
                        name=(suite_name if suite_name and len(artifact["suites"]) == 1 else suite["name"]),
                        parent_suite_id=int(root_suite["id"]),
                    )
                    suites_created.append(created_suite)
                    selected_suite_id = int(created_suite["id"])
                payload["suites"][suite_index]["external_suite_id"] = selected_suite_id
                self._save_json_tool_artifact(resolved_path, payload)
                total_scenarios += len(suite["scenarios"])
        except AzureDevOpsError as exc:
            raise AzureDevOpsError(
                _format_test_management_tool_error(
                    "test_plan_publish_artifact",
                    exc,
                    work_item_id=int(work_item_id),
                    file_path=str(resolved_path),
                )
            ) from exc

        # comment_html = _comment_section_html(
        #     "Test Plan Published",
        #     [
        #         f"Artifact title: {artifact_title}",
        #         f"Azure DevOps test plan: {created_plan['id']}",
        #         f"Root suite: {root_suite['id']}",
        #         f"Child suites created: {max(len(suites_created) - 1, 0)}",
        #         f"Planned scenarios captured: {total_scenarios}",
        #     ],
        #     extra_html=_markdownish_to_html(artifact["summary_markdown"]),
        # )
        # self.workitem_add_comment(int(work_item_id), comment_html)
        return {
            "work_item_id": int(work_item_id),
            "plan": plan,
            "plan_action": plan_action,
            "root_suite": root_suite,
            "created_suites": suites_created,
            "updated_suites": suites_updated,
            "reused_suites": suites_reused,
            "source_file_path": str(resolved_path),
            "planned_scenarios": total_scenarios,
        }

    def publish_test_cases_from_artifact(
        self,
        work_item_id: int,
        file_path: str,
        plan_id: Optional[int] = None,
        suite_id: Optional[int] = None,
        state: str = "Design",
        tags: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        resolved_path, payload = self._load_json_tool_artifact(file_path)
        if payload.get("stale_native_case_ids"):
            raise ValueError(
                f"Artifact {resolved_path} is stale after native Test Case updates "
                f"{payload['stale_native_case_ids']}. Reconcile it against the current "
                "requirement and native cases, then remove stale_native_case_ids before publication."
            )
        artifact = normalize_test_design_artifact(payload)
        if "suites" not in payload:
            payload["suites"] = [{
                "name": artifact["suites"][0]["name"],
                "test_cases": payload.get("test_cases") or payload.get("cases") or [],
            }]
        selected_plan_id = plan_id or payload.get("external_plan_id")
        if selected_plan_id is not None:
            payload["external_plan_id"] = int(selected_plan_id)
            self._save_json_tool_artifact(resolved_path, payload)

        created_cases: List[Dict[str, Any]] = []
        updated_cases: List[Dict[str, Any]] = []
        suite_map: Dict[str, Optional[int]] = {}
        try:
            for suite_index, suite in enumerate(artifact["suites"]):
                effective_suite_id = suite_id or payload["suites"][suite_index].get("external_suite_id")
                if selected_plan_id is not None and effective_suite_id is None:
                    created_suite = self.testsuite_create(
                        plan_id=int(selected_plan_id),
                        name=suite["name"],
                    )
                    effective_suite_id = int(created_suite["id"])
                    suite_map[suite["name"]] = effective_suite_id
                elif effective_suite_id is not None:
                    suite_map[suite["name"]] = int(effective_suite_id)
                else:
                    suite_map[suite["name"]] = None
                if effective_suite_id is not None:
                    payload["suites"][suite_index]["external_suite_id"] = int(effective_suite_id)
                    self._save_json_tool_artifact(resolved_path, payload)

                for case_index, test_case in enumerate(suite["test_cases"], start=1):
                    title_prefix = f"{test_case['id']} - " if test_case.get("id") else ""
                    title = f"{title_prefix}{test_case['title']}".strip() or f"Generated Test Case {suite_index + 1}.{case_index}"
                    expected_lines = test_case.get("expected") or []
                    steps = list(test_case.get("steps") or [])
                    if expected_lines and steps:
                        last_step = dict(steps[-1])
                        if not last_step.get("expected"):
                            last_step["expected"] = "\n".join(expected_lines).strip()
                            steps[-1] = last_step

                    description_parts: List[str] = []
                    if test_case.get("purpose"):
                        description_parts.append(f"**Purpose:** {test_case['purpose']}")
                    if test_case.get("preconditions"):
                        description_parts.append("**Preconditions:**")
                        description_parts.extend([f"- {item}" for item in test_case["preconditions"]])
                    if expected_lines:
                        description_parts.append("**Expected Results:**")
                        description_parts.extend([f"- {item}" for item in expected_lines])
                    description_parts.append("")
                    description_parts.append("Generated by the ET-AI-STLC background QA agent from a validated test design artifact.")
                    raw_suite = payload["suites"][suite_index]
                    raw_cases = next(
                        (raw_suite[key] for key in ("test_cases", "cases", "scenarios") if key in raw_suite),
                        None,
                    )
                    if not isinstance(raw_cases, list):
                        raise ValueError("Test design artifact has no writable test case list")
                    raw_case = raw_cases[case_index - 1]
                    existing_case_id = test_case.get("external_test_case_id")
                    if existing_case_id is not None:
                        updated = self.testcase_update(
                            id=int(existing_case_id),
                            title=title,
                            steps=steps,
                            description="\n".join(description_parts).strip(),
                            state=state,
                            priority=test_case.get("priority"),
                        )
                        case = updated["updated"]
                        case_id = int(existing_case_id)
                        updated_cases.append(case)
                    else:
                        logical_id = str(test_case.get("id") or "").strip()
                        if re.fullmatch(r"WI-\d+-TC-\d+", logical_id, re.IGNORECASE):
                            found = self.search_work_items(
                                query=logical_id, top=100, work_item_types=["Test Case"],
                            )["items"]
                            matching = [
                                item for item in found
                                if str(item.get("title") or "").casefold().startswith(logical_id.casefold() + " - ")
                            ]
                            if matching:
                                ids = ", ".join(str(item["id"]) for item in matching)
                                raise ValueError(
                                    f"Test design artifact {resolved_path} has no external_test_case_id "
                                    f"for {logical_id}, but native Test Case {ids} already uses that ID. "
                                    "Verify current native steps and set external_test_case_id before publishing; "
                                    "creating another case could duplicate existing work."
                                )
                        created = self.testcase_create(
                            title=title,
                            steps=steps,
                            description="\n".join(description_parts).strip(),
                            state=state,
                            tags=sorted(set((tags or []) + test_case.get("tags", []))),
                            priority=test_case.get("priority"),
                        )
                        case = created["created"]
                        case_id = int(case["id"])
                        raw_case["external_test_case_id"] = case_id
                        raw_case["publication_link_pending"] = True
                        self._save_json_tool_artifact(resolved_path, payload)
                    if raw_case.get("publication_link_pending"):
                        self.workitem_link(
                            source_id=int(work_item_id),
                            target_id=case_id,
                            link_type="tested_by",
                            comment="Generated by the background QA agent",
                        )
                        raw_case["publication_link_pending"] = False
                        self._save_json_tool_artifact(resolved_path, payload)
                    effective_suite_id = suite_map.get(suite["name"])
                    if selected_plan_id is not None and effective_suite_id is not None:
                        membership = {"plan_id": int(selected_plan_id), "suite_id": int(effective_suite_id)}
                        if raw_case.get("publication_suite_membership") != membership:
                            self.testcase_add_to_suite(int(selected_plan_id), int(effective_suite_id), case_id)
                            raw_case["publication_suite_membership"] = membership
                            self._save_json_tool_artifact(resolved_path, payload)
                    if existing_case_id is None:
                        created_cases.append(case)
        except AzureDevOpsError as exc:
            raise AzureDevOpsError(
                _format_test_management_tool_error(
                    "test_cases_publish_artifact",
                    exc,
                    work_item_id=int(work_item_id),
                    file_path=str(resolved_path),
                )
            ) from exc

        created_suite_ids = [str(value) for value in suite_map.values() if value is not None]
        comment_items = [
            f"Artifact title: {artifact['title']}",
            f"Suites processed: {len(artifact['suites'])}",
            f"Created test cases: {len(created_cases)}",
        ]
        if plan_id is not None:
            comment_items.append(f"Added under plan: {int(plan_id)}")
        if created_suite_ids:
            comment_items.append(f"Target suite ids: {', '.join(created_suite_ids)}")
        # comment_html = _comment_section_html(
        #     "Test Cases Published",
        #     comment_items,
        #     extra_html=_markdownish_to_html(artifact["summary_markdown"]),
        # )
        # self.workitem_add_comment(int(work_item_id), comment_html)
        return {
            "work_item_id": int(work_item_id),
            "source_file_path": str(resolved_path),
            "artifact_title": artifact["title"],
            "created_count": len(created_cases),
            "updated_count": len(updated_cases),
            "created_test_cases": created_cases,
            "updated_test_cases": updated_cases,
            "linked_plan_id": int(selected_plan_id) if selected_plan_id is not None else None,
            "linked_suite_ids": sorted({suite_id for suite_id in suite_map.values() if suite_id is not None}),
        }

    def make_tools(
        self,
        default_max_field_chars: int = 4000,
        default_max_comment_chars: int = 1500,
        default_comments_top: int = 30,
        read_only: bool = True,
    ) -> Dict[str, Any]:

        tool_map: Dict[str, Any] = {}

        @tool
        def work_search(
            query: Optional[str] = None,
            top: int = 20,
            work_item_types_csv: Optional[str] = None,
            states_csv: Optional[str] = None,
            tags_csv: Optional[str] = None,
            assigned_to: Optional[str] = None,
            area_paths_csv: Optional[str] = None,
        ) -> Dict[str, Any]:
            """
            Search work items in the configured work-tracking integration.
            """
            return self.search_work_items(
                query=query,
                top=top,
                work_item_types=_parse_csv(work_item_types_csv),
                states=_parse_csv(states_csv),
                tags=_parse_csv(tags_csv),
                assigned_to=assigned_to,
                area_paths=_parse_csv(area_paths_csv),
                max_field_chars=default_max_field_chars,
            )

        @tool
        def work_get(id: ExternalId, include_comments: bool = True, comments_top: int = default_comments_top) -> Dict[str, Any]:
            """
            Get complete work-item details, Acceptance Criteria, attachments, and optional comments.
            Native test cases include complete action/expected steps when steps_complete is true.
            If steps_complete is false, preserve the existing steps and report steps_warning.
            """
            return self.get_work_item(
                id=id,
                include_comments=include_comments,
                comments_top=comments_top,
                # Detailed reads supply requirement sources, not compact search/write summaries.
                max_field_chars=0,
                max_comment_chars=0,
            )

        @tool
        def identity_resolve(identity: str) -> Dict[str, Any]:
            """
            Resolve an identity from the configured work-tracking integration.
            """
            return self.resolve_identity(identity)

        @tool
        def work_team_settings_get(team: str) -> Dict[str, Any]:
            """
            Get team settings from the configured work-tracking integration.
            """
            return self.teamsettings_get(team)

        @tool
        def work_current_iteration(team: str) -> Dict[str, Any]:
            """
            Get the current iteration from the configured work-tracking integration.
            """
            return self.iteration_current(team)

        @tool
        def work_attachments_download(work_item_id: ExternalId, output_path: str) -> Dict[str, Any]:
            """
            Download attachments from a work item to a local directory.
            """
            return self.workitem_download_attachments(work_item_id=work_item_id, output_path=output_path)

        tool_map.update(
            {
                "work_search": work_search,
                "work_get": work_get,
                "identity_resolve": identity_resolve,
                "work_team_settings_get": work_team_settings_get,
                "work_current_iteration": work_current_iteration,
                "work_attachments_download": work_attachments_download,
            }
        )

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
            """
            Create a new work item.
            """
            return self.workitem_create(
                work_item_type=work_item_type,
                title=title,
                description=description,
                assigned_to=assigned_to,
                state=state,
                priority=priority,
                tags=_parse_csv(tags_csv),
                area_path=area_path,
                iteration_path=iteration_path,
                max_field_chars=default_max_field_chars,
            )

        @tool
        def work_update(id: ExternalId, state: Optional[str] = None, assigned_to: Optional[str] = None, priority: Optional[int] = None) -> Dict[str, Any]:
            """
            Update the fields of a work item. Pass only the fields that you want to update.
            """
            return self.workitem_update_fields(id=id, state=state, assigned_to=assigned_to, priority=priority, max_field_chars=default_max_field_chars)

        @tool
        def work_comment_add(id: ExternalId, comment: str) -> Dict[str, Any]:
            """
            Add a comment to a work item.
            """
            return self.workitem_add_comment(id=id, comment=comment, max_comment_chars=default_max_comment_chars)

        @tool
        def work_tags_add(id: ExternalId, tags_csv: str) -> Dict[str, Any]:
            """
            Add tags to a work item.
            """
            return self.workitem_add_tags(id=id, tags=_parse_csv(tags_csv) or [], max_field_chars=default_max_field_chars)

        @tool
        def work_link(source_id: ExternalId, target_id: ExternalId, link_type: str, comment: Optional[str] = None) -> Dict[str, Any]:
            """
            Link work items. Use tested_by from a User Story to a Test Case;
            tests is the inverse direction. Other accepted types: parent, child,
            related. Generic related does not establish test coverage.
            """
            return self.workitem_link(source_id=source_id, target_id=target_id, link_type=link_type, comment=comment, max_field_chars=default_max_field_chars)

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
            """Create a Bug with agent-authored content and link it as a child of the originating work item.

            Use only after searching for an existing matching defect and confirming application behavior is at fault.
            Parent area/iteration are inherited unless explicitly overridden.
            """
            return self.bug_create_child(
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
                max_field_chars=default_max_field_chars,
            )

        @tool
        def artifact_upload(file_path: str) -> Dict[str, Any]:
            """
            Upload a file binary to the configured work-tracking integration. Pair the returned URL with
            ``work_attachment_add``.

            Relative paths resolve under the **agent workspace root** (``path_resolve_anchor``)—the same anchor
            as the Playwright ``shell`` cwd and ``view_image`` / ``read_file``. Prefer stable paths such as
            ``artifacts/<name>.png``; verify the file exists (e.g. ``list_directory`` on ``artifacts/``) before
            uploading — do not guess ``./`` or nested ``workitems/...`` paths unless they exist under that root.
            """
            return self.attachment_upload(file_path)

        @tool
        def work_attachment_add(id: ExternalId, attachment_url: str, comment: Optional[str] = None) -> Dict[str, Any]:
            """
            Attach an attachment to a work item.
            """
            return self.workitem_attach(id=id, attachment_url=attachment_url, comment=comment, max_field_chars=default_max_field_chars)

        @tool
        def test_plan_list(top: int = 100) -> Dict[str, Any]:
            """
            List test plans.
            """
            return self.testplan_list(top=top)

        @tool
        def test_plan_create(name: str, area_path: Optional[str] = None, iteration: Optional[str] = None) -> Dict[str, Any]:
            """
            Create a new test plan.
            """
            return self.testplan_create(name=name, area_path=area_path, iteration=iteration)

        @tool
        def test_plan_update(plan_id: ExternalId, name: Optional[str] = None, area_path: Optional[str] = None, iteration: Optional[str] = None) -> Dict[str, Any]:
            """
            Update a test plan. Pass only the fields that you want to update.
            """
            return self.testplan_update(plan_id=plan_id, name=name, area_path=area_path, iteration=iteration)

        @tool
        def test_suite_create(plan_id: ExternalId, name: str, suite_type: str = "StaticTestSuite", parent_suite_id: Optional[ExternalId] = None) -> Dict[str, Any]:
            """
            Create a new test suite.
            """
            return self.testsuite_create(plan_id=plan_id, name=name, suite_type=suite_type, parent_suite_id=parent_suite_id)

        @tool
        def test_suite_update(plan_id: ExternalId, suite_id: ExternalId, name: Optional[str] = None) -> Dict[str, Any]:
            """
            Update a test suite. Pass only the fields that you want to update.
            """
            return self.testsuite_update(plan_id=plan_id, suite_id=suite_id, name=name)

        @tool
        def test_case_add_to_suite(plan_id: ExternalId, suite_id: ExternalId, test_case_id: ExternalId) -> Dict[str, Any]:
            """
            Add a test case to a test suite.
            """
            return self.testcase_add_to_suite(plan_id=plan_id, suite_id=suite_id, test_case_id=test_case_id)

        @tool
        def test_case_create(
            title: str,
            steps: Optional[Sequence[TestStep]] = None,
            description: Optional[str] = None,
            priority: Any = None,
            assigned_to: Optional[str] = None,
            state: Optional[Literal["Design", "Ready", "Closed"]] = "Design",
            tags_csv: Optional[str] = None,
        ) -> Dict[str, Any]:
            """
            Create a new test case in Design by default. Priority may be an integer (1–4) or label (P0–P4)
            as used in design artifacts. Promote to Ready only after successful validation.
            """
            return self.testcase_create(
                title=title,
                steps=steps,
                description=description,
                priority=priority,
                assigned_to=assigned_to,
                state=state,
                tags=_parse_csv(tags_csv),
                max_field_chars=default_max_field_chars,
            )

        @tool
        def test_case_update(
            id: ExternalId,
            title: Optional[str] = None,
            steps: Optional[Sequence[TestStep]] = None,
            description: Optional[str] = None,
            priority: Any = None,
            assigned_to: Optional[str] = None,
            state: Optional[Literal["Design", "Ready", "Closed"]] = None,
        ) -> Dict[str, Any]:
            """
            Update a test case. Pass only the fields that you want to update.
            If updating steps, pass the entire steps list, not just the changes.
            """
            result = self.testcase_update(
                id=id,
                title=title,
                steps=steps,
                description=description,
                priority=priority,
                assigned_to=assigned_to,
                state=state,
                max_field_chars=default_max_field_chars,
            )
            if any(value is not None for value in (title, steps, description, priority)):
                result["invalidated_artifacts"] = self._invalidate_local_test_artifacts(
                    int(id), (result.get("updated") or {}).get("title")
                )
            return result

        @tool
        def test_plan_publish_artifact(
            work_item_id: ExternalId,
            file_path: str,
            plan_name: Optional[str] = None,
            suite_name: Optional[str] = None,
            plan_id: Optional[ExternalId] = None,
        ) -> Dict[str, Any]:
            """
            Create or update an agent-selected native test plan and suites from a JSON planner artifact.
            Pass plan_id, or include external_plan_id/external_suite_id fields, only for deliberately selected existing entities.
            """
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
            plan_id: Optional[ExternalId] = None,
            suite_id: Optional[ExternalId] = None,
            state: str = "Design",
            tags_csv: Optional[str] = None,
        ) -> Dict[str, Any]:
            """
            Create or update native test cases from a JSON designer artifact, in Design by default, and link
            new cases to the work item. Include external_test_case_id only for an intentionally selected existing case.
            Promote individual cases to Ready only after successful validation.
            """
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
            test_point_id: Optional[ExternalId] = None,
            run_id: Optional[ExternalId] = None,
            run_name: str = "Agent Execution Run",
            plan_id: Optional[ExternalId] = None,
            duration_ms: Optional[int] = None,
            comment: Optional[str] = None,
            attachment_paths_csv: Optional[str] = None,
        ) -> Dict[str, Any]:
            """
            Publish an agent-chosen result for an existing test point, resolved by case/plan when unambiguous.
            Without run_id, create and complete a single-case run. An explicit run must be open and its lifecycle
            remains caller-managed. Inspect returned IDs/warnings before retrying; do not reuse a Completed run.
            """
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
            test_point_id: Optional[ExternalId] = None,
            run_id: Optional[ExternalId] = None,
            run_name: str = "Agent Execution Run",
            plan_id: Optional[ExternalId] = None,
            duration_ms: Optional[int] = None,
            comment: Optional[str] = None,
            attachment_paths_csv: Optional[str] = None,
        ) -> Dict[str, Any]:
            """Publish a chosen case outcome and promote that case to Ready only when outcome is Passed.

            Resolves an existing test point; a new single-case run is completed automatically. An explicit run
            must be open and remains caller-managed. Do not retry saved results because attachments warned.

            The caller chooses the case, outcome, comment, evidence, plan, and run. This tool does not create
            comments, tags, bugs, or repository changes.
            """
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
        def test_result_link_defect(run_id: ExternalId, result_id: ExternalId, bug_id: ExternalId) -> Dict[str, Any]:
            """
            Link a test result to a bug. Ensure the bug is created before linking the test result.
            """
            return self.testresult_link_bug(run_id=run_id, result_id=result_id, bug_id=bug_id)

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
        return tool_map
