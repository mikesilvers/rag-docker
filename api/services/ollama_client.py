from __future__ import annotations
from services import telemetry
import re
import time

import httpx

from config import settings

_BASE = f"http://{settings.ollama_host}:{settings.ollama_port}"


def keep_alive() -> int | str:
    """OLLAMA_KEEP_ALIVE as Ollama's `keep_alive` takes it (#673): whole seconds
    (`300`, `-1`) as a JSON number, since Ollama reads a string as a Go duration,
    which needs a unit; a duration with units (`5m`, `1h30m`) as a string."""
    value = settings.ollama_keep_alive
    return int(value) if re.fullmatch(r"-?[0-9]+", value) else value


@telemetry.traced("ollama.embed")
async def embed(text: str) -> list[float]:
    """The query vector for `text`: `/api/embed`, the endpoint and input Weaviate's
    text2vec-ollama uses (plus `keep_alive`, which doesn't change the vector), so it
    is the unit-length vector Weaviate makes for the same string (#936): Weaviate
    stores a document's vector for `content <text>` (the property name first) and
    embeds a question bare, as its own `near_text` does. `/api/embeddings` returns
    the model's raw vector, not unit length, which put `dot` and `l2-squared` scores
    on another scale. An empty `embeddings` (an empty text) gives `[]`."""
    # keep_alive only: the embedding model keeps its own context (num_ctx), as
    # Weaviate's own embedding calls do (#673).
    async with httpx.AsyncClient(timeout=60.0) as client:
        resp = await client.post(
            f"{_BASE}/api/embed",
            json={"model": settings.embed_model, "input": text,
                  "keep_alive": keep_alive()},
        )
        resp.raise_for_status()
        embeddings = resp.json()["embeddings"]
        return embeddings[0] if embeddings else []


async def _chat(model: str, system: str, user: str, temperature: float | None = None,
                num_predict: int | None = None, fmt: str | None = None) -> str:
    options = {"num_ctx": settings.ollama_num_ctx}
    if temperature is not None:          # 0 is a setting too
        options["temperature"] = temperature
    if num_predict:                      # ANSWER_MAX_TOKENS (#1110); 0 sends none
        options["num_predict"] = num_predict
    body = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "stream": False,
        # In the request, never on the server, which may be shared (#673).
        "options": options,
        "keep_alive": keep_alive(),
    }
    if fmt:                              # only the question check asks for one (#1113)
        body["format"] = fmt
    if settings.ollama_think:            # empty: no think key, as before (#1214)
        body["think"] = settings.ollama_think == "true"
    async with httpx.AsyncClient(timeout=300.0) as client:
        resp = await client.post(f"{_BASE}/api/chat", json=body)
        resp.raise_for_status()
        return resp.json()["message"]["content"]


@telemetry.traced("ollama.chat")
async def chat(system: str, user: str, temperature: float | None = None) -> str:
    """A call to the answer model: query's reformulation and answer (#671). With
    no temperature the model's own default applies, and none is sent (#1106).
    ANSWER_MAX_TOKENS above 0 caps the tokens it writes (#1110)."""
    return await _chat(settings.answer_model, system, user, temperature, settings.answer_max_tokens or None)


@telemetry.traced("ollama.chat")
async def check_chat(system: str, user: str) -> str:
    """The question gate's check call (#1113): the answer model at temperature 0,
    asked for JSON. ANSWER_MAX_TOKENS applies as to the answer."""
    return await _chat(settings.answer_model, system, user, 0, settings.answer_max_tokens or None, fmt="json")


@telemetry.traced("ollama.chat")
async def build_chat(system: str, user: str) -> str:
    """A call to the build model: preparation and gold standard generation (#671)."""
    return await _chat(settings.build_model, system, user)


def tagged(model: str) -> str:
    """`name:tag`, with `:latest` for a name without a tag (after its last `/`): the
    one tag rule for comparing model names with what Ollama lists (#673)."""
    return model if ":" in model.rsplit("/", 1)[-1] else f"{model}:latest"


