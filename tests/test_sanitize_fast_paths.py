"""The fast paths in sanitize give exactly what the plain per-character code gives.

The old_ functions below are copies of sanitize before its fast paths (ASCII text,
isprintable, the droppable-character search in clean_text, caches) were added. sanitize is
the security filter, so this checks every code point up to U+2FFFF and a sample of the rest,
alone and inside ASCII text, and the droppable class against all of U+0000 to U+10FFFF.
"""

from __future__ import annotations

import itertools
import re
import unicodedata

from wttr import sanitize

_ESCAPES = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]"
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?"
    r"|\x1b[@-Z\\-_]"
)
_ZWJ = "\u200d"
_DROPPED = frozenset({"Cc", "Cs", "Zl", "Zp"})


def old_allowed(ch: str) -> bool:
    category = unicodedata.category(ch)
    if category in _DROPPED:
        return False
    return not (category == "Cf" and ch != _ZWJ)


def old_clean_line(text: str) -> str:
    text = _ESCAPES.sub("", text)
    text = text.replace("\r\n", " ").replace("\n", " ").replace("\r", " ").replace("\t", " ")
    return "".join(ch for ch in text if OLD_ALLOWED.get(ch, False) or old_allowed(ch))


def old_char_width(ch: str) -> int:
    if ch == _ZWJ or unicodedata.combining(ch):
        return 0
    if unicodedata.category(ch) in ("Mn", "Me", "Cf"):
        return 0
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return 2
    return 1


def old_clean_text(text: str) -> str:
    text = _ESCAPES.sub("", text).replace("\r\n", "\n").replace("\r", "\n")
    return "\n".join(old_clean_line(line.expandtabs(4)) for line in text.split("\n"))


def old_wrap(text: str, width: int) -> list[str]:
    if width <= 0:
        return []
    if not text:
        return [""]
    lines: list[str] = []
    current: list[str] = []
    used = 0
    for ch in text:
        w = old_width(ch)
        if w > width:
            ch, w = "?", 1
        if used + w > width and ch == " ":
            lines.append("".join(current))
            current, used = [], 0
            continue
        if used + w > width:
            line = "".join(current)
            space = line.rfind(" ")
            if space > 0 and old_text_width(line[space + 1 :]) + w <= width:
                lines.append(line[:space])
                current = list(line[space + 1 :])
            else:
                lines.append(line)
                current = []
            used = old_text_width("".join(current))
        current.append(ch)
        used += w
    lines.append("".join(current))
    return lines


CODE_POINTS = [*range(0x30000), *range(0x30000, 0x110000, 101), 0xE0001, 0xE007F, 0x10FFFF]
CHARS = [chr(cp) for cp in CODE_POINTS]
# The old answers per character, worked out once with the old code above: the reference
# functions below look them up instead of asking unicodedata again, so the test stays fast.
OLD_WIDTH = {ch: old_char_width(ch) for ch in CHARS}
OLD_ALLOWED = {ch: old_allowed(ch) for ch in CHARS}


def old_width(ch: str) -> int:
    width = OLD_WIDTH.get(ch)
    return old_char_width(ch) if width is None else width


def old_text_width(text: str) -> int:
    return sum(map(old_width, text))


def old_fit(text: str, width: int) -> str:
    if width <= 0:
        return ""
    if old_text_width(text) <= width:
        return text
    out: list[str] = []
    used = 0
    for ch in text:
        w = old_width(ch)
        if used + w > width - 1:
            break
        out.append(ch)
        used += w
    return "".join(out) + "…"


def old_pad(text: str, width: int) -> str:
    text = old_fit(text, width)
    return text + " " * max(0, width - old_text_width(text))


def test_each_character_alone() -> None:
    widths = [OLD_WIDTH[ch] for ch in CHARS]
    assert list(map(sanitize.char_width, CHARS)) == widths
    # One character outside ASCII cannot start an escape or be a line break or tab, so the
    # old clean_line kept it exactly when old_allowed did.
    cleaned = [old_clean_line(ch) if ch.isascii() else ch * OLD_ALLOWED[ch] for ch in CHARS]
    assert list(map(sanitize.clean_line, CHARS)) == cleaned


