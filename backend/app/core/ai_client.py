"""Shared AI client for structured-JSON completions across providers.

Wraps anthropic, openai, openrouter, gemini, the local servers (ollama,
lmstudio) and a user-supplied custom endpoint behind a single `complete_json`
entry point. Each provider adapter handles its own authentication and
structured-JSON convention (prompt-only for anthropic, response_format for
openai/openrouter, the local servers and the custom endpoint, which speak the
same OpenAI-compatible contract, responseSchema for gemini).
"""

import asyncio
import json
import logging
import random
import re

import httpx

from app.core.errors import AIProviderError, ProviderErrorCode
from app.core.security import is_safe_local_ai_url, sanitize_log_value

logger = logging.getLogger(__name__)

ANTHROPIC_API_URL = "https://api.anthropic.com/v1/messages"
OPENAI_API_URL = "https://api.openai.com/v1/chat/completions"
OPENROUTER_API_URL = "https://openrouter.ai/api/v1/chat/completions"
GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"

DEFAULT_MODELS = {
    "anthropic": "claude-haiku-4-5-20251001",
    "openai": "gpt-4o-mini",
    "openrouter": "anthropic/claude-haiku-4-5-20251001",
    "gemini": "gemini-2.5-flash-lite",
}

# Ollama and LM Studio both expose the OpenAI-compatible /v1/chat/completions
# contract, so they reuse _call_openai_compatible with only the base URL
# differing. They are grouped here because several invariants elsewhere
# (credential presence, timeout, error wording) key off "is this local?" and
# must not each hardcode the slug list.
LOCAL_PROVIDERS = frozenset({"ollama", "lmstudio"})

# A user-supplied endpoint speaking the OpenAI chat-completions contract: any
# gateway, proxy, or hosted service that is not one of the built-in slugs. It
# exists because the built-in list cannot cover every provider, and because the
# Gemini adapter is tied to Google's own request shape.
#
# It is deliberately NOT in LOCAL_PROVIDERS: a custom endpoint is usually remote
# and authenticated, so it needs a key like the hosted slugs do. It is also NOT
# in DEFAULT_MODELS, because there is no sensible default model for an endpoint
# we know nothing about — the model is required, exactly as for the local slugs.
CUSTOM_PROVIDER = "custom"
CUSTOM_PROVIDERS = frozenset({CUSTOM_PROVIDER})

LOCAL_DEFAULT_BASE_URLS = {
    "ollama": "http://localhost:11434/v1",
    "lmstudio": "http://localhost:1234/v1",
}

# DEFAULT_MODELS deliberately has no entry for the local slugs: there is no
# correct default, because the answer depends on which weights the user pulled.
# That means DEFAULT_MODELS can no longer double as the set of providers that
# exist, which is what this is for.
KNOWN_PROVIDERS = frozenset(DEFAULT_MODELS) | LOCAL_PROVIDERS | CUSTOM_PROVIDERS


def resolve_local_base_url(provider: str, configured: str) -> str:
    """Base URL for a local provider: the configured value, else the default.

    Returns "" for a remote provider so a caller can use a truthy check as
    "is there a local endpoint here?" without a second membership test.
    A trailing slash is stripped so callers can append "/chat/completions"
    unconditionally without producing a double slash.
    """
    if provider not in LOCAL_PROVIDERS:
        return ""
    url = (configured or "").strip() or LOCAL_DEFAULT_BASE_URLS[provider]
    return url.rstrip("/")


def resolve_custom_base_url(configured: str) -> str:
    """Base URL for the custom provider, trailing slash stripped.

    Returns "" when unset, which callers treat as a configuration error: unlike
    the local slugs there is no conventional default to fall back to, because the
    whole point of this provider is that the endpoint is the user's choice.
    """
    return (configured or "").strip().rstrip("/")


def resolve_ai_base_url(provider: str, local_base_url: str = "", custom_base_url: str = "") -> str:
    """The base URL ``complete_json`` needs for this provider, or "".

    Call sites hold one config row with two separate address fields, because a
    local server and a custom gateway must not share one. This picks the right
    one so no caller has to branch on the provider, and so adding a future
    provider with its own address is a change in one place rather than five.

    Remote built-ins (anthropic, openai, openrouter, gemini) have fixed URLs and
    return "".
    """
    if provider in CUSTOM_PROVIDERS:
        return resolve_custom_base_url(custom_base_url)
    if provider in LOCAL_PROVIDERS:
        return resolve_local_base_url(provider, local_base_url)
    return ""


