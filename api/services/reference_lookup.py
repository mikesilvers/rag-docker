"""Exact references in a question, and their text (#1107): "Rivers 4:8" or
"Example Code § 12-301", found by fixed rules in a collection's reference source.

Code writes the text, from the source and character for character; no model sees
or repeats it. What can't be matched for certain is refused, never guessed: a
spelling that could be two names, a number that isn't there, a name that only
looks like one of the source's.

Nothing here logs: a question and a source's text belong in no log line.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from services.reference_source import Source, tokens

MAX_REFERENCES = 20
MAX_ENTRIES = 50
MAX_CHARACTERS = 20000
_MAX_STARTS = 1000        # numbers looked at in one question
_MAX_CANDIDATES = 5       # names offered for an ambiguous reference
_MAX_ECHO = 80            # characters of the question repeated in a reply
_REACH = 200              # characters looked at on either side of a number

ANSWER_LINE = "Answer from the documents:"
_TOO_LONG = "This question asks for more text than can be shown at once. Please ask for fewer references."
_ASK_AGAIN = "Please check the reference and ask again."

# ── Words ─────────────────────────────────────────────────────────────────────
#
# English only. Words that are not part of a name when they stand next to one or
# in front of a number. One that is missing here costs a refusal ("Paraphrase
# Rivers 4:8" is read as an unknown name), never a wrong text; a word that could
# begin or be a name must not be added.
_COMMON = frozenset("""
a about above according across after again against all almost along also although always am among an and another any
anyone anything apply applies are around as ask at away based be because become been before begin begins being below
beneath beside besides between beyond both bring but by call called can cannot can't check cite cited clarify
compare compared complete concerning consider contain contains could define describe did didn't difference discuss
display do does doesn't doing don't done down due during each either else equal even ever every exact exactly example
examine except explain explains extract few fetch find finally first-class follow following follows for found from full
fully further get get's give given gives go going good got had has have having he hello help her here hers hey hi him
his how however i i'd i'll i'm i've if in including indeed instead interpret into is isn't it its it's just keep kindly
know last let let's like list locate look lookup made make makes many may maybe me mean meaning means mention mentions
might more most much must my near need needs neither never next no nor not note nothing now of off often ok okay on once
one only onto open or other our out over paraphrase per perhaps please point print provide provides put question quick
quickly quotation quote quoted quotes read reading reads recite refer reference references regarding related repeat
reply require requires response retrieve right said same say saying says search see seen send shall share she should
show showing shows similar simply since so some something start state stated states still study such sum summarise
summarize summary sure take tell text than thank thanks that that's the their them then there there's therefore these
they thing things think this those though through thus till to together too toward towards translate translation try
turn two type under understand unless until up upon us use used uses using verify versus very via view vs want wants
was we well were what what's whatever when where where's whereas whether which while who who's whole whom whose why will
with within without wonder word wording words would write wrong yes yet you you're your yours answer answers
monday tuesday wednesday thursday friday saturday sunday january february march april june july august september
october november december today tomorrow yesterday tonight morning afternoon evening noon midnight night day days week
weeks weekly weekday weekdays weekend month months year years daily time times hour hours minute minutes second-hand
opens opened opening closes closed closing close starts started starting ends ended ending end arrive arrives arrived
leave leaves left depart departs meeting meet meets appointment schedule scheduled o'clock approximately approx roughly
nearly exceed least
ratio ratios odds score scores scored proportion mix mixed split scale dilution dilute aspect won win wins lost lose
beat tied tie
english spanish french german italian portuguese latin greek hebrew
""".split())
# Words for a kind of text, not for one text: "the Code" is not a name.
_GENERIC = frozenset("law laws code codes statute statutes act acts book books document documents source rule rules "
                     "regulation regulations".split())
_OWNED = frozenset("our my your their his her its this that these those each any a an".split())
_ORDINALS = frozenset("first second third fourth fifth sixth seventh eighth ninth tenth eleventh twelfth one two three "
                      "four five six seven eight nine ten".split())
_ORDINAL = re.compile(r"[0-9]+(?:st|nd|rd|th)")
_ROMAN = re.compile(r"(?=[ivxlc])(?:xc|xl|l?x{0,3})(?:ix|iv|v?i{0,3})")
_VERSE_WORDS = frozenset("verse verses v vv chapter chapters ch chap chs".split())
_LIST_WORDS = frozenset("and or & also then".split())

# ── Numbers ───────────────────────────────────────────────────────────────────

_D = r"[0-9]{1,12}"
_DASH = r"[-‐‑‒–—−]"
_HYPHEN = r"[-‐‑‒–−]"                     # a section number has no em dash: "§ 5—what is it?"
_VERSE = r"(?:verses?|vv?)(?![^\W\d_])\.?"
_CHAPTER = r"(?:chapters?|chaps?|chs?)(?![^\W\d_])\.?"
_WITH_VERSE = (rf"(?:(?<![^\W_]){_CHAPTER}\s{{0,3}})?(?P<c3>{_D})\s{{0,3}}[,:]?\s{{0,3}}"
               rf"(?P<word>{_VERSE})\s{{0,3}}(?P<v3>{_D})")
_CV_START = re.compile(
    rf"(?<![0-9])(?P<junk>(?:{_D}(?:[./]|{_DASH})){{1,4}}){_D}:{_D}"      # 4-5:8, 10.0.0.1:80: no reference in it
    rf"|{_WITH_VERSE}"
    rf"|(?<![0-9])(?P<c1>{_D})\s{{0,3}}:\s{{0,3}}(?P<v1>{_D})"
    rf"|(?<![0-9])(?<![0-9][.:/])(?P<c2>{_D})\.(?P<v2>{_D})", re.IGNORECASE)
_CV_NEXT = re.compile(
    rf"(?P<mark>(?:(?:{_VERSE}|{_CHAPTER})\s{{0,3}}){{0,2}})"
    rf"(?:{_WITH_VERSE}|(?P<c1>{_D})\s{{0,3}}:\s{{0,3}}(?P<v1>{_D})|(?P<c2>{_D})\.(?P<v2>{_D})|(?P<v>{_D}))",
    re.IGNORECASE)
# What makes a number another one than it seems: 4:8a, 4:8:2, 4:8ff.
_CV_BAD_END = re.compile(r"(?:[^\W\d]|[.:/][0-9]|\s?ff?\b)[\w:./]{0,40}", re.IGNORECASE)

_GROUP = r"\([0-9A-Za-z]{1,10}(?:[.\-][0-9A-Za-z]{1,10}){0,3}\)"
_LATER_GROUP = r"\s\((?:[A-Za-z]|[0-9]{1,3}|[ivxlc]{1,6}|[IVXLC]{1,6})\)"
_SECTION_NUMBER = (rf"[0-9][0-9A-Za-z]{{0,30}}(?:(?:[.:/]|{_HYPHEN})[0-9A-Za-z]{{1,30}}){{0,10}}"
                   rf"(?:{_GROUP}){{0,10}}(?:{_LATER_GROUP}){{0,10}}")
_MARK = r"(?:§§?|(?<![^\W_])(?:sections?|secs?)\b\.?)"
_SECTION_START = re.compile(
    rf"(?P<mark>{_MARK})\s{{0,3}}(?P<marked>{_SECTION_NUMBER})"
    rf"|(?<![0-9])(?<![0-9][.:/\-])(?P<plain>{_SECTION_NUMBER})", re.IGNORECASE)
_SECTION_NEXT = re.compile(rf"(?P<mark>(?:{_MARK}\s{{0,3}})?)(?P<number>{_SECTION_NUMBER})", re.IGNORECASE)
_SECTION_BAD_END = re.compile(
    rf"(?:\w|[.:/(][0-9A-Za-z]|{_HYPHEN}[0-9A-Za-z]|—[0-9])[\w.:/()\-]{{0,40}}"
    rf"|\s{{0,2}},?\s{{0,2}}et\.?\s{{0,2}}seq\b\.?"
    rf"|\s{{1,3}}{_DASH}\s{{1,3}}(?:{_MARK}\s{{0,3}})?{_SECTION_NUMBER}", re.IGNORECASE)
# "12-301(a) and (b)": a part of a section that is named without its number.
_SECTION_PART = re.compile(rf"(?:{_GROUP}){{1,5}}")

_RANGE = re.compile(rf"\s{{0,3}}(?:{_DASH}|\b(?:to|through|thru)\b)\s{{0,3}}", re.IGNORECASE)
_RANGE_WORD = re.compile(r"\s{0,3}\b(?:to|through|thru)\b\s{0,3}", re.IGNORECASE)
_MORE = re.compile(r"\s{0,3}(?:[,;]\s{0,3}(?:(?:and|or)\b|&)?|(?:and|or)\b|&)\s{0,3}", re.IGNORECASE)
# A number with no mark of its own belongs to the list only when no word follows it.
_LIST_GOES_ON = re.compile(rf"\s*(?:$|[.,;:?!)\]}}\"'”’*_]|(?:and|or|to|through|thru)\b|&|{_DASH})", re.IGNORECASE)

_CLOCK = re.compile(r"\s{0,2}(?:[ap]\.?\s?m\b|o['’]?clock\b)", re.IGNORECASE)
_AMOUNT = re.compile(r"\s{0,2}(?:%|percent\b|(?:hundred|thousand|million|billion|trillion)\b)", re.IGNORECASE)
_MEASURE = re.compile(
    r"\s{0,2}(?:%|h(?:ou)?rs?\b|h\b|min(?:ute)?s?\b|sec(?:ond)?s\b|noon\b|[ecmp][sd]?t\b|utc\b|gmt\b"
    r"|ratio\b|odds\b|split\b|mix\b|scale\b|score\b|win\b|lead\b|victory\b|majority\b|proportions?\b|dilution\b)",
    re.IGNORECASE)
_AFTER = re.compile(r"\s{0,3}(?P<comma>[,(]?)\s{0,3}(?:(?P<link>of|in|from|under)\b\s{0,3})?", re.IGNORECASE)


# ── What was found ────────────────────────────────────────────────────────────

@dataclass
class _Entry:
    """One number or range of a reference, as the question has it."""
    start: int
    end: int
    first: str | None                  # None: can't be a number of the source
    last: str | None = None            # the end of a range
    bad: bool = False


@dataclass
class _Reference:
    names: tuple[str, ...]             # the names it could mean; none: one the source doesn't have
    entry: _Entry
    echo: str


@dataclass(frozen=True)
class Lookup:
    """`text` is written by code: the found texts, or with `complete` False the
    whole reply. `shown` names what it shows, for the model's instructions."""
    text: str
    complete: bool
    shown: tuple[str, ...] = field(default=())


