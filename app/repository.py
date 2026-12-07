"""All SQL lives here. Functions take an open connection so callers control transactions."""

import json
from typing import Any
from uuid import UUID

from app.consumers import ConsumersFile, Impact
from app.db import Conn
from app.diff.engine import Change
from app.rag.chunking import ChunkIn
from app.rag.embeddings import to_pgvector


async def upsert_and_lock_service(conn: Conn, name: str, consumers: ConsumersFile | None) -> None:
    """Creates/updates the service and locks its row so registrations for one service run one at a time."""
    if consumers is None:
        await conn.execute("INSERT INTO services (name) VALUES (%s) ON CONFLICT (name) DO NOTHING", (name,))
    else:
        await conn.execute(
            """INSERT INTO services (name, owner, owner_email, http_consumers, event_consumers)
               VALUES (%s, %s, %s, %s, %s)
               ON CONFLICT (name) DO UPDATE SET
                 owner = EXCLUDED.owner, owner_email = EXCLUDED.owner_email,
                 http_consumers = EXCLUDED.http_consumers, event_consumers = EXCLUDED.event_consumers,
                 updated_at = now()""",
            (
                name,
                consumers.owner,
                str(consumers.owner_email) if consumers.owner_email else None,
                json.dumps(consumers.http_consumers),
                json.dumps(consumers.event_consumers),
            ),
        )
    await conn.execute("SELECT 1 FROM services WHERE name = %s FOR UPDATE", (name,))


async def get_service(conn: Conn, name: str) -> dict[str, Any] | None:
    cur = await conn.execute(
        """SELECT name, owner, owner_email, http_consumers, event_consumers, updated_at
             FROM services WHERE name = %s""",
        (name,),
    )
    return await cur.fetchone()


async def list_services(conn: Conn) -> list[dict[str, Any]]:
    cur = await conn.execute(
        """SELECT s.name, s.owner, s.owner_email, s.http_consumers,
                  v.version AS latest_version, v.created_at AS latest_registered_at
             FROM services s
             LEFT JOIN LATERAL (SELECT version, created_at FROM contract_versions
                                 WHERE service = s.name ORDER BY created_at DESC LIMIT 1) v ON true
            ORDER BY s.name"""
    )
    return await cur.fetchall()


async def latest_version(conn: Conn, service: str) -> dict[str, Any] | None:
    cur = await conn.execute(
        """SELECT id, version, git_sha, spec, spec_hash, created_at FROM contract_versions
            WHERE service = %s ORDER BY created_at DESC LIMIT 1""",
        (service,),
    )
    return await cur.fetchone()


async def get_version(conn: Conn, version_id: UUID) -> dict[str, Any] | None:
    cur = await conn.execute(
        "SELECT id, service, version, git_sha, spec FROM contract_versions WHERE id = %s", (version_id,)
    )
    return await cur.fetchone()


async def unindexed_latest_versions(conn: Conn) -> list[UUID]:
    """Latest version of each service that has no chunks yet (indexing was interrupted)."""
    cur = await conn.execute(
        """SELECT v.id FROM services s
             JOIN LATERAL (SELECT id FROM contract_versions WHERE service = s.name
                            ORDER BY created_at DESC LIMIT 1) v ON true
            WHERE NOT EXISTS (SELECT 1 FROM chunks c WHERE c.contract_version_id = v.id)"""
    )
    return [r["id"] for r in await cur.fetchall()]


async def list_versions(conn: Conn, service: str, limit: int) -> list[dict[str, Any]]:
    cur = await conn.execute(
        """SELECT v.id, v.version, v.git_sha, v.branch, v.created_at,
                  count(c.id) FILTER (WHERE c.severity = 'breaking') AS breaking,
                  count(c.id) FILTER (WHERE c.severity = 'warning') AS warnings
             FROM contract_versions v LEFT JOIN api_changes c ON c.contract_version_id = v.id
            WHERE v.service = %s GROUP BY v.id ORDER BY v.created_at DESC LIMIT %s""",
        (service, limit),
    )
    return await cur.fetchall()


async def insert_version(
    conn: Conn,
    service: str,
    version: str,
    git_sha: str | None,
    branch: str | None,
    spec: dict[str, Any],
    h: str,
) -> UUID:
    cur = await conn.execute(
        """INSERT INTO contract_versions (service, version, git_sha, branch, spec, spec_hash)
           VALUES (%s, %s, %s, %s, %s, %s) RETURNING id""",
        (service, version, git_sha, branch, json.dumps(spec), h),
    )
    row = await cur.fetchone()
    assert row is not None
    return row["id"]  # type: ignore[no-any-return]


