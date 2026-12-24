"""When was each line said? For a transcript without times and a recording with both speakers mixed together.

The recording is cut at its pauses, and the pieces are shared out to the lines in order. The best sharing is the
one where each line gets about as much speech as its text needs, lines change at real pauses, and pieces given to
the agent sound alike and pieces given to the customer sound alike. A sound no line fits (a cough, a "hello" the
transcript missed) is left out, and a line that can't be heard gets no length. The results are estimates: the
pauses themselves are real, but a short line next to another one can end up a little off.
"""
from __future__ import annotations

import unicodedata

import numpy as np

from .audio import FRAME, frame_db

JOIN = 0.12              # silence shorter than this doesn't separate two pieces
MOST = 40                # pieces one line may get
NOT_HEARD = 9.0          # cost of a line without any speech
LEFT_OUT = 4.0           # cost of a sound without a line, plus 3 per second


def pieces(x: np.ndarray, sr: int) -> list[tuple[float, float]]:
    """Stretches of speech, cut finer than audio.speech_segments so quick replies can be told apart."""
    db = frame_db(x, sr)
    on = db > max(np.percentile(db, 10) + 12, np.percentile(db, 99) - 40)
    edges = np.flatnonzero(np.diff(np.concatenate([[0], on.astype(int), [0]])))
    out: list[list[float]] = []
    for s, e in zip(edges[::2] * FRAME, edges[1::2] * FRAME):
        if out and s - out[-1][1] < JOIN:
            out[-1][1] = e
        else:
            out.append([s, e])
    return [(round(s, 2), round(e, 2)) for s, e in out if e - s >= 0.06]


def _length(text: str) -> float:
    """Roughly how long a text takes to say: letters without vowel signs; a digit is a whole word."""
    return 1.5 + sum(3 if c.isdigit() else 1 for c in text if unicodedata.category(c)[0] in "LN")


def _sound(x: np.ndarray, sr: int, s: float, e: float) -> np.ndarray:
    """What a piece sounds like: energy in 20 frequency bands, and how loud it is."""
    n = 256
    seg = x[int(s * sr): max(int(e * sr), int(s * sr) + n)]
    frames = np.lib.stride_tricks.sliding_window_view(np.pad(seg, (0, max(0, n - len(seg)))), n)[::n // 2]
    power = np.abs(np.fft.rfft(frames * np.hanning(n))) ** 2
    bands = np.array_split(power[:, 2:], 20, axis=1)
    log = np.log(np.array([b.mean(axis=1) for b in bands]) + 1e-10).mean(axis=1)
    loud = np.log(np.sqrt((seg ** 2).mean()) + 1e-6)
    return np.append(log - log.mean(), [loud] * 5)       # on a phone line the two sides often differ most in loudness


def _share(parts, who, need, sound_cost) -> list[tuple[int, int]]:
    """The cheapest way to give each line its pieces, in order: (first, last + 1), the same number twice for none."""
    n, m = len(who), len(parts)
    dur = np.concatenate([[0], np.cumsum([e - s for s, e in parts])])
    gap = np.array([0.0] + [parts[i][0] - parts[i - 1][1] for i in range(1, m)] + [0.0])
    inside = np.concatenate([[0], np.cumsum(np.maximum(0, gap[:m] - 0.5) * 0.8)])    # long pauses within a line
    close = np.maximum(0, 0.4 - gap) * 3                                             # a new line right after the last
    close[0] = close[m] = 0
    sound = {w: np.concatenate([[0], np.cumsum(c)]) for w, c in sound_cost.items()}
    best = np.full((n + 1, m + 1), np.inf)
    back = [[(0, 0, 0)] * (m + 1) for _ in range(n + 1)]                             # (line, piece) before, took pieces
    best[0, 0] = 0
    for t in range(n + 1):
        for j in range(m + 1):
            if j and best[t, j - 1] + (c := LEFT_OUT + 3 * (dur[j] - dur[j - 1])) < best[t, j]:
                best[t, j], back[t][j] = best[t, j - 1] + c, (t, j - 1, 0)
            if t and best[t - 1, j] + NOT_HEARD < best[t, j]:
                best[t, j], back[t][j] = best[t - 1, j] + NOT_HEARD, (t - 1, j, 1)
            if t and j:
                i = np.arange(max(0, j - MOST), j)
                cost = (best[t - 1, i] + 3 * np.log((dur[j] - dur[i] + 0.25) / (need[t - 1] + 0.25)) ** 2
                        + inside[j] - inside[i + 1] + close[i] + sound[who[t - 1]][j] - sound[who[t - 1]][i])
                k = int(np.argmin(cost))
                if cost[k] < best[t, j]:
                    best[t, j], back[t][j] = cost[k], (t - 1, int(i[k]), 1)
    out, t, j = [], n, m
    while t or j:
        t0, j0, line = back[t][j]
        if line:
            out.append((j0, j))
        t, j = t0, j0
    return out[::-1]


def align(x: np.ndarray, sr: int, lines: list[tuple[str, str]]) -> list[tuple[float, float]]:
    """(speaker, text) lines -> (start, end) in seconds for each; start == end for a line that can't be heard.
    Raises ValueError if the recording and the transcript don't belong together."""
    parts = pieces(x, sr)
    if len(parts) < 0.6 * len(lines):
        raise ValueError(f"the transcript has {len(lines)} lines but the recording has only {len(parts)} stretches of speech")
    who = [w for w, _ in lines]
    long = np.array([_length(t) for _, t in lines])
    dur = np.array([e - s for s, e in parts])
    looks = np.array([_sound(x, sr, s, e) for s, e in parts])
    looks = (looks - np.average(looks, axis=0, weights=dur)) / (looks.std(axis=0) + 1e-6)
    pace = {w: dur.sum() / long.sum() for w in set(who)}       # seconds a letter
    cost = {w: np.zeros(len(parts)) for w in set(who)}
    share = None
    for turn in range(12):                   # learn the two voices and their pace from the last sharing, then share again
        new = _share(parts, who, np.array([l * pace[w] for w, l in zip(who, long)]), cost)
        if new == share and turn > 4:
            break
        share = new
        mine = {w: np.concatenate([np.arange(a, b) for (a, b), v in zip(share, who) if v == w] or [[]]).astype(int) for w in set(who)}
        for w in mine:
            if len(mine[w]):
                pace[w] = float(np.median([dur[a:b].sum() / l for (a, b), v, l in zip(share, who, long) if v == w and b > a]))
        if len(mine) == 2 and all(len(i) > 2 for i in mine.values()):
            mid = {w: np.median(looks[i], axis=0) for w, i in mine.items()}
            # how much each clue varies within one speaker: a steady clue (often loudness) says more
            vary = np.median(np.concatenate([np.abs(looks[i] - mid[w]) for w, i in mine.items()]), axis=0) * 1.5 + 0.2
            far = {w: (((looks - mid[w]) / vary) ** 2).mean(axis=1) for w in mine}
            strength = min(1 + turn, 5)                    # trust the voices more as they get clearer
            cost = {w: np.clip(far[w] - min(far[o] for o in far if o != w), 0, 4) * np.minimum(dur + 0.3, 1.5) * strength for w in far}
    if sum(b > a for a, b in share) < 0.7 * len(lines):
        raise ValueError("the transcript doesn't seem to belong to this recording: most lines have no speech that fits")
    out, last = [], 0.0
    for a, b in share:
        out.append((parts[a][0], parts[b - 1][1]) if b > a else (last, last))
        last = out[-1][1]
    return out