class _TooMany(Exception):
    """Over a limit: more references, entries or characters than one reply shows."""


# ── Names ─────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class _Word:
    key: str
    raw: str
    start: int
    end: int

    @property
    def mark(self) -> bool:
        """Punctuation, or a word without a letter or digit."""
        return not any(char.isalnum() for char in self.key)

    @property
    def capital(self) -> bool:
        return next((char.isupper() for char in self.raw if char.isalpha()), False)

    @property
    def common(self) -> bool:
        return self.key.removesuffix("'s") in _COMMON or (self.key == "may" and not self.capital)

    @property
    def number(self) -> bool:
        """A number or ordinal, as in "2 Rivers" and "Second Rivers"."""
        if self.key == "i":
            return False
        roman = _ROMAN.fullmatch(self.key) and (len(self.key) > 1 or self.capital)
        return bool(self.key.isdigit() or self.key in _ORDINALS or _ORDINAL.fullmatch(self.key) or roman)

    @property
    def year(self) -> bool:
        """Four digits, as in "In 2024"."""
        return self.key.isdigit() and len(self.key) == 4

    @property
    def ends_sentence(self) -> bool:
        """A dot after a longer word ends a sentence; after a short one it may be an abbreviation."""
        return self.raw.endswith(".") and len(self.key) > 4

    @property
    def distinctive(self) -> bool:
        """Next to a known name it makes another one of it."""
        return not self.mark and (self.number or (self.capital and not self.common))


