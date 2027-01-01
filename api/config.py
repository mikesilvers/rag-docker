import re
import sys
from urllib.parse import urlsplit

from pydantic import SecretStr, ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource

# The LLM when LLM_MODEL isn't set (#647).
DEFAULT_LLM_MODEL = "llama3.1:8b"
# The Claude model when ANTHROPIC_MODEL isn't set (#1105).
DEFAULT_ANTHROPIC_MODEL = "claude-opus-5-5"
# Each anonymous Q&A limit's allowed range (#1109).
_ANONYMOUS_LIMITS = {
    "anonymous_qa_per_address_per_minute": (1, 1000),
    "anonymous_qa_per_minute": (1, 10000),
    "anonymous_qa_per_day": (0, 1000000),
    "anonymous_qa_max_running": (1, 32),
    "anonymous_qa_max_question_chars": (1, 4000),
}
# The input filter's and the answer's limits and the spending cap (#1110); 0 turns each off.
_INPUT_LIMITS = {
    "query_max_question_chars": (0, 100000),
    "query_per_user_per_minute": (0, 100000),
    "query_per_address_per_minute": (0, 100000),
    "answer_max_tokens": (0, 16000),
    "daily_spend_cap_usd": (0, 1000000),
    "anthropic_input_usd_per_mtok": (0, 10000),
    "anthropic_output_usd_per_mtok": (0, 10000),
}


def _webhook_url(url: str) -> bool:
    """http:// or https:// with a host, at most 2000 characters, no spaces or
    control characters."""
    if len(url) > 2000 or any(ord(c) <= 0x20 or ord(c) == 0x7f for c in url):
        return False
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(host)


class _WithoutComposeKeys(PydanticBaseSettingsSource):
    """The .env file's settings without Docker Compose's own keys (#1203).

    A second install's .env sets COMPOSE_PROJECT_NAME, and LAN mode's may set
    COMPOSE_FILE (README). Compose reads them, not the API, so they are left
    out here; every other key the API doesn't know is still refused.
    """

    def __init__(self, source: PydanticBaseSettingsSource):
        super().__init__(source.settings_cls)
        self._source = source

    def get_field_value(self, field, field_name):
        return None, "", False

    def __call__(self) -> dict:
        return {key: value for key, value in self._source().items() if not key.lower().startswith("compose_")}


