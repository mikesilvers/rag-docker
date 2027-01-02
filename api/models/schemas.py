from __future__ import annotations
import unicodedata
from typing import Any, Optional, Annotated, Literal
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, BeforeValidator, ValidationError, field_validator, model_validator, SecretStr, StrictBool, StrictInt

from services.age_stream import KEY_FILE_MAX
from services.collection_writes import canonical


def _numeric(value):
    if isinstance(value, bool):
        raise ValueError("A numeric setting cannot be a boolean")
    return value


IndexType = Literal["hnsw", "flat"]
DistanceMetric = Literal["cosine", "dot", "l2-squared"]
RetrievalMode = Literal["hnsw", "flat", "hybrid", "semantic"]
ResponseFormat = Literal["end_user", "engineer"]
ChunkingStrategy = Literal["fixed", "overlap", "language", "context_aware", "semantic"]
PositiveSize = Annotated[int, BeforeValidator(_numeric), Field(ge=1)]
NonnegativeSize = Annotated[int, BeforeValidator(_numeric), Field(ge=0)]
# Chunk bounds (#53): at least 50 characters, so a size-driven strategy can't
# be asked for one-character chunks; at most 6,000, about the 1,500 tokens the
# embedding model reads. `semantic` splits by similarity and ignores
# chunk_size, so these don't bound its chunks. They apply to settings being
# saved or used; a saved configuration from before them is still served and
# exported as it is.
ChunkSize = Annotated[int, BeforeValidator(_numeric), Field(ge=50, le=6000)]
MinChunkSize = Annotated[int, BeforeValidator(_numeric), Field(ge=0, le=6000)]
UnitInterval = Annotated[float, BeforeValidator(_numeric), Field(ge=0, le=1, allow_inf_nan=False)]
TopK = Annotated[int, BeforeValidator(_numeric), Field(ge=1, le=50)]
SEARCH_EF_MIN, SEARCH_EF_MAX = 16, 512
SearchEf = Annotated[int, BeforeValidator(_numeric), Field(ge=SEARCH_EF_MIN, le=SEARCH_EF_MAX)]
OVERLAP_RULE = "chunk_overlap must be smaller than chunk_size for overlap/language"
# A collection name as a caller sends it, replaced by the name Weaviate stores
# (first character upper-cased), so every file, registry entry, session, metric
# and guard is keyed by one spelling (#372). At most COLLECTION_NAME_MAX
# characters, checked before that: Weaviate's longest class name
# (ClassNameMaxLength in its entities/schema/validation.go), so a longer one
# can't be a collection and is refused, 422 INVALID_PARAMETER, before it reaches
# access.chain, whose work grows with the name's length (#1197).
COLLECTION_NAME_MAX = 255
CollectionName = Annotated[str, Field(max_length=COLLECTION_NAME_MAX), AfterValidator(canonical)]


# ── Collections ──────────────────────────────────────────────────────────────

class HnswConfig(BaseModel):
    efConstruction: Annotated[int, BeforeValidator(_numeric), Field(ge=64, le=512)] = 128
    maxConnections: Annotated[int, BeforeValidator(_numeric), Field(ge=16, le=128)] = 64
    ef: SearchEf = 64


class CreateCollectionRequest(BaseModel):
    name: CollectionName
    index_type: IndexType = "hnsw"
    distance_metric: DistanceMetric = "cosine"
    hnsw_config: HnswConfig = HnswConfig()


class StoredHnswConfig(BaseModel):
    # Existing SDK/server settings may exceed the workbench's new-request UI
    # ranges. Preserve them during import/rebuild without accepting booleans,
    # zero/negative sizes or unsupported index/distance names.
    efConstruction: PositiveSize = 128
    maxConnections: PositiveSize = 64
    ef: Annotated[int, BeforeValidator(_numeric), Field(ge=-1)] = 64

    @field_validator("ef")
    @classmethod
    def _nonzero_ef(cls, value):
        if value == 0:
            raise ValueError("Stored ef must be -1 (dynamic) or positive")
        return value


class StoredCollectionRequest(CreateCollectionRequest):
    hnsw_config: StoredHnswConfig = StoredHnswConfig()


class CollectionInfo(BaseModel):
    name: str
    object_count: int
    index_type: str
    distance_metric: str
    created_at: Optional[str]
    hnsw_config: Optional[dict[str, int]] = None


class CollectionsResponse(BaseModel):
    collections: list[CollectionInfo]


class CollectionAccessRequest(BaseModel):
    """PUT /collections/{name}/access (#606): the whole state at once. Open
    takes no names; restricted grants exactly the people, service principals
    and groups (#784) named (none: Engineers only). A body without `groups`
    grants no group."""
    model_config = ConfigDict(extra="forbid")
    restricted: bool
    users: list[Annotated[str, Field(max_length=64)]] = Field(default_factory=list, max_length=1000)
    service_principals: list[Annotated[str, Field(max_length=64)]] = Field(default_factory=list, max_length=1000)
    groups: list[Annotated[str, Field(max_length=64)]] = Field(default_factory=list, max_length=1000)

    @model_validator(mode="after")
    def _names_only_when_restricted(self):
        if not self.restricted and (self.users or self.service_principals or self.groups):
            raise ValueError("an open collection takes no users, service principals or groups")
        return self