def custom_chat_completions_url(base_url: str) -> str:
    """The chat-completions URL for a custom endpoint.

    Users paste the base URL they would give any OpenAI-compatible client, which
    may or may not already end in ``/v1`` and may or may not already include the
    full path. All three forms are accepted rather than guessed at:

    - ``https://api.example.com/v1``  -> ``.../v1/chat/completions``
    - ``https://api.example.com``     -> ``.../chat/completions``
    - ``https://api.example.com/v1/chat/completions`` -> unchanged

    Appending blindly to the last form would produce ``.../chat/completions
    /chat/completions``, a 404 that reads like a broken key.
    """
    url = resolve_custom_base_url(base_url)
    if not url:
        return ""
    if url.endswith("/chat/completions"):
        return url
    return f"{url}/chat/completions"


def ai_is_configured(provider: str, api_key: str) -> bool:
    """True if this provider has what it needs to make a call.

    Local providers authenticate to nothing, so requiring a key would silently
    disable them at every call site that guards on one. Four such gates exist
    (this module, curator, matching_coordinator, identification_coordinator);
    they all call this rather than testing the key directly.

    The custom provider is treated as authenticated: many self-hosted gateways
    sit behind no key at all, and requiring one here would disable them at every
    gate. Whether a key is actually needed is answered by the request itself —
    a 401 classifies as ``bad_key`` with an actionable message.
    """
    return provider in LOCAL_PROVIDERS or provider in CUSTOM_PROVIDERS or bool(api_key)


_TIMEOUT_SECONDS = 30.0

# Local inference is not comparable to a hosted API. LM Studio JIT-loads model
# weights on the FIRST request, so a cold 7B model can spend 30-60s before
# emitting a token, and CPU-only generation runs into the minutes. The remote
# 30s value would make local support look broken on first use.
LOCAL_TIMEOUT_SECONDS = 300.0
# Disc identification and episode matching both need room for local reasoning
# before the model emits its small JSON result.
LOCAL_COMPLETION_MAX_TOKENS = 4096
# The Test Connection button: still generous enough to survive a cold load, but
# bounded so a user is not left staring at a spinner for five minutes.
LOCAL_VALIDATE_TIMEOUT_SECONDS = 120.0

MAX_RETRIES = 3
_BACKOFF_BASE = 1.0  # seconds

_MAX_DETAIL_CHARS = 2048

# Model ids are user-settable config (AppConfig.ai_model) and the Gemini one is
# interpolated into a URL *path*, so an unvalidated value is a request-forgery
# primitive, not just a typo: "../../v1beta/tunedModels/x" would retarget the
# request. Slashes are allowed because OpenRouter ids legitimately contain one
# ("anthropic/claude-haiku-4-5-20251001"); requiring each segment to start with an
# alphanumeric is what keeps that safe, since it rules out "." and "..". Anything
# with a space, query, or fragment is rejected outright.
# Anchored with \Z, not $: Python's $ also matches just before a single trailing
# newline, so "gemini-2.5-flash-lite\n" would pass a ^...$ check despite carrying
# exactly the whitespace this guard exists to reject.
_MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@:-]*(?:/[A-Za-z0-9][A-Za-z0-9._@:-]*)*\Z")

# How many model ids to name in a "your key cannot see this model" message. A key
# can list dozens; the message is rendered verbatim in the UI.
_MAX_LISTED_MODELS = 12


def _is_safe_model_name(model: str) -> bool:
    """True if ``model`` is safe to place in a request path or body.

    Rejects path traversal, absolute paths, whitespace, and URL metacharacters.
    Requiring every slash-separated segment to *start* with an alphanumeric is
    what rules out "..", "." and empty segments, so no separate traversal check
    is needed.
    """
    if not model or len(model) > 200:
        return False
    return bool(_MODEL_NAME_RE.match(model))


# Display names for all six provider slugs. The slugs themselves are lowercase
# identifiers, and these sentences are read by users, so "OpenAI accepted the
# key" beats "openai accepted the key". Mirrors AI_PROVIDER_LABELS in the
# frontend's ConfigWizard, though that map still only covers the four remote
# providers until a later task adds the two local ones there.
_PROVIDER_LABELS = {
    "anthropic": "Anthropic",
    "openai": "OpenAI",
    "openrouter": "OpenRouter",
    "gemini": "Gemini",
    "ollama": "Ollama",
    "lmstudio": "LM Studio",
    "custom": "Your custom endpoint",
}