def _words(text: str, start: int, end: int) -> list[_Word]:
    return [_Word(key, text[start + a:start + b], start + a, start + b) for key, a, b in tokens(text[start:end])]


def _words_before(text: str, floor: int, end: int) -> list[_Word]:
    start = max(floor, end - _REACH)
    found = _words(text, start, end)
    # The first word may be the end of a longer one, which was cut off.
    return found[1:] if start > floor else found


def _words_after(text: str, start: int) -> list[_Word]:
    end = min(len(text), start + _REACH)
    found = _words(text, start, end)
    return found[:-1] if end < len(text) else found


def _known_before(source: Source, found: list[_Word]) -> tuple[tuple[str, ...], int] | None:
    """The longest spelling that ends `found`: its names, and the place of its first word."""
    best, key = None, ()
    for place in range(len(found) - 1, -1, -1):
        if found[place].key == ",":
            if place == len(found) - 1:
                return None
            continue
        key = (found[place].key, *key)
        if len(key) > source.longest:
            break
        if key in source.spellings:
            best = source.spellings[key], place
    return best


def _known_after(source: Source, found: list[_Word]) -> tuple[tuple[str, ...], int] | None:
    """The longest spelling that begins `found`: its names, and the place after its last word."""
    best, key = None, ()
    for place, word in enumerate(found):
        if word.key == ",":
            if place == 0:
                return None
            continue
        key = (*key, word.key)
        if len(key) > source.longest:
            break
        if key in source.spellings:
            best = source.spellings[key], place + 1
    return best


