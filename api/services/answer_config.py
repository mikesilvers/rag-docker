"""Per-collection answer settings (#1106): rules, scope, set replies, hand-off
topics, temperature, a reference source (#1107) and a minimum retrieval score
(#1111) for the answers of one collection.

One file per collection, beside ingest_configs and retrieval_configs. Unlike
theirs, a saved file that can't be used is never read as "nothing saved": the
collection would then answer without the rules its owner gave it. load() raises
InvalidAnswerSettings, and the callers refuse the question, the export or the
re-index until the settings are saved again. A file that can't even be looked up
is treated the same way: only "no such file" means nothing is saved (#1158).

The settings are text their owner wrote, so no log line and no error repeats it.
"""
from __future__ import annotations

import errno
import json
import logging
import os
import re
from pathlib import Path

from pydantic import ValidationError

from config import settings
from models.schemas import SaveAnswerConfigBody
from services import settings_store
from services.collection_writes import canonical
from services.folder_sync import sync_folder as _sync_folder  # shared helper (#488)

log = logging.getLogger(__name__)

DEFAULTS = {
    "rules": None,
    "scope": None,
    "out_of_scope_reply": None,
    "no_answer_reply": None,
    "handoff_topics": [],
    "handoff_reply": None,
    "temperature": None,
    "reference_source": None,
    "min_retrieval_score": None,
    "question_gate": False,
    "crisis_reply": None,
    "rule_change_reply": None,
}

_FOLDER = "answer_configs"


class InvalidAnswerSettings(Exception):
    """A collection's saved answer settings exist but can't be used, or can't be
    looked up.

    `problems` names the fields at fault, never their text.
    """

    def __init__(self, collection: str, problems: str):
        super().__init__(f"The saved answer settings of '{collection}' are invalid: {problems}. "
                         "Save this collection's answer settings again, then retry.")
        self.collection = collection
        self.problems = problems


def _dir() -> Path:
    # Not created here: reading settings never makes the folder.
    return Path(settings.upload_dir) / _FOLDER


def _path(collection: str) -> Path:
    return _dir() / f"{re.sub(r'[^a-zA-Z0-9_]', '_', canonical(collection))}.json"


def remove_interrupted_saves() -> None:
    """At startup: remove the temporary files of answer settings saves a crash
    interrupted (#488). The folder isn't created."""
    settings_store.remove_interrupted_saves(_dir())


def problems_of(exc: ValueError) -> str:
    """What is wrong with the settings, as field names and messages only."""
    if not isinstance(exc, ValidationError):
        return str(exc)
    return "; ".join(
        f"{'.'.join(map(str, error['loc']))}: {error['msg']}" if error["loc"] else error["msg"]
        for error in exc.errors(include_input=False, include_context=False))


def validate(config: dict, collection: str) -> dict:
    """Apply the API save contract, binding the settings to `collection`.

    For a package, whose file can name the collection it was exported from.
    Raises ValueError (pydantic's ValidationError is one).
    """
    if not isinstance(config, dict):
        raise ValueError("the settings are not a JSON object")
    return SaveAnswerConfigBody.model_validate({**config, "collection": collection}).model_dump()


def _read(path: Path, collection: str) -> dict:
    # A link is refused, not followed, as the recovery copies refuse one (#881).
    if path.is_symlink() or not path.is_file():
        raise ValueError("the settings file is not a regular file")
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ValueError(f"the settings file can't be read ({type(exc).__name__})") from None
    except (ValueError, RecursionError):
        raise ValueError("the settings file is not valid JSON") from None
    config = validate(saved, collection)
    # The file says whose settings it holds, so one that was copied or restored
    # under the wrong name never gives a collection another one's rules.
    if saved.get("collection") != collection:
        raise ValueError("the settings file belongs to another collection")
    return config


def load(collection: str) -> dict | None:
    """The saved settings, or None when the collection has none.

    Raises InvalidAnswerSettings when a file is there but can't be used, or when
    it can't be told whether one is there.
    """
    collection = canonical(collection)
    if not exists(collection):
        return None
    try:
        return _read(_path(collection), collection)
    except ValueError as exc:
        problems = problems_of(exc)
    log.warning("Invalid answer settings for %r: %s", collection, problems)
    raise InvalidAnswerSettings(collection, problems)


def resolve(collection: str) -> tuple[dict, bool]:
    """Return (settings, is_default). Raises InvalidAnswerSettings like load()."""
    saved = load(collection)
    if saved is None:
        return {"collection": canonical(collection), **DEFAULTS, "handoff_topics": []}, True
    return saved, False


def save(config: dict) -> None:
    """Publish one collection's whole set. `config` is a validated one."""
    _dir().mkdir(parents=True, exist_ok=True)
    settings_store.publish(_path(config["collection"]), config)


def delete(collection: str) -> None:
    """Remove the collection's settings, if any. An error removing them is raised,
    and InvalidAnswerSettings when it can't be told whether there are any."""
    if not exists(collection):
        return
    path = _path(collection)
    path.unlink(missing_ok=True)
    try:
        _sync_folder(path.parent)
    except OSError:
        log.warning("Could not flush the removal of the answer settings of %r", collection, exc_info=True)


def exists(collection: str) -> bool:
    """Whether a settings file is there, usable or not.

    Raises InvalidAnswerSettings when the lookup fails: os.path.lexists would
    call that "not there", and the collection would answer without its rules (#1158).
    """
    collection = canonical(collection)
    try:
        os.lstat(_path(collection))
    except FileNotFoundError:
        return False
    except OSError as exc:
        if exc.errno == errno.ENAMETOOLONG:
            return False    # no file of this name can exist, so none was saved
        problems = f"the settings file can't be looked up ({type(exc).__name__})"
        log.warning("Invalid answer settings for %r: %s", collection, problems)
        raise InvalidAnswerSettings(collection, problems) from exc
    return True
