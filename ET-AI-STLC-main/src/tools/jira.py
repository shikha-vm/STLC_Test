import logging
from typing import Any, Dict, List, Optional, Sequence
import os
import re
import html as html_lib
import mimetypes
import mammoth
import subprocess
import json
from io import BytesIO
from pathlib import Path
from requests.auth import HTTPBasicAuth
from markitdown import MarkItDown, StreamInfo
from src.tools.workspace import get_workspace_base, resolve_path_under_workspace, workspace_filesystem
from src.tools.downloads import AttachmentBudget, read_bounded_response
from src.tools.authenticated_http import SameOriginHTTPSession, https_origin
from src.security import actor_identifiers
from andromeda.tools import tool
from markitdown.converters import PdfConverter, PptxConverter, XlsConverter, XlsxConverter



from src.tools.test_artifacts import (
    format_agent_artifact_fix_retry_guidance,
    load_json_artifact,
    normalize_test_design_artifact,
    normalize_test_plan_artifact,
)

_MOJIBAKE_MARKERS = ("Ã", "Â", "â€™", "â€œ", "â€\x9d", "â€“", "â€”", "â€¢", "â€¦", "â„")
logger = logging.getLogger(__name__)
_SUPPORTED_ATTACHMENT_TEXT_EXTENSIONS = {".pdf", ".docx", ".xlsx", ".xls", ".pptx", ".ppt"}
_IMAGE_EXTENSIONS = {
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".bmp",
    ".webp",
    ".svg",
}

