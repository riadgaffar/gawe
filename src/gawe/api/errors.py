"""Errors the service raises. The HTTP layer maps each to a status code; messages are safe."""


class ApiError(Exception):
    status = 500
    code = "internal_error"
    # Where and why, never a submitted value (a settings proposal's failing fields, M30).
    details: list[dict[str, str]] | None = None

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class BadRequestError(ApiError):
    status = 422
    code = "bad_request"


class ForbiddenError(ApiError):
    status = 403
    code = "forbidden"


class NotFoundError(ApiError):
    """Also used for another tenant's resources, so existence is never revealed."""

    status = 404
    code = "not_found"


class ConflictError(ApiError):
    status = 409
    code = "conflict"


class RunFinishedConflict(ConflictError):
    """M39 D7: the run has ended or has a cancel registered, so its approval can't be decided."""

    code = "run_finished"


class UnauthorizedError(ApiError):
    status = 401
    code = "unauthorized"


class SignInRefusedError(ApiError):
    """M32: a sign-in that can't finish. Why is logged as a fixed code, never answered."""

    status = 401
    code = "sign_in_refused"

    def __init__(self, message: str, signout_url: str | None = None) -> None:
        super().__init__(message)
        # The provider's sign-out address for this refused person, or None. Never the reason.
        self.signout_url = signout_url


class TooManyRequestsError(ApiError):
    status = 429
    code = "too_many_requests"

    def __init__(self, message: str, retry_after: int) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class PeopleRefusedError(ApiError):
    """M33: a people change refused, answered with its code and nothing else (never an email or
    a name). `invite_pending` and `person_changed` are conflicts with what is already there;
    every other code is a request that can't be made as it stands."""

    CONFLICTS = frozenset({"invite_pending", "person_changed"})

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code
        self.status = 409 if code in self.CONFLICTS else 422


class PeopleUnavailableError(ApiError):
    """M33 D9: people are changed through the API in OIDC mode only. Every people route gives
    this one answer in token mode."""

    status = 404
    code = "people_need_oidc"

    def __init__(self) -> None:
        super().__init__("people are managed through the API only in OIDC mode")
