"""Bounded attachment downloads with destination and credential checks on every hop."""
from __future__ import annotations

from collections.abc import Callable
from urllib import error, parse, request

from src.security import SecurityPolicyError, configured_values, positive_int


def read_bounded_response(response, *, maximum: int | None = None) -> bytes:
    maximum = maximum if maximum is not None else positive_int("STLC_ATTACHMENT_MAX_BYTES", 64 * 1024 * 1024)
    length = getattr(response, "headers", {}).get("Content-Length")
    if length and (not length.isdecimal() or int(length) > maximum):
        raise SecurityPolicyError("Attachment exceeds maximum size or has an invalid length")
    data = response.read(maximum + 1)
    if len(data) > maximum:
        raise SecurityPolicyError("Attachment exceeds maximum size")
    return data


class AttachmentBudget:
    """Bound attempts and aggregate transfer/storage per attachment tool invocation."""

    def __init__(self, *, images_only: bool = False):
        self.maximum_attempts = positive_int("STLC_ATTACHMENT_MAX_FILES", 32)
        if images_only:
            self.maximum_attempts = min(self.maximum_attempts, positive_int("STLC_ATTACHMENT_MAX_IMAGES", 32))
        self.maximum_bytes = positive_int("STLC_ATTACHMENT_MAX_TOTAL_BYTES", 256 * 1024 * 1024)
        self.maximum_file_bytes = positive_int("STLC_ATTACHMENT_MAX_BYTES", 64 * 1024 * 1024)
        self.attempts = 0
        self.downloaded_bytes = 0
        self.stored_bytes = 0
        self.limited_count = 0
        self._exhausted = False

    def attempt(self) -> bool:
        if self._exhausted or self.attempts >= self.maximum_attempts or self.downloaded_bytes >= self.maximum_bytes:
            self.limited_count += 1
            return False
        self.attempts += 1
        return True

    def account(self, data: bytes, *, stored: bool = False) -> None:
        total = self.stored_bytes if stored else self.downloaded_bytes
        if len(data) > self.maximum_file_bytes or total + len(data) > self.maximum_bytes:
            self.limited_count += 1
            self._exhausted = True
            raise SecurityPolicyError("Attachment exceeds the invocation byte budget")
        if stored:
            self.stored_bytes += len(data)
        else:
            self.downloaded_bytes += len(data)


class AttachmentDownloader:
    def __init__(self, base_url: str, authorization: Callable[[], str], *, timeout: int = 60, refresh_authorization=None):
        self.base = parse.urlsplit(base_url.rstrip("/"))
        self.authorization = authorization
        self.refresh_authorization = refresh_authorization
        self.timeout = timeout
        self.maximum = positive_int("STLC_ATTACHMENT_MAX_BYTES", 64 * 1024 * 1024)
        self.allowed = configured_values("STLC_ALLOWED_ATTACHMENT_HOSTS")

    def _trusted(self, url: str) -> bool:
        value = parse.urlsplit(url)
        same_origin = (
            (value.scheme, value.hostname, value.port or 443)
            == (self.base.scheme, self.base.hostname, self.base.port or 443)
        )
        if not same_origin:
            return False
        base_path = self.base.path.rstrip("/")
        if base_path and not value.path.startswith(base_path + "/"):
            return False
        api_path = value.path[len(base_path):] if base_path else value.path
        path_parts = api_path.strip("/").lower().split("/")
        organization_attachment = path_parts[:3] == ["_apis", "wit", "attachments"]
        project_attachment = len(path_parts) >= 4 and path_parts[1:4] == [
            "_apis",
            "wit",
            "attachments",
        ]
        return organization_attachment or project_attachment

    def validate(self, url: str) -> None:
        value = parse.urlsplit(url)
        if value.scheme != "https" or not value.hostname or value.username or value.password or value.fragment:
            raise SecurityPolicyError("Attachment URL must be HTTPS without credentials or fragment")
        decoded_path = value.path
        for _ in range(4):
            decoded_path = parse.unquote(decoded_path)
        if "\\" in decoded_path or any(part in {".", ".."} for part in decoded_path.split("/")):
            raise SecurityPolicyError("Attachment URL contains an ambiguous path")
        if not self._trusted(url) and not (value.hostname.casefold() in self.allowed and (value.port or 443) == 443):
            raise SecurityPolicyError("Attachment destination is outside the configured service or STLC_ALLOWED_ATTACHMENT_HOSTS")

    def _request(self, url: str) -> request.Request:
        self.validate(url)
        req = request.Request(url, headers={"Accept": "application/octet-stream,image/*,application/json"})
        if self._trusted(url):
            # Unredirected headers cannot be copied to another origin by urllib.
            req.add_unredirected_header("Authorization", self.authorization())
        return req

    def download(self, url: str) -> bytes:
        downloader = self

        class Redirect(request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                # Construct a fresh request; never copy credential headers across hops.
                return downloader._request(newurl)

        opener = request.build_opener(Redirect())
        req = self._request(url)
        try:
            response = opener.open(req, timeout=self.timeout)
        except error.HTTPError as exc:
            if exc.code != 401 or not callable(self.refresh_authorization) or not self._trusted(exc.url):
                raise
            exc.close()
            self.refresh_authorization(req.get_header("Authorization"))
            response = opener.open(self._request(url), timeout=self.timeout)
        with response:
            self.validate(response.geturl())
            return read_bounded_response(response, maximum=self.maximum)
