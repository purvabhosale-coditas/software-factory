"""Tiny YAML-subset reader so the factory needs no third-party packages.

Supported: nested mappings (indentation), scalars (str/int/float/bool/null),
quoted strings, inline lists [a, b], block lists of scalars (- item), comments.
Not supported: anchors, multi-line scalars, lists of mappings. Config files in
config/ are written within this subset on purpose.
"""


def _strip_comment(line):
    quote = None
    for i, ch in enumerate(line):
        if quote:
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif ch == "#" and (i == 0 or line[i - 1] in " \t"):
            return line[:i]
    return line


def _split_commas(text):
    parts, cur, quote = [], "", None
    for ch in text:
        if quote:
            cur += ch
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
            cur += ch
        elif ch == ",":
            parts.append(cur)
            cur = ""
        else:
            cur += ch
    if cur.strip():
        parts.append(cur)
    return parts


def _scalar(text):
    s = text.strip()
    if len(s) >= 2 and s[0] in "\"'" and s[-1] == s[0]:
        return s[1:-1]
    if s.startswith("[") and s.endswith("]"):
        return [_scalar(p) for p in _split_commas(s[1:-1])]
    low = s.lower()
    if low in ("true", "false"):
        return low == "true"
    if low in ("null", "~", ""):
        return None
    try:
        return int(s)
    except ValueError:
        pass
    try:
        return float(s)
    except ValueError:
        return s


def _is_item(text):
    return text == "-" or text.startswith("- ")


def _block(rows, i, indent):
    if i >= len(rows):
        return None, i
    if _is_item(rows[i][1]):
        out = []
        while i < len(rows) and rows[i][0] == indent and _is_item(rows[i][1]):
            out.append(_scalar(rows[i][1][1:]))
            i += 1
        return out, i
    out = {}
    while i < len(rows) and rows[i][0] == indent and not _is_item(rows[i][1]):
        text = rows[i][1]
        if ":" not in text:
            raise ValueError("config line needs 'key: value': %r" % text)
        key, _, rest = text.partition(":")
        key, rest = key.strip().strip("\"'"), rest.strip()
        i += 1
        if rest:
            out[key] = _scalar(rest)
        elif i < len(rows) and (rows[i][0] > indent or (rows[i][0] == indent and _is_item(rows[i][1]))):
            out[key], i = _block(rows, i, rows[i][0])
        else:
            out[key] = None
    return out, i


def loads(text):
    rows = []
    for raw in text.splitlines():
        line = _strip_comment(raw).rstrip()
        if line.strip():
            rows.append((len(line) - len(line.lstrip(" ")), line.strip()))
    if not rows:
        return {}
    node, pos = _block(rows, 0, rows[0][0])
    if pos != len(rows):
        raise ValueError("unexpected indentation near: %r" % rows[pos][1])
    return node


def load(path):
    with open(path, "r", encoding="utf-8") as f:
        return loads(f.read())
