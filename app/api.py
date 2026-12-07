"""HTTP layer: request/response models, auth, routes. JSON is camelCase."""

import hmac
from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel

from app import repository as repo
from app.consumers import Impact
from app.diff.engine import Change
from app.service import ContractService, NotFoundError, check_service_name


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, details: Any = None) -> None:
        super().__init__(message)
        self.status, self.code, self.message, self.details = status, code, message, details


class Model(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, serialize_by_alias=True)


# ---- models ----------------------------------------------------------------------------------------

SpecInput = dict[str, Any] | str


class RegisterContractRequest(Model):
    service: str = Field(examples=["shipment-service"])
    spec: SpecInput = Field(description="OpenAPI 3.x document, as a JSON object or YAML/JSON text")
    version: str | None = Field(
        default=None, max_length=100, description="Label, e.g. 1.4.0 or the CI pipeline id"
    )
    git_sha: str | None = Field(default=None, max_length=64)
    branch: str | None = Field(default=None, max_length=200)
    consumers: SpecInput | None = Field(default=None, description="The service's consumers.yaml")


class ChangeOut(Model):
    severity: Literal["breaking", "warning", "info"]
    kind: str
    endpoint: str | None
    location: str
    message: str
    impacted_consumers: list[str] = Field(default_factory=list)


class NotificationOut(Model):
    consumer: str
    recipients: list[str]
    status: str
    error: str | None = None


class Summary(Model):
    breaking: int
    warning: int
    info: int


class RegisterContractResponse(Model):
    status: Literal["created", "unchanged"]
    service: str
    version: str
    version_id: UUID
    previous_version: str | None
    has_breaking_changes: bool
    summary: Summary
    changes: list[ChangeOut]
    notifications: list[NotificationOut]
    search_index: Literal["updating", "current"] = Field(
        description="'updating' while /ask's index for this version is built in the background"
    )


class DiffRequest(Model):
    old_spec: SpecInput | None = None
    new_spec: SpecInput
    service: str | None = Field(default=None, description="Compare against this service's latest contract")
    consumers: SpecInput | None = None


class DiffResponse(Model):
    base_version: str | None
    has_breaking_changes: bool
    summary: Summary
    changes: list[ChangeOut]


class AskRequest(Model):
    question: str = Field(min_length=3, max_length=2000)
    service: str | None = None
    k: int = Field(default=8, ge=1, le=20)


class SourceOut(Model):
    index: int
    service: str
    version: str
    kind: str
    endpoint: str | None
    title: str
    content: str
    score: float


class CitationOut(Model):
    source_index: int
    cited_text: str


class AskResponse(Model):
    answer: str | None
    citations: list[CitationOut]
    sources: list[SourceOut]
    model: str | None = None
    answer_error: str | None = None


def _changes_out(changes: list[Change], impacts: list[Impact]) -> list[ChangeOut]:
    by_change: dict[int, list[str]] = {}
    for i in impacts:
        by_change.setdefault(i.change_index, []).append(i.consumer)
    return [
        ChangeOut(
            severity=c.severity,
            kind=c.kind,
            endpoint=c.endpoint,
            location=c.location,
            message=c.message,
            impacted_consumers=sorted(by_change.get(n, [])),
        )
        for n, c in enumerate(changes)
    ]


def _summary(changes: list[Change]) -> Summary:
    return Summary(
        breaking=sum(c.severity == "breaking" for c in changes),
        warning=sum(c.severity == "warning" for c in changes),
        info=sum(c.severity == "info" for c in changes),
    )


# ---- dependencies ----------------------------------------------------------------------------------


def get_service(request: Request) -> ContractService:
    return request.app.state.service  # type: ignore[no-any-return]


def require_token(request: Request, authorization: Annotated[str | None, Header()] = None) -> None:
    expected: str | None = request.app.state.settings.platform_api_token
    if not expected:
        return
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(token.encode(), expected.encode()):
        raise ApiError(401, "UNAUTHORIZED", "Missing or invalid bearer token")


Svc = Annotated[ContractService, Depends(get_service)]
router = APIRouter(dependencies=[Depends(require_token)])


# ---- routes ----------------------------------------------------------------------------------------