# What the words around a number say about its name.
_NAMELESS = "nameless"
_NO_REFERENCE = "no reference"


@dataclass(frozen=True)
class _Name:
    names: tuple[str, ...]
    start: int
    end: int
    near: bool = False                      # a known name, made another one by the word in front of it


def _unknown_start(found: list[_Word], place: int) -> int:
    """Where an unknown name that ends at `place` starts, for the reply: the
    capitalized words and numbers in front belong to it."""
    while place > 0 and found[place - 1].distinctive and not found[place - 1].ends_sentence:
        place -= 1
    return found[place].start


def _name_before(source: Source, found: list[_Word], marked: bool) -> _Name | str:
    """The name in front of a number, from the words in front of it. `marked`: the
    number has a word or sign of its own (verse, section, §)."""
    verses = source.format == "chapter_verse"
    end = found[-1].end if found else 0
    gap = False                             # punctuation between the name and the number
    while found:
        known = _known_before(source, found)
        if known:
            names, place = known
            before = found[place - 1] if place else None
            if before and before.distinctive and not before.ends_sentence and not before.year:
                return _Name((), _unknown_start(found, place - 1), end, near=True)
            return _Name(names, found[place].start, end)
        last = found[-1]
        if verses and last.key in _VERSE_WORDS:
            marked = True
        elif last.mark and last.key in (",", ":", "(", "-") and not gap:
            gap = True
        else:
            break
        found = found[:-1]
    if not found or (gap and not marked):
        return _NAMELESS
    last = found[-1]
    if last.mark or (last.ends_sentence and not verses):
        return _NAMELESS
    place = len(found) - 1
    if last.key in _GENERIC:
        # "the Code § 5" names nothing; "Water Code § 5" names another one.
        before = found[place - 1] if place else None
        if before and before.distinctive:
            return _Name((), _unknown_start(found, place - 1), end)
        return _NAMELESS
    if last.common:
        return _NAMELESS
    if not any(char.isalpha() for char in last.key):
        return _Name((), _unknown_start(found, place), end) if marked and not last.year else _NAMELESS
    if verses or last.capital or last.number:
        return _Name((), _unknown_start(found, place), end)
    return _NO_REFERENCE                    # "our lease, section 5"


def _name_after(source: Source, text: str, position: int, only_linked: bool = False) -> _Name | str:
    """The name behind a number: "section 12-301 of the Example Code"."""
    match = _AFTER.match(text, position)
    link = (match["link"] or "").lower()
    if only_linked and not link:
        return _NAMELESS
    found = _words_after(text, match.end())
    owned = the = False
    while found and found[0].key in _OWNED | {"the"} and not _known_after(source, found):
        owned, the = owned or found[0].key in _OWNED, the or found[0].key == "the"
        found = found[1:]
    if not found or found[0].mark:
        return _NAMELESS

    def unknown(place: int) -> _Name:
        while place < len(found) and found[place].distinctive:
            place += 1
        return _Name((), position, found[max(place, 1) - 1].end)

    known = _known_after(source, found)
    if known:
        names, place = known
        behind = found[place] if place < len(found) else None
        if not link and behind and (behind.number or behind.key in ("§", "§§", "section", "chapter", "verse")):
            return _NAMELESS                # the next reference's name: "verse 4:8, Rivers 5:1"
        if behind and not found[place - 1].ends_sentence:
            if behind.distinctive:
                return unknown(place)
            if behind.key == "of" and place + 1 < len(found) and found[place + 1].distinctive:
                return unknown(place + 1)  # "section 5 of the Example Code of Elsewhere"
        return _Name(names, position, found[place - 1].end)
    first = found[0]
    if first.key in _GENERIC:
        behind = found[1:3]
        if behind and (behind[0].distinctive
                       or (behind[0].key == "of" and len(behind) > 1 and behind[1].distinctive)):
            return unknown(1 if behind[0].distinctive else 2)
        return _NO_REFERENCE if owned and not the else _NAMELESS
    if first.distinctive and (link or the or not match["comma"] or not first.number):
        return unknown(0)
    if first.capital or first.common:
        return _NAMELESS
    if link == "of" or (link and (owned or the)):
        return _NO_REFERENCE                # "section 5 of our lease"
    return _NAMELESS