# Human sentences per cause. Rendered verbatim in the UI, so they must be
# actionable and must never contain the provider's raw body.
_CAUSE_MESSAGES: dict[ProviderErrorCode, str] = {
    "bad_key": "The API key was rejected. Check it was copied in full and belongs to {provider}.",
    "no_credits": (
        "{provider} accepted the key but the account has no API credits. "
        "Note that a paid chat subscription does not include API usage."
    ),
    "rate_limited": "{provider} is rate limiting this key. Wait a moment and try again.",
    "model_unavailable": "This key does not have access to the model Engram uses for {provider}.",
    "bad_request": "{provider} rejected the request.",
    "network": "Could not reach {provider}. Check the internet connection.",
    "timeout": "{provider} did not respond in time.",
    "response_truncated": (
        "{provider} cut the response off before it was complete. "
        "This usually means the reply exceeded the token budget."
    ),
    "malformed_response": "{provider} returned a reply that was not valid JSON.",
    "unknown": "{provider} returned an unexpected error.",
}

# Shown when AppConfig.ai_model fails _is_safe_model_name. Says what to do, since
# the user cannot be expected to know which character offended.
_INVALID_MODEL_MESSAGE = (
    "The configured model name is not valid. Clear the AI model field in Settings "
    "to use Engram's default for {provider}."
)

# Local servers have no account, no billing and no key, so the remote wording
# ("the account has no API credits") is actively misleading. These override
# _CAUSE_MESSAGES for the local slugs only. {provider} is the display label,
# {url} the resolved base URL, {model} the requested model id, and {hint} a
# per-product instruction for starting the server.
_LOCAL_CAUSE_MESSAGES: dict[ProviderErrorCode, str] = {
    "network": "Could not reach {provider} at {url}. Is the server running? ({hint})",
    "timeout": (
        "{provider} at {url} did not respond in time. A model loading for the first "
        "time can be slow; try again once it is loaded."
    ),
    "model_unavailable": "Model '{model}' is not available in {provider}. {pull}",
    "bad_key": "{provider} rejected the request at {url}.",
    "no_credits": "{provider} rejected the request at {url}.",
    "rate_limited": "{provider} at {url} is busy. Wait a moment and try again.",
    "bad_request": "{provider} at {url} rejected the request.",
    "unknown": "{provider} at {url} returned an unexpected error.",
}

_LOCAL_START_HINTS = {
    "ollama": "run: ollama serve",
    "lmstudio": "start the server from LM Studio's Developer tab",
}

_LOCAL_PULL_HINTS = {
    "ollama": "Pull it first: ollama pull {model}",
    "lmstudio": "Download it in LM Studio, then load it.",
}

# Shown when a local provider has no model set. Unlike the remote providers
# there is no default to fall back to, so this is a hard stop rather than a
# silent None.
_LOCAL_BLANK_MODEL_MESSAGE = (
    "Select a model for {provider}. Local providers have no default, because the "
    "answer depends on which models you have installed."
)

# The custom endpoint gets the local wording's endpoint-naming but the remote
# wording's auth/billing vocabulary, because it is usually a remote service with
# a key. {url} is the resolved base URL, {provider} the display label.
_CUSTOM_CAUSE_MESSAGES: dict[ProviderErrorCode, str] = {
    "bad_key": (
        "Your custom endpoint rejected the API key (HTTP 401/403). Check the key "
        "belongs to {url} and is copied in full."
    ),
    "no_credits": "Your custom endpoint at {url} reports the account is out of credit or quota.",
    "rate_limited": "Your custom endpoint at {url} is rate limiting this key. Wait a moment.",
    "model_unavailable": (
        "Your custom endpoint at {url} does not offer the model '{model}'. "
        "Check the model id it expects — it must match the provider's own name exactly."
    ),
    "bad_request": (
        "Your custom endpoint rejected the request. The most common cause is a "
        "model id it does not recognise, or an endpoint that does not implement "
        "the OpenAI chat-completions API."
    ),
    "network": (
        "Could not reach your custom endpoint at {url}. Check the address, the port, "
        "and that the service is running."
    ),
    "timeout": "Your custom endpoint at {url} did not respond in time.",
    "unknown": "Your custom endpoint at {url} returned an unexpected error.",
}

# Hard stop when the custom provider is selected with no address. There is no
# default to fall back to, so this is a configuration error, not a fallback.
_CUSTOM_BLANK_URL_MESSAGE = (
    "Set the endpoint address for the custom AI provider. It must be the base URL "
    "of an OpenAI-compatible service, such as https://api.example.com/v1."
)


