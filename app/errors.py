"""The one error body every non-2xx response carries, and the handlers that produce it."""

import enum
import logging
from collections.abc import Mapping
from datetime import date
from http import HTTPStatus
from typing import Any

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError, ResponseValidationError
from fastapi.requests import Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy.exc import DBAPIError, IntegrityError, OperationalError
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.db import LOCK_CONFLICT_DETAIL, RETRYABLE_LOCK_ERRORS

logger = logging.getLogger(__name__)

INTERNAL_MESSAGE = "Something went wrong on our side."
VALIDATION_MESSAGE = "The request is not valid."


class ErrorCode(enum.StrEnum):
    """What went wrong, in a form a client can branch on.

    Append-only within `/v1`: new codes and new fields do not break clients. A client treats
    an unknown code as the generic code for its status, and never parses `message`.
    Removals and renames need `/v2`."""

    BAD_REQUEST = "bad_request"
    UNAUTHORIZED = "unauthorized"
    NOT_FOUND = "not_found"
    ROUTE_NOT_FOUND = "route_not_found"
    METHOD_NOT_ALLOWED = "method_not_allowed"
    CONFLICT = "conflict"
    PAYLOAD_TOO_LARGE = "payload_too_large"
    INVALID_REQUEST = "invalid_request"
    INTERNAL = "internal"
    INVALID_CURSOR = "invalid_cursor"
    LOCKED = "locked"
    ALREADY_EXISTS = "already_exists"
    UNKNOWN_REFERENCE = "unknown_reference"
    BALANCE_CONFLICT = "balance_conflict"
    FILE_VOIDED = "file_voided"
    IMPORT_BUSY = "import_busy"
    IMPORT_CHANGED = "import_changed"
    CATEGORY_IN_USE = "category_in_use"
    PERIOD_CLOSED = "period_closed"
    PERIOD_NOT_PLANNED = "period_not_planned"
    PERIOD_OUT_OF_ORDER = "period_out_of_order"
    SPLIT_REMAINDER_PROTECTED = "split_remainder_protected"
    CSV_FORMAT = "csv_format"
    CSV_ENCODING = "csv_encoding"
    CSV_EMPTY = "csv_empty"
    CSV_UNSUPPORTED_ACCOUNT = "csv_unsupported_account"
    IDEMPOTENCY_KEY_REUSED = "idempotency_key_reused"
    ALLOCATION_IMBALANCE = "allocation_imbalance"
    CATEGORY_INACTIVE = "category_inactive"
    TRANSACTION_SPLIT = "transaction_split"
    TRANSFER_MATCHED = "transfer_matched"
    STATEMENT_FORMAT = "statement_format"
    STATEMENT_CHAIN = "statement_chain"
    STATEMENT_CHANGED = "statement_changed"


GENERIC_CODES: Mapping[int, ErrorCode] = {
    400: ErrorCode.BAD_REQUEST,
    401: ErrorCode.UNAUTHORIZED,
    404: ErrorCode.NOT_FOUND,
    405: ErrorCode.METHOD_NOT_ALLOWED,
    409: ErrorCode.CONFLICT,
    413: ErrorCode.PAYLOAD_TOO_LARGE,
    422: ErrorCode.INVALID_REQUEST,
    500: ErrorCode.INTERNAL,
}


def generic_code(status: int) -> ErrorCode:
    """The generic code for a status; any other 4xx is `bad_request`, any other 5xx `internal`."""
    code = GENERIC_CODES.get(status)
    if code is not None:
        return code
    return ErrorCode.INTERNAL if status >= 500 else ErrorCode.BAD_REQUEST


class ValidationIssue(BaseModel):
    """One field at fault: where it is (`body`, `query`, `path` or `header` first), and why."""

    loc: list[str | int]
    msg: str
    type: str


class BalanceConflictItem(BaseModel):
    """One day where the file's opening balance disagrees with the stored chain."""

    booked_on: date
    expected_before_cents: int
    actual_before_cents: int


class BalanceConflict(BaseModel):
    """What an import rejected for disagreeing with stored rows carries: a message and the days."""

    message: str
    conflicts: list[BalanceConflictItem]


class BalanceConflictDetails(BaseModel):
    """The days where a file's opening balance disagrees with the stored chain."""

    conflicts: list[BalanceConflictItem]


class AllocationImbalanceDetails(BaseModel):
    """How far a budget period's allocations are from its expected income."""

    expected_income_cents: int
    allocated_cents: int
    difference_cents: int