# ── Numbers of each format ────────────────────────────────────────────────────

def _verse(chapter: str, verse: str) -> str | None:
    """The number as a source has it; leading zeros don't count."""
    chapter, verse = chapter.lstrip("0"), verse.lstrip("0")
    return f"{chapter}:{verse}" if 1 <= len(chapter) <= 3 and 1 <= len(verse) <= 3 else None


def _verse_of(match: re.Match, chapter: str | None = None) -> str | None:
    for c, v in (("c3", "v3"), ("c1", "v1"), ("c2", "v2")):
        if match[c] is not None:
            return _verse(match[c], match[v])
    return _verse(chapter or "", match["v"])


def _section(number: str) -> str | None:
    number = re.sub(_HYPHEN, "-", re.sub(r"\s", "", number))
    return number if len(number) <= 64 else None


def _finish(text: str, entry: _Entry, bad_end: re.Pattern) -> bool:
    """Marks `entry` when what follows makes another number of it."""
    tail = bad_end.match(text, entry.end)
    if tail:
        entry.end, entry.bad = tail.end(), True
    return entry.bad


def _verse_entries(source: Source, text: str, start: re.Match, named: bool) -> list[_Entry]:
    """The entry that starts at `start`, and those listed after it."""
    dotted = start["c2"] is not None
    entry = _Entry(start.start(), start.end(), None if start["junk"] else _verse_of(start), bad=bool(start["junk"]))
    entries = [entry]
    while True:
        chapter = entry.first.split(":")[0] if entry.first else None
        if _finish(text, entry, _CV_BAD_END):
            break
        link = _RANGE.match(text, entry.end)
        until = _CV_NEXT.match(text, link.end()) if link else None
        if until:
            entry.last = _verse_of(until, chapter)
            entry.bad = entry.last is None
            entry.end = until.end()
            if entry.last:
                chapter = entry.last.split(":")[0]
            if _finish(text, entry, _CV_BAD_END):
                break
        link = _MORE.match(text, entry.end)
        following = _CV_NEXT.match(text, link.end()) if link else None
        if not following or _CLOCK.match(text, following.end()) or _AMOUNT.match(text, following.end()):
            break
        if following["v"] is not None and not following["mark"] and not _LIST_GOES_ON.match(text, following.end()) \
                and not re.match(r"[a-z]\b", text[following.end():following.end() + 2]):
            break
        if following["c2"] is not None and not dotted and not _LIST_GOES_ON.match(text, following.end()):
            break
        if named and isinstance(_name_after(source, text, following.end(), only_linked=True), _Name):
            break                          # "Rivers 4:8 and verse 5:1 of Lakes"
        entry = _Entry(following.start(), following.end(), _verse_of(following, chapter))
        entries.append(entry)
        if len(entries) > MAX_REFERENCES:
            raise _TooMany
    return entries


def _section_entries(source: Source, text: str, start: re.Match, named: bool) -> list[_Entry]:
    entry = _Entry(start.start(), start.end(), _section(start["marked"] or start["plain"]))
    entries = [entry]
    while not _finish(text, entry, _SECTION_BAD_END):
        link = _RANGE_WORD.match(text, entry.end)
        until = _SECTION_NEXT.match(text, link.end()) if link else None
        if until:
            entry.last = _section(until["number"])
            entry.bad = entry.last is None
            entry.end = until.end()
            if _finish(text, entry, _SECTION_BAD_END):
                break
        link = _MORE.match(text, entry.end)
        if not link:
            break
        part = _SECTION_PART.match(text, link.end())
        if part:
            entry = _Entry(part.start(), part.end(), None, bad=True)
            entries.append(entry)
            break
        following = _SECTION_NEXT.match(text, link.end())
        if not following or _CLOCK.match(text, following.end()) or _AMOUNT.match(text, following.end()):
            break
        if not following["mark"] and following["number"].isalnum() and not _LIST_GOES_ON.match(text, following.end()):
            break
        if named and isinstance(_name_after(source, text, following.end(), only_linked=True), _Name):
            break
        entry = _Entry(following.start(), following.end(), _section(following["number"]))
        entries.append(entry)
        if len(entries) > MAX_REFERENCES:
            raise _TooMany
    return entries


