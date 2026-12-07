"""Use cases behind the API: register a contract, diff two specs, answer a question."""

import asyncio
import re
import time
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import structlog

from app import repository as repo
from app.consumers import Impact, endpoint_key, find_impacts, parse_consumers
from app.db import Pool
from app.diff.engine import Change, diff_specs
from app.notify import EmailSender, breaking_change_email
from app.rag.answer import Answer, AnswerError, AnswerGenerator, Source
from app.rag.chunking import change_chunks, endpoint_chunks
from app.rag.embeddings import Embedder
from app.specs import SpecError, load_openapi, spec_hash

log = structlog.get_logger()

SERVICE_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,99}$")


class NotFoundError(Exception):
    pass


def check_service_name(name: str) -> str:
    if not SERVICE_NAME.fullmatch(name):
        raise SpecError("service must be 1-100 chars of lowercase letters, digits, '.', '_' or '-'")
    return name


@dataclass
class Notification:
    consumer: str
    recipients: list[str]
    status: str  # sent | failed | skipped
    error: str | None = None


@dataclass
class Registration:
    status: str  # created | unchanged
    service: str
    version: str
    version_id: UUID
    previous_version: str | None
    changes: list[Change] = field(default_factory=list)
    impacts: list[Impact] = field(default_factory=list)
    notifications: list[Notification] = field(default_factory=list)


@dataclass
class AlertSettings:
    default_email: str | None