def classify_provider_error(
    provider: str,
    exc: Exception,
    *,
    base_url: str = "",
    model: str = "",
) -> tuple[ProviderErrorCode, str]:
    """Map a provider failure to a stable ``(code, human_message)`` pair.

    The provider's own body is the only thing that separates a permanently
    exhausted quota from transient throttling (both are HTTP 429 on OpenAI), so
    this reads it. The body is never returned to the caller; it is summarised
    into a fixed sentence and left to the logs.

    ``base_url`` and ``model`` are used only for the local providers, whose
    messages name the endpoint and the model because "connection refused" is
    useless to a user who has three inference servers on different ports.
    """
    code: ProviderErrorCode
    if isinstance(exc, httpx.TimeoutException):
        code = "timeout"
    elif isinstance(exc, httpx.HTTPStatusError):
        code = _classify_status(provider, exc)
    elif isinstance(exc, httpx.HTTPError):
        code = "network"
    else:
        code = "unknown"

    label = _PROVIDER_LABELS.get(provider, provider)
    if provider in CUSTOM_PROVIDERS:
        # Naming the endpoint is what makes these actionable: the user chose the
        # address, so "could not reach https://x/v1" beats "check the connection".
        template = _CUSTOM_CAUSE_MESSAGES.get(code, _CUSTOM_CAUSE_MESSAGES["unknown"])
        return code, template.format(
            provider=label, url=base_url or "(not set)", model=model or "(none set)"
        )
    if provider in LOCAL_PROVIDERS:
        template = _LOCAL_CAUSE_MESSAGES.get(code, _LOCAL_CAUSE_MESSAGES["unknown"])
        pull = _LOCAL_PULL_HINTS.get(provider, "").format(model=model or "the model")
        return code, template.format(
            provider=label,
            url=base_url or LOCAL_DEFAULT_BASE_URLS.get(provider, ""),
            model=model or "(none set)",
            hint=_LOCAL_START_HINTS.get(provider, ""),
            pull=pull,
        )
    return code, _CAUSE_MESSAGES[code].format(provider=label)


def _classify_status(provider: str, exc: httpx.HTTPStatusError) -> ProviderErrorCode:
    status = exc.response.status_code
    try:
        body = (exc.response.text or "")[:_MAX_DETAIL_CHARS].lower()
    except Exception:  # noqa: BLE001 — a body we cannot read must not mask the status
        body = ""

    # OpenRouter signals exhausted credit with 402, unlike OpenAI's 429.
    if status == 402:
        return "no_credits"
    if status in (401, 403):
        # Gemini uses 403 PERMISSION_DENIED for model access, not for a bad key.
        if status == 403 and "permission_denied" in body:
            return "model_unavailable"
        return "bad_key"
    if status == 404:
        return "model_unavailable"
    if status == 429:
        if "insufficient_quota" in body or "exceeded your current quota" in body:
            return "no_credits"
        return "rate_limited"
    if status == 400:
        # Gemini returns 400 INVALID_ARGUMENT for nearly every validation failure
        # (bad prompt, bad schema, bad model name, ...), not just a bad key — see
        # PR #344, where a schema-union request 400'd with "Proto field is not
        # repeating, cannot start list." Only a body that actually names the API
        # key counts as bad_key; everything else is an honest bad_request.
        if "api key" in body:
            return "bad_key"
        return "bad_request"
    return "unknown"


async def _gemini_available_models(api_key: str, timeout: float) -> list[str]:
    """Model ids this key can call generateContent on, or ``[]`` if unknowable.

    Gemini answers a 404 for a model the key cannot see, and resolves auth
    *before* the model (a bad key is 400, a missing key 403), so reaching a 404
    proves the credential works and the model is the whole problem. ListModels is
    the only thing that turns that into an actionable message, and it is free.

    Never raises: this runs while another failure is already being reported, and
    turning one error into two would be strictly worse than saying less.
    """
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.get(
                GEMINI_API_BASE,
                headers={"x-goog-api-key": api_key},
            )
            resp.raise_for_status()
            data = resp.json()
    except Exception:  # noqa: BLE001 — a best-effort hint must not mask the real error
        logger.debug("Gemini ListModels probe failed", exc_info=True)
        return []

    names: list[str] = []
    for entry in data.get("models") or []:
        if not isinstance(entry, dict):
            continue
        methods = entry.get("supportedGenerationMethods") or []
        if "generateContent" not in methods:
            continue
        name = str(entry.get("name") or "").removeprefix("models/")
        if name:
            names.append(name)
    return names


def _with_model_hint(message: str, model: str, available: list[str]) -> str:
    """Append what was asked for, and what the key could have had instead."""
    message = f"{message} Engram asked for '{model}'."
    if not available:
        return message
    shown = ", ".join(available[:_MAX_LISTED_MODELS])
    if len(available) > _MAX_LISTED_MODELS:
        shown += ", ..."
    return f"{message} Models available to this key: {shown}. Set one in Settings."