class StatementChainDetails(BaseModel):
    """Where a statement's balance disagrees with its stored neighbour: the neighbour's
    `volgnummer` and statement date, and the balance the chain expects and the one the
    statement carries."""

    neighbour_volgnummer: int
    neighbour_statement_date: date
    expected_balance_cents: int
    actual_balance_cents: int


ErrorDetails = (
    list[ValidationIssue]
    | BalanceConflictDetails
    | AllocationImbalanceDetails
    | StatementChainDetails
    | None
)


class ErrorBody(BaseModel):
    """The error: a code to branch on, a message for a person, and typed details.

    `details` is always present. By `code`: `invalid_request`, `invalid_cursor` and
    `unknown_reference` carry a list of `ValidationIssue`; `balance_conflict` carries
    `BalanceConflictDetails`; `allocation_imbalance` carries `AllocationImbalanceDetails`;
    `already_exists` carries a `ValidationIssue` list when one field is to blame, otherwise null;
    `statement_chain` carries `StatementChainDetails`; every other code carries null.

    The codes: `bad_request`, `unauthorized`, `not_found`, `route_not_found`,
    `method_not_allowed`, `conflict`, `payload_too_large`, `invalid_request`, `internal`,
    `invalid_cursor`, `locked`, `already_exists`, `unknown_reference`, `balance_conflict`,
    `file_voided`, `import_busy`, `import_changed`, `category_in_use`, `period_closed`,
    `period_not_planned`, `period_out_of_order`, `split_remainder_protected`, `csv_format`,
    `csv_encoding`, `csv_empty`, `csv_unsupported_account`, `idempotency_key_reused`,
    `allocation_imbalance`, `category_inactive`, `transaction_split`, `transfer_matched`,
    `statement_format`, `statement_chain` and `statement_changed`."""

    code: ErrorCode
    message: str
    details: ErrorDetails


class ErrorResponse(BaseModel):
    """The body of every non-2xx response."""

    error: ErrorBody


