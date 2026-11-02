class AuthError(Exception):
    def __init__(self, message, *, status=400, code=None, field="", retry_after=0, expired=False):
        super().__init__(message)
        self.status = status
        self.code = code if code is not None else status
        self.data = {"field": field, "retry_after": retry_after, "expired": expired}