class CollectionAccessResponse(BaseModel):
    restricted: bool
    users: list[str]
    service_principals: list[str]
    groups: list[str]


# ── Ingest ────────────────────────────────────────────────────────────────────

class IngestUploadResponse(BaseModel):
    job_id: str
    status: str
    files_queued: int
    collection: str


class FileProgress(BaseModel):
    """One file of an ingest job, for its time estimate (#614)."""
    file: str
    # Chunks (and their characters) made from the file so far, and those stored.
    chunks: int = 0
    chunks_stored: int = 0
    characters: int = 0
    characters_stored: int = 0
    # The whole file is chunked; false while a split file may have more parts.
    chunked: bool = False
    failed: bool = False
    # Computed when the status is read, while the job runs; else null.
    seconds_left: float | None = None


class ScanFlag(BaseModel):
    """A passage of a transcript the ingest scan flagged (#1114): still stored."""
    file: str
    start_seconds: float | None = None
    end_seconds: float | None = None
    reason: str


class HeldEntry(BaseModel):
    """A passage the passage check held (#1118): not stored until released
    (GET /ingest/held/{collection}). `pattern` is the id of the injection
    pattern it matched, for `injection_pattern`."""
    file: str
    id: str
    reason: str
    pattern: str | None = None


class ScanSummary(BaseModel):
    """What the ingest scan removed, redacted, excluded, flagged and held in a
    job's completed files (#1114, #1118). Older records read back as zeros."""
    invisible_removed: int = 0
    hidden_removed: int = 0
    pii_redacted: int = 0
    chunks_excluded: int = 0
    cues_cut: int = 0
    flags: list[ScanFlag] = []
    flags_omitted: int = 0
    chunks_held: int = 0
    held: list[HeldEntry] = []
    held_omitted: int = 0


class SourceHash(BaseModel):
    """The SHA-256 of a file's bytes as uploaded, as the retained-source index keeps it."""
    file: str
    sha256: str


class JobStatusResponse(BaseModel):
    job_id: str
    status: str
    files_total: int
    files_completed: int
    files_failed: int
    chunks_stored: int
    # Chunks sent to Weaviate and those it acknowledged without a per-chunk
    # error, including ones removed again because the check failed (#302).
    # Null on records written before they existed, where 0 would be untrue.
    chunks_submitted: int | None = None
    chunks_accepted: int | None = None
    errors: list[str]
    # Files the caller sent that could not be parsed at all; they never
    # became part of files_total, so without this they vanish silently. Also
    # inputs replaced by a later one with the same name in the upload (#22).
    skipped: list[str] = []
    # Earlier chunks of the same names that this job removed (#22). Records
    # written before the field existed read back as 0.
    chunks_replaced: int = 0
    # Files over the per-file limits, stored as parts `<name> (part N)` (#621):
    # one entry per such file that completed. Older records read back as [].
    split: list[str] = []
    # The time estimate (#614; services/ingest_estimate): each file's chunk
    # count once it is chunked, at most the newest 100 (file_progress_omitted
    # counts the rest). The rate is the instance's, measured from stored parts;
    # it and the times left are null when nothing has been measured yet and
    # whenever the job isn't running. The job's time left counts only work
    # already chunked: seconds_left_is_minimum says when more may follow.
    file_progress: list[FileProgress] = []
    file_progress_omitted: int = 0
    files_not_chunked: int | None = None
    rate_characters_per_second: float | None = None
    seconds_left: float | None = None
    seconds_left_is_minimum: bool = False
    # The ingest scan (#1114): its counts and flags, and each retained file's
    # hash, at most SOURCE_HASHES_MAX (source_hashes_omitted counts the rest).
    scan: ScanSummary = Field(default_factory=ScanSummary)
    source_hashes: list[SourceHash] = []
    source_hashes_omitted: int = 0


def _scan_phrase(value: str) -> str:
    value = value.strip()
    if not 1 <= len(value) <= SCAN_PHRASE_MAX:
        raise ValueError(f"must be 1 to {SCAN_PHRASE_MAX} characters after trimming")
    if any(unicodedata.category(ch) == "Cc" for ch in value):
        raise ValueError("must not hold a control character")
    return value


SCAN_PHRASE_MAX = 200
SCAN_LIST_MAX = 100
ScanPhrase = Annotated[str, AfterValidator(_scan_phrase)]
ScanPhrases = Annotated[list[ScanPhrase], Field(max_length=SCAN_LIST_MAX)]


class ScanSettings(BaseModel):
    """The opt-in parts of the ingest scan (#1114; services/ingest_scan). The
    invisible-character and hidden-HTML strips and the source hash are always on.
    `pii_names` is the Presidio person-name scan (#1117); it shares `pii_allow`."""
    model_config = ConfigDict(extra="forbid")

    pii: StrictBool = False
    pii_allow: ScanPhrases = []
    pii_names: StrictBool = False
    exclude_topics: ScanPhrases = []
    audio_cuts: StrictBool = False
    transcript_checks: StrictBool = False
    transcript_phrases: ScanPhrases = []
    # The passage check (#1118): each chunk is matched against the injection
    # patterns and read by the local answer model; a chunk that looks like
    # instructions to an assistant is held for review, not stored.
    injection_check: StrictBool = False