class ApiError(Exception):
    """An error with its final status and code; the handler answers it as the envelope."""

    def __init__(
        self,
        status: int,
        code: ErrorCode,
        message: str,
        details: ErrorDetails = None,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        """Keeps everything the response needs."""
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details
        self.headers = headers


def issue(loc: list[str | int], msg: str, type_: str = "value_error") -> ValidationIssue:
    """A validation issue for a field a route checked itself."""
    return ValidationIssue(loc=loc, msg=msg, type=type_)


def not_found(message: str) -> ApiError:
    """A missing entity: 404 `not_found`."""
    return ApiError(404, ErrorCode.NOT_FOUND, message)


def conflict(message: str, code: ErrorCode = ErrorCode.CONFLICT) -> ApiError:
    """The request clashes with stored state: 409, `conflict` unless a specific code fits."""
    return ApiError(409, code, message)


def invalid(message: str, *loc: str | int) -> ApiError:
    """A route-level 422: `invalid_request` with one issue naming the field at `loc`."""
    return ApiError(422, ErrorCode.INVALID_REQUEST, message, [issue(list(loc), message)])


def already_exists(message: str, field: str | None = None) -> ApiError:
    """A unique name, IBAN or row is taken; `field` is the body field to blame, if one is."""
    details = None if field is None else [issue(["body", field], message, "already_exists")]
    return ApiError(409, ErrorCode.ALREADY_EXISTS, message, details)


def unknown_reference(message: str, field: str) -> ApiError:
    """The body names an id that does not exist: 422, with the field in `details`."""
    return ApiError(
        422, ErrorCode.UNKNOWN_REFERENCE, message, [issue(["body", field], message, "unknown_id")]
    )


def constraint_of(exc: IntegrityError) -> str:
    """The name of the constraint a database error violated, or an empty string."""
    return str(getattr(getattr(exc.orig, "diag", None), "constraint_name", None) or "")


COMPATIBILITY_RULE = (
    "`ErrorCode` is append-only within `/v1`: new codes and new fields do not break clients. "
    "A client treats an unknown code as the generic code for its status, and never parses "
    "`message`. Removals and renames need `/v2`."
)

_DESCRIPTIONS = {
    400: "The request is malformed.",
    404: "The entity does not exist.",
    409: "The request clashes with stored state, or another request holds the data (`locked`).",
    413: "The upload is too large.",
    422: "The request is invalid or cannot be carried out as asked.",
}
_LOCKED = "Another request holds the data; retrying soon is right (`locked`)."


def errors(
    *statuses: int,
    descriptions: Mapping[int, str] | None = None,
    write: bool = False,
    takes_input: bool = True,
) -> dict[int | str, dict[str, Any]]:
    """The `responses=` of a route: each status is documented as an `ErrorResponse`.

    422 is declared only when the route takes input (a body, a path or a query parameter),
    and a writing route always declares the lock-timeout 409. The 401 every route has is
    declared once, on the `/v1` router."""
    wanted = {status for status in statuses if status != 422 or takes_input}
    if write:
        wanted.add(409)
    described = {**_DESCRIPTIONS, **(descriptions or {})}
    responses: dict[int | str, dict[str, Any]] = {}
    for status in sorted(wanted):
        description = described.get(status, "An error.")
        if write and status == 409 and not (descriptions and 409 in descriptions):
            description = f"{_DESCRIPTIONS[409]} {_LOCKED}"
        responses[status] = {"model": ErrorResponse, "description": description}
    return responses


def error_response(
    status: int,
    code: ErrorCode,
    message: str,
    details: ErrorDetails = None,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    """The envelope as a response, always built through `ErrorResponse`."""
    body = ErrorResponse(error=ErrorBody(code=code, message=message, details=details))
    return JSONResponse(
        status_code=status,
        content=body.model_dump(mode="json"),
        headers=None if headers is None else dict(headers),
    )


async def api_error_handler(request: Request, exc: ApiError) -> JSONResponse:
    """An `ApiError` answers with its own fields, its headers forwarded."""
    return error_response(exc.status, exc.code, exc.message, exc.details, exc.headers)


async def http_error_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    """A Starlette or FastAPI `HTTPException` answers with the generic code for its status.

    Routing raises Starlette's own class, so a 404 of that exact type is an unknown path."""
    code = generic_code(exc.status_code)
    if type(exc) is StarletteHTTPException and exc.status_code == 404:
        code = ErrorCode.ROUTE_NOT_FOUND
    message = exc.detail if isinstance(exc.detail, str) else _phrase(exc.status_code)
    return error_response(exc.status_code, code, message, None, exc.headers)


async def validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    """A request that fails validation answers each issue as its `loc`, `msg` and `type` only."""
    issues = [
        ValidationIssue(loc=list(error["loc"]), msg=error["msg"], type=error["type"])
        for error in exc.errors()
    ]
    return error_response(422, ErrorCode.INVALID_REQUEST, VALIDATION_MESSAGE, issues)


async def lock_timeout_handler(request: Request, exc: OperationalError) -> JSONResponse:
    """A lock wait cut short, or lost to a deadlock, means another request holds the row: 409.

    Any other database error is not this handler's to answer, and goes on to the 500."""
    if getattr(exc.orig, "sqlstate", None) not in RETRYABLE_LOCK_ERRORS:
        raise exc
    return error_response(409, ErrorCode.LOCKED, LOCK_CONFLICT_DETAIL)


def log_unexpected(log: logging.Logger, message: str, exc: BaseException) -> None:
    """Logs an unexpected exception without any value of the file or the request.

    A database error carries its statement parameters and the driver's text, and a response
    validation error carries the offending inputs, so each is logged by type and a safe
    locator only (the SQLSTATE, or the error locations), without a traceback. Anything else
    keeps its traceback."""
    if isinstance(exc, DBAPIError):
        sqlstate = getattr(exc.orig, "sqlstate", None)
        log.error("%s: %s, sqlstate %s", message, type(exc).__name__, sqlstate)
    elif isinstance(exc, ResponseValidationError):
        locations = [".".join(str(part) for part in error["loc"]) for error in exc.errors()]
        log.error("%s: %s at %s", message, type(exc).__name__, ", ".join(locations))
    else:
        log.error(message, exc_info=exc)


async def unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
    """Anything else is a logged 500 with a fixed message, never the exception's text."""
    log_unexpected(logger, f"unhandled exception on {request.method} {request.url.path}", exc)
    return error_response(500, ErrorCode.INTERNAL, INTERNAL_MESSAGE)


def install_handlers(app: FastAPI) -> None:
    """Registers the five handlers, so no response leaves the app in another shape."""
    app.add_exception_handler(ApiError, api_error_handler)  # type: ignore[arg-type]
    app.add_exception_handler(StarletteHTTPException, http_error_handler)  # type: ignore[arg-type]
    app.add_exception_handler(RequestValidationError, validation_error_handler)  # type: ignore[arg-type]
    app.add_exception_handler(OperationalError, lock_timeout_handler)  # type: ignore[arg-type]
    app.add_exception_handler(Exception, unhandled_error_handler)


def _phrase(status: int) -> str:
    """The standard reason phrase for a status, for a message when the exception has none."""
    try:
        return HTTPStatus(status).phrase
    except ValueError:
        return "Error"