def detail_from(exc: Exception) -> str:
    """The provider's own body, capped, for logs and diagnostics only."""
    response = getattr(exc, "response", None)
    if response is None:
        return str(exc)[:_MAX_DETAIL_CHARS]
    try:
        return (response.text or "")[:_MAX_DETAIL_CHARS]
    except Exception:  # noqa: BLE001
        return ""


async def _with_429_retry(coro_factory, *, provider: str, retries: int = MAX_RETRIES):
    """Call coro_factory() up to retries+1 times, backing off on 429.

    A 429 that classifies as ``no_credits`` is permanent within any retry window,
    so it is re-raised immediately rather than paying the backoff ladder for a
    guaranteed failure.

    coro_factory must be a no-arg callable returning a fresh coroutine each call.
    """
    delay = _BACKOFF_BASE
    for attempt in range(retries + 1):
        try:
            return await coro_factory()
        except httpx.HTTPStatusError as e:
            if e.response.status_code != 429 or attempt == retries:
                raise
            if classify_provider_error(provider, e)[0] == "no_credits":
                raise
            jitter = random.uniform(0, 0.25 * delay)
            await asyncio.sleep(delay + jitter)
            delay *= 2
    return None


class _TruncatedResponse(Exception):
    """Internal: provider stopped generating because it hit the token budget.

    Not an AIProviderError: complete_json translates it, so the adapters stay
    free of the raise_on_error policy decision.
    """