class DocumentExtractionError(RuntimeError):
    def __init__(self, reason: str, *, code: str, metadata: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(reason)
        self.code = code
        self.reason = reason
        self.metadata = metadata or {}


def _is_image_file_name(name: Optional[str]) -> bool:
    if not name:
        return False
    return Path(str(name)).suffix.lower() in _IMAGE_EXTENSIONS


def _slugify_artifact_name(value: str, fallback: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", (value or "").strip()).strip("._-")
    return cleaned or fallback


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
    filename: str,
    content: bytes,
    mime_type: Optional[str],
    ext: str,
) -> tuple[str, Dict[str, Any]]:
    if ext == ".docx":
        return _extract_docx_with_mammoth(content)


    converter_map = {
        ".pdf": PdfConverter,
        ".pptx": PptxConverter,
        ".xls": XlsConverter,
        ".xlsx": XlsxConverter,
    }
    converter_cls = converter_map.get(ext)
    if converter_cls is None:
        raise ValueError(f"No specific converter configured for {ext}")

    stream_info = StreamInfo(
        filename=filename,
        mimetype=mime_type or "application/octet-stream",
    )
    result = converter_cls().convert(
        BytesIO(content),
        stream_info,
    )
    text = (
        getattr(result, "text_content", None)
        or getattr(result, "markdown", None)
        or getattr(result, "text", None)
        or ""
    )
    return str(text), {"converter": converter_cls.__name__}


def _extract_with_markitdown(
    filename: str,
    content: bytes,
    mime_type: Optional[str],
    ext: str,
) -> tuple[str, Dict[str, Any]]:
    result = MarkItDown().convert_stream(
        BytesIO(content),
        file_extension=ext,
        mime_type=mime_type,
    )
    text = (
        getattr(result, "text_content", None)
        or getattr(result, "markdown", None)
        or getattr(result, "text", None)
        or ""
    )
    return str(text), {"converter": "MarkItDown"}


def extract_office_bytes(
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


def parse_inline_markdown(text: str) -> List[Dict[str, Any]]:
    if not text:
        return []
    text = html_lib.unescape(text)
    
    
    pattern = re.compile(
        r"(\[([^\]]+)\]\((https?://[^\)]+)\))|"  
        r"(https?://[^\s\)]+)|"                   
        r"(\*\*(.*?)\*\*)|"                       
        r"(\*(.*?)\*)|"                           
        r"(`(.*?)`)"                              
    )
    
    tokens = []
    last_idx = 0
    for match in pattern.finditer(text):
        start, end = match.span()
        if start > last_idx:
            plain_text = text[last_idx:start]
            if plain_text:
                tokens.append({"type": "text", "text": plain_text})
        
        if match.group(1):  # Markdown link
            link_text = match.group(2)
            url = match.group(3)
            sub_tokens = parse_inline_markdown(link_text)
            for tok in sub_tokens:
                if tok.get("type") == "text":
                    tok.setdefault("marks", []).append({
                        "type": "link",
                        "attrs": {"href": url}
                    })
                tokens.append(tok)
        elif match.group(4):  # Plain URL
            url = match.group(4)
            tokens.append({
                "type": "text",
                "text": url,
                "marks": [
                    {
                        "type": "link",
                        "attrs": {"href": url}
                    }
                ]
            })
        elif match.group(5):  # Bold
            bold_text = match.group(6)
            sub_tokens = parse_inline_markdown(bold_text)
            for tok in sub_tokens:
                if tok.get("type") == "text":
                    tok.setdefault("marks", []).append({"type": "strong"})
                tokens.append(tok)
        elif match.group(7):  
            ital_text = match.group(8)
            sub_tokens = parse_inline_markdown(ital_text)
            for tok in sub_tokens:
                tokens.append(tok)
        elif match.group(9):  
            code_text = match.group(10)
            tokens.append({
                "type": "text",
                "text": code_text,
                "marks": [{"type": "code"}]
            })
        
        last_idx = end
        
    if last_idx < len(text):
        plain_text = text[last_idx:]
        if plain_text:
            tokens.append({"type": "text", "text": plain_text})
            
    if not tokens:
        tokens.append({"type": "text", "text": text})
    return tokens


def html_to_markdown(html: str) -> str:
    if not html:
        return ""

    text = html_lib.unescape(html)
    text = re.sub(r"<h1>(.*?)</h1>", r"# \1\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<h2>(.*?)</h2>", r"## \1\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<h3>(.*?)</h3>", r"### \1\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<h4>(.*?)</h4>", r"#### \1\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<strong>(.*?)</strong>", r"**\1**", text, flags=re.IGNORECASE)
    text = re.sub(r"<b>(.*?)</b>", r"**\1**", text, flags=re.IGNORECASE)
    text = re.sub(r"<li>(.*?)</li>", r"- \1\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<ul>(.*?)</ul>", r"\1\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<ol>(.*?)</ol>", r"\1\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<p>(.*?)</p>", r"\1\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<br\s*/?>", r"\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<hr\s*/?>", r"---\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    return text.strip()


def markdown_to_adf(text: str) -> Dict[str, Any]:
    if not text:
        return {"type": "doc", "version": 1, "content": []}
    if re.search(r"<[a-zA-Z/][^>]*>", text):
        text = html_to_markdown(text)
    blocks = []
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        if not line.strip():
            i += 1
            continue
        heading_match = re.match(r"^(#{1,6})\s+(.*)$", line)
        if heading_match:
            level = len(heading_match.group(1))
            content_text = heading_match.group(2).strip()
            blocks.append(
                {
                    "type": "heading",
                    "attrs": {"level": level},
                    "content": parse_inline_markdown(content_text),
                }
            )
            i += 1
            continue

        if line.strip().startswith("|"):
            table_lines = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                table_lines.append(lines[i].strip())
                i += 1
            
            if len(table_lines) >= 2:
                headers_raw = table_lines[0].split("|")[1:-1]
                headers = [h.strip() for h in headers_raw]
                has_separator = False
                if len(table_lines) > 1:
                    sec_line = table_lines[1]
                    if re.match(r"^[|:\s-]+$", sec_line):
                        has_separator = True
                
                rows_start_idx = 2 if has_separator else 1
                table_rows = []
                
                header_cells = []
                for h in headers:
                    header_cells.append({
                        "type": "tableHeader",
                        "content": [
                            {
                                "type": "paragraph",
                                "content": parse_inline_markdown(h)
                            }
                        ]
                    })
                table_rows.append({
                    "type": "tableRow",
                    "content": header_cells
                })
                
                for r_idx in range(rows_start_idx, len(table_lines)):
                    cells_raw = table_lines[r_idx].split("|")[1:-1]
                    cells = [c.strip() for c in cells_raw]
                    
                    while len(cells) < len(headers):
                        cells.append("")
                    cells = cells[:len(headers)]
                    
                    row_cells = []
                    for cell in cells:
                        row_cells.append({
                            "type": "tableCell",
                            "content": [
                                {
                                    "type": "paragraph",
                                    "content": parse_inline_markdown(cell)
                                }
                            ]
                        })
                    table_rows.append({
                        "type": "tableRow",
                        "content": row_cells
                    })
                
                blocks.append({
                    "type": "table",
                    "content": table_rows
                })
            continue

        if line.strip().startswith("```"):
            code_lines = []            
            i += 1
            while i < len(lines) and not lines[i].strip().startswith("```"):
                code_lines.append(lines[i])
                i += 1
            if i < len(lines):
                i += 1
                blocks.append(
                    {
                        "type": "codeBlock",
                        "content": [
                            {
                                "type": "text",
                                "text": "\n".join(code_lines),
                            }
                        ],
                    }
                )
            continue
 
        if line.strip().startswith("- ") or line.strip().startswith("* "):
            list_items = []
            while i < len(lines) and (
                lines[i].strip().startswith("- ")
                or lines[i].strip().startswith("* ")
            ):
                item_text = re.sub(
                    r"^[-*]\s+",
                    "",
                    lines[i].strip(),
                )
                list_items.append(
                    {
                        "type": "listItem",
                        "content": [
                            {
                                "type": "paragraph",
                                "content": parse_inline_markdown(item_text),
                            }
                        ],
                    }
                )
                i += 1
            blocks.append(
                {
                    "type": "bulletList",
                    "content": list_items,
                }
            ) 
            continue 
        numbered_match = re.match(
            r"^(\d+)\.\s+(.*)$",
            line.strip(),
        ) 
        if numbered_match:
            list_items = [] 
            while i < len(lines) and re.match(
                r"^(\d+)\.\s+(.*)$",
                lines[i].strip(),
            ):
                item_match = re.match(
                    r"^(\d+)\.\s+(.*)$",
                    lines[i].strip(),
                ) 
                item_text = item_match.group(2) 
                list_items.append(
                    {
                        "type": "listItem",
                        "content": [
                            {
                                "type": "paragraph",
                                "content": parse_inline_markdown(item_text),
                            }
                        ],
                    }
                ) 
                i += 1 
            blocks.append(
                {
                    "type": "orderedList",
                    "content": list_items,
                }
            ) 
            continue 
        paragraph_text_lines = [] 
        while (
            i < len(lines)
            and lines[i].strip()
            and not lines[i].strip().startswith("#")
            and not lines[i].strip().startswith("- ")
            and not lines[i].strip().startswith("* ")
            and not re.match(r"^(\d+)\.\s+", lines[i].strip())
            and not lines[i].strip().startswith("```")
            and not lines[i].strip().startswith("|")
        ):
            paragraph_text_lines.append(lines[i].strip())
            i += 1 
        blocks.append(
            {
                "type": "paragraph",
                "content": parse_inline_markdown(
                    " ".join(paragraph_text_lines)
                ),
            }
        ) 
    return {
        "type": "doc",
        "version": 1,
        "content": blocks,
    } 
    if not text:
        return {
            "type": "doc",
            "version": 1,
            "content": [],
        }
    if re.search(r"<[a-zA-Z/][^>]*>", text):
        text = html_to_markdown(text)
    try:
        result = subprocess.run(
            ["npx", "md-to-adf"],
            input=text,
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        )
        return json.loads(result.stdout)

    except Exception as e:
        logger.warning(
            "Failed to convert markdown to ADF using md-to-adf: %s",
            e,
        )
        return {
            "type": "doc",
            "version": 1,
            "content": [
                {
                    "type": "paragraph",
                    "content": [
                        {
                            "type": "text",
                            "text": text,
                        }
                    ],
                }
            ],
        }


def adf_to_text(node: Any) -> str:
    if not node:
        return ""
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return "".join(adf_to_text(item) for item in node)
    if isinstance(node, dict):
        node_type = node.get("type")
        if node_type == "text":
            return node.get("text", "")
        if node_type == "media":
            attrs = node.get("attrs", {})
            name = (
                attrs.get("alt")
                or attrs.get("filename")
                or attrs.get("id")
                or "embedded file"
            )
            return f"\n[Embedded media: {name}]\n"
        if node_type == "mediaSingle":
            return adf_to_text(node.get("content", []))
        content = node.get("content")
        if content:
            text = adf_to_text(content)
            if node_type == "paragraph":
                return text + "\n"
            if node_type == "heading":
                return "\n" + text + "\n"
            if node_type == "listItem":
                return "- " + text + "\n"
            return text
    return ""

class JiraClient:

    def __init__(self, base_url: str, email: str, api_token: str, path_resolve_anchor: Optional[Path] = None):
        self.base_url = (base_url or "").rstrip("/")
        https_origin(self.base_url)
        self.auth = HTTPBasicAuth(email, api_token)
        self.headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        self.path_resolve_anchor = path_resolve_anchor

    def _resolve_tool_output_path(self, output_path: str) -> Path:
        anchor = self.path_resolve_anchor
        if anchor is None:
            return resolve_path_under_workspace(output_path)
        resolved_anchor = anchor.expanduser().resolve()
        outer = get_workspace_base().resolve()
        try:
            resolved_anchor.relative_to(outer)
        except ValueError as exc:
            raise ValueError(f"path_resolve_anchor must be under workspace {outer}, got {resolved_anchor}") from exc
        return resolve_path_under_workspace(output_path, root=resolved_anchor)

    def _request(
        self,
        method: str,
        endpoint: str,
        params: Optional[Dict] = None,
        body: Optional[Any] = None,
        headers: Optional[Dict] = None,
        timeout: int = 30,
    ) -> Dict[str, Any]:
        url = f"{self.base_url}{endpoint}"
        req_headers = dict(self.headers)
        if headers:
            req_headers.update(headers)
        with SameOriginHTTPSession() as session:
            response = session.request(
                method=method,
                url=url,
                headers=req_headers,
                auth=self.auth,
                params=params,
                json=body if method.upper() != "GET" else None,
                timeout=timeout,
            )
        response.raise_for_status()
        if response.text:
            try:
                return response.json()
            except ValueError:
                return {"text": response.text}
        return {}


    def get_current_user(self) -> Dict[str, Any]:
        res = self._request("GET", "/rest/api/3/myself")
        return {
            "id": res.get("accountId"),
            "display_name": res.get("displayName"),
            "unique_name": res.get("emailAddress"),
        }

    def resolve_identity(self, identity: str) -> Dict[str, Any]:
        if not identity or not identity.strip():
            raise ValueError("identity query is required")
        res = self._request(
            "GET",
            "/rest/api/3/user/search",
            params={"query": identity.strip()},
        )
        if not res or not isinstance(res, list):
            raise ValueError(f"Identity not found: {identity}")
        
        query = identity.strip().casefold()
        matches = [
            user for user in res
            if any(
                str(user.get(field) or "").casefold() == query
                for field in ("accountId", "emailAddress", "displayName")
            )
        ]
        if len(matches) != 1 or not matches[0].get("accountId"):
            raise ValueError(f"Identity must resolve to exactly one Jira account: {identity}")
        matched = matches[0]
        return {
            "id": matched.get("accountId"),
            "display_name": matched.get("displayName"),
            "unique_name": matched.get("emailAddress"),
        }


    def get_issue(
        self,
        issue_key: str,
        include_comments: bool = True,
        comments_top: int = 30,
        max_field_chars: Optional[int] = 4000,
        max_comment_chars: Optional[int] = 1500,
    ) -> Dict[str, Any]:
        raw_issue = self._request("GET", f"/rest/api/3/issue/{issue_key}")
        fields = raw_issue.get("fields") or {}
        
        desc_node = fields.get("description")
        body_text = adf_to_text(desc_node) if desc_node else ""
        if max_field_chars is not None and len(body_text) > max_field_chars:
            body_text = body_text[:max_field_chars] + "..."

        comments = []
        if include_comments:
            comment_page = fields.get("comment") or {}
            raw_comments = comment_page.get("comments") or []
            total = comment_page.get("total")
            if (
                comments_top > 0
                and isinstance(total, int)
                and total > len(raw_comments)
            ):
                latest = self._request(
                    "GET",
                    f"/rest/api/3/issue/{issue_key}/comment",
                    params={
                        "startAt": max(0, total - comments_top),
                        "maxResults": comments_top,
                    },
                )
                raw_comments = latest.get("comments") or []
            for c in (raw_comments[-comments_top:] if comments_top > 0 else []):
                c_body = adf_to_text(c.get("body"))
                if max_comment_chars is not None and len(c_body) > max_comment_chars:
                    c_body = c_body[:max_comment_chars] + "..."
                comments.append({
                    "id": c.get("id"),
                    "author_ids": actor_identifiers(c.get("updateAuthor") or c.get("author")),
                    "created_by": c.get("author", {}).get("displayName"),
                    "created_date": c.get("created"),
                    "text": c_body,
                })

        attachments = []
        for a in fields.get("attachment", []):
            attachments.append({
                "name": a.get("filename"),
                "url": a.get("content"),
                "comment": f"Size: {a.get('size')} bytes",
            })

        linked_items = []
        for link in fields.get("issuelinks", []):
            target = link.get("outwardIssue") or link.get("inwardIssue")
            if target:
                linked_items.append({
                    "id": target.get("id"),
                    "key": target.get("key"),
                    "title": target.get("fields", {}).get("summary", ""),
                    "type": target.get("fields", {}).get("issuetype", {}).get("name", ""),
                })

        return {
            "id": raw_issue.get("id"),
            "key": raw_issue.get("key"),
            "url": f"{self.base_url}/browse/{raw_issue.get('key')}",
            "type": fields.get("issuetype", {}).get("name"),
            "title": fields.get("summary"),
            "state": fields.get("status", {}).get("name"),
            "assigned_to": fields.get("assignee", {}).get("displayName") if fields.get("assignee") else None,
            "changed_date": fields.get("updated"),
            "tags": ", ".join(fields.get("labels", [])),
            "body": body_text,
            "attachments": attachments,
            "linked_items": linked_items,
            "comments": comments,
        }
    def _escape_jql_value(self, value: str) -> str:
        return (
            value
            .replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("'", "\\'")
        )

    def search_issues(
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
        next_page_token: Optional[str] = None,
    ) -> Dict[str, Any]:
        clauses = []
        if work_item_types:
            safe_types = ",".join(f"'{self._escape_jql_value(t)}'" for t in work_item_types)
            clauses.append(f"issuetype in ({safe_types})")
        if states:
            safe_states = ",".join(f"'{self._escape_jql_value(s)}'" for s in states)
            clauses.append(f"status in ({safe_states})")
        if tags:
            safe_tags = ",".join(f"'{self._escape_jql_value(t)}'" for t in tags)
            clauses.append(f"labels in ({safe_tags})")
        if assigned_to:
            safe_assignee = self._escape_jql_value(assigned_to)
            clauses.append(f"assignee = '{safe_assignee}'")
        if area_paths:
            safe_projects = ",".join(f"'{self._escape_jql_value(p)}'" for p in area_paths)
            clauses.append(f"project in ({safe_projects})")
        if query:
            safe_query = self._escape_jql_value(query)
            clauses.append(f'(summary ~ "{safe_query}" or description ~ "{safe_query}")')
        
        jql = " AND ".join(clauses) if clauses else "created >= -30d"
        request_body: Dict[str, Any] = {
            "jql": jql,
            "maxResults": top,
            "fields": fields or ["summary", "status", "issuetype", "assignee", "updated", "labels"],
        }
        if next_page_token:
            request_body["nextPageToken"] = next_page_token

        res = self._request(
            "POST",
            "/rest/api/3/search/jql",
            body=request_body,
        )
        items = []
        for raw in res.get("issues", []):
            f = raw.get("fields", {})
            title = f.get("summary", "")
            if len(title) > max_field_chars:
                title = title[:max_field_chars] + "..."
            items.append({
                "id": raw.get("id"),
                "key": raw.get("key"),
                "type": f.get("issuetype", {}).get("name"),
                "title": title,
                "state": f.get("status", {}).get("name"),
                "assigned_to": f.get("assignee", {}).get("displayName") if f.get("assignee") else None,
                "changed_date": f.get("updated"),
                "tags": ", ".join(f.get("labels", [])),
            })
        out: Dict[str, Any] = {
            "count": len(items),
            "items": items,
            "query": jql,
        }
        if res.get("nextPageToken"):
            out["next_page_token"] = res.get("nextPageToken")
        return out

    def create_issue(
        self,
        project_key: str,
        summary: str,
        description: str,
        issue_type: str = "Task",
    ) -> Dict[str, Any]:
        return self._request(
            "POST",
            "/rest/api/3/issue",
            body={
                "fields": {
                    "project": {
                        "key": project_key,
                    },
                    "summary": summary,
                    "description": markdown_to_adf(description),
                    "issuetype": {
                        "name": issue_type,
                    },
                }
            },
        )

    def update_issue(
        self,
        issue_key: str,
        fields: Dict[str, Any],
    ) -> Dict[str, Any]:
        self._request(
            "PUT",
            f"/rest/api/3/issue/{issue_key}",
            body={
                "fields": fields,
            },
        )
        return {"status": "success", "issue_key": issue_key}

    def add_comment(
        self,
        issue_key: str,
        comment: str,
    ) -> Dict[str, Any]:
        res = self._request(
            "POST",
            f"/rest/api/3/issue/{issue_key}/comment",
            body={
                "body": markdown_to_adf(comment)
            },
        )
        return {
            "issue_key": issue_key,
            "comment_id": res.get("id"),
            "created_date": res.get("created"),
            "text": comment,
        }

    def add_attachment(
        self,
        issue_key: str,
        file_path: str,
    ) -> Dict[str, Any]:
        if not file_path or not os.path.isfile(file_path):
            raise ValueError(
                format_agent_artifact_fix_retry_guidance(f"File does not exist: {file_path}")
            )

        url = f"/rest/api/3/issue/{issue_key}/attachments"
        headers = {
            "X-Atlassian-Token": "no-check",
        }

        with workspace_filesystem(self.path_resolve_anchor).open(file_path, "rb") as file:
            files = {
                "file": (os.path.basename(file_path), read_bounded_response(file), mimetypes.guess_type(file_path)[0] or "application/octet-stream"),
            }
            endpoint_url = f"{self.base_url}{url}"
            with SameOriginHTTPSession() as session:
                response = session.post(
                    endpoint_url,
                    headers=headers,
                    auth=self.auth,
                    files=files,
                    timeout=300,
                )
            response.raise_for_status()
            
        data = response.json()
        uploaded = data[0] if isinstance(data, list) and data else data
        return {
            "name": uploaded.get("filename"),
            "url": uploaded.get("content")
        }

    def get_transitions(
        self,
        issue_key: str,
    ) -> Dict[str, Any]:
        return self._request(
            "GET",
            f"/rest/api/3/issue/{issue_key}/transitions",
        )

    def transition_issue(
        self,
        issue_key: str,
        transition_id_or_name: str,
    ) -> Dict[str, Any]:
        transition_id = transition_id_or_name
        if not transition_id_or_name.isdigit():
            transitions = self.get_transitions(issue_key).get("transitions", [])
            matched = [t for t in transitions if t.get("name", "").lower() == transition_id_or_name.lower()]
            if not matched:
                raise ValueError(f"Transition '{transition_id_or_name}' not found for issue {issue_key}")
            transition_id = matched[0]["id"]

        self._request(
            "POST",
            f"/rest/api/3/issue/{issue_key}/transitions",
            body={
                "transition": {
                    "id": transition_id,
                }
            },
        )
        return {"status": "success", "transition_id": transition_id}

    def link_issues(
        self,
        source_key: str,
        target_key: str,
        link_type: str = "Relates",
    ) -> Dict[str, Any]:
        body = {
            "type": {
                "name": link_type,
            },
            "inwardIssue": {
                "key": source_key,
            },
            "outwardIssue": {
                "key": target_key,
            }
        }
        self._request("POST", "/rest/api/3/issueLink", body=body)
        return {"status": "success", "source": source_key, "target": target_key, "link_type": link_type}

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
    ) -> Dict[str, Any]:
        proj_key = area_path or os.getenv("JIRA_PROJECT")
        if not proj_key:
            raise ValueError("Jira project is required: provide area_path or set JIRA_PROJECT")
        body_fields: Dict[str, Any] = {
            "project": {"key": proj_key},
            "summary": title.strip(),
            "issuetype": {"name": work_item_type},
        }
        if description:
            body_fields["description"] = markdown_to_adf(description)
        if tags:
            body_fields["labels"] = list(tags)
        if assigned_to:
            resolved = self.resolve_identity(assigned_to)
            body_fields["assignee"] = {"id": resolved["id"]}
        if priority:
            priority_names = {1: "Highest", 2: "High", 3: "Medium", 4: "Low"}
            body_fields["priority"] = {"name": priority_names.get(priority, "Medium")}

        res = self._request("POST", "/rest/api/3/issue", body={"fields": body_fields})
        issue_key = res["key"]

        warnings = []
        if state:
            try:
                self.transition_issue(issue_key, state)
            except Exception as e:
                logger.warning(
                    "Failed to transition issue '%s' to state '%s': %s",
                    issue_key,
                    state,
                    e
                )
                warnings.append(f"Created {issue_key}, but could not transition to {state}: {e}")

        result = {"created": self.get_issue(issue_key, include_comments=False)}
        if warnings:
            result["warnings"] = warnings
        return result

    def workitem_update_fields(
        self,
        id: str, 
        state: Optional[str] = None,
        assigned_to: Optional[str] = None,
        priority: Optional[int] = None,
    ) -> Dict[str, Any]:
        fields: Dict[str, Any] = {}
        if assigned_to:
            resolved = self.resolve_identity(assigned_to)
            fields["assignee"] = {"id": resolved["id"]}
        if priority:
            priority_names = {1: "Highest", 2: "High", 3: "Medium", 4: "Low"}
            fields["priority"] = {"name": priority_names.get(priority, "Medium")}

        if fields:
            self._request("PUT", f"/rest/api/3/issue/{id}", body={"fields": fields})
        if state:
            self.transition_issue(id, state)
            
        return {"updated": self.get_issue(id, include_comments=False)}

    def workitem_set_field(self, id: str, field_ref_name: str, value: Any) -> Dict[str, Any]:
        if field_ref_name.lower() in {"system.tags", "labels"}:
            vals = [value] if isinstance(value, str) else list(value)
            self._request("PUT", f"/rest/api/3/issue/{id}", body={"fields": {"labels": vals}})
        else:
            self._request("PUT", f"/rest/api/3/issue/{id}", body={"fields": {field_ref_name: value}})
        return {
            "work_item_id": id,
            "field": field_ref_name,
            "value": value,
            "updated": self.get_issue(id, include_comments=False),
        }

    def workitem_set_agent_status(self, id: str, status: str, field_ref_name: str = "labels") -> Dict[str, Any]:
        if field_ref_name.lower() not in {"labels", "system.tags"}:
            return self.workitem_set_field(id, field_ref_name, status)
        normalized = status.strip().lower()
        if normalized not in {"queued", "running", "succeeded", "failed"}:
            raise ValueError(f"Unsupported Jira agent status: {status}")
        current = self.get_issue(id, include_comments=False)
        labels = [l.strip() for l in current.get("tags", "").split(",") if l.strip()]
        labels = [
            label for label in labels
            if label.lower() not in {"queued", "running", "succeeded", "failed"}
            and label.lower() not in {
                "agent-queued", "agent-running", "agent-succeeded", "agent-failed"
            }
        ]
        labels.append(f"agent-{normalized}")
        return self.workitem_set_field(id, "labels", labels)

    def workitem_add_comment(self, id: str, comment: str) -> Dict[str, Any]:
        return self.add_comment(id, comment)

    def workitem_add_tags(self, id: str, tags: Sequence[str]) -> Dict[str, Any]:
        current = self.get_issue(id, include_comments=False)
        existing = [t.strip() for t in current.get("tags", "").split(",") if t.strip()]
        merged = list(set(existing + list(tags)))
        self._request("PUT", f"/rest/api/3/issue/{id}", body={"fields": {"labels": merged}})
        return {"updated": self.get_issue(id, include_comments=False)}

    def workitem_link(self, source_id: str, target_id: str, link_type: str, comment: Optional[str] = None) -> Dict[str, Any]:
        rel_map = {
            "related": "Relates",
            "tests": "Relates",
            "tested_by": "Relates",
            "blocks": "Blocks",
        }
        if link_type in {"parent", "child"}:
            raise ValueError("Jira issue links do not create hierarchy; use related or a native sub-task")
        l_type = rel_map.get(link_type, link_type)
        self.link_issues(source_id, target_id, l_type)
        if comment:
            self.add_comment(source_id, comment)
        return {"updated": self.get_issue(source_id, include_comments=False), "relation": l_type}

    def attachment_upload(self, file_path: str) -> Dict[str, Any]:
        resolved_path = self._resolve_tool_output_path(file_path)
        scratch_key = os.getenv("JIRA_SCRATCH_ISSUE")
        if scratch_key:
            return self.add_attachment(scratch_key, str(resolved_path))
        return {"name": os.path.basename(str(resolved_path)), "url": str(resolved_path)}

    def workitem_attach(self, id: str, attachment_url: str, comment: Optional[str] = None) -> Dict[str, Any]:
        resolved = self._resolve_tool_output_path(attachment_url)
        if not resolved.is_file():
            raise ValueError(
                format_agent_artifact_fix_retry_guidance(
                    f"File does not exist or is not a file: {attachment_url!r} (resolved: {resolved})"
                )
            )
        self.add_attachment(id, str(resolved))
        if comment:
            self.add_comment(id, comment)
        return {"updated": self.get_issue(id, include_comments=False)}

    def download_attachment_bytes(self, url: str) -> bytes:
        import base64
        from src.tools.downloads import AttachmentDownloader
        def authorization():
            return "Basic " + base64.b64encode(f"{self.auth.username}:{self.auth.password}".encode()).decode()
        return AttachmentDownloader(self.base_url, authorization, timeout=300).download(url)

    def download_attachments(self, work_item_id: str, output_path: str) -> Dict[str, Any]:
        if not output_path or not output_path.strip():
            raise ValueError("output_path is required")
        out_dir = self._resolve_tool_output_path(output_path)
        filesystem = workspace_filesystem(self.path_resolve_anchor)
        filesystem.mkdir(out_dir)
        budget = AttachmentBudget()

        wi = self.get_issue(work_item_id, include_comments=False)
        attachments = wi.get("attachments", []) or []
        saved: List[Dict[str, Any]] = []
        skipped = 0

        for idx, attachment in enumerate(attachments, start=1):
            try:
                attachment_url = attachment.get("url")
                if not isinstance(attachment_url, str) or not attachment_url.strip():
                    skipped += 1
                    continue
                if not budget.attempt():
                    skipped += 1
                    continue
                raw_name = attachment.get("name")
                safe_name = os.path.basename(str(raw_name).strip()) if raw_name else f"attachment_{idx}.bin"
                if not safe_name:
                    safe_name = f"attachment_{idx}.bin"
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
            "work_item_id": work_item_id,
            "output_path": str(out_dir),
            "attachments_found": len(attachments),
            "limited_count": budget.limited_count,
            "saved_count": len(saved),
            "skipped_count": skipped,
            "saved": saved,
        }

    def extract_images(self, work_item_id: str, output_path: str) -> Dict[str, Any]:
        if not output_path or not output_path.strip():
            raise ValueError("output_path is required")
        out_dir = self._resolve_tool_output_path(output_path)
        filesystem = workspace_filesystem(self.path_resolve_anchor)
        filesystem.mkdir(out_dir)
        budget = AttachmentBudget(images_only=True)

        wi = self.get_issue(work_item_id, include_comments=False)
        saved: List[Dict[str, Any]] = []
        skipped = 0

        def _save_bytes(data: bytes, suggested_name: str, source_url: str, source_type: str) -> None:
            nonlocal saved
            base_name = _slugify_artifact_name(suggested_name, "image")
            stem = Path(base_name).stem or "image"
            suffix = Path(base_name).suffix or ".bin"
            final_name = f"{stem}{suffix}"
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
            if not _is_image_file_name(name) or not isinstance(url, str) or not url.strip():
                continue
            if not budget.attempt():
                skipped += 1
                continue
            try:
                _save_bytes(self.download_attachment_bytes(url), str(name) or f"attachment_image_{idx}.bin", url, "attachment")
            except Exception:
                skipped += 1

        return {
            "work_item_id": work_item_id,
            "output_path": str(out_dir),
            "images_found": len(saved),
            "limited_count": budget.limited_count,
            "skipped_count": skipped,
            "saved": saved,
        }

    def workitem_download_attachments(self, work_item_id: str, output_path: str) -> Dict[str, Any]:
        return self.download_attachments(work_item_id, output_path)

    def workitem_extract_images(self, work_item_id: str, output_path: str) -> Dict[str, Any]:
        return self.extract_images(work_item_id, output_path)

  

    def teamsettings_get(self, team: str) -> Dict[str, Any]:
        return {"team": team, "project": os.getenv("JIRA_PROJECT", "SCRUM")}

    def iteration_current(self, team: str) -> Dict[str, Any]:
        boards = self._request(
        "GET",
        "/rest/agile/1.0/board",
        )
        board_values = boards.get("values", [])
        if not board_values:
            return {
            "count": 0,
            "iterations": [],
        }
        board = next(
        (
            b for b in board_values
            if b.get("name", "").lower() == team.lower()
        ),
        board_values[0],
        )
        res = self._request(
        "GET",
        f"/rest/agile/1.0/board/{board['id']}/sprint",
        params={"state": "active"},
        )
        iterations = [
            {
            "id": sprint.get("id"),
            "name": sprint.get("name"),
            "state": sprint.get("state"),
            "attributes": {
                "startDate": sprint.get("startDate"),
                "finishDate": sprint.get("endDate"),
            },
            }
            for sprint in res.get("values", [])
    ]
        return {
        "count": len(iterations),
        "iterations": iterations,
    }


    def testplan_list(self, top: int = 100) -> Dict[str, Any]:
        res = self.search_issues(tags=["test-plan"], top=top)
        return {"count": res["count"], "plans": res["items"]}

    def testplan_create(self, name: str, area_path: Optional[str] = None, iteration: Optional[str] = None) -> Dict[str, Any]:
        proj = area_path or os.getenv("JIRA_PROJECT")
        if not proj:
            raise ValueError("Jira project is required: provide area_path or set JIRA_PROJECT")
        desc = f"JIRA Multi-Agent QA Test Plan iteration context: {iteration or 'Default'}"
        issue = self.workitem_create(
            work_item_type="Task",
            title=name,
            description=desc,
            area_path=proj,
            tags=["test-plan"],
        )
        created = issue["created"]
        return {
            "id": created["key"],
            "name": name,
            "state": created["state"],
            "root_suite": {"id": created["key"], "name": name, "suite_type": "StaticTestSuite"},
        }

    def testplan_update(self, plan_id: str, name: Optional[str] = None, area_path: Optional[str] = None, iteration: Optional[str] = None) -> Dict[str, Any]:
        fields: Dict[str, Any] = {}
        if name:
            fields["summary"] = name
        if fields:
            self._request("PUT", f"/rest/api/3/issue/{plan_id}", body={"fields": fields})
        return self.get_issue(plan_id, include_comments=False)

    def testsuite_create(self, plan_id: str, name: str, suite_type: str = "StaticTestSuite", parent_suite_id: Optional[str] = None) -> Dict[str, Any]:
        proj = plan_id.split("-")[0]
        res = self.workitem_create(
            work_item_type="Task",
            title=name,
            description=f"TestSuite under JIRA TestPlan: {plan_id}",
            area_path=proj,
            tags=["test-suite"]
        )
        suite_key = res["created"]["key"]
        self.link_issues(source_key=plan_id, target_key=suite_key, link_type="Relates")
        return {"id": suite_key, "name": name, "suite_type": suite_type}

    def testsuite_update(self, plan_id: str, suite_id: str, name: Optional[str] = None) -> Dict[str, Any]:
        if name:
            self._request("PUT", f"/rest/api/3/issue/{suite_id}", body={"fields": {"summary": name}})
        return {"id": suite_id, "name": name}

    def testcase_add_to_suite(self, plan_id: str, suite_id: str, test_case_id: str) -> Dict[str, Any]:
        self.link_issues(source_key=suite_id, target_key=test_case_id, link_type="Relates")
        return {"result": "success"}

    def testcase_create(
        self,
        title: str,
        steps: Optional[Sequence[Dict[str, str]]] = None,
        description: Optional[str] = None,
        priority: Any = None,
        assigned_to: Optional[str] = None,
        state: Optional[str] = None,
        tags: Optional[Sequence[str]] = None,
        project_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        normalized_state = (state or "Design").strip().lower()
        if normalized_state not in {"design", "ready"}:
            raise ValueError("Jira test case state must be Design or Ready")
        desc_parts = []
        if description:
            desc_parts.append(description)
        if steps:
            desc_parts.append("\n### Steps:")
            for idx, s in enumerate(steps, 1):
                desc_parts.append(f"{idx}. **Action**: {s.get('action', '')} | **Expected**: {s.get('expected', '')}")
        
        res = self.workitem_create(
            work_item_type="Task",
            title=title,
            description="\n".join(desc_parts),
            assigned_to=assigned_to,
            state=None,
            priority=priority,
            area_path=project_key,
            tags=sorted({*(tags or []), "test-case", f"stlc:test-state:{normalized_state}"}),
        )
        return res

    def testcase_update(
        self,
        id: str,
        title: Optional[str] = None,
        steps: Optional[Sequence[Dict[str, str]]] = None,
        description: Optional[str] = None,
        priority: Any = None,
        assigned_to: Optional[str] = None,
        state: Optional[str] = None,
    ) -> Dict[str, Any]:
        normalized_state = state.strip().lower() if state else None
        if normalized_state is not None and normalized_state not in {"design", "ready"}:
            raise ValueError("Jira test case state must be Design or Ready")
        fields: Dict[str, Any] = {}
        if title:
            fields["summary"] = title
        if description is not None or steps is not None:
            existing_body = (
                str(self.get_issue(id, include_comments=False, max_field_chars=None).get("body") or "")
                if description is None or steps is None
                else ""
            )
            marker = re.search(r"(?mi)^\s*(?:#{1,6}\s*)?(?:Test )?Steps:?\s*$", existing_body)
            existing_description = existing_body[:marker.start()].rstrip() if marker else existing_body
            existing_steps = existing_body[marker.start():].strip() if marker else ""
            text = (description if description is not None else existing_description).strip()
            if steps is None:
                if existing_steps:
                    text = f"{text}\n\n{existing_steps}".strip()
            elif steps:
                lines = [f"{idx}. **Action**: {step.get('action', '')} | **Expected**: {step.get('expected', '')}" for idx, step in enumerate(steps, 1)]
                text = f"{text}\n\n### Steps:\n" + "\n".join(lines)
            fields["description"] = markdown_to_adf(text)
        if assigned_to:
            resolved = self.resolve_identity(assigned_to)
            fields["assignee"] = {"id": resolved["id"]}
        if priority:
            priority_names = {1: "Highest", 2: "High", 3: "Medium", 4: "Low"}
            fields["priority"] = {"name": priority_names.get(priority, "Medium")}

        if fields:
            self._request("PUT", f"/rest/api/3/issue/{id}", body={"fields": fields})
        if normalized_state is not None:
            current = self.get_issue(id, include_comments=False)
            labels = [
                tag.strip() for tag in str(current.get("tags") or "").split(",")
                if tag.strip() and not tag.strip().startswith("stlc:test-state:")
            ]
            self.update_issue(id, {"labels": [*labels, f"stlc:test-state:{normalized_state}"]})
        return {"updated": self.get_issue(id, include_comments=False)}

    def testresult_publish(
        self,
        outcome: str,
        test_case_id: str,
        test_point_id: Optional[str] = None,
        run_id: Optional[str] = None,
        run_name: str = "Agent Execution Run",
        plan_id: Optional[str] = None,
        duration_ms: Optional[int] = None,
        comment: Optional[str] = None,
        attachment_file_paths: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        clean_outcome = outcome.strip()
        if not clean_outcome:
            raise ValueError("outcome is required")
        label_value = re.sub(r"[^a-z0-9]+", "-", clean_outcome.lower()).strip("-")
        if not label_value:
            raise ValueError("outcome must contain a letter or number")
        evidence_paths = []
        for path in attachment_file_paths or []:
            resolved = self._resolve_tool_output_path(path)
            if not resolved.is_file():
                raise ValueError(f"Test evidence file does not exist: {path}")
            evidence_paths.append(resolved)
        current = self.get_issue(test_case_id, include_comments=False)
        labels = [
            tag.strip() for tag in str(current.get("tags") or "").split(",")
            if tag.strip()
            and not tag.strip().startswith("stlc:test-result:")
            and tag.strip().lower() not in {
                "test-pass", "test-passed", "test-fail", "test-failed",
                "test-blocked", "test-skip", "test-skipped",
            }
        ]
        self.update_issue(test_case_id, {"labels": [*labels, f"stlc:test-result:{label_value}"]})
        lines = [f"## Test result: {clean_outcome}", f"- Run: {run_name or 'Agent Execution Run'}"]
        if plan_id:
            lines.append(f"- Test plan: {plan_id}")
        if test_point_id:
            lines.append(f"- Test point: {test_point_id}")
        if duration_ms is not None:
            lines.append(f"- Duration: {duration_ms} ms")
        if comment:
            lines.extend(["", comment.strip()])
        created_comment = self.add_comment(test_case_id, "\n".join(lines))
        attached = 0
        warnings = []
        for resolved in evidence_paths:
            try:
                self.add_attachment(test_case_id, str(resolved))
                attached += 1
            except Exception as exc:
                warnings.append(f"Result recorded, but evidence {resolved.name} was not attached: {exc}")
        comment_id = created_comment.get("comment_id")
        if comment_id is None:
            warnings.append("Result comment was created without a returned comment ID; inspect it before retrying.")

        result = {
            "run_id": run_id or (f"jira-{comment_id}" if comment_id is not None else None),
            "result_id": test_case_id,
            "comment_id": comment_id,
            "outcome": clean_outcome,
            "attachments_added": attached,
        }
        if warnings:
            result["warnings"] = warnings
        return result

    def testcase_record_outcome(self, **kwargs: Any) -> Dict[str, Any]:
        test_case_id = str(kwargs["test_case_id"])
        result = self.testresult_publish(**kwargs)
        state_update = None
        if str(kwargs["outcome"]).strip().casefold() == "passed":
            state_update = self.testcase_update(test_case_id, state="Ready")
        return {
            "test_case_id": test_case_id,
            "result": result,
            "state_update": state_update,
        }

    def testresult_link_bug(self, run_id: str, result_id: str, bug_id: str) -> Dict[str, Any]:
        self.link_issues(source_key=result_id, target_key=bug_id, link_type="Relates")
        return {"run_id": run_id, "result_id": result_id, "bug_id": bug_id, "status": "success"}


    def publish_test_plan_artifact(
        self,
        work_item_id: str,
        file_path: str,
        plan_name: Optional[str] = None,
        suite_name: Optional[str] = None,
        plan_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        resolved_path = self._resolve_tool_output_path(file_path)
        resolved_path, payload = load_json_artifact(str(resolved_path))
        artifact = normalize_test_plan_artifact(payload)

        project_key = work_item_id.split("-")[0]
        summary = plan_name or f"Test Plan - {artifact['title']}"
        sections = [f"### Objective\n{artifact['objective']}"]
        if artifact["summary_markdown"]:
            sections.append(artifact["summary_markdown"])
        for heading, field in (
            ("In scope", "scope_in"),
            ("Out of scope", "scope_out"),
            ("Assumptions", "assumptions"),
            ("Risks", "risks"),
            ("Dependencies", "dependencies"),
            ("Entry criteria", "entry_criteria"),
            ("Exit criteria", "exit_criteria"),
        ):
            if artifact[field]:
                sections.append(
                    f"### {heading}\n" + "\n".join(f"- {value}" for value in artifact[field])
                )
        description = "\n\n".join(sections)
        selected_plan_id = plan_id or artifact.get("external_plan_id")
        if selected_plan_id:
            plan_key = str(selected_plan_id)
            self.update_issue(plan_key, {
                "summary": summary,
                "description": markdown_to_adf(description),
            })
            self.workitem_add_tags(plan_key, ["test-plan"])
            action = "updated"
        else:
            plan_res = self.create_issue(
                project_key=project_key,
                summary=summary,
                description=description,
                issue_type="Task",
            )
            plan_key = str(plan_res["key"])
            self.update_issue(plan_key, {"labels": ["test-plan"]})
            self.add_attachment(plan_key, str(resolved_path))
            self.link_issues(source_key=work_item_id, target_key=plan_key, link_type="Relates")
            action = "created"

        created_suites = []
        updated_suites = []
        reused_suites = []
        for suite in artifact["suites"]:
            name = suite_name if suite_name and len(artifact["suites"]) == 1 else suite["name"]
            if suite.get("external_suite_id"):
                updated_suites.append(self.testsuite_update(plan_key, suite["external_suite_id"], name))
            elif name == summary:
                reused_suites.append({"id": plan_key, "name": summary})
            else:
                created_suites.append(self.testsuite_create(plan_key, name))

        return {
            "work_item_id": work_item_id,
            "plan_issue_key": plan_key,
            "plan": {"id": plan_key, "name": summary},
            "plan_action": action,
            "created_suites": created_suites,
            "updated_suites": updated_suites,
            "reused_suites": reused_suites,
            "source_file_path": str(resolved_path),
            "planned_scenarios": sum(len(s.get("scenarios", [])) for s in artifact.get("suites", [])),
        }

    def publish_test_cases_from_artifact(
        self,
        work_item_id: str,
        file_path: str,
        plan_id: Optional[str] = None,
        suite_id: Optional[str] = None,
        state: str = "Design",
        tags_csv: Optional[str] = None,
    ) -> Dict[str, Any]:
        resolved_path = self._resolve_tool_output_path(file_path)
        resolved_path, payload = load_json_artifact(str(resolved_path))
        artifact = normalize_test_design_artifact(payload)
        
        project_key = work_item_id.split("-")[0]
        created_cases = []
        updated_cases = []
        tags = [t.strip() for t in tags_csv.split(",") if t.strip()] if tags_csv else []

        for suite in artifact.get("suites", []):
            for case in suite.get("test_cases", []):
                summary = f"[{case.get('id', 'TC')}] {case.get('title')}"
                
                desc_parts = [
                    f"### Purpose\n{case.get('purpose', 'N/A')}\n",
                    "### Preconditions\n" + "\n".join(f"- {p}" for p in case.get("preconditions", [])),
                ]
                if case.get("expected"):
                    desc_parts.append(
                        "\n### Expected results\n"
                        + "\n".join(f"- {value}" for value in case["expected"])
                    )
                
                desc_parts.append(f"\n*Generated automatically from validated designer artifact `{resolved_path.name}`.*")

                values = {
                    "title": summary,
                    "description": "\n".join(desc_parts),
                    "steps": case["steps"],
                    "priority": case.get("priority"),
                    "state": state,
                }
                existing_id = case.get("external_test_case_id")
                if existing_id:
                    case_key = str(existing_id)
                    updated_cases.append(self.testcase_update(case_key, **values)["updated"])
                else:
                    created = self.testcase_create(
                        **values,
                        project_key=project_key,
                        tags=sorted({*tags, *case.get("tags", [])}),
                    )["created"]
                    case_key = str(created["key"])
                    created_cases.append(created)
                    self.link_issues(source_key=work_item_id, target_key=case_key, link_type="Relates")
                    plan_or_suite = suite_id or plan_id
                    if plan_or_suite:
                        self.link_issues(source_key=plan_or_suite, target_key=case_key, link_type="Relates")

        return {
            "work_item_id": work_item_id,
            "source_file_path": str(resolved_path),
            "artifact_title": artifact["title"],
            "created_count": len(created_cases),
            "updated_count": len(updated_cases),
            "created_test_cases": created_cases,
            "updated_test_cases": updated_cases,
            "linked_plan_id": plan_id,
            "linked_suite_ids": [suite_id] if suite_id else [],
        }

    def defect_create_child(
        self,
        parent_work_item_id: str,
        title: str,
        description: str,
        assigned_to: Optional[str] = None,
        state: Optional[str] = None,
        priority: Optional[int] = None,
        tags: Optional[Sequence[str]] = None,
        area_path: Optional[str] = None,
        iteration_path: Optional[str] = None,
        relation_comment: Optional[str] = None,
    ) -> Dict[str, Any]:
        parent_key = str(parent_work_item_id)
        project_match = re.fullmatch(r"([A-Za-z][A-Za-z0-9_]*)-\d+", parent_key)
        res = self.workitem_create(
            work_item_type="Bug",
            title=title,
            description=description,
            assigned_to=assigned_to,
            state=state,
            priority=priority,
            tags=tags or ["stlc-defect"],
            area_path=area_path or (project_match.group(1) if project_match else None),
            iteration_path=iteration_path,
        )
        created_key = res["created"]["key"]
        self.workitem_link(
            source_id=created_key,
            target_id=parent_work_item_id,
            link_type="related",
            comment=relation_comment or "Defect linked to the originating work item.",
        )
        return {
            "created": res["created"],
            "relation": "Relates",
            "parent_work_item_id": parent_work_item_id,
        }

    def make_tools(self, *, read_only: bool = False) -> Dict[str, Any]:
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
            """Search Jira issues using criteria filters."""
            work_types = [t.strip() for t in work_item_types_csv.split(",")] if work_item_types_csv else None
            states = [s.strip() for s in states_csv.split(",")] if states_csv else None
            tags = [tag.strip() for tag in tags_csv.split(",")] if tags_csv else None
            projects = [p.strip() for p in area_paths_csv.split(",")] if area_paths_csv else None
            return self.search_issues(
                query=query,
                top=top,
                work_item_types=work_types,
                states=states,
                tags=tags,
                assigned_to=assigned_to,
                area_paths=projects,
            )

        @tool
        def work_get(
            id: str,
            include_comments: bool = True,
            comments_top: int = 30,
        ) -> Dict[str, Any]:
            """Get structural details and content of a specific Jira issue."""
            return self.get_issue(str(id), include_comments=include_comments, comments_top=comments_top)

        @tool
        def identity_resolve(identity: str) -> Dict[str, Any]:
            """Resolve a Jira user email or display name into accountId details."""
            return self.resolve_identity(identity)

        @tool
        def work_team_settings_get(team: str) -> Dict[str, Any]:
            """Retrieve settings configurations for a specific Jira workspace team project."""
            return self.teamsettings_get(team)

        @tool
        def work_current_iteration(team: str) -> Dict[str, Any]:
            """Lookup active sprint iteration details and timeframes in Jira."""
            return self.iteration_current(team)

        @tool
        def work_attachments_download(
            work_item_id: str,
            output_path: str,
        ) -> Dict[str, Any]:
            """Download attachments belonging to a Jira issue into a local directory."""
            return self.download_attachments(str(work_item_id), output_path)

        tools: Dict[str, Any] = {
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
            description: Optional[str] = None,
            assigned_to: Optional[str] = None,
            state: Optional[str] = None,
            priority: Optional[int] = None,
            tags_csv: Optional[str] = None,
            area_path: Optional[str] = None,
            iteration_path: Optional[str] = None,
        ) -> Dict[str, Any]:
            """Create a new Jira issue."""
            tags = [t.strip() for t in tags_csv.split(",")] if tags_csv else None
            return self.workitem_create(
                work_item_type=work_item_type,
                title=title,
                description=description,
                assigned_to=assigned_to,
                state=state,
                priority=priority,
                tags=tags,
                area_path=area_path,
                iteration_path=iteration_path,
            )

        @tool
        def work_update(
            id: str,
            state: Optional[str] = None,
            assigned_to: Optional[str] = None,
            priority: Optional[int] = None,
        ) -> Dict[str, Any]:
            """Update state, assignee, or priority on an existing Jira issue."""
            return self.workitem_update_fields(str(id), state=state, assigned_to=assigned_to, priority=priority)

        @tool
        def work_comment_add(id: str, comment: str) -> Dict[str, Any]:
            """Add a comment to a Jira issue."""
            return self.workitem_add_comment(str(id), comment)

        @tool
        def work_tags_add(id: str, tags_csv: str) -> Dict[str, Any]:
            """Add tags/labels to an existing Jira issue."""
            tags = [t.strip() for t in tags_csv.split(",")] if tags_csv else []
            return self.workitem_add_tags(str(id), tags)

        @tool
        def work_link(
            source_id: str,
            target_id: str,
            link_type: str,
            comment: Optional[str] = None,
        ) -> Dict[str, Any]:
            """Link two Jira issues together."""
            return self.workitem_link(str(source_id), str(target_id), link_type=link_type, comment=comment)

        @tool
        def defect_create_child(
            parent_work_item_id: str,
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
            """Create a Jira Bug and link it to the originating work item."""
            tags = [t.strip() for t in tags_csv.split(",")] if tags_csv else None
            return self.defect_create_child(
                parent_work_item_id=str(parent_work_item_id),
                title=title,
                description=description,
                assigned_to=assigned_to,
                state=state,
                priority=priority,
                tags=tags,
                area_path=area_path,
                iteration_path=iteration_path,
                relation_comment=relation_comment,
            )

        @tool
        def artifact_upload(file_path: str) -> Dict[str, Any]:
            """Upload an artifact file."""
            return self.attachment_upload(file_path)

        @tool
        def work_attachment_add(
            id: str,
            attachment_url: str,
            comment: Optional[str] = None,
        ) -> Dict[str, Any]:
            """Attach a file to a Jira issue."""
            return self.workitem_attach(str(id), attachment_url, comment=comment)

        @tool
        def test_plan_list(top: int = 100) -> Dict[str, Any]:
            """List test plans in Jira."""
            return self.testplan_list(top=top)

        @tool
        def test_plan_create(
            name: str,
            area_path: Optional[str] = None,
            iteration: Optional[str] = None,
        ) -> Dict[str, Any]:
            """Create a test plan task issue in Jira."""
            return self.testplan_create(name, area_path=area_path, iteration=iteration)

        @tool
        def test_plan_update(
            plan_id: str,
            name: Optional[str] = None,
            area_path: Optional[str] = None,
            iteration: Optional[str] = None,
        ) -> Dict[str, Any]:
            """Update a test plan in Jira."""
            return self.testplan_update(str(plan_id), name=name, area_path=area_path, iteration=iteration)

        @tool
        def test_suite_create(
            plan_id: str,
            name: str,
            suite_type: str = "StaticTestSuite",
            parent_suite_id: Optional[str] = None,
        ) -> Dict[str, Any]:
            """Create a test suite under a test plan in Jira."""
            return self.testsuite_create(
                str(plan_id),
                name=name,
                suite_type=suite_type,
                parent_suite_id=str(parent_suite_id) if parent_suite_id is not None else None,
            )

        @tool
        def test_suite_update(
            plan_id: str,
            suite_id: str,
            name: Optional[str] = None,
        ) -> Dict[str, Any]:
            """Update a test suite in Jira."""
            return self.testsuite_update(str(plan_id), str(suite_id), name=name)

        @tool
        def test_case_add_to_suite(
            plan_id: str,
            suite_id: str,
            test_case_id: str,
        ) -> Dict[str, Any]:
            """Add a test case to a test suite in Jira."""
            return self.testcase_add_to_suite(str(plan_id), str(suite_id), str(test_case_id))

        @tool
        def test_case_create(
            title: str,
            steps: Optional[Sequence[Dict[str, str]]] = None,
            description: Optional[str] = None,
            priority: Any = None,
            assigned_to: Optional[str] = None,
            state: Optional[str] = "Design",
            tags_csv: Optional[str] = None,
        ) -> Dict[str, Any]:
            """Create a test case issue in Jira."""
            tags = [t.strip() for t in tags_csv.split(",")] if tags_csv else None
            return self.testcase_create(
                title=title,
                steps=steps,
                description=description,
                priority=priority,
                assigned_to=assigned_to,
                state=state,
                tags=tags,
            )

        @tool
        def test_case_update(
            id: str,
            title: Optional[str] = None,
            steps: Optional[Sequence[Dict[str, str]]] = None,
            description: Optional[str] = None,
            priority: Any = None,
            assigned_to: Optional[str] = None,
            state: Optional[str] = None,
        ) -> Dict[str, Any]:
            """Update properties or steps on a Jira test case."""
            return self.testcase_update(
                str(id),
                title=title,
                steps=steps,
                description=description,
                priority=priority,
                assigned_to=assigned_to,
                state=state,
            )

        @tool
        def test_plan_publish_artifact(
            work_item_id: str,
            file_path: str,
            plan_name: Optional[str] = None,
            suite_name: Optional[str] = None,
            plan_id: Optional[str] = None,
        ) -> Dict[str, Any]:
            """Publish a test plan JSON artifact to Jira."""
            return self.publish_test_plan_artifact(
                str(work_item_id), file_path, plan_name, suite_name, plan_id
            )

        @tool
        def test_cases_publish_artifact(
            work_item_id: str,
            file_path: str,
            plan_id: Optional[str] = None,
            suite_id: Optional[str] = None,
            state: str = "Design",
            tags_csv: Optional[str] = None,
        ) -> Dict[str, Any]:
            """Publish test cases from a designer artifact to Jira."""
            return self.publish_test_cases_from_artifact(
                str(work_item_id),
                file_path,
                str(plan_id) if plan_id is not None else None,
                str(suite_id) if suite_id is not None else None,
                state=state,
                tags_csv=tags_csv,
            )

        @tool
        def test_result_publish(
            outcome: str,
            test_case_id: str,
            test_point_id: Optional[str] = None,
            run_id: Optional[str] = None,
            run_name: Optional[str] = None,
            plan_id: Optional[str] = None,
            duration_ms: Optional[int] = None,
            comment: Optional[str] = None,
            attachment_paths_csv: Optional[str] = None,
        ) -> Dict[str, Any]:
            """Publish a test execution outcome (Pass/Fail) to Jira."""
            paths = [p.strip() for p in attachment_paths_csv.split(",")] if attachment_paths_csv else None
            return self.testresult_publish(
                outcome=outcome,
                test_case_id=str(test_case_id),
                test_point_id=str(test_point_id) if test_point_id is not None else None,
                run_id=str(run_id) if run_id is not None else None,
                run_name=run_name or "Agent Execution Run",
                plan_id=str(plan_id) if plan_id is not None else None,
                duration_ms=duration_ms,
                comment=comment,
                attachment_file_paths=paths,
            )

        @tool
        def test_case_record_outcome(
            test_case_id: str,
            outcome: str,
            test_point_id: Optional[str] = None,
            run_id: Optional[str] = None,
            run_name: Optional[str] = None,
            plan_id: Optional[str] = None,
            duration_ms: Optional[int] = None,
            comment: Optional[str] = None,
            attachment_paths_csv: Optional[str] = None,
        ) -> Dict[str, Any]:
            """Record a test outcome and promote passed test case."""
            paths = [p.strip() for p in attachment_paths_csv.split(",")] if attachment_paths_csv else None
            return self.testcase_record_outcome(
                outcome=outcome,
                test_case_id=str(test_case_id),
                test_point_id=str(test_point_id) if test_point_id is not None else None,
                run_id=str(run_id) if run_id is not None else None,
                run_name=run_name or "Agent Execution Run",
                plan_id=str(plan_id) if plan_id is not None else None,
                duration_ms=duration_ms,
                comment=comment,
                attachment_file_paths=paths,
            )

        @tool
        def test_result_link_defect(
            run_id: str,
            result_id: str,
            bug_id: str,
        ) -> Dict[str, Any]:
            """Link a test result run to a defect/bug in Jira."""
            return self.testresult_link_bug(str(run_id), str(result_id), str(bug_id))

        tools.update(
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
        return tools