def _joined(text: str, start: int, end: int) -> bool:
    """Only a comma, "and" or the like between two references."""
    return all(word.key in _LIST_WORDS or word.key in (",", ";") or word.key in _VERSE_WORDS
               for word in _words(text, start, end))


def _is_time(text: str, match: re.Match, entries: list[_Entry]) -> bool:
    """10:05, 4:30:15, 3:1 odds, 10.0.0.1:80: with no known name these are no references."""
    if match["junk"] or match["c1"] is None:
        return bool(match["junk"])
    return (match["v1"].startswith("0") or bool(re.match(r":[0-9]{2}", text[match.end():match.end() + 3]))
            or any(_CLOCK.match(text, end) or _MEASURE.match(text, end)
                   for end in (match.end(), *(entry.end for entry in entries))))


def _references(question: str, source: Source) -> list[_Reference]:
    """Every reference in `question`, in its order. Raises _TooMany."""
    verses = source.format == "chapter_verse"
    starts = _CV_START if verses else _SECTION_START
    read = _verse_entries if verses else _section_entries
    found: list[_Reference] = []
    # `floor`: what is before it belongs to another number, so no name starts there.
    position = floor = seen = 0
    previous: _Name | None = None
    while match := starts.search(question, position):
        seen += 1
        if seen > _MAX_STARTS:
            raise _TooMany
        position = match.end()
        if not verses and match["plain"] and match["plain"].isalnum():
            continue                       # "Example Code 5": no section mark, so no reference
        before = _words_before(question, floor, match.start())
        floor = position
        if _CLOCK.match(question, position):
            continue
        # Kinds of numbers that are references only with a known name, and those
        # with a word or sign of their own, which can do without one.
        if verses:
            needs_name = match["c2"] is not None or (
                match["c3"] is not None and match[0][0].isdigit() and not match["word"].lower().startswith("verse"))
            marked = not needs_name and (match["c3"] is not None or (bool(before) and before[-1].key in _VERSE_WORDS))
        else:
            needs_name, marked = match["plain"] is not None, match["plain"] is None
        name = _name_before(source, before, marked)
        known = isinstance(name, _Name) and (bool(name.names) or name.near)
        if name == _NO_REFERENCE or (needs_name and not known):
            continue
        if verses and match["c2"] is not None and _AMOUNT.match(question, position):
            continue
        entries = read(source, question, match, isinstance(name, _Name))
        if verses and not known and not marked and (
                name == _NAMELESS or _is_time(question, match, entries) or _one_letter(before, match.start())):
            continue
        behind = False
        start = _mark_start(before, match.start()) if verses else match.start()
        if name == _NAMELESS:
            name = _name_after(source, question, entries[-1].end)
            behind = isinstance(name, _Name)
            if name == _NO_REFERENCE:
                floor = position = entries[-1].end
                continue
            if not behind:
                since = before[0].start if before else start
                name = previous if previous and _joined(question, since, match.start()) \
                    else _Name(tuple(source.texts), start, start)
        for place, entry in enumerate(entries):
            shown = question[entry.start:entry.end]
            if behind:
                shown = question[start:entry.end] if place == 0 else shown
                shown += question[name.start:name.end]
            elif place == 0 and name is not previous:
                shown = question[name.start:entry.end]
            elif name.start < name.end:
                shown = f"{question[name.start:name.end]} {shown}"
            found.append(_Reference(name.names, entry, _echo(shown)))
            if len(found) > MAX_REFERENCES:
                raise _TooMany
        previous = name
        floor = position = max(entries[-1].end, name.end)
    return found


def _mark_start(before: list[_Word], start: int) -> int:
    """Where "chapter" or "verse" in front of a number starts, for the reply."""
    for word in reversed(before):
        if word.key not in _VERSE_WORDS:
            break
        start = word.start
    return start


def _one_letter(before: list[_Word], end: int) -> bool:
    """T14:30, 2026-12-16T14:30: a letter written against the number is no name."""
    return bool(before) and before[-1].end == end and (
        len(before[-1].key) == 1 or any(char.isdigit() for char in before[-1].key))