async def complete_json(
    *,
    prompt: str,
    schema: dict | None,
    provider: str,
    api_key: str,
    model: str | None = None,
    max_tokens: int = 1024,
    raise_on_error: bool = False,
    retries: int = MAX_RETRIES,
    base_url: str = "",
    timeout: float | None = None,
) -> dict | None:
    """Send a prompt to an LLM provider and return its JSON response as a dict.

    Returns None on any failure (network, HTTP, malformed JSON) when
    ``raise_on_error`` is False (the default). Callers must treat None as "no
    usable result" and fall back to other behaviour.

    When ``raise_on_error`` is True, a transport/HTTP failure raises
    ``AIProviderError`` (carrying a classified ``code`` and provider ``detail``),
    a truncated response (provider stopped at the token budget) raises it with
    code ``response_truncated``, an empty or unparseable response body raises it
    with code ``malformed_response``, and an unexpected (non-transport) error
    propagates as-is — so callers can distinguish a provider outage or a
    truncated/garbled reply from "the model ran and was not confident" (which
    stays a plain ``None`` from the layer above ``complete_json``, e.g.
    ``match_episode_via_llm`` returning None for a low-confidence match). Two of
    the pre-flight guards (a missing credential, an unknown provider slug) return
    None regardless of ``raise_on_error``, because neither says anything a caller
    could act on; the three that describe a fixable config mistake (an unsafe
    base URL, a blank model for a local provider, an unsafe model name) honour
    ``raise_on_error`` and raise with code ``bad_request``. All five exit before
    the try/except that implements the transport policy above.

    ``retries`` and ``timeout`` let a caller (e.g. a "test connection"
    pre-flight check) fail fast instead of paying the full backoff ladder.

    ``base_url`` applies to the local providers (ollama, lmstudio), where blank
    means the slug's conventional default port, and to the custom provider,
    where blank is a configuration error because there is no default to fall
    back to. ``timeout`` of None means "pick the right default for this
    provider", which is much longer for local ones.
    """
    if not ai_is_configured(provider, api_key):
        logger.debug("complete_json called without a usable credential; returning None")
        return None

    if provider not in KNOWN_PROVIDERS:
        logger.warning("Unknown AI provider: %s", sanitize_log_value(provider))
        return None

    is_local = provider in LOCAL_PROVIDERS
    is_custom = provider in CUSTOM_PROVIDERS
    local_url = resolve_local_base_url(provider, base_url)

    if is_local and not is_safe_local_ai_url(local_url):
        # Refused before any request is issued, so a malformed value can never
        # become an outbound fetch.
        logger.warning("Rejecting unsafe local AI base URL: %s", sanitize_log_value(local_url))
        if raise_on_error:
            raise AIProviderError(
                f"'{local_url}' is not a valid server address. Use a plain http(s) "
                "URL such as http://localhost:11434/v1.",
                code="bad_request",
            )
        return None

    # The custom provider has no default address, so an empty one is a config
    # error rather than something to guess at. A blank model is likewise fatal:
    # there is no default model for an endpoint we know nothing about.
    custom_base_url = ""
    if is_custom:
        custom_base_url = resolve_custom_base_url(base_url)
        if not custom_base_url:
            logger.warning("Custom AI provider selected with no base URL")
            if raise_on_error:
                raise AIProviderError(_CUSTOM_BLANK_URL_MESSAGE, code="bad_request")
            return None
        # Same SSRF guard as the local slugs: this is a user-supplied address the
        # server will fetch. It permits loopback and private hosts (a gateway on
        # the LAN is a legitimate target) while refusing credentials, queries,
        # traversal and metadata hosts.
        if not is_safe_local_ai_url(custom_base_url):
            logger.warning(
                "Rejecting unsafe custom AI base URL: %s", sanitize_log_value(custom_base_url)
            )
            if raise_on_error:
                raise AIProviderError(
                    f"'{custom_base_url}' is not a valid endpoint address. Use a plain "
                    "http(s) URL with no credentials or query string, such as "
                    "https://api.example.com/v1.",
                    code="bad_request",
                )
            return None

    model = model or DEFAULT_MODELS.get(provider)
    if not model:
        # Reachable for a local provider (no default exists) and for the custom
        # provider (we cannot know which models the endpoint serves).
        logger.warning("No model set for provider %s", sanitize_log_value(provider))
        if raise_on_error:
            raise AIProviderError(
                _LOCAL_BLANK_MODEL_MESSAGE.format(
                    provider=_PROVIDER_LABELS.get(provider, provider)
                ),
                code="bad_request",
            )
        return None

    if not _is_safe_model_name(model):
        # A bad model name is a config mistake the user can fix, so this honours
        # raise_on_error rather than sending them hunting for a key or network
        # problem.
        logger.warning("Rejecting unsafe AI model name: %s", sanitize_log_value(model))
        if raise_on_error:
            raise AIProviderError(
                _INVALID_MODEL_MESSAGE.format(provider=_PROVIDER_LABELS.get(provider, provider)),
                code="bad_request",
            )
        return None

    if timeout is None:
        # A custom endpoint is usually a hosted service, so it gets the remote
        # budget. Treating it as local would leave the user waiting five minutes
        # on a dead gateway.
        timeout = LOCAL_TIMEOUT_SECONDS if is_local else _TIMEOUT_SECONDS

    if provider == "anthropic":

        def factory():
            return _call_anthropic(prompt, api_key, model, max_tokens, timeout)
    elif provider == "openai":

        def factory():
            return _call_openai_compatible(
                prompt, api_key, OPENAI_API_URL, model, max_tokens, schema, timeout
            )
    elif provider == "openrouter":

        def factory():
            return _call_openai_compatible(
                prompt, api_key, OPENROUTER_API_URL, model, max_tokens, schema, timeout
            )
    elif provider == "gemini":

        def factory():
            return _call_gemini(prompt, api_key, model, max_tokens, schema, timeout)
    elif is_custom:
        # A custom endpoint is assumed to speak the OpenAI chat-completions
        # contract, which is the de facto standard for gateways and proxies.
        # json_schema_mode is off: it is the stricter form, and a third-party
        # gateway is more likely to accept the widely-implemented json_object.
        # An empty key is sent as "local" because some gateways reject a blank
        # Authorization header while others ignore it entirely.
        def factory():
            return _call_openai_compatible(
                prompt,
                api_key or "local",
                custom_chat_completions_url(custom_base_url),
                model,
                max_tokens,
                schema,
                timeout,
            )
    elif is_local:
        # Both local servers speak the OpenAI chat-completions contract, so this
        # is the same adapter the openai/openrouter slugs use. Ollama requires an
        # Authorization header but ignores its value, and LM Studio ignores the
        # header entirely, so an empty api_key is correct for both.
        def factory():
            return _call_openai_compatible(
                prompt,
                api_key or "local",
                f"{local_url}/chat/completions",
                model,
                max_tokens,
                schema,
                timeout,
                json_schema_mode=(provider == "lmstudio"),
                warn_on_model_substitution=True,
                temperature=None,
            )
    else:
        logger.warning("Unsupported AI provider: %s", sanitize_log_value(provider))
        return None

    try:
        result = await _with_429_retry(factory, provider=provider, retries=retries)
    except _TruncatedResponse:
        # `provider` comes from AppConfig.ai_provider, which the user sets through
        # PUT /api/config, so it is untrusted input on every log line below.
        logger.warning(
            "AI provider %s truncated its response (token budget)",
            sanitize_log_value(provider),
        )
        if raise_on_error:
            raise AIProviderError(
                _CAUSE_MESSAGES["response_truncated"].format(
                    provider=_PROVIDER_LABELS.get(provider, provider)
                ),
                code="response_truncated",
            ) from None
        return None
    except httpx.HTTPError as e:
        code, message = classify_provider_error(
            provider, e, base_url=custom_base_url or local_url, model=model
        )
        # str(e) embeds the request URL, which is built from `model` (also
        # user-settable config), so it is sanitized alongside provider and body.
        logger.warning(
            "AI provider %s failed (%s): %s | body=%s",
            sanitize_log_value(provider),
            code,
            sanitize_log_value(str(e)),
            sanitize_log_value(detail_from(e)),
            exc_info=True,
        )
        if raise_on_error:
            if provider == "gemini" and code == "model_unavailable":
                # Only on the human-facing paths (the connection test and the
                # single-title Inspector re-match set raise_on_error). The bulk
                # matcher would pay one extra request per title for a message
                # nobody reads.
                message = _with_model_hint(
                    message, model, await _gemini_available_models(api_key, timeout)
                )
            raise AIProviderError(message, code=code, detail=detail_from(e)) from e
        return None
    except Exception as e:
        logger.warning(
            "AI provider %s unexpected error: %s",
            sanitize_log_value(provider),
            sanitize_log_value(str(e)),
            exc_info=True,
        )
        if raise_on_error:
            # Deliberate: let unexpected (non-transport) errors propagate unwrapped so
            # callers classify them as internal errors, not retryable provider errors.
            raise
        return None

    if result is None and raise_on_error:
        # The transport succeeded but the body was empty or unparseable. Callers
        # with raise_on_error set need this separated from "the model ran and had
        # no confident answer", which is also a None from the layer above.
        raise AIProviderError(
            _CAUSE_MESSAGES["malformed_response"].format(
                provider=_PROVIDER_LABELS.get(provider, provider)
            ),
            code="malformed_response",
        )
    return result


