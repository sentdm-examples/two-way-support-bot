"""Fail on dashes, stock marketing words, placeholder names and other habits that make text read as machine written."""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKIP_DIRS = {".git", ".venv", "node_modules", "data", "__pycache__", ".mypy_cache", ".ruff_cache", ".pytest_cache"}
SUFFIXES = {".md", ".html", ".js", ".py", ".toml", ".yml", ".yaml", ".css", ".txt"}

WORDS = (
    "seamless",
    "seamlessly",
    "effortless",
    "effortlessly",
    "leverage",
    "leveraging",
    "robust",
    "powerful",
    "delve",
    "elevate",
    "supercharge",
    "cutting-edge",
    "game-changer",
    "revolutionize",
    "unleash",
    "streamline",
    "next-level",
    "state-of-the-art",
    "best-in-class",
    "blazing",
    "lightning-fast",
    "world-class",
    "holistic",
    "synergy",
    "tapestry",
    "testament to",
)

PHRASES = (
    (re.compile("[\u2014\u2013]"), "em or en dash"),
    (re.compile(r"\bnot just\b[^.\n]{0,60}\bbut\b", re.I), '"not just X but Y" pattern'),
    (re.compile(r"\bin today'?s\b", re.I), '"in today\'s" opener'),
    (re.compile(r"\b(ever-evolving|fast-paced world|digital landscape)\b", re.I), "stock opener"),
    (re.compile(r"\bwhether you'?re\b", re.I), '"whether you\'re" opener'),
    (re.compile(r"\b(dive into|deep dive|let'?s dive)\b", re.I), '"dive into" phrase'),
    (re.compile(r"\b(acme|lorem ipsum|foo bar|john doe|jane doe)\b", re.I), "placeholder name"),
    (re.compile(r"\b(TODO|FIXME|XXX)\b"), "unfinished marker"),
    (re.compile(r"^#{1,6}\s.*\?\s*$", re.M), "question as a heading"),
    (re.compile(r"^\s*[-*]\s+\*\*[^*]+\*\*\s*[:\-]", re.M), "bold label bullet"),
)

CODE_ONLY_REASONS = ("dash", "placeholder", "unfinished")


def files() -> list[Path]:
    found: list[Path] = []
    for path in ROOT.rglob("*"):
        if any(part in SKIP_DIRS or part.endswith(".egg-info") for part in path.relative_to(ROOT).parts):
            continue
        if path.is_file() and path.suffix in SUFFIXES and path.name != "lint_prose.py":
            found.append(path)
    return sorted(found)


def main() -> int:
    problems = 0
    for path in files():
        relative = path.relative_to(ROOT)
        is_code = path.suffix in {".py", ".js"}
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if "lint-prose: ignore" in line:
                continue
            lowered = line.lower()
            hits: list[str] = []
            for word in WORDS:
                if re.search(rf"\b{re.escape(word).replace('-', '[- ]')}\b", lowered):
                    hits.append(f'overused marketing word "{word}"')
            for pattern, reason in PHRASES:
                if is_code and not any(key in reason for key in CODE_ONLY_REASONS):
                    continue
                if pattern.search(line):
                    hits.append(reason)
            for reason in hits:
                problems += 1
                print(f"{relative}:{number}  {reason}\n    {line.strip()[:140]}")
    if problems:
        plural = "" if problems == 1 else "s"
        print(f"\n{problems} writing problem{plural} found. Rewrite the text in plain full sentences.")
        print('Add "lint-prose: ignore" to a line that must stay as it is.')
        return 1
    print("Prose check passed: no dashes, stock phrases, placeholder names or marketing words found.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
