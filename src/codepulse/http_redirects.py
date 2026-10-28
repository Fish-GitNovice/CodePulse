"""Origin boundary for HTTP integrations carrying credentials or session data."""
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, build_opener


class SameOriginRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, new_url):
        def origin(url):
            parsed = urlsplit(url)
            if (parsed.scheme not in {'http', 'https'} or not parsed.hostname
                    or parsed.username is not None or parsed.password is not None
                    or (parsed.port is not None and not 1 <= parsed.port <= 65535)):
                raise ValueError('invalid integration redirect')
            port = parsed.port if parsed.port is not None else (443 if parsed.scheme == 'https' else 80)
            return parsed.scheme, parsed.hostname.lower(), port

        try:
            same_origin = origin(request.full_url) == origin(new_url)
        except ValueError:
            same_origin = False
        if not same_origin:
            raise HTTPError(request.full_url, code, 'HTTP redirect to another origin is blocked', headers, fp)
        return super().redirect_request(request, fp, code, message, headers, new_url)


def open_authenticated(request, *, timeout):
    return build_opener(SameOriginRedirect()).open(request, timeout=timeout)
