"""Typed failures shared by the automation worker and its RPC client."""


class AutomationError(ValueError):
    def __init__(self, message, code='automation_error'):
        super().__init__(message)
        self.code = code


class AutomationPreconditionError(AutomationError):
    """The requested action has not started and can be corrected or retried."""

    def __init__(self, message):
        super().__init__(message, 'automation_precondition')
