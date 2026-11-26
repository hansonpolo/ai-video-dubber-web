class DubberError(Exception):
    """Base class for expected, user-actionable errors."""

    def __init__(self, message: str, *, stage: str | None = None, details: str | None = None):
        super().__init__(message)
        self.message = message
        self.stage = stage
        self.details = details


class MediaValidationError(DubberError):
    pass


class AdapterError(DubberError):
    pass


class SeparationError(DubberError):
    pass


class AlignmentError(DubberError):
    pass


class JobNotFoundError(DubberError):
    pass


class JobStateError(DubberError):
    pass


class JobCancelled(DubberError):
    pass
