"""SCPI program message headers and numeric conventions."""

import re

# Rigol returns values around ±9.9E37 for unavailable measurements or samples.
INVALID_SENTINEL = 9.0e37

_SEPARATOR = re.compile(r"""[;'"]|#[0-9]""")


def program_headers(message: str) -> list[str]:
    """Return the headers of one text program message, including compound commands."""
    if "\r" in message or "\n" in message:
        raise ValueError("Send one SCPI program message per call")
    units = []
    start = pos = 0
    while match := _SEPARATOR.search(message, pos):
        token = match[0]
        pos = match.end()
        if token == ";":
            units.append(message[start:match.start()])
            start = pos
        elif token in ("'", '"'):
            # Doubled quote characters form adjacent quoted spans.
            end = message.find(token, pos)
            if end < 0:
                raise ValueError("Unterminated quoted SCPI argument")
            pos = end + 1
        else:
            # A block payload may itself contain semicolons or quote characters.
            digits = int(token[1])
            if digits == 0:  # indefinite block extends to the message terminator
                break
            length = message[pos:pos + digits]
            if len(length) != digits or not length.isascii() or not length.isdecimal():
                raise ValueError("Invalid SCPI block length")
            pos += digits + int(length)
            if pos > len(message):
                raise ValueError("Incomplete SCPI block")
    units.append(message[start:])
    headers = [unit.split(maxsplit=1)[0].upper() for unit in units if unit.strip()]
    if not headers:
        raise ValueError("Expected a SCPI command")
    return headers
