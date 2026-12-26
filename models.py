from typing import Literal, Optional
from pydantic import BaseModel, ConfigDict, Field

WarningCode = Literal[
    "login_required",
    "not_found",
    "outdated",
    "injection",
    "partial",
    "other",
]

ErrorCode = Literal[
    "unsupported",
    "blocked",
    "not_found",
    "internal",
]

SliceKind = Literal["section", "table", "chart"]


class EngineError(Exception):
    """Structured error mapped directly to { error: { code, message } }."""

    def __init__(self, code: ErrorCode, message: str, status_code: int = 400) -> None:
        """Create a structured engine error with an agent-search/1 error code and HTTP status."""
        super().__init__(message)
        self.code: ErrorCode = code
        self.message = message
        self.status_code = status_code


class AccountInput(BaseModel):
    """Never log or repr credentials."""

    model_config = ConfigDict(extra="ignore")

    username: str = Field(default="", repr=False)
    password: str = Field(default="", repr=False)
    login_url: str = Field(default="", repr=False)
    cookie: str = Field(default="", repr=False)

    def __repr__(self) -> str:
        """Return a redacted representation so credentials are never printed in logs."""
        return "AccountInput([REDACTED])"

    def __str__(self) -> str:
        """Return a redacted string so credentials are never exposed in tracebacks."""
        return "AccountInput([REDACTED])"


class FreshnessInput(BaseModel):
    model_config = ConfigDict(extra="ignore")
    max_age_days: int = Field(..., gt=0)


class SourceInput(BaseModel):
    model_config = ConfigDict(extra="ignore")
    search_url: str


class WarningItem(BaseModel):
    code: WarningCode
    detail: str

    def clamped(self) -> "WarningItem":
        """Trim warning detail to the 300-character agent-search/1 wire limit."""
        detail = self.detail.strip()
        if len(detail) > 300:
            detail = detail[:297] + "..."
        return WarningItem(code=self.code, detail=detail)


# ---- /find ----

class FindRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    contract: str
    query: str
    role: Optional[str] = None
    freshness: Optional[FreshnessInput] = None
    source: Optional[SourceInput] = None
    account: Optional[AccountInput] = None


class FindResult(BaseModel):
    url: str
    title: str
    date: Optional[str] = None
    trust: float = Field(..., ge=0.0, le=1.0)
    why: str


class FindResponse(BaseModel):
    results: list[FindResult]


# ---- /inspect ----

class InspectRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    contract: str
    url: str
    query: str
    account: Optional[AccountInput] = None


class OutlineSlice(BaseModel):
    slice_id: str
    kind: SliceKind
    title: str
    tokens: int = Field(..., ge=0)


class InspectResponse(BaseModel):
    outline: list[OutlineSlice]
    warnings: list[WarningItem]


# ---- /open ----

class OpenRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    contract: str
    url: str
    slice_id: str
    account: Optional[AccountInput] = None


class OpenResponse(BaseModel):
    slice_id: str
    kind: SliceKind
    content: str
    date: Optional[str] = None
    warnings: list[WarningItem]


# ---- Error ----

class ErrorBody(BaseModel):
    code: ErrorCode
    message: str


class ErrorResponse(BaseModel):
    error: ErrorBody
