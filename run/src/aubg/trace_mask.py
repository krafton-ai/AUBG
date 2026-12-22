"""Hide secret shapes and contact details in local trace strings."""

import re

HIDDEN = "[hidden]"
EMAIL = "[email]"
PHONE = "[phone]"

_PREFIXES = "acl_|agk_|bnk_"
_SECRETS = re.compile(
    "|".join(
        [
            rf"(?<![A-Za-z0-9])(?:{_PREFIXES})[A-Za-z0-9_-]{{6,}}",
            r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{16,}",
            r"(?<![A-Za-z0-9])(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Za-z0-9])",
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----(?:.*?-----END [A-Z ]*PRIVATE KEY-----|.*)",
            r"\b(?i:bearer)\s+[A-Za-z0-9._~+/=-]{8,}",
        ]
    ),
    re.DOTALL,
)

# An address: any run without a space or another ``@`` on each side of the ``@``, ending
# in a dot and a letter TLD, as the regional export's former pattern matched it: quoted,
# commented, Unicode and RFC 5322 specials such as ``person'@…`` are covered. Brackets,
# quotes or a word written against the address go with it, which hides more, never
# less. A search starts only after a space, an ``@`` or the start, so a long run is read
# once; :func:`_emails` then tries the shape again where a match ended, as the former
# pattern did, so ``a@x.com,b@y.com`` hides both.
_EMAIL = re.compile(r"(?<![^\s@])[^\s@]+@[^\s@]+\.[A-Za-z]{2,}")
_EMAIL_AT = re.compile(r"[^\s@]+@[^\s@]+\.[A-Za-z]{2,}")


def _emails(text: str) -> str:
    parts: list[str] = []
    pos = 0
    while found := _EMAIL.search(text, pos):
        parts += [text[pos : found.start()], EMAIL]
        pos = found.end()
        while glued := _EMAIL_AT.match(text, pos):
            parts.append(EMAIL)
            pos = glued.end()
    parts.append(text[pos:])
    return "".join(parts)


# Phone numbers, in shapes a reader would call a phone number. Every shape but the
# international one starts with a mark ordinary game text rarely has (a leading 0, an
# area code in brackets, three-three-four with dashes or dots), never a bare run of
# digits or space-separated numbers: reasoning is full of coordinates, distances,
# steps, timestamps and ids. Not glued to a letter, digit, ``.``, ``+`` or ``-`` on
# either side, and not followed by a unit (``212-555-0199 m`` is a measurement).
_UNIT = (
    r"k?m|cm|ms|s|secs?|mins?|h|hp|px|fps|deg|degrees?|meters?|metres?"
    r"|steps?|ticks?|frames?|units?|rounds?|ammo"
)
_PHONE = re.compile(
    r"(?<![A-Za-z0-9_+.-])(?:"
    # international: +CC, one bracketed group or none, then digit groups split by
    # one space, dot or dash (never two digit groups in a row: no backtracking blow-up
    # on a long digit run); at least 8 digits in all, checked by _phone()
    r"(?P<intl>\+[1-9]\d{0,2}(?:[ .-]?\(\d{1,4}\))?[ .-]?\d{1,12}"
    r"(?:[ .-]\d{1,12}){0,5})"
    # Korean mobile, with or without separators: 010-1234-5678, 01012345678
    r"|01[016-9][ .-]?\d{3,4}[ .-]?\d{4}"
    # Korean landline and 070 with separators or a bracketed area code: 02-123-4567,
    # (031) 123-4567, (02)123-4567
    r"|(?:\(0(?:2|[3-6][1-5]|70)\)[ .-]?|0(?:2|[3-6][1-5]|70)[ .-])\d{3,4}[ .-]\d{4}"
    # North American: (555) 123-4567, (212) 555 0199; bare, with dashes or dots and an
    # exchange starting 2-9 as real ones do: 212-555-0199, 212.555.0199, 1-212-555-0199
    r"|(?:1[ .-])?(?:\([2-9]\d{2}\) ?\d{3}[ .-]|[2-9]\d{2}[.-][2-9]\d{2}[.-])\d{4}"
    # European national with a trunk 0: 020 7946 0958, 030 1234567, 07700 900123;
    # at least 10 digits in all, checked by _phone()
    r"|(?P<national>0\d{2,4}[ -]\d{3,4}[ -]?\d{3,4})"
    rf")(?![A-Za-z0-9_-]|[.,]\d|\s?(?:(?:{_UNIT})\b|[%°]))"
)


def _phone(match: re.Match[str]) -> str:
    digits = sum(c.isdigit() for c in match.group())
    if (match.group("intl") and digits < 8) or (
        match.group("national") and digits < 10
    ):
        return match.group()
    return PHONE


def mask_secrets(text: str) -> str:
    return _PHONE.sub(_phone, _emails(_SECRETS.sub(HIDDEN, text)))