def same_model(a: str, b: str) -> bool:
    """Whether two model names are one model: `x` and `x:latest` are."""
    return tagged(a) == tagged(b)


def required_models() -> list[str]:
    """The embedding, answer and build models, `name:tag`, each once, in that order.
    The answer model isn't needed when the Anthropic API answers (#1105)."""
    seen: list[str] = []
    answer = () if settings.hosted_answers else (settings.answer_model,)
    for model in (settings.embed_model, *answer, settings.build_model):
        if tagged(model) not in seen:
            seen.append(tagged(model))
    return seen


@telemetry.traced("ollama.models")
async def list_models() -> set[str]:
    """Full names (`name:tag`) of the models Ollama reports."""
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(f"{_BASE}/api/tags")
        resp.raise_for_status()
        return {m["name"] for m in resp.json().get("models", [])}


async def missing_models() -> list[str] | None:
    """The required models Ollama doesn't list, tag-exact (#673), or None when it
    can't be asked."""
    try:
        reported = {tagged(name) for name in await list_models()}
    except Exception:                                 # noqa: BLE001
        return None
    return [model for model in required_models() if model not in reported]


@telemetry.traced("ollama.version")
async def version() -> str | None:
    """The running Ollama's version (`GET /api/version`), or None (#673)."""
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(f"{_BASE}/api/version")
            resp.raise_for_status()
            value = resp.json().get("version")
            return value if isinstance(value, str) and value else None
    except Exception:                                 # noqa: BLE001
        return None


@telemetry.traced("ollama.ps")
async def loaded_models() -> list[dict]:
    """What Ollama has loaded (`GET /api/ps`), for information only (#673).

    The Ollama may be shared with other apps: nothing here, or anywhere in
    rag-docker, unloads or changes another model."""
    async with httpx.AsyncClient(timeout=5.0) as client:
        resp = await client.get(f"{_BASE}/api/ps")
        resp.raise_for_status()
        return [{key: m.get(key) for key in ("name", "size", "size_vram", "expires_at")}
                for m in resp.json().get("models", []) if isinstance(m, dict)]


@telemetry.traced("ollama.health")
async def check_health(with_version: bool = True) -> dict:
    """`llm` is the answer model, `build_llm` the build model (#671). A model is
    present only when Ollama lists its exact `name:tag` (#673). `with_version`
    adds `version` (`GET /api/version`), for /health/details. With hosted answers
    (#1105) `llm` names the Claude model and is never checked: a call costs money,
    and an outage there must not mark this stack unhealthy."""
    answer, build = settings.answer_model, settings.build_model
    hosted = ({"status": "ok", "latency_ms": None, "model": settings.anthropic_model,
               "provider": "anthropic"} if settings.hosted_answers else None)
    same = hosted is None and same_model(answer, build)
    start = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(f"{_BASE}/api/tags")
            resp.raise_for_status()
            latency_ms = int((time.monotonic() - start) * 1000)
            models = {tagged(m["name"]) for m in resp.json().get("models", [])}

            def entry(model: str) -> dict:
                ok = tagged(model) in models
                return {"status": "ok" if ok else "error", "latency_ms": latency_ms, "model": model}

            result = {"llm": hosted or entry(answer), "build_llm": entry(build),
                      "embed": entry(settings.embed_model), "same_model": same}
            if any(result[k]["status"] != "ok" for k in ("llm", "build_llm", "embed")):
                telemetry.outcome("error")
    except Exception as exc:
        telemetry.outcome("error", exc)
        latency_ms = int((time.monotonic() - start) * 1000)
        return {
            "llm": hosted or {"status": "error", "latency_ms": latency_ms, "model": answer},
            "build_llm": {"status": "error", "latency_ms": latency_ms, "model": build},
            "embed": {"status": "error", "latency_ms": latency_ms, "model": settings.embed_model},
            "same_model": same,
            **({"version": None} if with_version else {}),
        }
    # Information only: the version never decides the status (#673).
    if with_version:
        result["version"] = await version()
    return result