class Settings(BaseSettings):
    weaviate_host: str = "localhost"
    weaviate_port: int = 8080
    ollama_host: str = "localhost"
    ollama_port: int = 11434
    # External Ollama mode (#673), set only by docker-compose.external-ollama.yml.
    # When true the stack runs no Ollama of its own: the API uses one on the host
    # (usually a native install shared with other apps), never reads or writes a
    # model store, and refuses exports with models.
    rag_external_ollama: bool = False
    # Sent with rag-docker's own Ollama requests in both modes (#673), never set
    # on the Ollama server, which may be shared: num_ctx with the LLM chat
    # requests only (an embedding request keeps the model's own context), and
    # keep_alive with every request. The defaults are Ollama 0.3.14's, so the
    # contained stack's results don't change.
    ollama_num_ctx: int = 2048
    ollama_keep_alive: str = "5m"
    # Ollama's `think` option (#1214), sent with the LLM chat requests only
    # when set: `true` or `false`. Empty sends nothing, so an Ollama that
    # doesn't know the option (the bundled 0.3.14) gets the request it gets today.
    ollama_think: str = ""
    # Two LLMs (#671): the build model prepares documents and writes gold
    # standard pairs; the answer model answers questions. Each is its own
    # setting when set and not empty, else LLM_MODEL, else DEFAULT_LLM_MODEL.
    # Code reads only the resolved `build_model` and `answer_model` below,
    # never these three fields directly.
    llm_model: str = DEFAULT_LLM_MODEL
    build_llm_model: str = ""
    answer_llm_model: str = ""
    # Who answers questions (#1105): `ollama`, the local answer model above, or
    # `anthropic`, a hosted Claude model. With `anthropic`, each question, the
    # passages retrieved for it (with their source file names in the engineer
    # format), the collection's answer instructions and the names of the
    # references shown (#1107) leave this host. The three settings below are
    # used, and checked, only then. The key comes from exactly one of the last
    # two and is read once, at start; code reads `hosted_answers` below, never
    # the provider.
    answer_llm_provider: str = "ollama"
    anthropic_model: str = DEFAULT_ANTHROPIC_MODEL
    anthropic_api_key: SecretStr = SecretStr("")
    anthropic_api_key_file: str = ""
    embed_model: str = "nomic-embed-text"
    upload_dir: str = "/app/uploads"
    # Retained original documents, content-addressed per collection. Kept in
    # its own volume because it grows with the corpus, unlike upload_dir which
    # holds only small config and session files.
    sources_dir: str = "/app/sources"
    # Written export packages. A host bind mount, not a named volume: the
    # whole point is that the user can pick the file up and carry it away.
    exports_dir: str = "/app/exports"
    # Text sources of exact references (#1107), one JSON file each, mounted
    # read-only by docker-compose.references.yml. The folder is absent without it.
    references_dir: str = "/app/references"
    # How long a package this instance exported stays in exports_dir when nobody
    # downloads it (#677), in whole hours, 1 to 720. Counted from the export's
    # finish; the sweep (services/package_retention.py) deletes it after that.
    # Packages copied in to be imported are never expired.
    export_retention_hours: int = 24
    # Ollama's model store, mounted from the same volume the ollama service
    # uses. Only touched when a package bundles models.
    ollama_models_dir: str = "/ollama"
    # Reported by /health/details and compared against the memory Docker actually
    # provides. Raise it in docker-compose.yml; no rebuild required.
    recommended_memory_gb: float = 12.0
    # The most an upload's ZIPs may expand to, in bytes, summed over every ZIP
    # in one request, gzipped members' output included (#298). A small ZIP of
    # zeros can otherwise unpack to gigabytes and fill Docker's disk.
    max_zip_expanded_bytes: int = 2 * 1024 * 1024 * 1024
    # The most entries one ZIP may hold, folders included (#28), and the most a
    # member of 1 MiB or more may expand relative to its compressed size, as
    # declared and as actually read. Members under 1 MiB are exempt from the ratio.
    max_zip_members: int = 5000
    max_zip_member_ratio: int = 200
    # The caps on an imported package's TAR (#317): the most its members' sizes
    # may add up to, and the most entries it may hold, folders included. A
    # package carrying models is several GB, so these are not the ZIP caps.
    # Checked as each header is read, before the member is extracted.
    max_package_expanded_bytes: int = 16 * 1024 * 1024 * 1024
    max_package_members: int = 100000
    # Accounts, sessions and the login throttle (#25): one SQLite file in the
    # auth_data volume. Not /app/auth, which would hide the `auth` package that
    # `python -m auth` runs.
    auth_dir: str = "/app/auth_data"
    # Marks the session cookie Secure. Off for the loopback HTTP profile, where a
    # Secure cookie would never be sent back; LAN mode serves TLS and turns it on (#26).
    auth_cookie_secure: bool = False
    # LAN mode (#26), set only by docker-compose.lan.yml. When true the API
    # refuses to start unless the cookie is Secure and an enabled Engineer
    # exists (lan_mode.py).
    rag_lan_mode: bool = False
    # Query-only mode (#670), set only by docker-compose.query-only.yml. When
    # true the API refuses every route that creates, changes or deletes a
    # collection or its data (auth/policy.py QUERY_ONLY_REFUSED) with
    # 403 QUERY_ONLY; collections are loaded on the host with `python -m loader`.
    rag_query_only: bool = False
    # Anonymous questions to one collection (#1109), set to true only by
    # docker-compose.anonymous-qa.yml. Then an Engineer opens one collection
    # with PUT /anonymous-qa/settings, and POST /anonymous-qa/query answers
    # questions on it without an account (routers/anonymous_qa.py).
    rag_anonymous_qa: bool = False
    # Its limits (#1109), also set by the overlay: questions admitted from one
    # client address and from all addresses in any 60 seconds, per UTC day
    # (0 = no daily cap, refused with the hosted model), answered at once, and
    # the characters in a question.
    anonymous_qa_per_address_per_minute: int = 5
    anonymous_qa_per_minute: int = 20
    anonymous_qa_per_day: int = 500
    anonymous_qa_max_running: int = 2
    anonymous_qa_max_question_chars: int = 1000
    # The audit log (#29): append-only JSON Lines in the ingest_uploads volume,
    # rotated by size (services/audit.py). The folder is its own setting so
    # tests that point upload_dir elsewhere don't find an audit/ folder there.
    audit_dir: str = "/app/uploads/audit"
    # Whether a query's question text is recorded. Off by default; an operator
    # setting only, no route or page changes it.
    audit_log_questions: bool = False
    # audit.jsonl is rotated once it reaches this size; this many rotated files
    # are kept (audit.jsonl.1 newest), the oldest beyond them deleted.
    audit_log_max_bytes: int = 10 * 1024 * 1024
    audit_log_keep: int = 10
    # Guardrail events (#1115) are kept in day files (guardrail-YYYY-MM-DD.jsonl,
    # beside audit.jsonl) for this many UTC days, today included, then deleted.
    guardrail_log_retention_days: int = 30
    # A day file grows to at most this many bytes (#1110): past it, that day's
    # events are counted in memory, not written.
    guardrail_log_max_bytes_per_day: int = 50 * 1024 * 1024
    # The input filter (#1110), on POST /query: the characters in a question,
    # and questions admitted per signed-in user and per client address in any
    # 60 seconds (in memory). 0 turns each off.
    query_max_question_chars: int = 4000
    query_per_user_per_minute: int = 30
    query_per_address_per_minute: int = 60
    # The most tokens an answer may have (#1110): Ollama's num_predict for the
    # answer model, the Anthropic API's max_tokens. 0: the model's own limit.
    answer_max_tokens: int = 0
    # The hosted model's daily spending cap in USD, per UTC day (#1110,
    # services/spend.py), from the operator's prices per million tokens. 0: off.
    daily_spend_cap_usd: float = 0.0
    anthropic_input_usd_per_mtok: float = 0.0
    anthropic_output_usd_per_mtok: float = 0.0
    # Where operator alerts are POSTed as JSON (#1110, services/alerts.py).
    # Empty: no webhook. A secret: a URL can hold a token.
    alert_webhook_url: SecretStr = SecretStr("")
    # The preparation area (#638): raw documents uploaded for preparation and
    # their prepared parts, in the rag_preparation volume, until deleted.
    preparation_dir: str = "/app/preparation"
    # The most the area's files may hold, raw and prepared together. A
    # best-effort cap: each upload and each prepared part is checked before it
    # is written, nothing is reserved, so writes running at once can pass it
    # briefly (maintainer's decision, #638).
    max_preparation_bytes: int = 20 * 1024 * 1024 * 1024

    @field_validator("auth_cookie_secure", "rag_lan_mode", "rag_query_only", "rag_external_ollama",
                     "audit_log_questions", "rag_anonymous_qa", mode="before")
    @classmethod
    def _exact_boolean(cls, value, info):
        # pydantic would read "1", "yes" or "on" as true. A typo in a security
        # setting must stop the API instead of silently meaning something.
        if isinstance(value, bool):
            return value
        if value in ("true", "false"):
            return value == "true"
        raise ValueError(f"{info.field_name.upper()} must be exactly true or false")

    @field_validator("ollama_num_ctx")
    @classmethod
    def _num_ctx(cls, value):
        if not 256 <= value <= 1048576:
            raise ValueError("OLLAMA_NUM_CTX must be 256 to 1048576")
        return value

    @field_validator("ollama_keep_alive")
    @classmethod
    def _keep_alive(cls, value):
        # A duration as Ollama reads it: whole seconds (`300`, `-1`), which
        # ollama_client.keep_alive() sends as a JSON number, or units (`5m`,
        # `1h30m`, `500ms`), sent as a string. Anything else would fail every request.
        if not (re.fullmatch(r"-?[0-9]+", value)
                or re.fullmatch(r"-?([0-9]+(\.[0-9]+)?(ms|s|m|h))+", value)):
            raise ValueError("OLLAMA_KEEP_ALIVE must be a duration such as 5m, 1h30m, 300 or -1")
        return value

    @field_validator("ollama_think")
    @classmethod
    def _think(cls, value):
        # Exact values, as for the true/false settings: a typo stops the API.
        if value not in ("", "true", "false"):
            raise ValueError("OLLAMA_THINK must be empty, true or false")
        return value

    @field_validator("audit_log_max_bytes")
    @classmethod
    def _rotation_size(cls, value):
        # One record must fit; a smaller limit would rotate on every write.
        if value < 4096:
            raise ValueError("AUDIT_LOG_MAX_BYTES must be at least 4096")
        return value

    @field_validator("max_preparation_bytes")
    @classmethod
    def _preparation_cap(cls, value):
        if value < 1024 * 1024:
            raise ValueError("MAX_PREPARATION_BYTES must be at least 1048576")
        return value

    @field_validator("max_package_expanded_bytes", "max_package_members")
    @classmethod
    def _package_cap(cls, value, info):
        # 0 or less would refuse every package import (#599).
        if value < 1:
            raise ValueError(f"{info.field_name.upper()} must be at least 1")
        return value

    @field_validator("export_retention_hours")
    @classmethod
    def _retention_hours(cls, value):
        # No value turns expiry off (#677): a package must not stay for good.
        if not 1 <= value <= 720:
            raise ValueError("EXPORT_RETENTION_HOURS must be 1 to 720")
        return value

    @field_validator("audit_log_keep")
    @classmethod
    def _rotation_keep(cls, value):
        if not 1 <= value <= 1000:
            raise ValueError("AUDIT_LOG_KEEP must be 1 to 1000")
        return value

    @field_validator("guardrail_log_retention_days")
    @classmethod
    def _guardrail_retention(cls, value):
        if not 1 <= value <= 3650:
            raise ValueError("GUARDRAIL_LOG_RETENTION_DAYS must be 1 to 3650")
        return value

    @field_validator("guardrail_log_max_bytes_per_day")
    @classmethod
    def _guardrail_day_bytes(cls, value):
        # Room for the longest event (a 2,000-character question), up to 10 GiB.
        if not 65536 <= value <= 10 * 1024 ** 3:
            raise ValueError("GUARDRAIL_LOG_MAX_BYTES_PER_DAY must be 65536 to 10737418240")
        return value

    @field_validator("anonymous_qa_per_address_per_minute", "anonymous_qa_per_minute", "anonymous_qa_per_day",
                     "anonymous_qa_max_running", "anonymous_qa_max_question_chars")
    @classmethod
    def _anonymous_limits(cls, value, info):
        low, high = _ANONYMOUS_LIMITS[info.field_name]
        if not low <= value <= high:
            raise ValueError(f"{info.field_name.upper()} must be {low} to {high}")
        return value

    @field_validator(*_INPUT_LIMITS)
    @classmethod
    def _input_limits(cls, value, info):
        # Also refuses nan and inf, which a float field accepts.
        low, high = _INPUT_LIMITS[info.field_name]
        if not low <= value <= high:
            raise ValueError(f"{info.field_name.upper()} must be {low} to {high}")
        return value

    @field_validator("alert_webhook_url")
    @classmethod
    def _webhook(cls, value):
        # The message never holds the URL, which can hold a token (#1110).
        url = value.get_secret_value()
        if url and not _webhook_url(url):
            raise ValueError("ALERT_WEBHOOK_URL must be an http:// or https:// URL")
        return value

    @field_validator("answer_llm_provider", mode="before")
    @classmethod
    def _provider(cls, value):
        # A typo must not quietly choose where questions are sent (#1105).
        if value in ("", "ollama", "anthropic"):
            return value or "ollama"
        raise ValueError("ANSWER_LLM_PROVIDER must be exactly ollama or anthropic")

    @model_validator(mode="after")
    def _hosted_model(self):
        # No message here may hold the key or the file's content (#1105).
        if not self.hosted_answers:
            return self
        self.anthropic_model = self.anthropic_model or DEFAULT_ANTHROPIC_MODEL
        if not re.fullmatch(r"[A-Za-z0-9._:-]{1,100}", self.anthropic_model):
            raise ValueError("ANTHROPIC_MODEL must be a Claude model ID: 1 to 100 letters, digits "
                             "and . _ : -")
        given, path = self.anthropic_api_key.get_secret_value(), self.anthropic_api_key_file
        if bool(given) == bool(path):
            raise ValueError("ANSWER_LLM_PROVIDER=anthropic needs exactly one of ANTHROPIC_API_KEY_FILE "
                             f"and ANTHROPIC_API_KEY; {'both are' if given else 'neither is'} set")
        source, key = "ANTHROPIC_API_KEY", given.encode("utf-8", "replace")
        if path:
            source = "ANTHROPIC_API_KEY_FILE"
            try:
                with open(path, "rb") as file:
                    key = file.read(4096)
            except (OSError, ValueError) as error:
                raise ValueError(f"{source} can't be read ({type(error).__name__})") from None
        key = key.strip()
        if not key:
            raise ValueError(f"{source} holds no key: it is empty")
        if not re.fullmatch(rb"[\x21-\x7e]{1,1000}", key):
            raise ValueError(f"{source} doesn't hold a key: it must be one line of at most 1000 "
                             "printable ASCII characters, without spaces")
        self.anthropic_api_key = SecretStr(key.decode("ascii"))
        return self

    @model_validator(mode="after")
    def _anonymous_cap(self):
        # Each anonymous question may be billed with the hosted model (#1109).
        if self.rag_anonymous_qa and self.hosted_answers and self.anonymous_qa_per_day == 0:
            raise ValueError("RAG_ANONYMOUS_QA=true with ANSWER_LLM_PROVIDER=anthropic needs "
                             "ANONYMOUS_QA_PER_DAY above 0, a daily cap on paid questions")
        return self

    @model_validator(mode="after")
    def _spend_prices(self):
        # A cap is counted from the operator's prices (#1110).
        if (self.hosted_answers and self.daily_spend_cap_usd > 0
                and not (self.anthropic_input_usd_per_mtok > 0 and self.anthropic_output_usd_per_mtok > 0)):
            raise ValueError("DAILY_SPEND_CAP_USD needs ANTHROPIC_INPUT_USD_PER_MTOK and "
                             "ANTHROPIC_OUTPUT_USD_PER_MTOK above 0")
        return self

    @property
    def hosted_answers(self) -> bool:
        """Whether the Anthropic API answers questions, not the local answer model (#1105)."""
        return self.answer_llm_provider == "anthropic"

    @property
    def build_model(self) -> str:
        """The LLM for preparation and gold standard generation (#671)."""
        return self.build_llm_model or self.llm_model or DEFAULT_LLM_MODEL

    @property
    def answer_model(self) -> str:
        """The LLM that answers questions (#671)."""
        return self.answer_llm_model or self.llm_model or DEFAULT_LLM_MODEL

    @classmethod
    def settings_customise_sources(cls, settings_cls, init_settings, env_settings, dotenv_settings,
                                   file_secret_settings):
        # pydantic-settings' own order, with Compose's keys left out of .env (#1203).
        return init_settings, env_settings, _WithoutComposeKeys(dotenv_settings), file_secret_settings

    class Config:
        env_file = ".env"
        # A ValidationError's text would otherwise show the values given, the
        # Anthropic key included (#1105).
        hide_input_in_errors = True


def refusal_lines(error: ValidationError) -> list[str]:
    """One `Settings refused:` line per invalid setting (#555), without the values given."""
    reasons: dict[str, list[str]] = {}
    for item in error.errors(include_url=False, include_input=False):
        name = ".".join(str(part) for part in item["loc"]).upper()
        own = str(item["ctx"]["error"]) if item["type"] == "value_error" and "error" in item.get("ctx", {}) else ""
        message = own or item["msg"]
        reason = message if not name or name in message else f"{name}: {message}"
        reasons.setdefault(name, []).append(reason)
    return ["Settings refused: " + "; ".join(parts) for parts in reasons.values()]


def _load() -> Settings:
    # An invalid setting stops the API, and anything else importing this
    # module, with one line per setting and no traceback (#555), like LAN
    # mode's refusal: SystemExit isn't printed as a traceback.
    try:
        return Settings()
    except ValidationError as error:
        for line in refusal_lines(error):
            print(line, file=sys.stderr, flush=True)
        raise SystemExit(1) from None


settings = _load()
