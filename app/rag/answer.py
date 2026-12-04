"""Writes answers to /ask questions with Claude, grounded in the retrieved contract chunks.

Each retrieved chunk is sent as a plain-text document with citations enabled, so every claim in
the answer can be traced back to the chunk (and contract version) it came from.
"""

from dataclasses import dataclass, field
from typing import Any, Protocol

import anthropic

SYSTEM_PROMPT = """You answer engineers' questions about the HTTP API contracts of the services in
their platform.

The user's message contains documents retrieved from the contract registry. Each document is either
an endpoint description from a service's latest registered OpenAPI contract, or a recorded contract
change (with its severity and the consumers it affects).

- Answer only from these documents and cite them. If they don't contain the answer, say what is missing
  instead of guessing.
- Name the service and contract version you are describing. Call out breaking changes explicitly.
- Be concise: a short paragraph or a few bullet points, using exact field names, types, paths and
  status codes."""


@dataclass(frozen=True)
class Source:
    service: str
    version: str
    kind: str
    endpoint: str | None
    title: str
    content: str
    score: float


@dataclass(frozen=True)
class Citation:
    source_index: int
    cited_text: str


@dataclass
class Answer:
    text: str | None
    citations: list[Citation] = field(default_factory=list)
    model: str | None = None
    stop_reason: str | None = None


class AnswerError(Exception):
    """The answer could not be generated; the retrieved sources are still useful on their own."""


class AnswerGenerator(Protocol):
    async def answer(self, question: str, sources: list[Source]) -> Answer: ...


class ClaudeAnswerGenerator:
    def __init__(self, model: str, client: Any | None = None) -> None:
        self.model = model
        self._client = client

    def _get_client(self) -> Any:
        if self._client is None:
            # Credentials: ANTHROPIC_API_KEY, or a profile from `ant auth login`.
            self._client = anthropic.AsyncAnthropic()
        return self._client

    async def answer(self, question: str, sources: list[Source]) -> Answer:
        documents: list[dict[str, Any]] = [
            {
                "type": "document",
                "source": {"type": "text", "media_type": "text/plain", "data": s.content},
                "title": s.title,
                "context": f"service={s.service}; contract version={s.version}; kind={s.kind}",
                "citations": {"enabled": True},
            }
            for s in sources
        ]
        try:
            response = await self._get_client().beta.messages.create(
                model=self.model,
                max_tokens=16000,
                system=SYSTEM_PROMPT,
                output_config={"effort": "medium"},
                # If the model declines for policy reasons, retry on the server-defined fallback model.
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
                messages=[{"role": "user", "content": [*documents, {"type": "text", "text": question}]}],
            )
        except anthropic.AuthenticationError as exc:
            raise AnswerError("Claude API credentials are missing or invalid") from exc
        except anthropic.RateLimitError as exc:
            raise AnswerError("Claude API rate limit reached; try again shortly") from exc
        except anthropic.APIStatusError as exc:
            raise AnswerError(f"Claude API error {exc.status_code}") from exc
        except anthropic.APIConnectionError as exc:
            raise AnswerError("Could not reach the Claude API") from exc
        except anthropic.AnthropicError as exc:
            raise AnswerError(f"Claude API client error: {exc}") from exc
        except TypeError as exc:
            # The SDK raises TypeError when no credentials are configured at all.
            if "authentication" not in str(exc):
                raise
            raise AnswerError(
                "Claude API credentials are not configured (set ANTHROPIC_API_KEY or run `ant auth login`)"
            ) from exc

        if response.stop_reason == "refusal":
            return Answer(text=None, model=response.model, stop_reason="refusal")

        parts: list[str] = []
        citations: list[Citation] = []
        seen: set[tuple[int, str]] = set()
        for block in response.content:
            if block.type != "text":
                continue
            parts.append(block.text)
            for c in getattr(block, "citations", None) or []:
                index = getattr(c, "document_index", None)
                if index is None:
                    continue
                key = (index, c.cited_text)
                if key not in seen:
                    seen.add(key)
                    citations.append(Citation(index, c.cited_text))
        return Answer("".join(parts).strip(), citations, response.model, response.stop_reason)
