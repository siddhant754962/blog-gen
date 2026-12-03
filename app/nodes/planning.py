
from langchain_core.messages import SystemMessage, HumanMessage
from pydantic import ValidationError

from ..models import get_llm
from ..schemas import Plan, EvidenceItem
from ..research import tavily_search
from ..state import State


ORCH_SYSTEM = """
You are a senior technical writer.

Create a useful blog outline with 5–7 tasks.

Each task must contain:
- A goal
- 3–6 bullets
- target_words
- requires_research
- requires_citations
- requires_code
- tags

For open_book topics:
- Use blog_kind=news_roundup.
- Do not invent events, dates, releases, or statistics.
- Use only the supplied research evidence for factual claims.
- Do not treat unsupported claims as verified facts.

For other topics, select the most suitable blog_kind.

Return data matching the supplied Plan schema.
"""


def _clean_url(url: str) -> str:
    """Normalize common escaped URL characters."""
    url = (url or "").strip()
    url = url.replace(r"\\/", "/").replace(r"\\.", ".").replace(r"\\:", ":")
    url = url.replace(r"\u0026", "&").replace("\\u0026", "&")
    return url.rstrip(".,;)]}")


def _evidence_from_search_results(raw: list) -> list[EvidenceItem]:
    """Convert Tavily results into validated evidence items."""
    items: list[EvidenceItem] = []
    seen: set[str] = set()

    for result in raw:
        if not isinstance(result, dict):
            continue

        url = _clean_url(str(result.get("url", "")))

        if not url.startswith(("https://", "http://")):
            continue

        if url in seen:
            continue

        seen.add(url)

        title = str(result.get("title") or "Untitled source").strip()
        snippet = result.get("snippet") or result.get("content")
        published_at = (
            result.get("published_at")
            or result.get("published_date")
        )
        source = result.get("source")

        try:
            items.append(
                EvidenceItem(
                    title=title[:500],
                    url=url,
                    snippet=str(snippet)[:2000] if snippet else None,
                    published_at=str(published_at) if published_at else None,
                    source=str(source) if source else None,
                )
            )
        except (ValidationError, TypeError, ValueError):
            continue

    return items


def research_node(state: State) -> dict:
    raw = []

    for query in (state.get("queries") or [])[:8]:
        try:
            results = tavily_search(query, max_results=5)

            if isinstance(results, list):
                raw.extend(results)

        except Exception:
            continue

    if not raw:
        return {"evidence": []}

    evidence = _evidence_from_search_results(raw)

    return {"evidence": evidence}


def orchestrator_node(state: State) -> dict:
    evidence = [
        e.model_dump() if hasattr(e, "model_dump") else e
        for e in state.get("evidence", [])
    ]

    messages = [
        SystemMessage(content=ORCH_SYSTEM),
        HumanMessage(
            content=(
                f"Topic: {state['topic']}\n"
                f"Mode: {state.get('mode', 'hybrid')}\n"
                f"As-of date: {state['as_of']}\n"
                f"Evidence: {evidence[:15]}\n\n"
                "Create the complete blog plan. "
                "Do not invent factual claims."
            )
        ),
    ]

    # Native Groq JSON Schema output instead of tool/function calling.
    structured_llm = get_llm().with_structured_output(
        Plan,
        method="json_schema",
        strict=False,
    )

    last_error = None

    # One retry for an occasional malformed response.
    for attempt in range(2):
        try:
            plan = structured_llm.invoke(messages)

            if not isinstance(plan, Plan):
                plan = Plan.model_validate(plan)

            if state.get("mode") == "open_book":
                plan.blog_kind = "news_roundup"

            return {"plan": plan}

        except Exception as exc:
            last_error = exc

            if attempt == 0:
                continue

    raise RuntimeError(
        f"Blog planning failed after 2 attempts: {last_error}"
    ) from last_error
    