def _echo(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= _MAX_ECHO else text[:_MAX_ECHO - 1].rstrip() + "…"


# ── The source's texts ────────────────────────────────────────────────────────

def _verses_between(source: Source, name: str, first: str, last: str) -> list[str] | None:
    """Every verse from `first` to `last`, or None when one is missing."""
    texts, lasts = source.texts[name], source.last_verse[name]
    (chapter, verse), (end_chapter, end_verse) = (tuple(map(int, number.split(":"))) for number in (first, last))
    if (end_chapter, end_verse) < (chapter, verse) or first not in texts or last not in texts:
        return None
    found: list[str] = []
    while chapter <= end_chapter:
        if chapter not in lasts:
            return None
        for number in range(verse, (end_verse if chapter == end_chapter else lasts[chapter]) + 1):
            if f"{chapter}:{number}" not in texts:
                return None
            found.append(f"{chapter}:{number}")
        chapter, verse = chapter + 1, 1
    return found


def _numbers(source: Source, name: str, entry: _Entry) -> list[str] | None:
    """The numbers of `name` that `entry` asks for, or None: not found."""
    texts = source.texts[name]
    if entry.bad or entry.first not in texts:
        return None
    if entry.last is None:
        return [entry.first]
    if entry.last not in texts:
        return None
    if source.format == "chapter_verse":
        return _verses_between(source, name, entry.first, entry.last)
    order = list(texts)
    first, last = order.index(entry.first), order.index(entry.last)
    return order[first:last + 1] if first <= last else None


def _label(name: str, numbers: list[str]) -> str:
    return f"{name} {numbers[0]}" if len(numbers) == 1 else f"{name} {numbers[0]} to {numbers[-1]}"


def unmatched(text: str, source: Source) -> bool:
    """Whether `text` holds a reference to a name the source has, with a number
    (or range) it lacks: the ingest scan's transcript check (#1114). References to
    names the source doesn't have don't count, and a text with more than
    MAX_REFERENCES references isn't checked."""
    try:
        references = _references(text, source)
    except _TooMany:
        return False
    return any(reference.names and all(_numbers(source, name, reference.entry) is None
                                       for name in reference.names)
               for reference in references)


def look_up(question: str, source: Source) -> Lookup | None:
    """The text of every reference in `question`, or what stands in the way of it.
    None when the question has no reference."""
    blocks: dict[tuple[str, str], str] = {}
    problems: list[str] = []
    missing = False
    try:
        references = _references(question, source)
        if not references:
            return None
        characters = 0
        for reference in references:
            having = {name: numbers for name in reference.names
                      if (numbers := _numbers(source, name, reference.entry)) is not None}
            if not having:
                missing = True
                problems.append(f'"{reference.echo}" was not found in {source.label}.')
                continue
            if len(reference.names) > 1 and len(having) > 1:
                candidates = ", ".join(_label(name, having[name]) for name in list(having)[:_MAX_CANDIDATES])
                problems.append(f'"{reference.echo}" could mean more than one text in {source.label}: {candidates}. '
                                "Please name the one you mean.")
                continue
            if len(reference.names) > 1:
                names = ", ".join(reference.names[:_MAX_CANDIDATES])
                more = ", …" if len(reference.names) > _MAX_CANDIDATES else ""
                (name, numbers), = having.items()
                problems.append(f'"{reference.echo}" could mean more than one name in {source.label} ({names}{more}); '
                                f"only {_label(name, numbers)} is there. Please name the one you mean.")
                continue
            (name, numbers), = having.items()
            for number in numbers:
                if (name, number) in blocks:
                    continue
                text = source.texts[name][number]
                characters += len(text)
                if len(blocks) >= MAX_ENTRIES or characters > MAX_CHARACTERS:
                    raise _TooMany
                blocks[name, number] = f"{name} {number} (source: {source.label})\n{text}"
    except _TooMany:
        return Lookup(_TOO_LONG, False)
    if not problems:
        return Lookup("\n\n".join(blocks.values()), True, tuple(f"{name} {number}" for name, number in blocks))
    lines = list(dict.fromkeys(problems)) + ([_ASK_AGAIN] if missing else [])
    return Lookup("\n\n".join([*blocks.values(), "\n".join(lines)]), False)
