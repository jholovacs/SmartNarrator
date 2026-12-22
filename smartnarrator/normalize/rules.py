"""Deterministic TTS normalization rules (numbers, dates, currency, units, titles)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Transform:
    kind: str
    start: int
    end: int
    original: str
    replacement: str
    ipa: str | None = None
    confidence: float = 1.0
    source: str = "rule"

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "start": self.start,
            "end": self.end,
            "original": self.original,
            "replacement": self.replacement,
            "ipa": self.ipa,
            "confidence": self.confidence,
            "source": self.source,
        }


ONES = [
    "zero",
    "one",
    "two",
    "three",
    "four",
    "five",
    "six",
    "seven",
    "eight",
    "nine",
    "ten",
    "eleven",
    "twelve",
    "thirteen",
    "fourteen",
    "fifteen",
    "sixteen",
    "seventeen",
    "eighteen",
    "nineteen",
]
TENS = [
    "",
    "",
    "twenty",
    "thirty",
    "forty",
    "fifty",
    "sixty",
    "seventy",
    "eighty",
    "ninety",
]

ORDINAL_ONES = [
    "zeroth",
    "first",
    "second",
    "third",
    "fourth",
    "fifth",
    "sixth",
    "seventh",
    "eighth",
    "ninth",
    "tenth",
    "eleventh",
    "twelfth",
    "thirteenth",
    "fourteenth",
    "fifteenth",
    "sixteenth",
    "seventeenth",
    "eighteenth",
    "nineteenth",
]
ORDINAL_TENS = {
    20: "twentieth",
    30: "thirtieth",
    40: "fortieth",
    50: "fiftieth",
    60: "sixtieth",
    70: "seventieth",
    80: "eightieth",
    90: "ninetieth",
}

# Unambiguous title / honorific abbreviations (trailing period optional in match).
TITLE_ABBREVS: dict[str, str] = {
    "dr": "Doctor",
    "mr": "Mister",
    "mrs": "Missus",
    "ms": "Miz",
    "sgt": "Sergeant",
    "capt": "Captain",
    "lt": "Lieutenant",
    "col": "Colonel",
    "gen": "General",
    "prof": "Professor",
    "rev": "Reverend",
    "jr": "Junior",
    "sr": "Senior",
}

UNIT_WORDS: dict[str, str] = {
    "km": "kilometers",
    "m": "meters",
    "cm": "centimeters",
    "mm": "millimeters",
    "mi": "miles",
    "ft": "feet",
    "in": "inches",
    "kg": "kilograms",
    "g": "grams",
    "lb": "pounds",
    "oz": "ounces",
    "mph": "miles per hour",
    "kph": "kilometers per hour",
    "hz": "hertz",
    "mhz": "megahertz",
    "ghz": "gigahertz",
    "kb": "kilobytes",
    "mb": "megabytes",
    "gb": "gigabytes",
}


def int_to_words(n: int) -> str:
    if n < 0:
        return "minus " + int_to_words(-n)
    if n < 20:
        return ONES[n]
    if n < 100:
        tens, ones = divmod(n, 10)
        if ones == 0:
            return TENS[tens]
        return f"{TENS[tens]}-{ONES[ones]}"
    if n < 1000:
        hundreds, rest = divmod(n, 100)
        if rest == 0:
            return f"{ONES[hundreds]} hundred"
        return f"{ONES[hundreds]} hundred {int_to_words(rest)}"
    if n < 1_000_000:
        thousands, rest = divmod(n, 1000)
        head = int_to_words(thousands) + " thousand"
        if rest == 0:
            return head
        return f"{head} {int_to_words(rest)}"
    if n < 1_000_000_000:
        millions, rest = divmod(n, 1_000_000)
        head = int_to_words(millions) + " million"
        if rest == 0:
            return head
        return f"{head} {int_to_words(rest)}"
    return str(n)


def year_to_words(year: int) -> str:
    """Fiction-oriented year speech: 1998 → nineteen ninety-eight."""
    if 2000 <= year <= 2009:
        return f"two thousand {int_to_words(year - 2000)}" if year > 2000 else "two thousand"
    if 2010 <= year <= 2099:
        return f"twenty {int_to_words(year - 2000)}"
    if 1100 <= year <= 1999:
        left, right = divmod(year, 100)
        if right == 0:
            return f"{int_to_words(left)} hundred"
        if right < 10:
            return f"{int_to_words(left)} oh {ONES[right]}"
        return f"{int_to_words(left)} {int_to_words(right)}"
    return int_to_words(year)


def ordinal_to_words(n: int) -> str:
    if n < 0:
        return "minus " + ordinal_to_words(-n)
    if n < 20:
        return ORDINAL_ONES[n]
    if n < 100:
        tens, ones = divmod(n, 10)
        if ones == 0:
            return ORDINAL_TENS[tens * 10]
        return f"{TENS[tens]}-{ORDINAL_ONES[ones]}"
    # 101st → one hundred first
    return int_to_words(n - (n % 100)) + " " + ordinal_to_words(n % 100) if n % 100 else (
        int_to_words(n // 100) + " hundredth" if n < 1000 else int_to_words(n) + "th"
    )


def _digit_words(s: str) -> str:
    return " ".join(ONES[int(ch)] for ch in s if ch.isdigit())


def _overlaps(start: int, end: int, taken: list[tuple[int, int]]) -> bool:
    for a, b in taken:
        if start < b and end > a:
            return True
    return False


def _add(
    out: list[Transform],
    taken: list[tuple[int, int]],
    *,
    kind: str,
    start: int,
    end: int,
    original: str,
    replacement: str,
) -> None:
    if start >= end or not replacement or _overlaps(start, end, taken):
        return
    out.append(
        Transform(
            kind=kind,
            start=start,
            end=end,
            original=original,
            replacement=replacement,
        )
    )
    taken.append((start, end))


# Currency: $12, $5.50, USD 10
_CURRENCY = re.compile(
    r"(?<!\w)(?P<sym>\$|USD\s*|€|£)\s*(?P<num>\d{1,3}(?:,\d{3})*(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)",
    re.IGNORECASE,
)
# Clock times 3:30, 15:05, 3:30pm
_CLOCK = re.compile(
    r"(?<!\w)(?P<h>\d{1,2}):(?P<m>\d{2})\s*(?P<ampm>[ap]\.?m\.?)?(?!\w)",
    re.IGNORECASE,
)
# Ordinals 1st 2nd 3rd 21st
_ORDINAL = re.compile(r"(?<!\w)(?P<n>\d+)(?P<suf>st|nd|rd|th)(?!\w)", re.IGNORECASE)
# Years as standalone 4-digit in typical range (prefer year reading)
_YEAR = re.compile(r"(?<!\w)(?P<y>(?:1[1-9]|20)\d{2})(?!\w)")
# Decimals / plain integers (after more specific patterns claim spans)
_NUMBER = re.compile(r"(?<!\w)(?P<n>\d{1,3}(?:,\d{3})+|\d+)(?P<dec>\.\d+)?(?!\w)")
# Fractions 1/2, 3/4
_FRACTION = re.compile(r"(?<!\w)(?P<a>\d+)\s*/\s*(?P<b>\d+)(?!\w)")
# Percent
_PERCENT = re.compile(r"(?<!\w)(?P<n>\d+(?:\.\d+)?)\s*%")
# Units: 5km, 10 mph
_UNIT = re.compile(
    r"(?<!\w)(?P<n>\d+(?:\.\d+)?)\s*(?P<u>"
    + "|".join(re.escape(u) for u in sorted(UNIT_WORDS, key=len, reverse=True))
    + r")(?!\w)",
    re.IGNORECASE,
)
# Titles Dr. Mr. etc. — not St. (ambiguous)
_TITLE = re.compile(
    r"(?<!\w)(?P<t>"
    + "|".join(re.escape(t) for t in sorted(TITLE_ABBREVS, key=len, reverse=True))
    + r")\.(?=\s|$)",
    re.IGNORECASE,
)
# Other unambiguous abbrevs
_MISC_ABBREV = re.compile(
    r"(?<!\w)(?P<a>vs\.|etc\.|e\.g\.|i\.e\.)(?=\s|$)",
    re.IGNORECASE,
)
_MISC_MAP = {
    "vs.": "versus",
    "etc.": "et cetera",
    "e.g.": "for example",
    "i.e.": "that is",
}


def _money_words(num_s: str, sym: str) -> str:
    cleaned = num_s.replace(",", "")
    if "." in cleaned:
        whole_s, frac_s = cleaned.split(".", 1)
        whole = int(whole_s or "0")
        cents = int((frac_s + "00")[:2])
    else:
        whole = int(cleaned or "0")
        cents = 0
    sym = sym.strip().upper()
    if sym in {"$", "USD"}:
        major = "dollar" if whole == 1 else "dollars"
        body = f"{int_to_words(whole)} {major}"
        if cents:
            minor = "cent" if cents == 1 else "cents"
            body += f" and {int_to_words(cents)} {minor}"
        return body
    if sym == "£":
        major = "pound" if whole == 1 else "pounds"
        body = f"{int_to_words(whole)} {major}"
        if cents:
            body += f" and {int_to_words(cents)} pence"
        return body
    if sym == "€":
        major = "euro" if whole == 1 else "euros"
        body = f"{int_to_words(whole)} {major}"
        if cents:
            body += f" and {int_to_words(cents)} cents"
        return body
    return int_to_words(whole)


def _clock_words(h: int, m: int, ampm: str | None) -> str:
    hour = h % 12 if ampm else h
    if ampm and hour == 0:
        hour = 12
    spoken_h = int_to_words(hour if (ampm or h <= 12) else h)
    if m == 0:
        body = f"{spoken_h} o'clock" if not ampm else spoken_h
    elif m < 10:
        body = f"{spoken_h} oh {ONES[m]}"
    else:
        body = f"{spoken_h} {int_to_words(m)}"
    if ampm:
        ap = ampm.lower().replace(".", "")
        body += " A M" if ap.startswith("a") else " P M"
    return body


def find_rule_transforms(
    text: str,
    *,
    numbers: bool = True,
    abbreviations: bool = True,
    reserved: list[tuple[int, int]] | None = None,
) -> list[Transform]:
    """Find non-overlapping deterministic transforms in `text`."""
    taken = list(reserved or [])
    out: list[Transform] = []

    if abbreviations:
        for m in _TITLE.finditer(text):
            key = m.group("t").casefold()
            repl = TITLE_ABBREVS.get(key)
            if repl:
                _add(
                    out,
                    taken,
                    kind="abbreviation",
                    start=m.start(),
                    end=m.end(),
                    original=m.group(0),
                    replacement=repl,
                )
        for m in _MISC_ABBREV.finditer(text):
            key = m.group("a").casefold()
            # normalize lookup
            for k, v in _MISC_MAP.items():
                if k.casefold() == key:
                    _add(
                        out,
                        taken,
                        kind="abbreviation",
                        start=m.start(),
                        end=m.end(),
                        original=m.group(0),
                        replacement=v,
                    )
                    break

    if not numbers:
        out.sort(key=lambda t: t.start)
        return out

    for m in _CURRENCY.finditer(text):
        repl = _money_words(m.group("num"), m.group("sym"))
        _add(
            out,
            taken,
            kind="currency",
            start=m.start(),
            end=m.end(),
            original=m.group(0),
            replacement=repl,
        )

    for m in _CLOCK.finditer(text):
        repl = _clock_words(int(m.group("h")), int(m.group("m")), m.group("ampm"))
        _add(
            out,
            taken,
            kind="number",
            start=m.start(),
            end=m.end(),
            original=m.group(0),
            replacement=repl,
        )

    for m in _PERCENT.finditer(text):
        num = m.group("n")
        if "." in num:
            whole, frac = num.split(".", 1)
            spoken = f"{int_to_words(int(whole))} point {_digit_words(frac)} percent"
        else:
            spoken = f"{int_to_words(int(num))} percent"
        _add(
            out,
            taken,
            kind="unit",
            start=m.start(),
            end=m.end(),
            original=m.group(0),
            replacement=spoken,
        )

    for m in _UNIT.finditer(text):
        u = m.group("u").casefold()
        unit = UNIT_WORDS.get(u, u)
        num = m.group("n")
        if "." in num:
            whole, frac = num.split(".", 1)
            spoken_n = f"{int_to_words(int(whole))} point {_digit_words(frac)}"
        else:
            spoken_n = int_to_words(int(num))
        _add(
            out,
            taken,
            kind="unit",
            start=m.start(),
            end=m.end(),
            original=m.group(0),
            replacement=f"{spoken_n} {unit}",
        )

    for m in _FRACTION.finditer(text):
        a, b = int(m.group("a")), int(m.group("b"))
        if b == 2 and a == 1:
            repl = "one half"
        elif b == 4 and a == 1:
            repl = "one quarter"
        elif b == 4 and a == 3:
            repl = "three quarters"
        else:
            repl = f"{int_to_words(a)} over {int_to_words(b)}"
        _add(
            out,
            taken,
            kind="number",
            start=m.start(),
            end=m.end(),
            original=m.group(0),
            replacement=repl,
        )

    for m in _ORDINAL.finditer(text):
        n = int(m.group("n"))
        _add(
            out,
            taken,
            kind="number",
            start=m.start(),
            end=m.end(),
            original=m.group(0),
            replacement=ordinal_to_words(n),
        )

    for m in _YEAR.finditer(text):
        y = int(m.group("y"))
        # Skip if this looks like a plain large integer already claimed.
        _add(
            out,
            taken,
            kind="number",
            start=m.start(),
            end=m.end(),
            original=m.group(0),
            replacement=year_to_words(y),
        )

    for m in _NUMBER.finditer(text):
        raw = m.group(0)
        whole = m.group("n").replace(",", "")
        dec = m.group("dec")
        if dec:
            repl = f"{int_to_words(int(whole))} point {_digit_words(dec[1:])}"
        else:
            n = int(whole)
            # Very long digit strings (phones): speak digit-wise.
            if len(whole) >= 7:
                repl = _digit_words(whole)
            else:
                repl = int_to_words(n)
        _add(
            out,
            taken,
            kind="number",
            start=m.start(),
            end=m.end(),
            original=raw,
            replacement=repl,
        )

    out.sort(key=lambda t: t.start)
    return out


# Ambiguous abbreviations that need LLM / context.
_AMBIGUOUS_ABBREV = re.compile(
    r"(?<!\w)(?P<a>St\.|U\.S\.|US)(?=\s|$)",
)


def find_ambiguous_abbrev_spans(text: str) -> list[dict[str, Any]]:
    spans = []
    for m in _AMBIGUOUS_ABBREV.finditer(text):
        spans.append(
            {
                "kind": "abbreviation",
                "start": m.start(),
                "end": m.end(),
                "original": m.group(0),
                "hint": "St. is saint or street; US/U.S. is United States or pronoun 'us'",
            }
        )
    return spans
