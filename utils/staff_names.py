"""Normalisation of the staff names a site visit is assigned to.

The names are typed by hand in Znuny articles ("@maah", "maaH", "[1] @Maah."),
so the same person arrives in many spellings. Everything that stores or matches
site_visits.assigned_to goes through normalize_assigned_to(), so they all end up
as one "Maah".
"""
import re
import unicodedata
from typing import Optional

# What separates two people: , ; / \ & + | @ line breaks, the word "and", and
# the "[1]" markers of a numbered list.
_SEPARATORS = re.compile(r"\[\s*\d+\s*\]|[,;/\\&+|@\r\n]|\band\b", re.IGNORECASE)
_NOT_ASSIGNED = re.compile(r"\bn/a\b", re.IGNORECASE)


def _clean_name(raw: str) -> str:
    chars = []
    for ch in raw:
        category = unicodedata.category(ch)
        if category[0] in "LMN":  # letters, marks (Thaana vowels), numbers
            chars.append(ch)
        elif ch in "'`\u2019" or category == "Cf":  # apostrophes, invisible characters
            continue
        else:
            chars.append(" ")
    return " ".join(word.capitalize() for word in "".join(chars).split())


def normalize_assigned_to(raw: Optional[str]) -> str:
    """Return the assignees as "Maah, Ayan": special characters removed, each
    word capitalised, repeated names listed once, original order kept."""
    text = _NOT_ASSIGNED.sub(" ", unicodedata.normalize("NFKC", raw or ""))
    names = []
    for part in _SEPARATORS.split(text):
        name = _clean_name(part)
        # A bare number is a list marker, not a person.
        if name and not name.replace(" ", "").isdigit() and name not in names:
            names.append(name)
    return ", ".join(names)