@router.post("/contracts", response_model=RegisterContractResponse, status_code=201)
async def register_contract(body: RegisterContractRequest, svc: Svc) -> RegisterContractResponse:
    """Stores a contract version sent by CI, diffs it against the previous one and alerts affected consumers.
    Re-sending the latest spec unchanged returns status=unchanged (idempotent CI retries)."""
    reg = await svc.register(
        service=body.service,
        spec_raw=body.spec,
        version=body.version,
        git_sha=body.git_sha,
        branch=body.branch,
        consumers_raw=body.consumers,
    )
    return RegisterContractResponse(
        status=reg.status,  # type: ignore[arg-type]
        service=reg.service,
        version=reg.version,
        version_id=reg.version_id,
        previous_version=reg.previous_version,
        has_breaking_changes=any(c.severity == "breaking" for c in reg.changes),
        summary=_summary(reg.changes),
        changes=_changes_out(reg.changes, reg.impacts),
        notifications=[NotificationOut(**vars(n)) for n in reg.notifications],
        search_index="updating" if reg.status == "created" else "current",
    )


@router.post("/diff", response_model=DiffResponse)
async def diff(body: DiffRequest, svc: Svc) -> DiffResponse:
    """Compares two specs with deterministic rules (no AI). Nothing is stored."""
    changes, impacts, base = await svc.diff(
        old_raw=body.old_spec, new_raw=body.new_spec, service=body.service, consumers_raw=body.consumers
    )
    return DiffResponse(
        base_version=base,
        has_breaking_changes=any(c.severity == "breaking" for c in changes),
        summary=_summary(changes),
        changes=_changes_out(changes, impacts),
    )


@router.post("/ask", response_model=AskResponse)
async def ask(body: AskRequest, svc: Svc) -> AskResponse:
    """Answers a question from the stored contracts and change history, citing its sources."""
    sources, answer, error = await svc.ask(body.question, body.service, body.k)
    return AskResponse(
        answer=answer.text if answer else None,
        citations=[
            CitationOut(source_index=c.source_index, cited_text=c.cited_text) for c in answer.citations
        ]
        if answer
        else [],
        sources=[SourceOut(index=i, **vars(s)) for i, s in enumerate(sources)],
        model=answer.model if answer else None,
        answer_error=error
        or (
            "Claude declined to answer this question" if answer and answer.stop_reason == "refusal" else None
        ),
    )


class ServiceOut(Model):
    name: str
    owner: str | None
    owner_email: str | None
    http_consumers: dict[str, list[str]]
    latest_version: str | None
    latest_registered_at: datetime | None


class VersionOut(Model):
    id: UUID
    version: str
    git_sha: str | None
    branch: str | None
    created_at: datetime
    breaking: int
    warnings: int


class HistoryChangeOut(Model):
    version: str
    git_sha: str | None
    severity: str
    kind: str
    endpoint: str | None
    location: str
    message: str
    impacted_consumers: list[str]
    created_at: datetime


@router.get("/services", response_model=list[ServiceOut])
async def list_services(svc: Svc) -> list[ServiceOut]:
    async with svc.pool.connection() as conn:
        rows = await repo.list_services(conn)
    return [ServiceOut(**{k: r[k] for k in ServiceOut.model_fields}) for r in rows]


async def _ensure_service(svc: ContractService, name: str) -> None:
    check_service_name(name)
    async with svc.pool.connection() as conn:
        if await repo.get_service(conn, name) is None:
            raise NotFoundError(f"service '{name}' is not registered")


@router.get("/services/{name}/versions", response_model=list[VersionOut])
async def list_versions(
    name: str, svc: Svc, limit: Annotated[int, Query(ge=1, le=200)] = 50
) -> list[VersionOut]:
    await _ensure_service(svc, name)
    async with svc.pool.connection() as conn:
        rows = await repo.list_versions(conn, name, limit)
    return [VersionOut(**r) for r in rows]


@router.get("/services/{name}/changes", response_model=list[HistoryChangeOut])
async def list_changes(
    name: str,
    svc: Svc,
    severity: Literal["breaking", "warning", "info"] | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> list[HistoryChangeOut]:
    await _ensure_service(svc, name)
    async with svc.pool.connection() as conn:
        rows = await repo.list_changes(conn, name, severity, limit)
    return [
        HistoryChangeOut(
            **{
                k: r[k]
                for k in ("version", "git_sha", "severity", "kind", "location", "message", "created_at")
            },
            endpoint=f"{r['method']} {r['path']}" if r["method"] and r["path"] else None,
            impacted_consumers=list(r["impacted_consumers"]),
        )
        for r in rows
    ]