def test_each_character_in_ascii_text() -> None:
    """Every code point between ASCII letters, eight to a text.

    Alone, each character already took the fast paths it can take (a text is printable or
    ASCII only when all its characters are), so texts of several still test every one.
    """
    texts = ["".join(f"a{ch}b" for ch in CHARS[i : i + 8]) for i in range(0, len(CHARS), 8)]
    assert list(map(sanitize.clean_line, texts)) == list(map(old_clean_line, texts))
    assert list(map(sanitize.text_width, texts)) == list(map(old_text_width, texts))
    # These take 16 to 40 cells: 20 cuts them before, inside or after a character. A quarter
    # of them: fit and pad add no fast path of their own for text outside ASCII.
    some = texts[::4]
    assert [sanitize.pad(t, 20) for t in some] == [old_pad(t, 20) for t in some]


def test_ascii_and_long_text_at_every_width() -> None:
    ascii_texts = ["".join(map(chr, range(128))), "plain ascii text " * 40, "", "\x1b[31m", "x"]
    long_texts = ["".join(CHARS[i : i + 600]) for i in range(0, 0x30000, 0x3001)]  # not cached
    for text in ascii_texts + long_texts:
        assert sanitize.clean_line(text) == old_clean_line(text)
        assert sanitize.text_width(text) == old_text_width(text)
        for width in (-1, 0, 1, 2, 3, 10, 127, 128, 129, 700, 1000):
            assert sanitize.fit(text, width) == old_fit(text, width)
            assert sanitize.pad(text, width) == old_pad(text, width)


def test_droppable_class_has_every_dropped_character() -> None:
    """clean_text's one-search check finds every character the filter drops, up to U+10FFFF."""
    assert sanitize._DROPPABLE_CHECKED, "new Unicode data: check the class, raise the version"
    every = "".join(map(chr, range(0x110000)))
    found = set(sanitize._DROPPABLE.findall(every))
    # What old_allowed drops, by the same categories, worked out faster for 1.1M characters.
    dropping = (_DROPPED | {"Cf"}).__contains__
    dropped = set(itertools.compress(every, map(dropping, map(unicodedata.category, every))))
    dropped -= {_ZWJ, "\t", "\n"}
    assert {ch for ch in CHARS if not OLD_ALLOWED[ch]} - {"\t", "\n"} <= dropped
    assert dropped <= found
    assert not found & {"\t", "\n", " ", "\u200d", "a"}


def test_clean_text() -> None:
    plain = "".join(ch for ch in CHARS if OLD_ALLOWED[ch] and ch not in "\t\n")
    texts = [
        plain,  # the fast path: nothing to drop
        "col\tumns\n\tand\ttabs\n" + plain[:5000],
        "".join(CHARS[:0x3000]) + "\r\n\tline\x1b[2J two\u202e\n" + "".join(CHARS[0xFE00:]),
        "\x1b\x1b[31m[0m left an escape behind",  # removing one escape makes another
        "a\rb\r\nc\n\nd\t\x00\u2028e\ufeff",
        "",
        "\n",
    ]
    texts += ["".join(CHARS[i : i + 3000]) for i in range(0, len(CHARS), 9000)]  # a third
    for text in texts:
        assert sanitize.clean_text(text) == old_clean_text(text)


def test_wrap() -> None:
    """Every text of up to 9 letters and spaces (ASCII), and of up to 4 wide, combining,
    joining and plain characters, at every width that changes anything."""
    texts = ["", "x" * 30, "a\x01 b\x7f c " * 5, "word " * 9]
    for n in range(1, 10):
        texts += ["".join(p) for p in itertools.product("a ", repeat=n)]
    for n in range(1, 5):
        texts += [
            "".join(p) for p in itertools.product(["中", " ", "ab", "e\u0301", "\u200d"], repeat=n)
        ]
    for width in range(-1, 14):
        assert [sanitize.wrap(t, width) for t in texts] == [old_wrap(t, width) for t in texts]