def _to_gemini_schema(schema):
    """Translate a standard JSON Schema into Gemini's OpenAPI-subset dialect.

    Gemini's ``responseSchema`` is Protobuf-backed and accepts only a single
    scalar ``type`` plus a separate ``nullable`` flag. A JSON-Schema union such
    as ``type: ["object", "null"]`` is rejected with HTTP 400 ("Proto field is
    not repeating, cannot start list"), which silently disables *all* Gemini
    structured-output calls. This rewrites union types to ``type: <T>`` +
    ``nullable: True`` and recurses through ``properties``/``items`` so nested
    shapes are converted too. Returns a new object; the caller's schema is left
    unmutated (it is shared with other providers).
    """
    if isinstance(schema, list):
        return [_to_gemini_schema(s) for s in schema]
    if not isinstance(schema, dict):
        return schema

    out: dict = {}
    for key, value in schema.items():
        if key == "type" and isinstance(value, list):
            non_null = [t for t in value if t != "null"]
            if "null" in value:
                out["nullable"] = True
            # Gemini takes a single type; keep the first concrete one.
            out["type"] = non_null[0] if non_null else "null"
        elif key == "properties" and isinstance(value, dict):
            out["properties"] = {k: _to_gemini_schema(v) for k, v in value.items()}
        elif key == "items":
            out["items"] = _to_gemini_schema(value)
        else:
            out[key] = value
    return out


def _extract_first_json_object(text: str) -> str | None:
    """Return the first balanced {...} span in ``text``, or None.

    Small local models frequently wrap their answer in prose ("Let me think...
    the answer is: {...}"), which no amount of prompting reliably suppresses.
    Brace counting is string-aware so that a '}' inside a value (an episode
    title, say) does not truncate the span, and escape-aware so a quote escaped
    inside a string does not flip the in-string state.
    """
    start = text.find("{")
    if start == -1:
        return None

    depth = 0
    in_string = False
    escaped = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start : i + 1]
    return None


def _parse_json_text(text: str | None) -> dict | None:
    """Parse JSON, tolerating ```json fences, surrounding whitespace, and a
    reasoning preamble or trailing commentary around the JSON object.

    Accepts None so a provider that sends an explicit null text field yields a
    clean "no usable result" rather than an AttributeError.
    """
    if not text:
        return None
    text = text.strip()
    if text.startswith("```"):
        lines = [ln for ln in text.split("\n") if not ln.strip().startswith("```")]
        text = "\n".join(lines)
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        # Last resort, and only on a path that has already failed: pull the first
        # balanced object out of surrounding prose. Reached in practice only for
        # local models, so it cannot regress the hosted providers.
        candidate = _extract_first_json_object(text)
        if candidate is not None and candidate != text:
            try:
                data = json.loads(candidate)
            except json.JSONDecodeError:
                logger.warning("Failed to parse AI response as JSON: %s", text[:200])
                return None
            return data if isinstance(data, dict) else None
        logger.warning("Failed to parse AI response as JSON: %s", text[:200])
        return None
    return data if isinstance(data, dict) else None


