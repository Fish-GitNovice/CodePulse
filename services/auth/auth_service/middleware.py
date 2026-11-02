from django.core.exceptions import DisallowedHost
from django.http import JsonResponse


class ResponsePolicy:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        try:
            request.get_host()
            size = int(request.META.get("CONTENT_LENGTH") or 0)
            from .profiles import MAX_PROFILE_BODY
            limit = MAX_PROFILE_BODY if request.path == "/v2/plugin/profile/update" else 16384
            if size < 0 or size > limit:
                response = JsonResponse({"code": 413, "msg": "请求内容过大。", "data": {}}, status=413)
            else:
                response = self.get_response(request)
        except (DisallowedHost, ValueError):
            response = JsonResponse({"code": 400, "msg": "登录服务地址或请求无效。", "data": {}}, status=400)
        response["Cache-Control"] = "no-store"
        response["Referrer-Policy"] = "no-referrer"
        response["X-Content-Type-Options"] = "nosniff"
        response["X-Frame-Options"] = "DENY"
        response["Content-Security-Policy"] = (
            "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "font-src 'self'; img-src 'self' data:; connect-src 'self'; "
            "base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
        return response
