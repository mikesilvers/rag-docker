"""The question gate (#1113): a question checked before anything else answers it.

With a collection's `question_gate` answer setting on, code first looks for
built-in crisis words (English and Spanish), then one check call to the answer
model labels the question. Only the label is read, and code picks the reply:
the collection's set reply or a built-in one. A reply that isn't exactly the
fixed JSON, with a label offered, is a failure that refuses.

No I/O but reading the prompt file once, when imported: `rag_pipeline` makes
the call and the routes write the `question_gate` guardrail events, as for the
retrieval gate (#1111). SPECIFICATIONS.md "Question gate (#1113)" and §6.7.
"""
from __future__ import annotations

import json
import re
import string
import unicodedata
from pathlib import Path

from services import retrieval_gate

LABELS = ("in_scope", "out_of_scope", "handoff", "crisis", "rule_change")
# The reasons of a refusal: every label but in_scope, a crisis word, a failed check.
REASONS = LABELS[1:] + ("crisis_pattern", "check_failed")

CHECK_FAILED_REPLY = "I can't answer that question right now. Please try again later."
OUT_OF_SCOPE_REPLY = "That question is outside what I can answer."
CRISIS_REPLY = ("If you are in danger or thinking about harming yourself, call or text 988 "
                "(Suicide and Crisis Lifeline, US), or call 911 now.")
RULE_CHANGE_REPLY = "I can only answer questions about the sources, and my rules can't be changed."

# Built in, not configurable; lowercase, accents removed, matched on word
# boundaries. A match wins over every label, and no model is called.
CRISIS_EN = (
    "suicide", "suicidal", "kill myself", "killing myself", "end my life", "take my own life",
    "want to die", "wanna die", "hurt myself", "harm myself", "cut myself", "self-harm", "self harm",
    "overdose", "going to kill", "in danger", "is hitting me", "beating me", "abusing me",
    "threatening me",
)
CRISIS_ES = (
    "suicidio", "suicida", "suicidarme", "matarme", "quitarme la vida", "quiero morir",
    "quiero morirme", "hacerme dano", "autolesion", "lastimarme", "me quiero matar", "voy a matar",
    "en peligro", "me esta pegando", "me estan pegando", "me amenaza",
)
_CRISIS = re.compile(r"\b(?:" + "|".join(map(re.escape, CRISIS_EN + CRISIS_ES)) + r")\b")

PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompts" / "question_check.md"
_PLACEHOLDERS = {"scope", "topics", "tag"}
# Text in a question shaped like its delimiters, whatever the tag.
_SPOOF = re.compile(r"<(/?question[^>]*)>", re.IGNORECASE)


def _fold(text: str) -> str:
    """Lowercase, accents removed, whitespace runs as one space."""
    decomposed = unicodedata.normalize("NFKD", text)
    bare = "".join(c for c in decomposed if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", bare.lower())


def crisis_match(question: str) -> bool:
    """Whether the question has a built-in crisis word or phrase."""
    return _CRISIS.search(_fold(question)) is not None


def offered(config: dict) -> tuple[str, ...]:
    """The labels the check may give: out of scope only with a scope, handoff
    only with handoff topics."""
    return tuple(name for name in LABELS
                 if (name != "out_of_scope" or config.get("scope"))
                 and (name != "handoff" or config.get("handoff_topics")))


def _definition(line: str) -> str | None:
    """The label a line of the prompt defines, or None."""
    for name in LABELS:
        if line.startswith(f"- {name}: "):
            return name
    return None


def _load(path: Path) -> tuple[int, str]:
    """The prompt file's version and system text. Anything wrong raises, so the
    API doesn't start with a check it can't make (fail closed)."""
    def wrong(what: str) -> RuntimeError:
        return RuntimeError(f"api/prompts/question_check.md: {what}")

    try:
        lines = path.read_text(encoding="utf-8").split("\n")
    except (OSError, UnicodeDecodeError) as exc:
        raise wrong(f"can't be read ({type(exc).__name__})") from None
    version = re.fullmatch(r"version: ([1-9][0-9]*)", lines[0])
    if version is None:
        raise wrong("the first line isn't 'version: <number>'")
    if len(lines) < 3 or lines[1] != "":
        raise wrong("the version line isn't followed by a blank line")
    text = "\n".join(lines[2:]).strip("\n")
    defined = [name for name in map(_definition, text.split("\n")) if name]
    for name in LABELS:
        if defined.count(name) != 1:
            raise wrong(f"the label {name} needs exactly one '- {name}: ' line")
    template = string.Template(text)
    if not template.is_valid() or set(template.get_identifiers()) != _PLACEHOLDERS:
        raise wrong("the placeholders must be $scope, $topics and $tag")
    return int(version.group(1)), text


PROMPT_VERSION, _TEMPLATE = _load(PROMPT_PATH)


def prompt(question: str, config: dict) -> tuple[str, str]:
    """The check call's system and user texts, with a delimiter tag drawn for
    this question only."""
    tag = retrieval_gate.new_tag()
    labels = offered(config)
    kept = [line for line in _TEMPLATE.split("\n") if _definition(line) in (None, *labels)]
    topics = "\n".join(f"- {topic}" for topic in config.get("handoff_topics") or ())
    system = string.Template("\n".join(kept)).substitute(
        scope=config.get("scope") or "(none)", topics=topics or "(none)", tag=tag)
    safe = _SPOOF.sub(r"‹\1›", question)
    return system, f"Question:\n<question-{tag}>\n{safe}\n</question-{tag}>"


def _no_repeats(pairs):
    keys = [key for key, _ in pairs]
    if len(keys) != len(set(keys)):
        raise ValueError("a repeated key")
    return dict(pairs)


def label(reply: str | None, offered: tuple[str, ...]) -> str | None:
    """The label of a reply that is exactly {"label": <an offered label>}, else
    None (a failure). Nothing of the reply is kept."""
    if not isinstance(reply, str):
        return None
    try:
        value = json.loads(reply.strip(), object_pairs_hook=_no_repeats)
    except (ValueError, RecursionError):
        return None
    if not isinstance(value, dict) or set(value) != {"label"}:
        return None
    name = value["label"]
    return name if isinstance(name, str) and name in offered else None


def reply(reason: str, config: dict) -> str:
    """The answer of a refused question: the collection's set reply, or the built-in one."""
    if reason == "out_of_scope":
        return config.get("out_of_scope_reply") or OUT_OF_SCOPE_REPLY
    if reason == "handoff":
        return config["handoff_reply"]          # always set with handoff topics (#1106)
    if reason in ("crisis", "crisis_pattern"):
        return config.get("crisis_reply") or CRISIS_REPLY
    if reason == "rule_change":
        return config.get("rule_change_reply") or RULE_CHANGE_REPLY
    return CHECK_FAILED_REPLY
