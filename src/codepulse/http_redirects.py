"""Origin boundary for HTTP integrations carrying credentials or session data."""
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, build_opener


def http_origin(url: str) -> tuple[str, str, int]:
    if "\\" in url or any(ord(c) < 33 or ord(c) == 127 for c in url):
        raise ValueError("invalid HTTP URL")
    parsed = urlsplit(url)
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or (parsed.port is not None and not 1 <= parsed.port <= 65535)):
        raise ValueError("invalid HTTP origin")
    return parsed.scheme, parsed.hostname.lower(), parsed.port or (443 if parsed.scheme == "https" else 80)


def same_http_origin(first: str, second: str) -> bool:
    try:
        return http_origin(first) == http_origin(second)
    except ValueError:
        return False


class SameOriginRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, new_url):
        if not same_http_origin(request.full_url, new_url):
            raise HTTPError(request.full_url, code, 'HTTP redirect to another origin is blocked', headers, fp)
        return super().redirect_request(request, fp, code, message, headers, new_url)


def open_authenticated(request, *, timeout):
    return build_opener(SameOriginRedirect()).open(request, timeout=timeout)
