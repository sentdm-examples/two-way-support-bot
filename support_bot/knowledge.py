"""The knowledge file: what the bot may say and which words select it. Checked in full when the app starts."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from string import Formatter
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

# Words Sent and the carriers handle. A customer text that is exactly one of these never reaches the matcher.
OPT_OUT_WORDS = frozenset({"stop", "cancel", "unsubscribe", "quit", "end", "stopall", "revoke", "optout"})
OPT_IN_WORDS = frozenset({"start", "unstop", "subscribe", "yes"})
HELP_WORDS = frozenset({"help", "info"})
COMPLIANCE_WORDS = OPT_OUT_WORDS | OPT_IN_WORDS | HELP_WORDS | {"opt out", "stop all"}

KEYWORD_POINTS = 1
PHRASE_POINTS = 2

BASE_FIELDS = frozenset({"business_name", "support_hours"})
SAMPLE_VALUES = {
    "business_name": "Harbor Coffee Roasters",
    "support_hours": "Monday to Friday, 9am to 5pm Eastern",
    "number": "HC-1001",
    "status": "received and waiting to be roasted",
    "items": "2 bags Harbor Blend 12 oz, 1 bag Dock Street Decaf 12 oz",
    "eta": " Expected delivery: Saturday, December 20.",
}
MESSAGE_FIELDS: dict[str, frozenset[str]] = {
    "help": BASE_FIELDS,
    "fallback": BASE_FIELDS,
    "handoff_notice": BASE_FIELDS,
    "order_ask_number": BASE_FIELDS,
    "cancel_ask_number": BASE_FIELDS,
    "cancel_notice": BASE_FIELDS | {"number"},
    "order_not_found": BASE_FIELDS,
    "order_found": BASE_FIELDS | {"number", "status", "items", "eta"},
    "order_eta": BASE_FIELDS | {"eta"},
}


class KnowledgeError(Exception):
    """The knowledge file cannot be used. The message lists every problem found."""

    def __init__(self, source: str, problems: list[str]) -> None:
        super().__init__(f"Invalid knowledge file {source}:\n" + "\n".join(f"  {problem}" for problem in problems))
        self.problems = problems


def normalize(text: str) -> str:
    """Lowercase, drop accents and apostrophes, and turn every other symbol into a space."""
    decomposed = unicodedata.normalize("NFKD", text)
    plain = "".join(char for char in decomposed if not unicodedata.combining(char)).lower()
    plain = re.sub(r"['\u2019`]", "", plain)
    return " ".join(re.sub(r"[^a-z0-9]+", " ", plain).split())


class Terms(BaseModel):
    model_config = ConfigDict(extra="forbid")

    keywords: list[str] = Field(default_factory=list)
    phrases: list[str] = Field(default_factory=list)


class Topic(Terms):
    id: str
    label: str


class Intent(Terms):
    id: str
    action: Literal["answer", "order_status"] = "answer"
    answer: str | None = None


class RefundRule(Terms):
    answer_intent: str


class Messages(BaseModel):
    model_config = ConfigDict(extra="forbid")

    help: str
    fallback: str
    handoff_notice: str
    order_ask_number: str
    cancel_ask_number: str
    cancel_notice: str
    order_not_found: str
    order_found: str
    order_eta: str

    @field_validator("*")
    @classmethod
    def _single_line(cls, value: str) -> str:
        return re.sub(r"\s+", " ", value)


class KnowledgeFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: Literal[1]
    order_prefix: str = Field(pattern=r"^[A-Za-z]{2,4}$")
    messages: Messages
    order_statuses: dict[str, str]
    person_request: Terms
    cancel_request: Terms
    refund: RefundRule
    needs_person: list[Topic]
    intents: list[Intent]


@dataclass(frozen=True)
class TermPattern:
    term: str
    points: int
    pattern: re.Pattern[str]


@dataclass(frozen=True)
class CompiledTerms:
    """Keywords and phrases of one intent or topic, ready to score a normalized text."""

    id: str
    patterns: tuple[TermPattern, ...]

    def matches(self, normalized: str) -> list[TermPattern]:
        return [item for item in self.patterns if item.pattern.search(normalized)]

    def score(self, normalized: str) -> int:
        return sum(item.points for item in self.matches(normalized))


@dataclass(frozen=True)
class CompiledIntent:
    id: str
    terms: CompiledTerms
    action: Literal["answer", "order_status"]
    answer: str | None


@dataclass(frozen=True)
class CompiledTopic:
    id: str
    label: str
    terms: CompiledTerms


def _pattern(term: str) -> re.Pattern[str]:
    return re.compile(r"(?<![a-z0-9])" + r"\s+".join(re.escape(word) for word in term.split()) + r"(?![a-z0-9])")


def _compile(owner: str, terms: Terms) -> CompiledTerms:
    patterns = [TermPattern(normalize(word), KEYWORD_POINTS, _pattern(normalize(word))) for word in terms.keywords]
    patterns += [TermPattern(normalize(phrase), PHRASE_POINTS, _pattern(normalize(phrase))) for phrase in terms.phrases]
    return CompiledTerms(owner, tuple(patterns))


def _fields(template: str) -> set[str]:
    return {name for _, name, _, _ in Formatter().parse(template) if name}


def _check_terms(owner: str, terms: Terms, seen: dict[str, str], problems: list[str]) -> None:
    for kind, values in (("keyword", terms.keywords), ("phrase", terms.phrases)):
        for raw in values:
            term = normalize(raw)
            if not term:
                problems.append(f"{owner}: the {kind} {raw!r} has no letters or digits")
                continue
            if kind == "keyword" and " " in term:
                problems.append(f"{owner}: the keyword {raw!r} is more than one word, list it under phrases")
            if term in COMPLIANCE_WORDS:
                problems.append(f"{owner}: {term!r} is a compliance word that is handled before the bot")
            if term in seen:
                where = "twice" if seen[term] == owner else f"and in {seen[term]}"
                problems.append(f"{owner}: {term!r} appears {where}")
            else:
                seen[term] = owner


def _check_template(label: str, template: str, allowed: frozenset[str], max_chars: int, problems: list[str]) -> None:
    unknown = _fields(template) - allowed
    if unknown:
        names = ", ".join("{" + name + "}" for name in sorted(unknown))
        problems.append(f"{label}: unknown placeholder {names}")
        return
    try:
        rendered = template.format_map(SAMPLE_VALUES)
    except (ValueError, IndexError, KeyError) as exc:
        problems.append(f"{label}: the text is not a valid template ({exc})")
        return
    if len(rendered) > max_chars:
        problems.append(f"{label}: {len(rendered)} characters is over the limit of {max_chars}")


def validate(data: KnowledgeFile, max_chars: int) -> list[str]:
    problems: list[str] = []
    seen: dict[str, str] = {}
    ids: set[str] = set()

    def claim_id(kind: str, ident: str) -> None:
        if ident in ids:
            problems.append(f"{kind} id {ident!r} is used twice")
        ids.add(ident)

    for intent in data.intents:
        claim_id("intent", intent.id)
        _check_terms(f"intent {intent.id}", intent, seen, problems)
        if not intent.keywords and not intent.phrases:
            problems.append(f"intent {intent.id}: needs at least one keyword or phrase")
        if intent.action == "answer":
            if not (intent.answer or "").strip():
                problems.append(f"intent {intent.id}: needs an answer")
            else:
                _check_template(f"intent {intent.id}", intent.answer or "", BASE_FIELDS, max_chars, problems)
        elif intent.answer:
            problems.append(f"intent {intent.id}: an order_status intent takes its text from messages")
    for topic in data.needs_person:
        claim_id("needs_person", topic.id)
        _check_terms(f"needs_person {topic.id}", topic, seen, problems)
    _check_terms("person_request", data.person_request, seen, problems)
    _check_terms("cancel_request", data.cancel_request, seen, problems)
    if not data.cancel_request.keywords and not data.cancel_request.phrases:
        problems.append("cancel_request: needs at least one keyword or phrase")
    _check_terms("refund", data.refund, seen, problems)
    if not data.person_request.keywords and not data.person_request.phrases:
        problems.append("person_request: needs at least one keyword or phrase")
    if not data.refund.keywords and not data.refund.phrases:
        problems.append("refund: needs at least one keyword or phrase")
    answer_ids = {intent.id for intent in data.intents if intent.action == "answer"}
    if data.refund.answer_intent not in answer_ids:
        problems.append(f"refund: answer_intent {data.refund.answer_intent!r} is not an intent with an answer")
    if sum(intent.action == "order_status" for intent in data.intents) != 1:
        problems.append("intents: exactly one intent needs the action order_status")
    for name in Messages.model_fields:
        template = getattr(data.messages, name)
        _check_template(f"messages.{name}", template, MESSAGE_FIELDS[name], max_chars, problems)
    for status, text in data.order_statuses.items():
        if not text.strip():
            problems.append(f"order_statuses.{status}: the text is empty")
    return problems


class Knowledge:
    """The validated file in a form the matcher uses. Build it with `load_knowledge` or `parse_knowledge`."""

    def __init__(self, data: KnowledgeFile) -> None:
        self.order_prefix = data.order_prefix.upper()
        self.messages = data.messages
        self.order_statuses = dict(data.order_statuses)
        self.person_request = _compile("person_request", data.person_request)
        self.cancel_request = _compile("cancel_request", data.cancel_request)
        self.refund = _compile("refund", data.refund)
        self.refund_answer_intent = data.refund.answer_intent
        self.needs_person = [
            CompiledTopic(topic.id, topic.label, _compile(topic.id, topic)) for topic in data.needs_person
        ]
        self.intents = [
            CompiledIntent(intent.id, _compile(intent.id, intent), intent.action, intent.answer)
            for intent in data.intents
        ]
        self.order_number = re.compile(
            rf"(?<![A-Za-z0-9]){re.escape(self.order_prefix)}[\s-]?(\d{{3,6}})(?![A-Za-z0-9])", re.I
        )

    def intent(self, intent_id: str) -> CompiledIntent:
        return next(item for item in self.intents if item.id == intent_id)

    def intent_ids(self) -> list[str]:
        return [item.id for item in self.intents]

    def all_terms(self) -> set[str]:
        groups = [self.person_request, self.cancel_request, self.refund, *(topic.terms for topic in self.needs_person)]
        groups += [intent.terms for intent in self.intents]
        return {item.term for group in groups for item in group.patterns}


def parse_knowledge(raw: str, *, max_chars: int, source: str = "knowledge file") -> Knowledge:
    try:
        document: Any = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise KnowledgeError(source, [f"the file is not valid YAML ({exc.__class__.__name__})"]) from None
    if not isinstance(document, dict):
        raise KnowledgeError(source, ["the file must be a YAML mapping"])
    try:
        data = KnowledgeFile.model_validate(document)
    except ValidationError as exc:
        problems = [f"{'.'.join(str(part) for part in err['loc'])}: {err['msg']}" for err in exc.errors()]
        raise KnowledgeError(source, problems) from None
    problems = validate(data, max_chars)
    if problems:
        raise KnowledgeError(source, problems)
    return Knowledge(data)


def load_knowledge(path: Path, *, max_chars: int) -> Knowledge:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise KnowledgeError(str(path), [f"the file cannot be read ({exc.__class__.__name__})"]) from None
    return parse_knowledge(raw, max_chars=max_chars, source=str(path))


def render(template: str, **values: str) -> str:
    """Fill a validated template. The settings supply `business_name` and `support_hours`."""
    return template.format_map(values)
