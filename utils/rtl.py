"""Persian and Arabic for a drawing library that places glyphs one after another from the left (reportlab).

Two things the library does not do: joining the letters (each letter is swapped for its isolated, initial, medial or final
presentation form) and putting right-to-left text in visual order (the implicit part of the Unicode bidirectional algorithm,
UAX #9; explicit embedding and isolate characters are dropped). Both tables come from ``unicodedata``, and no native library
is needed, so it works the same on every host.

Use ``prepare`` once for a paragraph, cut its shaped text into lines, then call ``visual`` for each line.
"""
import unicodedata

_FORM_TAGS = ("<isolated>", "<initial>", "<medial>", "<final>")
_ALEFS = "\u0622\u0623\u0625\u0627"
_LAM = "\u0644"
_JOIN_CAUSING = "\u0640\u200d"                          # tatweel and the zero width joiner
_EXPLICIT = frozenset("LRE RLE LRO RLO PDF LRI RLI FSI PDI".split())
_INVISIBLE = "\u200c\u200d\u200e\u200f\u061c\u00ad\ufeff"   # they steer joining or direction and are never drawn
_BRACKETS = {"(": ")", "[": "]", "{": "}"}
_BRACKET_LIMIT = 5000     # rule N0 looks through everything between two brackets, so it is skipped in a longer paragraph
_MIRRORED = dict(zip("()[]{}<>«»‹›≤≥", ")(][}{><»«›‹≥≤", strict=True))


def _tables():
    letters, ligatures = {}, {}
    for code in (*range(0xFB50, 0xFE00), *range(0xFE70, 0xFF00)):
        parts = unicodedata.decomposition(chr(code)).split()
        if not parts or parts[0] not in _FORM_TAGS:
            continue
        targets = [chr(int(part, 16)) for part in parts[1:]]
        if len(targets) == 1:
            letters.setdefault(targets[0], {}).setdefault(parts[0], chr(code))
        elif len(targets) == 2 and targets[0] == _LAM and targets[1] in _ALEFS:
            ligatures.setdefault(targets[1], {})[parts[0]] = chr(code)
    return letters, ligatures


_LETTERS, _LAM_ALEF = _tables()


def _transparent(char):
    """Marks above and below the letters: joining passes through them."""
    return unicodedata.category(char) in ("Mn", "Me")


def _joins_next(char):
    return char in _JOIN_CAUSING or "<initial>" in _LETTERS.get(char, ())


def _joins_previous(char):
    return char in _JOIN_CAUSING or "<final>" in _LETTERS.get(char, ())


def _neighbour(text, index, step):
    index += step
    while 0 <= index < len(text) and _transparent(text[index]):
        index += step
    return text[index] if 0 <= index < len(text) else ""


def shape(text, has_glyph=lambda char: True):
    """``text`` (in logical order) with every letter in the form its neighbours ask for. ``has_glyph``: what the font has."""
    out, index = [], 0
    while index < len(text):
        char = text[index]
        forms = _LETTERS.get(char)
        # looked at for letters only: looking back from every mark of a long run of them would take quadratic time
        previous = _neighbour(text, index, -1) if forms else ""
        joined = bool(previous) and _joins_next(previous) and _joins_previous(char)
        if char == _LAM:
            end = index + 1
            while end < len(text) and _transparent(text[end]):
                end += 1
            ligature = _LAM_ALEF.get(text[end]) if end < len(text) else None
            if ligature:
                out.append(ligature["<final>" if joined else "<isolated>"])
                out.extend(text[index + 1:end])
                index = end + 1
                continue
        if forms:
            following = _neighbour(text, index, 1)
            continues = bool(following) and _joins_next(char) and _joins_previous(following)
            tag = ("<medial>" if continues else "<final>") if joined else ("<initial>" if continues else "<isolated>")
            form = forms.get(tag, char)
            out.append(form if has_glyph(form) else char)
        else:
            out.append(char)
        index += 1
    return "".join(out)


def paragraph_level(text, default=0):
    """1 (right to left) or 0. A Persian paragraph may well start with an English word, so the first letter is not enough."""
    kinds = [unicodedata.bidirectional(char) for char in text]
    strong = [kind for kind in kinds if kind in ("L", "R", "AL")]
    if not strong:
        return default
    right = sum(kind != "L" for kind in strong)
    return 1 if strong[0] != "L" or right * 2 >= len(strong) else 0