class ContractService:
    def __init__(
        self,
        pool: Pool,
        embedder: Embedder,
        answers: AnswerGenerator,
        email: EmailSender | None,
        alerts: AlertSettings,
    ) -> None:
        self.pool, self.embedder, self.answers, self.email, self.alerts = (
            pool,
            embedder,
            answers,
            email,
            alerts,
        )
        self._tasks: set[asyncio.Task[None]] = set()
        self._index_locks: dict[str, asyncio.Lock] = {}

    # ---- POST /contracts -------------------------------------------------------------------------

    async def register(
        self,
        *,
        service: str,
        spec_raw: dict[str, Any] | str,
        version: str | None,
        git_sha: str | None,
        branch: str | None,
        consumers_raw: dict[str, Any] | str | None,
    ) -> Registration:
        check_service_name(service)
        spec = load_openapi(spec_raw)
        consumers = parse_consumers(consumers_raw) if consumers_raw is not None else None
        if consumers and consumers.service and consumers.service != service:
            raise SpecError(f"consumers.yaml is for '{consumers.service}', not '{service}'")
        h = spec_hash(spec)
        label = version or (git_sha[:12] if git_sha else None) or h[:12]

        async with self.pool.connection() as conn, conn.transaction():
            # Locks the service row: concurrent registrations for one service are serialized.
            await repo.upsert_and_lock_service(conn, service, consumers)
            row = await repo.get_service(conn, service)
            assert row is not None
            http_consumers: dict[str, list[str]] = row["http_consumers"] or {}

            latest = await repo.latest_version(conn, service)
            if latest and latest["spec_hash"] == h:
                return Registration("unchanged", service, latest["version"], latest["id"], latest["version"])

            changes = diff_specs(latest["spec"], spec).changes if latest else []
            impacts = find_impacts(changes, http_consumers)
            version_id = await repo.insert_version(conn, service, label, git_sha, branch, spec, h)
            await repo.insert_changes(
                conn, version_id, latest["id"] if latest else None, service, changes, impacts
            )

            producer_email = row["owner_email"]

        result = Registration(
            "created", service, label, version_id, latest["version"] if latest else None, changes, impacts
        )
        # After commit: building the /ask index (embeddings are slow on small CPUs) runs in the background,
        # and an email failure must never lose the registration.
        self.schedule_indexing(service, version_id)
        result.notifications = await self._alert(result, git_sha, producer_email)
        return result

    # ---- search index for /ask (background) ------------------------------------------------------

    def schedule_indexing(self, service: str, version_id: UUID) -> None:
        task = asyncio.create_task(self._index_safely(service, version_id))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def wait_for_indexing(self) -> None:
        """Waits until queued indexing has finished (bound it with asyncio.timeout)."""
        if self._tasks:
            await asyncio.wait(list(self._tasks))

    async def reindex_interrupted(self) -> None:
        """At startup: index latest versions whose indexing never finished (e.g. the process restarted)."""
        async with self.pool.connection() as conn:
            ids = await repo.unindexed_latest_versions(conn)
            for version_id in ids:
                row = await repo.get_version(conn, version_id)
                if row:
                    self.schedule_indexing(row["service"], version_id)

    async def _index_safely(self, service: str, version_id: UUID) -> None:
        lock = self._index_locks.setdefault(service, asyncio.Lock())
        async with lock:  # one indexing job per service at a time, in registration order
            try:
                await self.index_version(version_id)
            except Exception:  # noqa: BLE001 - logged; the registration itself is already stored
                log.exception("indexing failed", service=service, version_id=str(version_id))

    async def index_version(self, version_id: UUID) -> None:
        """Builds chunks for a stored version from the database: endpoint chunks (only if it is still the
        service's latest version) and one chunk per recorded change. Safe to run more than once."""
        async with self.pool.connection() as conn:
            v = await repo.get_version(conn, version_id)
            if v is None:
                return
            svc = await repo.get_service(conn, v["service"])
            rows = await repo.changes_for_version(conn, version_id)
        http_consumers: dict[str, list[str]] = (svc or {}).get("http_consumers") or {}
        changes = [
            Change(r["severity"], r["kind"], r["method"], r["path"], r["location"], r["message"])
            for r in rows
        ]
        impacted = {i: list(r["impacted_consumers"]) for i, r in enumerate(rows) if r["impacted_consumers"]}
        ep_chunks = endpoint_chunks(
            v["service"], v["version"], v["spec"], consumers_by_endpoint(http_consumers)
        )
        ch_chunks = change_chunks(v["service"], v["version"], v["git_sha"], changes, impacted)

        started = time.perf_counter()
        embeddings = await self.embedder.embed_passages([c.content for c in [*ep_chunks, *ch_chunks]])

        async with self.pool.connection() as conn, conn.transaction():
            await repo.upsert_and_lock_service(conn, v["service"], None)
            latest = await repo.latest_version(conn, v["service"])
            if latest and latest["id"] == version_id:
                await repo.replace_endpoint_chunks(
                    conn, v["service"], version_id, ep_chunks, embeddings[: len(ep_chunks)]
                )
            await repo.delete_change_chunks(conn, version_id)
            await repo.insert_chunks(conn, v["service"], version_id, ch_chunks, embeddings[len(ep_chunks) :])
        log.info(
            "search index updated",
            service=v["service"],
            version=v["version"],
            chunks=len(ep_chunks) + len(ch_chunks),
            seconds=round(time.perf_counter() - started, 1),
        )

    async def _alert(
        self, reg: Registration, git_sha: str | None, producer_email: str | None
    ) -> list[Notification]:
        by_consumer: dict[str, list[Change]] = {}
        for i in reg.impacts:
            change = reg.changes[i.change_index]
            if change.severity == "breaking":
                by_consumer.setdefault(i.consumer, []).append(change)
        sent: list[Notification] = []
        for consumer, changes in sorted(by_consumer.items()):
            async with self.pool.connection() as conn:
                row = await repo.get_service(conn, consumer)
            to = [row["owner_email"]] if row and row["owner_email"] else []
            if not to and self.alerts.default_email:
                to = [self.alerts.default_email]
            cc = [producer_email] if producer_email and producer_email not in to else []
            email = breaking_change_email(
                producer=reg.service,
                version=reg.version,
                git_sha=git_sha,
                consumer=consumer,
                changes=changes,
                to=to,
                cc=cc,
            )
            if not to:
                n = Notification(
                    consumer, [], "skipped", "no owner_email for consumer and no ALERT_DEFAULT_EMAIL"
                )
            elif self.email is None:
                n = Notification(consumer, to + cc, "skipped", "SMTP is not configured")
            else:
                try:
                    await self.email.send(email)
                    n = Notification(consumer, to + cc, "sent")
                except Exception as exc:  # noqa: BLE001 - any SMTP failure is recorded, not raised
                    n = Notification(consumer, to + cc, "failed", f"{type(exc).__name__}: {exc}"[:500])
            log.info("breaking change alert", consumer=consumer, status=n.status, error=n.error)
            async with self.pool.connection() as conn:
                await repo.insert_notification(
                    conn, reg.version_id, consumer, n.recipients, email.subject, email.body, n.status, n.error
                )
            sent.append(n)
        return sent

    # ---- POST /diff ------------------------------------------------------------------------------

    async def diff(
        self,
        *,
        old_raw: dict[str, Any] | str | None,
        new_raw: dict[str, Any] | str,
        service: str | None,
        consumers_raw: dict[str, Any] | str | None,
    ) -> tuple[list[Change], list[Impact], str | None]:
        """Compares two specs without storing anything. With `service` and no old spec, compares the new spec
        against that service's latest registered contract (a CI pre-merge check)."""
        new = load_openapi(new_raw)
        http_consumers: dict[str, list[str]] = {}
        base_version: str | None = None
        if old_raw is not None:
            old = load_openapi(old_raw)
        elif service:
            check_service_name(service)
            async with self.pool.connection() as conn:
                latest = await repo.latest_version(conn, service)
                row = await repo.get_service(conn, service)
            if latest is None:
                raise NotFoundError(f"service '{service}' has no registered contract")
            old, base_version = latest["spec"], latest["version"]
            http_consumers = (row or {}).get("http_consumers") or {}
        else:
            raise SpecError("send oldSpec, or service to compare against its latest registered contract")
        if consumers_raw is not None:
            http_consumers = parse_consumers(consumers_raw).http_consumers
        changes = diff_specs(old, new).changes
        return changes, find_impacts(changes, http_consumers), base_version

    # ---- POST /ask -------------------------------------------------------------------------------

    async def ask(
        self, question: str, service: str | None, k: int
    ) -> tuple[list[Source], Answer | None, str | None]:
        if service:
            check_service_name(service)
        embedding = await self.embedder.embed_query(question)
        async with self.pool.connection() as conn:
            rows = await repo.search_chunks(conn, question, embedding, service, k)
        sources = [
            Source(
                r["service"],
                r["version"],
                r["kind"],
                r["endpoint"],
                r["title"],
                r["content"],
                float(r["score"]),
            )
            for r in rows
        ]
        if not sources:
            return sources, None, "No registered contracts match the question"
        try:
            return sources, await self.answers.answer(question, sources), None
        except AnswerError as exc:
            log.warning("answer generation failed", error=str(exc))
            return sources, None, str(exc)


def consumers_by_endpoint(http_consumers: dict[str, list[str]]) -> dict[str, list[str]]:
    uses: dict[str, set[str]] = {}
    for consumer, endpoints in http_consumers.items():
        for e in endpoints or []:
            key = endpoint_key(e)
            if key:
                uses.setdefault(key, set()).add(consumer)
    return {k: sorted(v) for k, v in uses.items()}