class IngestConfig(BaseModel):
    chunking_strategy: ChunkingStrategy = "overlap"
    chunk_size: ChunkSize = 1000
    chunk_overlap: NonnegativeSize = 200
    similarity_threshold: Optional[UnitInterval] = None
    min_chunk_size: MinChunkSize = 100
    # The collection's ingest scan (#1114). A settings save without it keeps the
    # stored one (routers/ingest.py).
    scan: ScanSettings = Field(default_factory=ScanSettings)

    @model_validator(mode="after")
    def _relationships(self):
        if self.chunking_strategy in ("overlap", "language") and self.chunk_overlap >= self.chunk_size:
            raise ValueError(OVERLAP_RULE)
        return self


class StoredIngestConfig(IngestConfig):
    # Ingest settings in an import package (#510). A configuration saved before the
    # #53 chunk bounds is imported as it is, never clamped, so these two fields keep
    # the rules from before the bounds; every other save rule still applies.
    chunk_size: PositiveSize = 1000
    min_chunk_size: NonnegativeSize = 100


class IngestConfigResponse(BaseModel):
    collection: str
    chunking_strategy: str
    chunk_size: int
    chunk_overlap: int
    similarity_threshold: Optional[Annotated[float, Field(allow_inf_nan=False)]]   # JSON has no NaN (#515)
    min_chunk_size: int
    scan: ScanSettings = Field(default_factory=ScanSettings)
    is_default: bool


# ── Retrieval config ──────────────────────────────────────────────────────────

# These bounds apply to saves. A saved or packaged ef that is an integer outside
# SEARCH_EF_MIN-SEARCH_EF_MAX was stored before PR #108 and is inactive, so
# export and import clear it to null (retrieval_config.normalize), not refuse it.
class SaveRetrievalConfigBody(BaseModel):
    collection: CollectionName
    retrieval_mode: RetrievalMode = "hnsw"
    top_k: TopK = 5
    alpha: UnitInterval = 0.75
    ef: Optional[SearchEf] = None
    response_format: ResponseFormat = "end_user"


class RetrievalConfigResponse(BaseModel):
    collection: str
    retrieval_mode: str
    top_k: int
    alpha: Annotated[float, Field(allow_inf_nan=False)]   # JSON has no NaN (#477)
    ef: Optional[int]
    response_format: str
    is_default: bool


# ── Answer settings (#1106) ───────────────────────────────────────────────────

ANSWER_TOPICS_MAX = 10
ANSWER_TOPIC_MAX = 100


def _answer_text(value):
    """Cleaned before its length is checked: one kind of line end, no control
    characters, no lone surrogates (they can't be sent to the model), trimmed.
    A value that isn't text goes on to the type check, which refuses it. No
    message repeats the text."""
    if not isinstance(value, str):
        return value
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    for char in value:
        category = unicodedata.category(char)
        if category == "Cs" or (category == "Cc" and char not in "\n\t"):
            raise ValueError("must not hold control characters or lone surrogates")
    return value.strip()


def _optional_answer_text(value):
    """Empty text turns the setting off, like null."""
    value = _answer_text(value)
    return None if value == "" else value


def _answer_topic(value):
    value = _answer_text(value)
    if isinstance(value, str) and ("\n" in value or "\t" in value):
        raise ValueError("must be one line, without tabs")
    return value


