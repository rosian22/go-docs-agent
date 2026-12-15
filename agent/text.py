"""Small text helpers shared by the analyst, the writer and the judge."""
import re


def sentences(text) -> list:
    return [s for s in re.split(r"(?<=[.!?])\s+(?=[A-Z`])", text.strip()) if s]


def squash(text) -> str:
    """Without spaces and comment marks, so a re-wrapped quote still matches."""
    return re.sub(r"\s+|//", "", text)


def real_quote(quote, squashed_source) -> bool:
    """Models sometimes join or shorten the lines they quote, so each line is looked up on its own."""
    parts = [squash(quote)] if squash(quote) in squashed_source else [p for p in map(squash, re.split(r"\.\.\.|\n|;", quote)) if p not in ("", "}", ")", "{", "},")]
    return bool(parts) and max(map(len, parts)) >= 8 and all(p in squashed_source for p in parts)
