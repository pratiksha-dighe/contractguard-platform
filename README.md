# contractguard-platform

[![CI](https://github.com/pratiksha-dighe/contractguard-platform/actions/workflows/ci.yml/badge.svg)](https://github.com/pratiksha-dighe/contractguard-platform/actions/workflows/ci.yml)

The central service of **ContractGuard AI**. It catches API contract changes that would break other services
*before* they ship, tells the teams that depend on them, and answers questions about contracts and their
history.

Works with [shipment-service](https://github.com/pratiksha-dighe/shipment-service) (producer) and
[tracking-service](https://github.com/pratiksha-dighe/tracking-service) (consumer).

```
 shipment-service CI                         contractguard-platform (FastAPI)            Postgres + pgvector (Neon)
 ───────────────────                         ────────────────────────────────            ──────────────────────────
 pull request ── POST /diff ───────────────▶ diff vs latest contract (rules, no AI) ───▶ contract_versions
              ◀─ breaking? fail the build ─                                             api_changes, change_impacts
 main branch  ── POST /contracts ─────────▶ store version, diff, find affected      ───▶ chunks (vector(384) + tsvector)
                                            consumers (consumers.yaml), index for RAG   notifications
                                                 │
                                                 └─▶ email the consumer's owner (SMTP)
 engineer     ── POST /ask ───────────────▶ hybrid search (vector + full text, RRF) ──▶ Claude answers with citations
```

## Web UI

Open `/` in a browser. It is served by the same FastAPI app (plain HTML/JS in [`app/static`](app/static), no
build step), so the UI and API share one URL and one deploy.

| Page | What you can do |
|---|---|
| **Services** | Every registered service: owner, latest version, declared consumers |
| **Service detail** | Version history with breaking/warning counts; change history filtered by severity, with affected consumers |
| **Diff** | Paste a new spec and compare it with a service's registered contract, or compare two specs |
| **Ask** | Ask a question; see Claude's answer, the quoted citations and the retrieved sources |

The UI asks once for `PLATFORM_API_TOKEN` and keeps it in that browser tab's session storage only. All data
is rendered as text (never as HTML), and the page is served with a strict Content-Security-Policy.

## Endpoints

| Endpoint | What it does |
|---|---|
| `POST /contracts` | CI registers a new contract version (`service`, `spec`, optional `version`, `gitSha`, `branch`, `consumers`). It is diffed against the previous version, changes and affected consumers are stored, the RAG index is updated, and the owners of affected consumers are emailed. Re-sending the latest spec unchanged returns `status: "unchanged"`, so CI retries are safe. |
| `POST /diff` | Compares `oldSpec` with `newSpec`, or `newSpec` with the `service`'s latest registered contract. Returns breaking, warning and info changes plus affected consumers. Stores nothing. |
| `POST /ask` | `{question, service?, k?}` → an answer from Claude, citing the retrieved contract chunks, plus the sources themselves. If Claude is unavailable, the sources are still returned with `answerError`. |
| `GET /services`, `GET /services/{name}/versions`, `GET /services/{name}/changes?severity=breaking` | Registry and change history. |
| `GET /health`, `GET /ready` | Liveness; readiness (database reachable). |

Interactive docs: `http://localhost:8000/docs`. Every endpoint except health checks needs
`Authorization: Bearer $PLATFORM_API_TOKEN`. Errors always look like
`{"error": {"code", "message", "details?", "correlationId"}}`.

## How breaking changes are detected (plain code, no AI)

[`app/diff/engine.py`](app/diff/engine.py) compares two OpenAPI 3.x documents. Rules depend on direction: a
**request** must keep accepting what it accepted before; a **response** must keep returning what it returned.

| Breaking | Warning | Info |
|---|---|---|
| endpoint removed; required parameter or request field added; optional made required; response field removed or made optional; type changed incompatibly; request enum value removed; success response or media type removed | endpoint deprecated; parameter removed; new enum value in a response; format changed; oneOf/anyOf changed | endpoint added; optional parameter or field added; request type widened |

`$ref`s (with cycle protection) and `allOf` are resolved; `/x/{id}` and `/x/{shipmentId}` count as the same path.

## Who gets told

Each producer sends its `consumers.yaml`:

```yaml
service: shipment-service
owner: shipments-team
owner_email: shipments@example.com
http_consumers:
  tracking-service:
    - GET /shipments/{id}
```

A breaking change on an endpoint a consumer declares produces one email per consumer. It goes **to** the
consumer's `owner_email` (from its own registration), else `ALERT_DEFAULT_EMAIL`, and **cc** the producer's
owner. Emails are sent after the registration commits, so an SMTP failure never loses data. Every attempt is
recorded in `notifications` as `sent`, `failed` or `skipped`.

## RAG for `/ask`

- **Chunks:** one per endpoint of the *latest* contract (parameters, request and response fields with types,
  who uses it), and one per recorded change (kept as history).
- **Embeddings:** local and free, [fastembed](https://github.com/qdrant/fastembed) `BAAI/bge-small-en-v1.5`
  (384 dims, CPU). No embedding API keys.
- **Retrieval:** pgvector HNSW cosine search plus Postgres full-text search, merged with reciprocal rank
  fusion. Full-text catches exact names like `shipmentStatus` that embeddings blur.
- **Answer:** Claude (`claude-opus-5-5`), with each chunk sent as a document with citations enabled, so every
  claim points at a contract version.

## Run it

```bash
docker compose up -d                       # pgvector on :5435
cp .env.example .env                       # set PLATFORM_API_TOKEN; optional SMTP_* settings
uv sync
uv run uvicorn app.main:app_factory --factory --port 8000
```

Migrations run at startup. With Neon, set `DATABASE_URL` to the pooled URL and `DATABASE_URL_UNPOOLED`
to the direct one (used for migrations); `sslmode=verify-full` is supported.

Claude credentials for `/ask`: run `ant auth login` locally, or set `ANTHROPIC_API_KEY`.

## Deploy on Render (free)

[`render.yaml`](render.yaml) is a Render Blueprint for the Docker image:

1. Render dashboard → **New → Blueprint** → pick this repository.
2. Fill in the secrets it asks for: `DATABASE_URL` (Neon pooled), `DATABASE_URL_UNPOOLED` (Neon direct),
   optionally `ANTHROPIC_API_KEY` and the `SMTP_*` settings. `PLATFORM_API_TOKEN` is generated for you;
   copy it from the service's Environment tab to sign in to the UI and to use from CI.
3. Deploy. Migrations run at startup; open the service URL for the UI.

The free plan sleeps when idle (the first request after that takes up to a minute) and has 512 MB of memory,
which fits: the container peaks around 340 MB while embedding (texts are embedded 4 at a time; one large batch needed ~670 MB). The free CPU (0.1 vCPU) is slow for embeddings, so registration answers CI right away and builds the search index for `/ask` in the background (a few minutes per version on the free plan; `searchIndex: "updating"` in the response). An interrupted index is rebuilt at startup. The image honours `PORT`, so it also runs on
Cloud Run, Koyeb or Hugging Face Spaces.

## Use it from a service's CI

[`scripts/contractguard-check.sh`](scripts/contractguard-check.sh) (needs `curl` and `jq`):

```yaml
# .github/workflows/contract.yml in shipment-service
- run: ./contractguard-check.sh
  env:
    CONTRACTGUARD_URL: ${{ vars.CONTRACTGUARD_URL }}
    CONTRACTGUARD_TOKEN: ${{ secrets.CONTRACTGUARD_TOKEN }}
    SERVICE_NAME: shipment-service
    MODE: ${{ github.event_name == 'pull_request' && 'check' || 'register' }}
    VERSION: ${{ github.run_number }}
    GIT_SHA: ${{ github.sha }}
    BRANCH: ${{ github.ref_name }}
```

On a pull request it fails the build if there are breaking changes:

```
[BREAKING] GET /shipments/{id}: Property 'status' was removed from response 200 body  (affects: tracking-service)
Summary: 5 breaking, 0 warning, 5 info
Breaking contract changes found. Coordinate with the affected consumers before merging.
```

## Demo

[`scripts/demo.sh`](scripts/demo.sh) runs the story in one command per step, against a local or hosted
instance (`CONTRACTGUARD_URL`, default `http://localhost:8000`; it asks for the token if
`CONTRACTGUARD_TOKEN` is unset). It expects shipment-service and tracking-service checked out next to this
repo and never changes their files.

```bash
scripts/demo.sh reset    # clear demo data (asks first), register both services at 1.0.0
scripts/demo.sh check    # PR check: Shipment.status renamed -> 5 breaking, affects tracking-service, exit 1
scripts/demo.sh break    # register it as 1.1.0 -> history in the UI, email to tracking-service's owner
scripts/demo.sh ask      # "Which breaking changes in shipment-service affect tracking-service?"
```

`reset` empties the database named in `.env`. With Render on Neon, that is the hosted demo data.

## Tests

```bash
docker compose up -d && docker compose exec db psql -U postgres -c "CREATE DATABASE contractguard_test"
uv run pytest            # diff rules, parsing, chunking, Claude call shape (fake client), API on pgvector
uv run ruff check . && uv run mypy app
```

API tests use a deterministic hash embedder and fake Claude/SMTP, so they need no network or keys.

## Design notes

- **Concurrency:** registrations for one service lock its `services` row, so two CI runs can't both diff
  against the same "previous" version.
- **Idempotency:** the spec hash is canonical (key order and formatting don't matter); re-sending the latest
  spec does nothing.
- **Safety:** YAML is parsed with a safe loader that rejects aliases (no "billion laughs"); bodies over 2 MB
  are rejected even without `Content-Length`; bearer tokens are compared in constant time.
