"""Hide secret shapes and contact details in local trace strings."""

import re
from collections.abc import Callable

HIDDEN = "[hidden]"
EMAIL = "[email]"
PHONE = "[phone]"

_PREFIXES = "acl_|agk_|bnk_"
# Where a token may start: not inside a word, but also right after an escape, whose last
# character would read as the word's: one written out in quoted JSON (a backslash and
# ``n``, ``r`` or ``t``, or ``u`` and four hex digits), a URL-encoded ASCII character such
# as ``%3D``, or a terminal colour or erase code (``[0m``, ``[K``; its ESC may be written
# out). A look-behind has a fixed width, so the last one lists each length up to two
# full colours; it is tried only after a digit, a separator or the bracket.
_CODE = "|".join(rf"(?<=\[[0-9;:]{{{n}}}[mK])" for n in range(36))
_ESCAPE = (
    r"(?<=\\[nrt])|(?<=\\u[0-9A-Fa-f]{4})|(?<=%[0-7][0-9A-Fa-f])"
    rf"|(?<=[0-9;:\[][mK])(?:{_CODE})"
)
_EDGE = rf"(?:(?<![A-Za-z0-9])|{_ESCAPE})"
# A space, also URL-encoded or as a form writes it.
_SPACE = r"(?:\s|%20|\+)"
# What stands between a name and its value: ``=`` or ``:``, also URL-encoded, with or
# without quotes (also escaped ones), and after the ``]`` of ``environ["API_KEY"]``.
_QUOTE = r"""(?:\\{0,3}["'`]|%2[27]|%60)?"""
_GIVEN = rf"{_QUOTE}(?:\]|%5[Dd])?{_SPACE}*(?:[=:]|%3[ADad]){_SPACE}*{_QUOTE}"
# What may stand between the words of a name ("API key", "secret access key").
_GAP = rf"(?:[_-]|{_SPACE})?"
_NAME = (
    rf"(?i:api{_GAP}key|password|passwd|token|secret(?:{_GAP}access)?(?:{_GAP}key)?)"
)
# A ``+`` or a URL escape inside a value, but not the one before the next secret's name:
# that name would go with this value, and its own value would stay.
_INNER = (
    r"(?:(?!(?:\+|%[0-7][0-9A-Fa-f])[0-9A-Za-z_.-]{0,30}"
    rf"(?:{_NAME}{_GIVEN}|(?i:authorization)(?:[^0-9A-Za-z%]|%[0-7][0-9A-Fa-f])))"
    r"(?:\+|%[0-9A-Fa-f]{2}))"
)
# The letters of Korean, Japanese and Chinese, for a character class. These are written
# with no space before or after another script, but ``\w`` and ``\b`` read them as part of
# the word they touch.
_CJK = (
    "\u2460-\u24ff"
    "\u1100-\u11ff\u3005-\u3007\u3031-\u3035\u303b\u303c\u3041-\u3096\u309d-\u309f"
    "\u30a1-\u30fa\u30fc-\u30ff\u3105-\u312f\u3131-\u318e\u31a0-\u31bf\u31f0-\u31ff"
    "\u3400-\u4dbf\u4e00-\u9fff\ua960-\ua97c\uac00-\ud7a3\ud7b0-\ud7fb\uf900-\ufaff"
    "\uff66-\uff9f\uffa0-\uffdc\U00020000-\U0003ffff"
)
_BEARER = rf"(?i:bearer){_SPACE}++(?:[A-Za-z0-9._~/=-]|{_INNER}){{8,}}"
# A base64 value must not take the start of a key behind it, or that key's rest stays.
# So it ends at its padding, and at any URL escape but those of its own signs (also
# encoded twice, and of the ``\/`` some JSON writers use). A ``+`` can also be the space
# before the next key, so one with a key's start behind it ends the value too: a short
# word and ``_`` or ``-`` (no value with a ``+`` holds one), a start with a dot, or a
# name such as ``token``.
_KEY_START = (
    r"[0-9A-Za-z]{1,12}[_-]{1,4}[0-9A-Za-z]|(?:SG|ya29|hooks)\.|AIza|xoxd-"
    rf"|[0-9A-Za-z_.-]{{0,30}}(?:{_NAME}|(?i:authorization|bearer))"
)
_BASE64_SIGN = (
    r"\\/|%(?:25)?5[Cc]%(?:25)?2[Ff]|%(?:25)?2[Ff]"
    rf"|(?:\+|%(?:25)?2[Bb])(?!{_KEY_START})"
)
_PADDING = r"(?:=|%(?:25)?3[Dd])*+"
# The tokens that can run on past ``[0-9A-Za-z_-]``, so a JWT's signature would take
# only their start.
_LONGER = "|".join(
    [
        r"ya29\.(?:[a-z]\.)?[0-9A-Za-z_-]{20,}",
        r"gl(?:pat|dt|rt|ptt)-[0-9A-Za-z_-]{20,}"
        r"(?:\.(?!eyJ[0-9A-Za-z_-]{10})[0-9A-Za-z]{2,12}){0,2}",
        r"xoxd-[0-9A-Za-z%/+=_-]{10,}",
        r"hooks\.slack(?:-gov)?\.com/(?:services|workflows|triggers)/[0-9A-Za-z/_-]{10,}",
        # SendGrid: SG.<22>.<43>
        r"SG\.[0-9A-Za-z_-]{16,32}\.[0-9A-Za-z_-]{16,}",
        # an AWS session token, by the two starts its base64 always has
        r"(?:IQoJb3JpZ2lu|FwoGZXIvYXdz)"
        rf"(?:[0-9A-Za-z/]|{_BASE64_SIGN}){{50,}}{_PADDING}",
    ]
)
#: A JWT's payload and signature, hidden whatever stands before the dot. A header right
#: after a dot reads as one more payload. A signature that starts a longer token is left
#: for that token's own shape.
_JWT_REST = (
    r"(?:\.eyJ[0-9A-Za-z_-]{10,})+"
    rf"(?:\.(?!{_LONGER}|{_BEARER})[0-9A-Za-z_-]+)?"
)
_TOKENS = "|".join(
    [
        rf"(?:{_PREFIXES})[A-Za-z0-9_-]{{6,}}",
        r"sk-[A-Za-z0-9_-]{16,}",
        r"(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Za-z0-9])",
        r"AIza[0-9A-Za-z_-]{35}",
        r"GOCSPX-[0-9A-Za-z_-]{20,}",
        # ghs_<app id>_<JWT>, GitHub's stateless installation token (2026)
        r"ghs_[0-9A-Za-z]{1,40}_eyJ[0-9A-Za-z_-]+(?:\.[0-9A-Za-z_-]+){0,2}",
        r"gh[oprsu]_[0-9A-Za-z]{36,}",
        r"github_pat_[0-9A-Za-z_]{22,}",
        _LONGER,
        r"xox[abceprs]-[0-9A-Za-z-]{10,}",
        r"xapp-[0-9]-[0-9A-Za-z-]{10,}",
        r"hf_[0-9A-Za-z]{30,}",
        r"gsk_[0-9A-Za-z]{40,}",
        r"xai-[0-9A-Za-z]{40,}",
        r"npm_[0-9A-Za-z]{36,}",
        r"pypi-[0-9A-Za-z_-]{50,}",
        r"[rs]k_live_[0-9A-Za-z]{16,}",
        r"dckr_pat_[0-9A-Za-z_-]{20,}",
        # NVIDIA, then Perplexity and Cerebras, then Replicate
        r"nvapi-[0-9A-Za-z_-]{30,}",
        r"(?:pplx|csk)-[0-9A-Za-z]{30,}",
        r"r8_[0-9A-Za-z]{30,}",
        # A bare JWT. A start in a header reads no further than the next one that
        # could match (or an AIza key, which may have a JWT glued to it), so a long
        # run of near misses is read once. A header with such a start inside shows
        # its first part; its payload and signature are always hidden (_JWT_REST).
        # Only ``_`` and ``-`` need the look: the other edges hold a character no
        # header has.
        r"eyJ(?=[0-9A-Za-z_-]{10})"
        r"(?:[0-9A-Za-z]++|[_-](?!eyJ[0-9A-Za-z_-]{10}|AIza))*+"
        rf"{_JWT_REST}",
    ]
)
# The secrets known by their name.
_NAMED = [
    # A value of 16 or more characters given to a name that ends in ``api_key``, so a
    # sentence about an api_key stays.
    rf"(?i:api{_GAP}key){_GIVEN}(?:[A-Za-z0-9._~/=-]|\\/|{_INNER}){{16,}}",
    # The same for a name that ends in one of these words (or in ``secret_key`` or
    # ``secret_access_key``), when the value holds a digit: "token: understanding..."
    # stays. A password may hold signs no token has. The look for the digit is bounded,
    # so that a long run of names is read in linear time.
    rf"(?i:password|passwd|token|secret(?:{_GAP}access)?(?:{_GAP}key)?)"
    rf"{_GIVEN}(?=(?:[A-Za-z._~+/=!@#$^?-]|\\/|%(?:[0-9A-Fa-f]{{2}})?+){{0,128}}+[0-9])"
    rf"(?:[A-Za-z0-9._~/=!@#$^?-]|\\/|{_INNER}|%(?![0-9A-Fa-f]{{2}})){{16,}}",
    # HTTP Basic sign-in, only after the header's name, so "basic training" stays
    r"(?i:authorization)(?:[^0-9A-Za-z%]|%[0-7][0-9A-Fa-f]){1,12}(?i:basic)"
    rf"{_SPACE}+(?=(?:[A-Za-z0-9+/=_-]|\\/|%[0-9A-Fa-f]{{2}}){{8}})"
    rf"(?:[A-Za-z0-9/_-]|{_BASE64_SIGN})+{_PADDING}",
]
_SECRETS = re.compile(
    "|".join(
        [
            # the look at the first letter only saves time
            rf"(?=[AaPpSsTt])(?:{'|'.join(_NAMED)})",
            # one or more: a token written against a fixed-length one goes with it
            rf"{_EDGE}(?:{_TOKENS})+(?:{_BEARER})?",
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----(?:.*?-----END [A-Z ]*PRIVATE KEY-----|.*)",
            rf"(?:\b|(?<=[{_CJK}])|{_ESCAPE}){_BEARER}",
            _JWT_REST,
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
_NUMBER = (
    r"(?:"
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
    rf")(?![A-Za-z0-9_-]|\.\d|\s?(?:(?:{_UNIT})\b|[%°]))"
)
_PHONE = re.compile(rf"(?<![A-Za-z0-9_+.-]){_NUMBER}")
_PHONE_AT = re.compile(_NUMBER)


def _phone(match: re.Match[str]) -> str:
    digits = sum(c.isdigit() for c in match.group())
    if (match.group("intl") and digits < 8) or (
        match.group("national") and digits < 10
    ):
        return match.group()
    return PHONE


def _phones(text: str) -> str:
    """Hide every number in one pass: a comma after a number starts the next one, and a
    number written against a hidden one (``…5678+82 10-…``) is tried where that ended."""
    parts: list[str] = []
    pos = 0
    while found := _PHONE.search(text, pos):
        parts.append(text[pos : found.start()])
        while found:
            shown = _phone(found)
            parts.append(shown)
            pos = found.end()
            found = _PHONE_AT.match(text, pos) if shown == PHONE else None
    parts.append(text[pos:])
    return "".join(parts)


# One pass takes every match of a shape, but what it hides can still complete another (an
# address that starts with ``[email]``), so a mask repeats until the text stops changing.
# A text still changing on the last pass is hidden whole: a mask never returns a text it
# has not seen settle, so masking a masked text changes nothing.
_PASSES = 6


def _settled(step: Callable[[str], str], text: str) -> str:
    for _ in range(_PASSES):
        masked = step(text)
        if masked == text:
            return text
        text = masked
    return HIDDEN


def _private(text: str) -> str:
    """One pass over the secret shapes, email addresses and phone numbers."""
    return _phones(_emails(_SECRETS.sub(HIDDEN, text)))


def mask_secrets(text: str) -> str:
    return _settled(_private, text)
