"""Turn a rough span edge and the words quoted at it into an exact cut time."""

import re

JOIN = "join"
WORD = "word"
FILE = "file"


def _letters(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def locate(words: list, quote: str, near_s: float, end: bool) -> float | None:
    """Time of the quote's outer edge closest to near_s; None when it isn't heard."""
    target = _letters(quote)
    text, starts = "", []
    for w in words:
        if letters := _letters(w[2]):
            starts.append((len(text), w))
            text += letters
    for n in (len(target), 14, 9):  # the whole quote, then only its outermost letters
        piece = target[-n:] if end else target[:n]
        best, i = None, -1
        while piece and (i := text.find(piece, i + 1)) >= 0:
            word = [w for at, w in starts if at <= (i + len(piece) - 1 if end else i)][-1]
            t = word[1] if end else word[0]
            if best is None or abs(t - near_s) < abs(best - near_s):
                best = t
        if best is not None:
            return best
    return None


def exact_edge(words: list, joins: list[float], duration_s: float, near_s: float, quote: str,
               end: bool) -> tuple[float, str]:
    """(time, how) for one edge: the file's own end, a join, else inside the pause beside the quote."""
    heard = locate(words, quote, near_s, end)
    t = near_s if heard is None else heard
    if not end and t < 3:
        return 0.0, FILE
    if end and t > duration_s - 4:
        return duration_s, FILE
    if heard is None:
        close = [j for j in joins if abs(j - near_s) <= 1]
        if close:
            return min(close, key=lambda j: abs(j - near_s)), f"{JOIN}, QUOTE NOT HEARD"
        return near_s, "as given, QUOTE NOT HEARD"
    before, after = (0.6, 1.6) if end else (1.6, 0.6)
    close = [j for j in joins if heard - before <= j <= heard + after]
    if close:
        return min(close, key=lambda j: abs(j - heard)), JOIN
    if end:
        following = min([w[0] for w in words if w[0] >= heard - 0.02], default=heard + 1)
        return round(min(heard + 0.3, (heard + following) / 2), 2), WORD
    preceding = max([w[1] for w in words if w[1] <= heard + 0.02], default=heard - 1)
    return round(max(heard - 0.15, (heard + preceding) / 2), 2), WORD
