"""Text written on another machine, made safe to show on this one.

One module, imported wherever such text reaches a terminal or a log: the
daemon and CLI (com8.py), adopt (com8_adopt.py) and the bus client (bus.py).
A peer's card, a far daemon's answer, a far host's output or a message body
can carry escape sequences, C1 controls, carriage returns and bidi controls
that would redraw the terminal, change its title or forge a line. Nothing here
prints raw: every such character becomes a visible \\xNN / \\uNNNN escape, and
altered text says so.
"""
import unicodedata

MARKER = "[non-printable characters shown escaped]"


def _escape(c):
    o = ord(c)
    return ("\\x%02x" % o if o < 0x100 else
            "\\u%04x" % o if o < 0x10000 else "\\U%08x" % o)


def escaped(value, limit, quote=None):
    """shown's two halves: the escaped text, and the marker that says it was
    altered. `quote`, when given, is escaped too, so a value can never close
    the quotes it is shown in."""
    if value is None:
        return "(none)", ""
    if not isinstance(value, str):
        return "(not text: %s)" % type(value).__name__, ""
    out, changed = [], False
    for c in value[:limit]:
        if c == "\\" or c == quote:
            out.append("\\" + c)
        elif c.isprintable():
            out.append(c)
        else:
            changed = True
            out.append(_escape(c))
    text = "".join(out)
    if len(value) > limit:
        text += "...(+%d more)" % (len(value) - limit)
    return text, (" " + MARKER if changed else "")


def shown(value, limit=120):
    """A one-line value written elsewhere (a card field, a far daemon's error
    or device name, a hub's error) made safe to print. Control characters
    (C0, DEL, C1) and anything else unprintable (bidi and other format
    characters, odd spaces, line separators) become visible escapes, a
    backslash is doubled so nothing can pose as one, a value past `limit` is
    cut, and an altered value says so. A non-text value shows only its type."""
    text, marker = escaped(value, limit)
    return text + marker


def quoted(value):
    """A peer's value in single quotes, unambiguously: a quote inside it is
    escaped, and the altered-text marker goes after the closing quote."""
    text, marker = escaped(value, 300, quote="'")
    return "'%s'%s" % (text, marker)


# What ordinary text needs beyond printable characters, kept as is in a body:
# line breaks and tabs; the joiners that emoji sequences and Indic and Arabic
# scripts are written with; the variation selectors; and the implicit
# directional marks (LRM, RLM, ALM), which change no layout outside their run.
_BODY_KEEP = frozenset("\n\t‌‍‎‏؜")


def _body_keeps(c):
    if c in _BODY_KEEP or c.isprintable():
        return True
    o = ord(c)
    if 0xFE00 <= o <= 0xFE0F or 0xE0100 <= o <= 0xE01EF:   # variation selectors
        return True
    # A space separator (no-break, ideographic, thin...) is a visible space;
    # line and paragraph separators (Zl, Zp) are not kept.
    return unicodedata.category(c) == "Zs"


def shown_body(text):
    """Message text (a mail or reply body, a terminal screen) made safe to
    print, keeping what ordinary text is made of: lines, tabs, every script,
    emoji sequences. Everything else `shown` escapes is escaped here too:
    every other C0 control (carriage return and ESC among them), DEL, every
    C1 control (U+009B, the 8-bit CSI, among them), and the bidi embedding,
    override and isolate controls (U+202A-202E, U+2066-2069). Backslashes are
    left alone, so code and paths stay as written; nothing is cut. When
    anything was escaped, a last line says so."""
    if text is None:
        return ""
    if not isinstance(text, str):
        return "(not text: %s)" % type(text).__name__
    body, changed = _body_escape(text)
    return body + ("\n" + MARKER if changed else "")


def _body_escape(text):
    out, changed = [], False
    for c in text:
        if _body_keeps(c):
            out.append(c)
        else:
            changed = True
            out.append(_escape(c))
    return "".join(out), changed


BODY_FRAME = "  | "


def framed(text):
    """A message body set apart from COM8's own lines: shown_body, with every
    line (the marker line too) behind BODY_FRAME, so no line of a body can
    pass for a line COM8 printed."""
    return "\n".join(BODY_FRAME + line for line in shown_body(text).split("\n"))


def filter_stream(stdin, stdout):
    """The bash front ends' one way to show text from another machine: copy
    `stdin` to `stdout` under shown_body's rule, line by line as it arrives,
    in this one process. Bytes that are not UTF-8 are escaped too. When
    anything was escaped, a last line says so."""
    changed = False
    for raw in iter(stdin.readline, b""):
        line, line_changed = _body_escape(raw.decode("utf-8", "surrogateescape"))
        changed = changed or line_changed
        stdout.write(line.encode("utf-8"))
        stdout.flush()
    if changed:
        stdout.write(("\n" if not line.endswith("\n") else "").encode("utf-8")
                     + (MARKER + "\n").encode("utf-8"))
        stdout.flush()
    return 0


if __name__ == "__main__":
    # `python3 -I -B com8_text.py --filter`: lib/common.sh's comm_show_far.
    import sys
    if sys.argv[1:] != ["--filter"]:
        sys.stderr.write("usage: com8_text.py --filter  (reads stdin, writes it shown)\n")
        raise SystemExit(2)
    raise SystemExit(filter_stream(sys.stdin.buffer, sys.stdout.buffer))