AnswerRules = Annotated[Optional[Annotated[str, Field(max_length=2000)]], BeforeValidator(_optional_answer_text)]
AnswerText = Annotated[Optional[Annotated[str, Field(max_length=500)]], BeforeValidator(_optional_answer_text)]
AnswerTopic = Annotated[str, BeforeValidator(_answer_topic), Field(min_length=1, max_length=ANSWER_TOPIC_MAX)]
# The file <name>.json in the references folder (#1107). Whether it is there and
# usable is checked when it is saved and used, not here: a package can name one.
ReferenceSourceName = Annotated[
    Optional[Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")]], BeforeValidator(_optional_answer_text)]
AnswerTemperature = Annotated[float, BeforeValidator(_numeric), Field(ge=0, le=0.2, allow_inf_nan=False)]
# The lowest best-passage score a question is answered from (#1111), in the
# citation score's units. Their range depends on the retrieval mode and the
# metric (cosine -1 to 1, dot unbounded), so only a finite number is checked.
MinRetrievalScore = Annotated[float, BeforeValidator(_numeric), Field(allow_inf_nan=False)]


class SaveAnswerConfigBody(BaseModel):
    """How one collection's questions are answered. Every setting is optional;
    a save replaces the whole set, so one left out is off."""
    # An error about these settings never repeats their text.
    model_config = ConfigDict(hide_input_in_errors=True)

    collection: CollectionName
    rules: AnswerRules = None
    scope: AnswerText = None
    out_of_scope_reply: AnswerText = None
    no_answer_reply: AnswerText = None
    handoff_topics: Annotated[list[AnswerTopic], Field(max_length=ANSWER_TOPICS_MAX)] = []
    handoff_reply: AnswerText = None
    temperature: Optional[AnswerTemperature] = None
    reference_source: ReferenceSourceName = None
    min_retrieval_score: Optional[MinRetrievalScore] = None
    # The question gate (#1113): code and one check call before anything else.
    question_gate: StrictBool = False
    crisis_reply: AnswerText = None
    rule_change_reply: AnswerText = None

    @model_validator(mode="after")
    def _settings_that_work_together(self):
        # Each of these alone would be saved and then do nothing.
        if self.out_of_scope_reply is not None and self.scope is None:
            raise ValueError("out_of_scope_reply needs scope")
        if self.handoff_topics and self.handoff_reply is None:
            raise ValueError("handoff_topics needs handoff_reply")
        if self.handoff_reply is not None and not self.handoff_topics:
            raise ValueError("handoff_reply needs handoff_topics")
        if self.crisis_reply is not None and not self.question_gate:
            raise ValueError("crisis_reply needs question_gate")
        if self.rule_change_reply is not None and not self.question_gate:
            raise ValueError("rule_change_reply needs question_gate")
        return self


class AnswerConfigResponse(SaveAnswerConfigBody):
    is_default: bool


class HelpResponse(BaseModel):
    topic: str
    markdown: str


# ── Export / Import ───────────────────────────────────────────────────────────

# Passphrase length for an encrypted export (#27): long enough to resist
# guessing with scrypt in the way, short enough to bound the request.
PASSPHRASE_MIN = 12
PASSPHRASE_MAX = 1024


def _utf8_passphrase(v: Optional[SecretStr]) -> Optional[SecretStr]:
    """A passphrase is used as UTF-8. JSON can carry a lone surrogate (`\\ud800`),
    which has no UTF-8 form; it is refused here, as a 422, instead of failing in
    the worker (#27 review). The message never contains the value."""
    if v is not None:
        try:
            v.get_secret_value().encode("utf-8")
        except UnicodeEncodeError:
            raise ValueError("passphrase must be valid Unicode text (no lone surrogates)") from None
    return v


class ExportRequest(BaseModel):
    collection: CollectionName
    include_models: bool = False
    # How the package is encrypted (#676): a new X25519 key, written to a key
    # file beside it (the default); a passphrase (#27); or not at all, an
    # explicit opt-out refused in LAN mode. Left out, a request with a
    # passphrase is a passphrase export and one without is a key export.
    encryption: Optional[Literal["key", "passphrase", "none"]] = None
    # Given, the package is written encrypted as `.tar.gz.age` (#27).
    # SecretStr keeps it out of any repr or log line, and the 422 handler drops
    # `input`, so a refused passphrase is never echoed.
    passphrase: Optional[SecretStr] = None

    @model_validator(mode="after")
    def _encryption(self):
        if self.encryption is None:
            self.encryption = "passphrase" if self.passphrase is not None else "key"
        elif (self.encryption == "passphrase") != (self.passphrase is not None):
            raise ValueError("a passphrase goes with encryption 'passphrase', and that needs one")
        return self

    @field_validator("passphrase")
    @classmethod
    def _passphrase(cls, v: Optional[SecretStr]) -> Optional[SecretStr]:
        if v is not None and not PASSPHRASE_MIN <= len(v.get_secret_value()) <= PASSPHRASE_MAX:
            raise ValueError(f"passphrase must be {PASSPHRASE_MIN} to {PASSPHRASE_MAX} characters")
        return _utf8_passphrase(v)


class ExportStartResponse(BaseModel):
    job_id: str
    status: str
    collection: str


class ExportJobStatusResponse(BaseModel):
    job_id: str
    status: str
    collection: str
    chunks_written: int
    filename: Optional[str]
    size_bytes: Optional[int]
    source_document_count: Optional[int]
    fidelity: Optional[str]
    # What the package actually carries. A request for models that could not be
    # honoured comes back false, with the reason in `warnings`.
    models_bundled: Optional[bool]
    retrieve_script: Optional[bool]
    warnings: list[str]
    error: Optional[str]
    # Whether the package is encrypted (#27). Records from before #27 have no
    # such key.
    encrypted: bool = False
    # "key", "passphrase" or "none" (#676); records from before #676 read as
    # "passphrase" when encrypted, else "none".
    encryption: Optional[str] = None
    # A key export's key file (#676): its name, never its contents, and whether
    # it is still in ./exports (it is deleted by its own full download).
    key_filename: Optional[str] = None
    key_on_server: bool = False
    error_code: Optional[str] = None
    error_detail: Optional[dict] = None
    # When the package expires (UTC, #677): set for a completed export whose
    # package is still recorded, null once it is downloaded or swept.
    expires_at: Optional[str] = None


class ImportRequest(BaseModel):
    filename: str
    # Required, no default (spec §6.4): silently picking a conflict policy could
    # delete a collection the caller did not mean to touch.
    on_conflict: str
    # Required for a passphrase `.tar.gz.age` package and refused for any other
    # (#27). Its length is checked on export only; any encodable value is tried here.
    passphrase: Optional[SecretStr] = None
    # The text of the key file of a key-encrypted package (#676): required for
    # one and refused for any other. Never stored, logged or returned.
    key: Optional[SecretStr] = None

    @field_validator("passphrase")
    @classmethod
    def _passphrase(cls, v: Optional[SecretStr]) -> Optional[SecretStr]:
        return _utf8_passphrase(v)

    @field_validator("key")
    @classmethod
    def _key(cls, v: Optional[SecretStr]) -> Optional[SecretStr]:
        if v is not None and len(v.get_secret_value()) > KEY_FILE_MAX:
            raise ValueError(f"key must be at most {KEY_FILE_MAX} characters: the text of the key file")
        return _utf8_passphrase(v)

    @model_validator(mode="after")
    def _one_secret(self):
        if self.passphrase is not None and self.key is not None:
            raise ValueError("send a passphrase or a key, not both")
        return self

    @field_validator("on_conflict")
    @classmethod
    def _on_conflict(cls, v: str) -> str:
        allowed = ("abort", "rename", "replace")
        if v not in allowed:
            raise ValueError(f"on_conflict must be one of {allowed}, got {v!r}")
        return v


class ImportStartResponse(BaseModel):
    job_id: str
    status: str
    filename: str


class ImportedSessionMapping(BaseModel):
    source_session_id: str
    session_id: str
    collection: str


class ImportJobStatusResponse(BaseModel):
    job_id: str
    status: str
    filename: str
    on_conflict: str
    # The name actually imported under; differs from original_collection when
    # on_conflict='rename' resolved a collision.
    collection: Optional[str]
    original_collection: Optional[str]
    chunks_written: int
    fidelity: Optional[str]
    renamed: bool
    notes: list[str]
    restored_sessions: list[ImportedSessionMapping] = Field(default_factory=list)
    error: Optional[str]
    error_code: Optional[str]
    error_detail: Optional[dict]
    encrypted: bool = False
    # "key", "passphrase" or "none", by the secret the import was sent (#676).
    encryption: Optional[str] = None


class PackageSummary(BaseModel):
    filename: str
    size_bytes: int
    # Null when the archive could not be read; the listing still shows the file
    # so the user is not left wondering where it went.
    collection: Optional[str]
    chunk_count: Optional[int]
    fidelity: Optional[str]
    created_at: Optional[str]
    readable: bool
    # An encrypted package (`.tar.gz.age`, #27) lists no metadata: its manifest
    # can't be read without the passphrase. `readable` then says whether its
    # age header is valid.
    encrypted: bool = False
    # "none" for a `.tar.gz`; "key" or "passphrase" from a `.tar.gz.age` header,
    # null when that header can't be read (#676). `key_on_server`: the package's
    # key file is still in ./exports.
    encryption: Optional[str] = None
    key_on_server: bool = False
    # When a package this instance exported is deleted if nobody downloads it
    # (UTC, #677); null for one copied in to be imported or from before #677.
    expires_at: Optional[str] = None


class PackageListResponse(BaseModel):
    packages: list[PackageSummary]


# ── Tuning ────────────────────────────────────────────────────────────────────

class _ChunkingFields(BaseModel):
    chunking_strategy: Optional[ChunkingStrategy] = None
    chunk_size: Optional[ChunkSize] = None
    chunk_overlap: Optional[NonnegativeSize] = None
    similarity_threshold: Optional[UnitInterval] = None
    min_chunk_size: Optional[MinChunkSize] = None

    @model_validator(mode="after")
    def _relationships(self):
        # Fields are already checked, so only the overlap rule can fail here.
        # A plain ValueError keeps the nested model's input out of the error.
        try:
            # The scan (#1114) isn't a chunking field; IngestConfig's default serves.
            IngestConfig(**{name: getattr(self, name) for name in IngestConfig.model_fields
                            if name != "scan" and getattr(self, name) is not None})
        except ValidationError:
            raise ValueError(OVERLAP_RULE) from None
        return self

    def has_chunking(self) -> bool:
        return any(getattr(self, f) is not None for f in
                   ("chunking_strategy", "chunk_size", "chunk_overlap",
                    "similarity_threshold", "min_chunk_size"))

    def chunking(self) -> dict:
        """Defaults match the ingest pipeline, so an omitted field means 'as before'."""
        return {
            "strategy": self.chunking_strategy or "overlap",
            "chunk_size": self.chunk_size if self.chunk_size is not None else 1000,
            "chunk_overlap": self.chunk_overlap if self.chunk_overlap is not None else 200,
            "similarity_threshold": (self.similarity_threshold
                                     if self.similarity_threshold is not None else 0.85),
            "min_chunk_size": self.min_chunk_size if self.min_chunk_size is not None else 100,
        }


class RechunkRequest(_ChunkingFields):
    collection: CollectionName


class ReembedRequest(_ChunkingFields):
    """Chunking fields are optional here, and only legal with `with-sources`."""
    collection: CollectionName


class ReindexRequest(BaseModel):
    collection: CollectionName
    index_type: Optional[IndexType] = None
    distance_metric: Optional[DistanceMetric] = None


class TuneStartResponse(BaseModel):
    job_id: str
    status: str
    collection: str
    operation: str


class TuneJobStatusResponse(BaseModel):
    job_id: str
    status: str
    collection: str
    operation: str
    chunks_total: int
    chunks_written: int
    notes: list[str]
    error: Optional[str]
    error_code: Optional[str]
    error_detail: Optional[dict]


class TuneOptionsResponse(BaseModel):
    collection: str
    fidelity: str
    source_document_count: int
    can_rechunk: bool
    can_reembed: bool
    can_reindex: bool
    note: str


# ── Query ─────────────────────────────────────────────────────────────────────

class QueryRequest(BaseModel):
    question: str
    collection: CollectionName
    retrieval_mode: RetrievalMode = "hnsw"
    top_k: TopK = 5
    alpha: UnitInterval = 0.75
    include_citations: bool = False
    response_format: ResponseFormat = "end_user"


class Citation(BaseModel):
    source_file: str
    chunk_index: int
    score: Optional[float]  # higher is better in every mode; null when missing (#376)
    excerpt: str
    # Where the passage comes from (#1108); each is left out when it isn't known.
    source_date: Optional[str] = None  # YYYY, YYYY-MM or YYYY-MM-DD
    added_at: Optional[str] = None  # the document's latest upload, UTC; only without a source_date
    page: Optional[int] = None  # a PDF's, from 1
    start_seconds: Optional[float] = None  # a subtitle file's times
    end_seconds: Optional[float] = None
    link: Optional[str] = None  # the document's URL, at the page or time where the site allows it
    transcript: Optional[bool] = None  # true when the passage is from a subtitle file


class QueryResponse(BaseModel):
    answer: str
    citations: Optional[list[Citation]]
    retrieval_latency_ms: int
    llm_latency_ms: int
    chunks_retrieved: int
    # The start of `answer` that code wrote from the collection's reference
    # source (#1107), to show as it is. None when no reference was asked for.
    reference_text: Optional[str] = None


# ── Anonymous questions (#1109) ───────────────────────────────────────────────

class AnonymousQaSettingsRequest(BaseModel):
    """The one collection open to anonymous questions; null closes it."""
    model_config = ConfigDict(extra="forbid")
    collection: Optional[CollectionName] = None
    show_sources: bool = False
    confirm_public: bool = False


class AnonymousQaSettingsResponse(BaseModel):
    enabled: bool
    collection: Optional[str]
    show_sources: bool
    state: Literal["closed", "open", "unavailable"]
    limits: dict[str, int]
    today: dict[str, Any]


class AnonymousQuestion(BaseModel):
    """A question without an account: no collection, mode or format to choose."""
    model_config = ConfigDict(extra="forbid")
    question: str


class AnonymousCitation(BaseModel):
    """A source shown to a visitor without an account: its file, place and
    excerpt only. Where it comes from (#1108: dates, page, times, link,
    transcript) stays out (maintainer decision, 2026-12-22)."""
    model_config = ConfigDict(extra="ignore")
    source_file: str
    chunk_index: int
    score: Optional[float]
    excerpt: str


class AnonymousAnswer(BaseModel):
    answer: str
    reference_text: Optional[str] = None
    citations: Optional[list[AnonymousCitation]] = None


# ── Gold Standard ─────────────────────────────────────────────────────────────

class GenerateRequest(BaseModel):
    collection: CollectionName
    sample_size: int = 20
    seed: Optional[int] = None

    @field_validator("sample_size", "seed", mode="before")
    @classmethod
    def _numeric(cls, value):
        if isinstance(value, bool):
            raise ValueError("Sampling settings cannot be booleans")
        return value

    @field_validator("sample_size")
    @classmethod
    def _sample_size(cls, value):
        if not 1 <= value <= 100:
            raise ValueError("sample_size must be between 1 and 100")
        return value


class GenerateResponse(BaseModel):
    session_id: str
    status: str
    pairs_total: int
    # `attempted` reaches `total` even when a pair fails, so it drives progress;
    # `completed` is how many pairs actually exist.
    pairs_attempted: int = 0
    pairs_completed: int
    pairs_failed: int = 0


class GoldPair(BaseModel):
    pair_id: str
    question: str
    answer: str
    contexts: list[str]
    ground_truth: str
    source_file: str
    chunk_index: int
    status: str


class SessionValidity(BaseModel):
    stale: bool = False
    stale_reason: Optional[str] = None
    stale_at: Optional[str] = None
    orphaned: bool = False
    orphaned_reason: Optional[str] = None
    orphaned_at: Optional[str] = None


class SessionImportProvenance(BaseModel):
    session_id: str
    collection: str
    imported_at: str


class SessionResponse(SessionValidity):
    session_id: str
    status: str
    pairs_total: int
    # `attempted` reaches `total` even when a pair fails, so it drives progress;
    # `completed` is how many pairs actually exist.
    pairs_attempted: int = 0
    pairs_completed: int
    pairs_failed: int = 0
    pairs: list[GoldPair]
    collection: str
    errors: list[str] = []
    imported_from: SessionImportProvenance | None = None


class PatchPairRequest(BaseModel):
    status: Optional[str] = None
    question: Optional[str] = None
    answer: Optional[str] = None
    ground_truth: Optional[str] = None

    @model_validator(mode="after")
    def _content_edit_needs_edited_status(self):
        """Rewriting a pair's content must be recorded as an edit.

        Without this a caller could change the question while the pair still
        reads "approved", and the export would ship content nobody approved
        under a status that says otherwise.
        """
        content = [f for f in ("question", "answer", "ground_truth")
                   if getattr(self, f) is not None]
        if content and self.status != "edited":
            raise ValueError(
                f"changing {', '.join(content)} requires status='edited'; "
                f"got status={self.status!r}")
        return self

    @field_validator("question", "answer", "ground_truth")
    @classmethod
    def _content_not_empty(cls, v: Optional[str], info) -> Optional[str]:
        """An empty field would be saved into the RAGAS export as an empty row
        field. Generation refuses empty model fields the same way (#381)."""
        if v is not None and not v.strip():
            raise ValueError(f"{info.field_name} must not be empty or only whitespace")
        return v

    @field_validator("status")
    @classmethod
    def validate_status(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return v
        allowed = {"approved", "edited", "rejected", "pending"}
        if v not in allowed:
            raise ValueError(f"status must be one of {allowed}")
        return v


class RegenerateRequest(BaseModel):
    session_id: str
    pair_id: str


class SaveRequest(BaseModel):
    session_id: str
    filename: Optional[str] = None
    allow_historical: bool = False

    @field_validator("allow_historical", mode="before")
    @classmethod
    def _explicit_opt_in(cls, value):
        if not isinstance(value, bool):
            raise ValueError("allow_historical must be a boolean")
        return value


class SaveResponse(BaseModel):
    filename: str
    pairs_saved: int
    pairs_excluded: int
    download_url: str
    historical: bool = False
    session_validity: SessionValidity = SessionValidity()


# ── Metrics ───────────────────────────────────────────────────────────────────

class LatencyStats(BaseModel):
    p50: float
    p95: float
    p99: float
    mean: float
    count: int


class LatencyRecord(BaseModel):
    """One recorded query, for plotting latency over time."""
    timestamp: str
    collection: str
    retrieval_mode: str
    retrieval_ms: int
    llm_ms: int
    total_ms: int


class MetricsResponse(BaseModel):
    total_records: int
    retrieval_latency: LatencyStats
    llm_latency: LatencyStats
    total_latency: LatencyStats
    # Most recent records, oldest first so a chart reads left to right.
    # Bounded by the `limit` query parameter: the ring buffer holds up to 500
    # entries and the UI polls every 30s, so returning all of them every time
    # would be wasteful.
    history: list[LatencyRecord]


# ── Authentication (#25) ─────────────────────────────────────────────────────

# Generous caps, so absurd input is a 422 before any hashing work; the real
# rules (usernames 3-32 characters, passwords 12-256) are checked by the routes.
class LoginRequest(BaseModel):
    username: str = Field(max_length=256)
    password: str = Field(max_length=1024)


class PasswordChangeRequest(BaseModel):
    current_password: str = Field(max_length=1024)
    new_password: str = Field(max_length=1024)


class MfaCodeRequest(BaseModel):
    code: str = Field(max_length=64)   # a 6-digit TOTP code or a recovery code (#607)


class MfaDisableRequest(BaseModel):
    password: str = Field(max_length=1024)
    code: str = Field(max_length=64)


class MfaPolicyRequest(BaseModel):
    required: bool


class AuthStatus(BaseModel):
    setup_required: bool


class AuthUser(BaseModel):
    username: str
    role: Literal["end_user", "developer", "engineer"]
    must_change_password: bool
    kind: Optional[Literal["user", "service"]] = None   # GET /auth/me: a session's user or a key's principal
    # Two-step verification (#607): enrolled, the switch, and a set-up due because of it.
    mfa_enrolled: Optional[bool] = None
    mfa_required: Optional[bool] = None
    mfa_enrollment_required: Optional[bool] = None
    # Query-only mode (#670): the UI hides the pages that change data.
    query_only: Optional[bool] = None
    # LAN mode (#26): the Transfer page hides the unencrypted export (#676).
    lan_mode: Optional[bool] = None


class AdminUser(BaseModel):
    username: str
    role: Literal["end_user", "developer", "engineer"]
    enabled: bool
    must_change_password: bool
    created_at: str
    mfa_enrolled: bool = False


class AdminUserList(BaseModel):
    users: list[AdminUser]


class AdminUserResult(BaseModel):
    user: AdminUser
    password: Optional[str] = None   # a generated password, in this answer only


class UserCreateRequest(BaseModel):
    username: str   # no length cap: the route refuses any name breaking the rule as INVALID_USERNAME (#551)
    role: Literal["end_user", "developer", "engineer"]


class RoleChangeRequest(BaseModel):
    role: Literal["end_user", "developer", "engineer"]


class ServiceKey(BaseModel):
    id: str
    label: str
    created_at: str
    expires_at: str
    revoked_at: Optional[str]
    last_used_at: Optional[str]
    status: Literal["active", "expired", "revoked"]


class ServicePrincipal(BaseModel):
    name: str
    role: Literal["end_user", "developer", "engineer"]
    enabled: bool
    created_at: str
    keys: list[ServiceKey]


class ServicePrincipalList(BaseModel):
    principals: list[ServicePrincipal]


class ServicePrincipalResult(BaseModel):
    principal: ServicePrincipal
    key: Optional[ServiceKey] = None
    secret: Optional[str] = None   # a newly issued key, in this answer only


class PrincipalCreateRequest(BaseModel):
    name: str   # no length cap: the route refuses any name breaking the rule as INVALID_USERNAME (#551)
    role: Literal["end_user", "developer", "engineer"]


class KeyIssueRequest(BaseModel):
    label: str = Field(default="", max_length=64)
    days: StrictInt = Field(default=90, ge=1, le=365)


# Groups for collection access (#784).

class Group(BaseModel):
    name: str
    created_at: str
    users: list[str]
    service_principals: list[str]


class GroupList(BaseModel):
    groups: list[Group]


class GroupResult(BaseModel):
    group: Group


class GroupCreateRequest(BaseModel):
    name: str   # no length cap: the route refuses any name breaking the rule as INVALID_GROUP_NAME


class GroupRenameRequest(BaseModel):
    name: str   # the new name; refused as INVALID_GROUP_NAME when it breaks the rule


class GroupMembersRequest(BaseModel):
    """PUT /auth/groups/{name}/members: the whole member list at once."""
    model_config = ConfigDict(extra="forbid")
    users: list[Annotated[str, Field(max_length=64)]] = Field(default_factory=list, max_length=1000)
    service_principals: list[Annotated[str, Field(max_length=64)]] = Field(default_factory=list, max_length=1000)


class GroupDeleteResult(BaseModel):
    name: str
    collections: list[str]


# ── Error ─────────────────────────────────────────────────────────────────────

class ErrorDetail(BaseModel):
    code: str
    message: str
    detail: Any = None


class ErrorResponse(BaseModel):
    error: ErrorDetail


# ── Running and recent jobs (#617) ────────────────────────────────────────────
# What GET /ingest/jobs, /export/jobs, /import/jobs and /goldstandard/sessions
# answer: the fields of the lookup by ID, plus who started the job and when it
# started and finished. The lookups by ID answer as before.

class JobOwner(BaseModel):
    name: str
    kind: Literal["user", "service"]


class ListedTimes(BaseModel):
    # None: a record from before #617, shown to Engineers as "owner unknown".
    owner: Optional[JobOwner] = None
    created_at: Optional[str] = None
    # The finish time the list used; None while the job runs.
    finished_at: Optional[str] = None


class IngestJobEntry(JobStatusResponse, ListedTimes):
    collection: Optional[str] = None
    files: list[str] = []


class ExportJobEntry(ExportJobStatusResponse, ListedTimes):
    pass


class ImportJobEntry(ImportJobStatusResponse, ListedTimes):
    pass


class GenerationEntry(ListedTimes):
    session_id: str
    collection: str = ""
    status: str
    pairs_total: int
    pairs_attempted: Optional[int] = None
    pairs_completed: int
    pairs_failed: int = 0
    errors: list[str] = []

    @model_validator(mode="after")
    def _attempted_defaults_to_completed(self):
        # As GET /goldstandard/session/{id} answers a session without it.
        if self.pairs_attempted is None:
            self.pairs_attempted = self.pairs_completed
        return self


class IngestJobList(BaseModel):
    jobs: list[IngestJobEntry]


class ExportJobList(BaseModel):
    jobs: list[ExportJobEntry]


class ImportJobList(BaseModel):
    jobs: list[ImportJobEntry]


class GenerationList(BaseModel):
    sessions: list[GenerationEntry]


# ── Document preparation (#638) ───────────────────────────────────────────────

class _PrepareSelection(BaseModel):
    """Exactly one of `document_ids` (possibly empty, which is refused with 400
    NO_DOCUMENTS) or `all: true`."""
    document_ids: Optional[list[str]] = None
    all: Optional[bool] = None

    @model_validator(mode="after")
    def _one_selection(self):
        if (self.document_ids is None) == (self.all is not True):
            raise ValueError("give either document_ids or \"all\": true")
        if self.document_ids is not None and self.all is not None:
            raise ValueError("give either document_ids or \"all\": true, not both")
        return self


class PrepareStartRequest(_PrepareSelection):
    pass


class PrepareImportRequest(_PrepareSelection):
    collection: CollectionName
    strategy: ChunkingStrategy = "overlap"
    chunk_size: ChunkSize = 1000
    chunk_overlap: NonnegativeSize = 200
    similarity_threshold: UnitInterval = 0.85
    min_chunk_size: MinChunkSize = 100

    @model_validator(mode="after")
    def _overlap_rule(self):
        if self.strategy in ("overlap", "language") and self.chunk_overlap >= self.chunk_size:
            raise ValueError(OVERLAP_RULE)
        return self


class PrepareJobEntry(ListedTimes):
    job_id: str
    status: str
    documents_total: int = 0
    documents_completed: int = 0
    documents_failed: int = 0
    document_ids: list[str] = []
    names: list[str] = []
    current: Optional[dict] = None
    errors: list[str] = []


class PrepareJobList(BaseModel):
    jobs: list[PrepareJobEntry]