def _weak(kinds, sor):
    """Rules W1 to W7: settle the characters with a weak direction."""
    previous = sor
    for i, kind in enumerate(kinds):                               # W1
        if kind == "NSM":
            kinds[i] = previous
        previous = kinds[i]
    strong = sor
    for i, kind in enumerate(kinds):                               # W2, W3
        if kind in ("L", "R", "AL"):
            strong = kind
        elif kind == "EN" and strong == "AL":
            kinds[i] = "AN"
    kinds[:] = ["R" if kind == "AL" else kind for kind in kinds]
    for i in range(1, len(kinds) - 1):                             # W4
        before, after = kinds[i - 1], kinds[i + 1]
        if before == after and ((kinds[i] == "ES" and before == "EN") or (kinds[i] == "CS" and before in ("EN", "AN"))):
            kinds[i] = before
    i = 0
    while i < len(kinds):                                          # W5
        end = i
        while end < len(kinds) and kinds[end] == "ET":
            end += 1
        if end > i:
            if (i > 0 and kinds[i - 1] == "EN") or (end < len(kinds) and kinds[end] == "EN"):
                kinds[i:end] = ["EN"] * (end - i)
            i = end
        else:
            i += 1
    strong = sor
    for i, kind in enumerate(kinds):                               # W6, W7
        if kind in ("ES", "ET", "CS"):
            kinds[i] = "ON"
        elif kind in ("L", "R"):
            strong = kind
        elif kind == "EN" and strong == "L":
            kinds[i] = "L"


def _direction(kind):
    return "R" if kind in ("R", "EN", "AN") else ("L" if kind == "L" else None)


def _brackets(text, kinds, original, sor):
    """Rule N0: both brackets of a pair take one direction, decided by what they enclose."""
    stack, pairs = [], []
    for i, char in enumerate(text):
        if kinds[i] != "ON":
            continue
        if char in _BRACKETS:
            if len(stack) == 63:                                   # the depth limit of the standard (BD16)
                break
            stack.append((_BRACKETS[char], i))
        else:
            for depth in range(len(stack) - 1, -1, -1):
                if stack[depth][0] == char:
                    pairs.append((stack[depth][1], i))
                    del stack[depth:]
                    break
    opposite = "L" if sor == "R" else "R"
    for start, end in sorted(pairs):
        inside = {_direction(kind) for kind in kinds[start + 1:end]}
        if sor in inside:
            chosen = sor
        elif opposite in inside:
            before = next((d for d in (_direction(kinds[i]) for i in range(start - 1, -1, -1)) if d), sor)
            chosen = opposite if before == opposite else sor
        else:
            continue
        for position in (start, end):
            kinds[position] = chosen
            after = position + 1
            while after < len(text) and original[after] == "NSM":
                kinds[after] = chosen
                after += 1


def _levels(text, base):
    """The embedding level of every character of a paragraph."""
    sor = "R" if base else "L"
    original = [unicodedata.bidirectional(char) or "L" for char in text]
    if not base and not {"R", "AL", "AN"} & set(original):         # nothing right to left: code, English
        return [0] * len(original)
    kinds = list(original)
    _weak(kinds, sor)
    if len(text) <= _BRACKET_LIMIT:
        _brackets(text, kinds, original, sor)
    i = 0
    while i < len(kinds):                                          # N1, N2
        end = i
        while end < len(kinds) and kinds[end] in ("B", "S", "WS", "ON"):
            end += 1
        if end == i:
            i += 1
            continue
        before = _direction(kinds[i - 1]) if i else sor
        after = _direction(kinds[end]) if end < len(kinds) else sor
        kinds[i:end] = [before if before == after else sor] * (end - i)
        i = end
    if base:                                                       # I1, I2
        return [1 if kind == "R" else 2 for kind in kinds]
    return [1 if kind == "R" else (2 if kind in ("EN", "AN") else 0) for kind in kinds]


def prepare(paragraph, default=0, has_glyph=lambda char: True):
    """A paragraph as ``(shaped text, levels, base level)``; ``default`` is the direction of one with no letters."""
    base = paragraph_level(paragraph, default)
    kept = "".join(char for char in paragraph if unicodedata.bidirectional(char) not in _EXPLICIT)
    text = shape(kept, has_glyph)
    text = "".join(char for char in text if char not in "\u200c\u200d\u00ad\ufeff")
    return text, _levels(text, base), base


def visual(text, levels, base, start=0, end=None):
    """The characters of ``text[start:end]`` (one line) from left to right, as they are to be drawn."""
    line = text[start:end]
    levels = list(levels[start:end if end is not None else len(text)])
    trailing = True
    for i in range(len(line) - 1, -1, -1):                         # L1: spaces at the end of a line or before a tab
        kind = unicodedata.bidirectional(line[i])
        if kind in ("S", "B"):
            levels[i], trailing = base, True
        elif kind == "WS" and trailing:
            levels[i] = base
        else:
            trailing = False
    clusters = []                                                  # a mark stays with its letter when a run is reversed
    for char, level in zip(line, levels, strict=True):
        if clusters and unicodedata.bidirectional(char) == "NSM" and clusters[-1][0] == level:
            clusters[-1][1].append(char)
        else:
            clusters.append((level, [char]))
    for floor in range(max(levels, default=0), 0, -1):             # L2
        i = 0
        while i < len(clusters):
            end_of_run = i
            while end_of_run < len(clusters) and clusters[end_of_run][0] >= floor:
                end_of_run += 1
            clusters[i:end_of_run] = clusters[i:end_of_run][::-1]
            i = end_of_run + 1
    drawn = []
    for level, chars in clusters:
        for char in chars:
            if char not in _INVISIBLE:
                drawn.append(_MIRRORED.get(char, char) if level % 2 else char)
    return "".join(drawn)