async def _call_anthropic(
    prompt: str, api_key: str, model: str, max_tokens: int, timeout: float
) -> dict | None:
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(
            ANTHROPIC_API_URL,
            headers={
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            json={
                "model": model,
                "max_tokens": max_tokens,
                "messages": [{"role": "user", "content": prompt}],
            },
        )
        resp.raise_for_status()
        data = resp.json()
        if data.get("stop_reason") == "max_tokens":
            raise _TruncatedResponse
        content = data.get("content") or []
        if not content:
            return None
        text = content[0].get("text") or ""
        return _parse_json_text(text)


async def _call_openai_compatible(
    prompt: str,
    api_key: str,
    api_url: str,
    model: str,
    max_tokens: int,
    schema: dict | None,
    timeout: float,
    json_schema_mode: bool = False,
    warn_on_model_substitution: bool = False,
    temperature: float | None = 0,
) -> dict | None:
    body: dict = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
    }
    # Respect local server/model sampling defaults. Forcing greedy decoding can
    # trap reasoning models in repetition before they reach the JSON response.
    if temperature is not None:
        body["temperature"] = temperature
    if schema is not None:
        if json_schema_mode:
            # LM Studio rejects {"type": "json_object"} outright with
            # "'response_format.type' must be 'json_schema' or 'text'", so it gets
            # the richer form. This is strictly better where supported: the server
            # constrains generation to the schema rather than merely to "some JSON".
            # openai/openrouter already work on json_object and are left alone to
            # avoid needless risk to existing users; ollama is not installed on this
            # machine to verify against, and its documented OpenAI-compatibility
            # explicitly lists json_object as supported, so it stays on the
            # documented-safe path too.
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "response", "strict": True, "schema": schema},
            }
        else:
            body["response_format"] = {"type": "json_object"}

    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(
            api_url,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json=body,
        )
        resp.raise_for_status()
        data = resp.json()
        _warn_on_model_substitution(model, data, warn=warn_on_model_substitution)
        choices = data.get("choices") or []
        if not choices:
            return None
        if choices[0].get("finish_reason") == "length":
            raise _TruncatedResponse
        text = choices[0].get("message", {}).get("content") or ""
        return _parse_json_text(text)


def _warn_on_model_substitution(requested: str, data: dict, *, warn: bool) -> None:
    """Log when the server answered with a model other than the one asked for.

    LM Studio serves whichever model is currently loaded when asked for one it
    does not have, returning HTTP 200 with no error. ``validate_ai`` catches a
    typo up front by checking the server's model list, but that runs only when
    the user presses Test Connection: swapping the loaded model afterwards would
    otherwise let real matches run on a different model silently, and nothing in
    the result would show it.

    The response body names the model that actually answered, so this costs no
    extra request. It is a log line rather than a failure because the reply is
    still usable and refusing it would strand a job over a warning.

    Only for local providers. Hosted APIs legitimately answer with a pinned
    version of the requested id ("gpt-4o-mini" -> "gpt-4o-mini-2024-07-18"),
    which is why the prefix check below is not enough on its own.
    """
    if not warn:
        return
    answered = str((data or {}).get("model") or "")
    if answered and not answered.startswith(requested):
        logger.warning(
            "Local AI server answered with model %s, not the requested %s. "
            "The configured model may no longer be loaded.",
            sanitize_log_value(answered),
            sanitize_log_value(requested),
        )


async def _call_gemini(
    prompt: str,
    api_key: str,
    model: str,
    max_tokens: int,
    schema: dict | None,
    timeout: float,
) -> dict | None:
    url = f"{GEMINI_API_BASE}/{model}:generateContent"
    generation_config: dict = {
        "responseMimeType": "application/json",
        "maxOutputTokens": max_tokens,
        "temperature": 0,
    }
    if schema is not None:
        generation_config["responseSchema"] = _to_gemini_schema(schema)

    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": generation_config,
    }

    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(
            url,
            headers={
                "x-goog-api-key": api_key,
                "Content-Type": "application/json",
            },
            json=body,
        )
        resp.raise_for_status()
        data = resp.json()
        candidates = data.get("candidates") or []
        if not candidates:
            return None
        if candidates[0].get("finishReason") == "MAX_TOKENS":
            raise _TruncatedResponse
        parts = candidates[0].get("content", {}).get("parts") or []
        if not parts:
            return None
        text = parts[0].get("text") or ""
        return _parse_json_text(text)