async def insert_changes(
    conn: Conn,
    version_id: UUID,
    previous_id: UUID | None,
    service: str,
    changes: list[Change],
    impacts: list[Impact],
) -> None:
    for position, c in enumerate(changes):
        cur = await conn.execute(
            """INSERT INTO api_changes (contract_version_id, previous_version_id, service, severity, kind,
                                        method, path, location, message, position)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
            (
                version_id,
                previous_id,
                service,
                c.severity,
                c.kind,
                c.method,
                c.path,
                c.location,
                c.message,
                position,
            ),
        )
        row = await cur.fetchone()
        assert row is not None
        for impact in (i for i in impacts if i.change_index == position):
            await conn.execute(
                "INSERT INTO change_impacts (change_id, consumer, endpoint) VALUES (%s, %s, %s)",
                (row["id"], impact.consumer, impact.endpoint),
            )


async def changes_for_version(conn: Conn, version_id: UUID) -> list[dict[str, Any]]:
    cur = await conn.execute(
        """SELECT c.severity, c.kind, c.method, c.path, c.location, c.message,
                  coalesce(array_agg(i.consumer ORDER BY i.consumer)
                             FILTER (WHERE i.consumer IS NOT NULL), '{}') AS impacted_consumers
             FROM api_changes c LEFT JOIN change_impacts i ON i.change_id = c.id
            WHERE c.contract_version_id = %s GROUP BY c.id ORDER BY c.position""",
        (version_id,),
    )
    return await cur.fetchall()


async def list_changes(conn: Conn, service: str, severity: str | None, limit: int) -> list[dict[str, Any]]:
    cur = await conn.execute(
        """SELECT v.version, v.git_sha, c.severity, c.kind, c.method, c.path, c.location, c.message,
                  c.created_at,
                  coalesce(array_agg(i.consumer ORDER BY i.consumer)
                             FILTER (WHERE i.consumer IS NOT NULL), '{}') AS impacted_consumers
             FROM api_changes c
             JOIN contract_versions v ON v.id = c.contract_version_id
             LEFT JOIN change_impacts i ON i.change_id = c.id
            WHERE c.service = %s AND (%s::text IS NULL OR c.severity = %s)
            GROUP BY c.id, v.id ORDER BY c.created_at DESC, c.position LIMIT %s""",
        (service, severity, severity, limit),
    )
    return await cur.fetchall()


async def delete_change_chunks(conn: Conn, version_id: UUID) -> None:
    await conn.execute("DELETE FROM chunks WHERE contract_version_id = %s AND kind = 'change'", (version_id,))


async def replace_endpoint_chunks(
    conn: Conn, service: str, version_id: UUID, chunks: list[ChunkIn], embeddings: list[list[float]]
) -> None:
    """Endpoint chunks describe only the latest contract; change chunks are history and are kept."""
    await conn.execute("DELETE FROM chunks WHERE service = %s AND kind = 'endpoint'", (service,))
    await insert_chunks(conn, service, version_id, chunks, embeddings)


async def insert_chunks(
    conn: Conn, service: str, version_id: UUID, chunks: list[ChunkIn], embeddings: list[list[float]]
) -> None:
    async with conn.cursor() as cur:
        await cur.executemany(
            """INSERT INTO chunks (service, contract_version_id, kind, endpoint, title, content, embedding)
               VALUES (%s, %s, %s, %s, %s, %s, %s::vector)""",
            [
                (service, version_id, c.kind, c.endpoint, c.title, c.content, to_pgvector(e))
                for c, e in zip(chunks, embeddings, strict=True)
            ],
        )


async def search_chunks(
    conn: Conn, question: str, embedding: list[float], service: str | None, k: int
) -> list[dict[str, Any]]:
    """Hybrid search: vector similarity + full-text, merged with reciprocal rank fusion (RRF)."""
    cur = await conn.execute(
        """WITH vec AS (
             SELECT id, row_number() OVER (ORDER BY embedding <=> %(emb)s::vector) AS r
               FROM chunks WHERE (%(service)s::text IS NULL OR service = %(service)s)
              ORDER BY embedding <=> %(emb)s::vector LIMIT 20
           ), fts AS (
             SELECT id, row_number() OVER (ORDER BY ts_rank_cd(tsv, q) DESC) AS r
               FROM chunks, websearch_to_tsquery('english', %(q)s) q
              WHERE tsv @@ q AND (%(service)s::text IS NULL OR service = %(service)s)
              ORDER BY ts_rank_cd(tsv, q) DESC LIMIT 20
           )
           SELECT c.service, c.kind, c.endpoint, c.title, c.content, v.version,
                  coalesce(1.0 / (60 + vec.r), 0) + coalesce(1.0 / (60 + fts.r), 0) AS score
             FROM chunks c
             JOIN contract_versions v ON v.id = c.contract_version_id
             LEFT JOIN vec ON vec.id = c.id
             LEFT JOIN fts ON fts.id = c.id
            WHERE vec.id IS NOT NULL OR fts.id IS NOT NULL
            ORDER BY score DESC, c.created_at DESC
            LIMIT %(k)s""",
        {"emb": to_pgvector(embedding), "q": question, "service": service, "k": k},
    )
    return await cur.fetchall()


async def insert_notification(
    conn: Conn,
    version_id: UUID,
    consumer: str,
    recipients: list[str],
    subject: str,
    body: str,
    status: str,
    error: str | None,
) -> None:
    await conn.execute(
        """INSERT INTO notifications (contract_version_id, consumer, recipients, subject, body, status, error)
           VALUES (%s, %s, %s, %s, %s, %s, %s)""",
        (version_id, consumer, recipients, subject, body, status, error),
    )
