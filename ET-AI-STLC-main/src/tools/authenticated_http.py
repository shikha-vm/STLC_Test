"""HTTPS requests whose credentials stay on the original origin."""

from __future__ import annotations

from typing import Any, Callable
from urllib import error, parse, request

import requests


def https_origin(url: str) -> tuple[str, str, int]:
    try:
        parts = parse.urlsplit(url)
        if (
            parts.scheme != "https"
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
            or parts.fragment
            or any(ord(char) <= 32 or ord(char) == 127 for char in url)
        ):
            raise ValueError
        port = parts.port
        return parts.scheme, parts.hostname.lower(), 443 if port is None else port
    except ValueError as exc:
        raise ValueError(
            "Authenticated HTTP clients require an HTTPS URL with a host, "
            "without user information, whitespace, or a fragment."
        ) from exc


class _SameOriginHTTPSRedirectHandler(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            same_origin = https_origin(req.full_url) == https_origin(newurl)
        except ValueError:
            same_origin = False
        if not same_origin:
            raise error.HTTPError(
                req.full_url,
                code,
                "Refusing authenticated redirect outside the original HTTPS origin",
                headers,
                fp,
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def open_authenticated_request(
    req: request.Request,
    *,
    timeout: float,
    opener: Callable[..., Any] | None = None,
) -> Any:
    """Open HTTPS with same-origin redirects only.

    An injected opener is a trusted transport hook and must enforce the same
    redirect policy. The initial URL is validated even for injected transports.
    No process-global urllib opener is installed or reused.
    """
    https_origin(req.full_url)
    if opener is None:
        opener = request.build_opener(_SameOriginHTTPSRedirectHandler()).open
    return opener(req, timeout=timeout)


class SameOriginHTTPSession(requests.Session):
    """Keep Requests authentication and uploaded bodies on one HTTPS origin."""

    def send(self, request, **kwargs):
        https_origin(request.url)
        return super().send(request, **kwargs)

    def get_redirect_target(self, response):
        target = super().get_redirect_target(response)
        if target is not None:
            try:
                same_origin = https_origin(response.url) == https_origin(parse.urljoin(response.url, target))
            except ValueError:
                same_origin = False
            if not same_origin:
                response.close()
                raise requests.HTTPError(
                    "Refusing authenticated redirect outside the original HTTPS origin", response=response,
                )
        return target
