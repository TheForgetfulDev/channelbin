"""How a commercial is told from the show, one second at a time (dev/docs/DESIGN-commercials.md 3).

Every second is described by a picture and its sound. A small trained model says how ad-like it is,
a second one weighs that against what is usual on this channel, and a model of how breaks run turns
the answers into show, ad, or an ad beside the show. Live, a third then puts the start and the end of a
break where they belong (third_look).

    Seconds   puts the pictures and the sound of a stream together, one second after another
    Live      answers each second once AHEAD more have come; its memory stops growing after an hour
    Whole     answers a finished file, looking both ways

numpy and Pillow only, and nothing of ChannelBin: worker.py runs this in a process that never
imports the app, and dev/tools/ad_bench_model.py trains and scores with these same functions. What
an answer says depends on the stream alone, never on who asked for it.
"""
import hashlib
import io
import time
from collections import deque
from pathlib import Path

import numpy as np

SHOW, AD, SIDE = 0, 1, 2
STATES = (SHOW, AD, SIDE)
NAMES = {SHOW: 'show', AD: 'ad', SIDE: 'ad_beside_show'}

MODEL_FILE = Path(__file__).resolve().parent / 'detector.npz'

#: The picture everything is read from, and what the image model takes.
PICTURE_W, PICTURE_H = 384, 216
CLIP_MEAN = np.array([0.48145466, 0.4578275, 0.40821073], np.float32)
CLIP_STD = np.array([0.26862954, 0.26130258, 0.27577711], np.float32)

RATE = 16000
HOP = RATE // 10         # sound numbers every 0.1 s
WIN = 2048
BANDS = 24

#: The shortest a break and a stretch of show between two are taken to be, in seconds. Live, that only
#: steadies what the second stage says; the third decides, and STILL is what keeps it from flicking.
MIN_LEN = {SHOW: 45, AD: 40, SIDE: 40}
MEAN_LEN = {SHOW: 480, AD: 150, SIDE: 120}
#: Neighboring seconds say nearly the same thing, so each counts for this much of a vote.
VOTE = 0.25
#: What the first stage is smoothed over, each side; what the second stage and the model of how
#: breaks run may each see ahead, live; and what those add up to.
SMOOTH = 2
LOOK = 5
AHEAD = SMOOTH + 2 * LOOK
#: How far back each of the second stage's four averages goes.
BACKS = (2, 10, 30, 90)

#: What the third stage reads, live, in seconds from the one it judges: the first stage's answers and
#: how much the picture and the sound change, from so far back to AHEAD, and the second's at these.
JOIN_BACK, CHANGE_BACK, VOTES_AT = 8, 5, (-4, 0, 2, LOOK)
#: A break starts once the third stage is this sure of an ad, and is over once it is no more than this
#: sure. Within STILL seconds of the last change it has to be surer still, so the sound does not flick.
STARTS, ENDS = 0.65, 0.15
STARTS_AGAIN, ENDS_AGAIN, STILL = 0.9, 0.05, 10

#: A logo is looked for in blocks of this many seconds, this many blocks back (and, in a finished
#: file, ahead).
BLOCK, REACH = 30, 30
#: A scene counts as seen before when it was on between this long ago and this long ago.
NEAR, FAR = 150, 3600
#: Live, a channel's usual is the last this many seconds, worked out again every USUAL_EVERY.
USUAL, USUAL_EVERY = 3600, 60


# ── One picture, one second of sound ────────────────────────────────────────

def for_image_model(im):
    """The whole 16:9 picture, squeezed square: cropping loses the corners, which is where a
    channel's logo and a score are."""
    from PIL import Image
    x = np.asarray(im.convert('RGB').resize((224, 224), Image.BICUBIC), np.float32) / 255
    return ((x - CLIP_MEAN) / CLIP_STD).transpose(2, 0, 1)


def described(net, batch):
    """What the image model says of each picture, every row of length 1."""
    got = net.run(None, {net.get_inputs()[0].name: np.stack(batch)})[0]
    return (got / np.linalg.norm(got, axis=1, keepdims=True)).astype(np.float32)


def slopes(gray):
    """Which way each pixel of a picture gets brighter, as a direction; nothing where it is flat."""
    y, x = np.gradient(gray.astype(np.float32))
    size = np.hypot(x, y)
    on = size > 6
    return np.stack([np.where(on, x / (size + 1e-6), 0), np.where(on, y / (size + 1e-6), 0)]).astype(np.float32)


def _band_sums():
    freqs = np.fft.rfftfreq(WIN, 1 / RATE)
    which = np.digitize(freqs, np.geomspace(60, 7600, BANDS + 1)) - 1
    m = np.zeros((len(freqs), BANDS), np.float32)
    for i, b in enumerate(which):
        if 0 <= b < BANDS:
            m[i, b] = 1
    return m


class Sound:
    """16 kHz stereo PCM in, and every 0.1 s: loudness, how far apart left and right are, and
    energy in 24 bands."""

    def __init__(self):
        self._bank, self._window = _band_sums(), np.hanning(WIN).astype(np.float32)
        self._odd = b''
        self._tail = np.zeros((0, 2), np.float32)

    def feed(self, data: bytes):
        data = self._odd + data
        whole = len(data) // 4 * 4
        self._odd = data[whole:]
        pcm = np.frombuffer(data[:whole], np.int16).reshape(-1, 2) / 32768.0
        x = np.concatenate([self._tail, pcm.astype(np.float32)])
        n = (len(x) - WIN) // HOP + 1
        if n <= 0:
            self._tail = x
            return np.zeros((0, 2 + BANDS), np.float32)
        mid, apart = x.mean(1), (x[:, 0] - x[:, 1]) / 2
        at = np.arange(n)[:, None] * HOP + np.arange(WIN)
        m, s = mid[at], apart[at]
        self._tail = x[n * HOP:]
        return np.column_stack([
            10 * np.log10((m ** 2).mean(1) + 1e-10), 10 * np.log10((s ** 2).mean(1) + 1e-10),
            10 * np.log10((np.abs(np.fft.rfft(m * self._window, axis=1)) ** 2) @ self._bank + 1e-6),
        ]).astype(np.float32)


def sound_columns(level, side, bands, usual):
    """The first stage's columns for the sound of n seconds, from n x 10 rows. Loudness is taken
    against `usual`, the stream so far, since channels differ by far more than an ad differs from
    its show."""
    shape = bands - bands.mean(2, keepdims=True)
    return np.concatenate([
        shape.mean(1) / 6, bands.std(1) / 6, (level.mean(1) - usual)[:, None] / 6,
        level.std(1)[:, None] / 6, level.min(1)[:, None] / 20, (side - level).mean(1)[:, None] / 10], 1)


# ── What is usual on this channel ───────────────────────────────────────────

class Logo:
    """How much of what usually stays put on this channel (its logo, a score bar) is on screen.

    A logo keeps the same edges in the same place while everything behind it moves, so the edges
    that agree over many minutes are it. Two numbers a second: how much of it is up, and how many
    such edges there are. Live, they are judged against the REACH blocks before; `both` also takes
    the blocks after, so its answers come REACH blocks late, the last of them from finish()."""

    def __init__(self, both=False):
        self._both = both
        self._blocks = {}           # block number -> its mean slopes
        self._waiting = deque()     # (block number, [gray, ...]), `both` only
        self._now, self._sum, self._n = [], None, 0
        self._of, self._slopes = None, None
        self._usual = (None, None, 0)

    def _slopes_of(self, gray):
        # A picture is on for several seconds when keyframes are apart, so it is worked out once.
        if gray is not self._of:
            self._of, self._slopes = gray, slopes(gray)
        return self._slopes

    def _judged_against(self, numbers):
        kept = [self._blocks[b] for b in numbers if b in self._blocks]
        if len(kept) < 4:
            return None, None, 0
        # A running sum, since the stack of an hour of blocks is a copy of all of them.
        mean = sum(kept) / len(kept)
        stays = np.hypot(*mean) > 0.55
        return mean, stays, int(stays.sum())

    @staticmethod
    def _up(now, usual):
        mean, stays, many = usual
        if many < 25:
            return 0.0, 0.0
        return float((now * mean)[:, stays].sum() / np.hypot(*mean)[stays].sum()), float(np.log1p(many) / 5)

    def add(self, gray):
        b, at = divmod(self._n, BLOCK)
        self._n += 1
        if at == 0:
            self._now, self._sum = [], None
            if not self._both:
                # The block itself and the one before are left out: a still picture agrees with itself.
                self._usual = self._judged_against(range(max(0, b - REACH), b - 1))
        edges = self._slopes_of(gray)
        if at % 3 == 0:
            self._sum = edges.copy() if self._sum is None else self._sum + edges
        self._now.append(gray)
        out = [] if self._both else [self._up(edges, self._usual)]
        if at == BLOCK - 1:
            self._close(b)
            out += self._ready(b)
        return out

    def _close(self, b):
        self._blocks[b] = self._sum / len(self._now[::3])
        if self._both:
            self._waiting.append((b, self._now))
        self._now = []

    def _ready(self, last, end=False):
        out = []
        while self._waiting and (end or self._waiting[0][0] + REACH - 1 <= last):
            b, pictures = self._waiting.popleft()
            usual = self._judged_against([*range(max(0, b - REACH), b - 1), *range(b + 2, b + REACH)])
            out += [self._up(self._slopes_of(g), usual) for g in pictures]
        first = (self._waiting[0][0] if self._waiting else last + 1) - REACH
        for old in [k for k in self._blocks if k < first]:
            del self._blocks[old]
        return out

    def finish(self):
        if not self._both:
            return []
        b = max(self._n - 1, 0) // BLOCK
        if self._now:
            self._close(b)
        return self._ready(b, end=True)


def seen_before(pics, when, few, few_when, live):
    """How often a scene much like each of `pics` was on at some other time, among `few` (every
    third second's). A studio or a rink comes back all night; an ad comes back once or twice."""
    out = np.zeros((len(pics), 4), np.float32)
    if not len(few):
        return out
    gone = when[:, None] - few_when
    ok = (gone > NEAR) & (gone < FAR) if live else (np.abs(gone) > NEAR) & (np.abs(gone) < FAR)
    like = np.where(ok, pics @ few.T, -1)
    out[:, 0] = np.sort(like, 1)[:, -20:].mean(1)
    for j, limit in enumerate((0.85, 0.9, 0.95), 1):
        out[:, j] = np.log1p((like > limit).sum(1)) / 3
    out[ok.sum(1) < 60] = 0
    return out


def usual_range(clues):
    return np.percentile(clues, [10, 85], axis=0)


def against_usual(clues, usual):
    """Each clue on this channel's own scale, 0 its usual low and 1 its usual high. A faint logo
    and a bold one read very differently, and what tells is whether it is up as much as it
    normally is here."""
    low, high = usual
    return np.clip((clues - low) / (high - low + 0.05), -0.5, 1.5)


# ── The stages, and how breaks run ──────────────────────────────────────────

def window(x, back, ahead):
    """The mean of each row with the `back` rows before it and `ahead` after, ends clipped."""
    total = np.concatenate([np.zeros((1, x.shape[1])), np.cumsum(x, 0, dtype=np.float64)])
    n = np.arange(len(x))
    a, b = np.maximum(n - back, 0), np.minimum(n + ahead + 1, len(x))
    return ((total[b] - total[a]) / (b - a)[:, None]).astype(np.float32)


def leaning(says, clues):
    return np.column_stack([ad_over_rest(says), says[:, SIDE] - says[:, SHOW], clues])


def second_look(lean, ahead):
    """What the second stage reads: how ad-like it has been lately, and is about to be, next to
    whether the logo is up and the scene has been on before."""
    return np.concatenate([window(lean, back, min(back, ahead)) for back in BACKS], 1)


def ad_over_rest(says):
    """How much likelier an ad is than the show and an ad beside it together, as log odds."""
    return says[:, AD] - np.logaddexp(says[:, SHOW], says[:, SIDE])


def third_look(n, votes, first, pics, low):
    """What the third stage reads for each second in `n`, to tell where a break really starts and ends.
    The stages before it read averages, which blur a join over several seconds: the sound came back a
    median of 6 s late (dev/changelog/2499). This has each second by itself: `votes` the second stage's
    log odds of an ad and `first` the first stage's, `pics` the pictures' descriptions, and `low` how
    quiet the sound got. An index past either end reads the last second there is."""
    def at(x, k):
        return x[np.clip(n + k, 0, len(x) - 1)]

    def unlike(size):
        sides = [sum(at(pics, k) for k in range(a, a + size)) for a in (-size, 0)]
        before, after = (s / np.linalg.norm(s, axis=1, keepdims=True) for s in sides)
        return 1 - (before * after).sum(1)
    changed = np.concatenate([[0], 1 - (pics[1:] * pics[:-1]).sum(1)])
    return np.column_stack([at(votes, k) for k in VOTES_AT]
                           + [at(first, k) for k in range(-JOIN_BACK, AHEAD + 1)]
                           + [at(x, k) for x in (changed, low) for k in range(-CHANGE_BACK, AHEAD + 1)]
                           + [unlike(3), unlike(6)]).astype(np.float32)


class Joins:
    """Live, settles each second. The third stage says whether it is an ad, and holds to that until it is
    sure; how breaks run only tells the show from an ad beside it."""

    def __init__(self):
        self._ad, self._since = False, STILL

    def add(self, share, ad):
        """(state, how likely each state is) from Runs' share and the third stage's likelihood of an ad."""
        still = self._since < STILL
        now = ad > ((ENDS_AGAIN if still else ENDS) if self._ad else (STARTS_AGAIN if still else STARTS))
        self._ad, self._since = now, 0 if now != self._ad else self._since + 1
        rest = share[SHOW] + share[SIDE]
        beside = share[SIDE] / rest if rest > 0 else 0.0
        share = np.array([(1 - ad) * (1 - beside), ad, (1 - ad) * beside])
        return AD if now else SIDE if beside > 0.5 else SHOW, share


class Linear:
    """The first stage: a logistic regression."""

    def __init__(self, mean, scale, coef, intercept):
        self.mean, self.scale, self.coef, self.intercept = mean, scale, coef, intercept

    def says(self, x):
        return _log_shares(((x - self.mean) / self.scale) @ self.coef.T + self.intercept)


class Trees:
    """The second and third stages: boosted trees, every node of every tree in one table. A leaf points
    at itself, so a walk of `depth` steps always ends on one. One that tells only two things apart has
    one sum for the second of them, and the first stands at 0."""

    def __init__(self, feature, threshold, left, right, value, roots, owner, start, depth):
        self.feature, self.threshold, self.left, self.right = feature, threshold, left, right
        self.value, self.roots, self.owner, self.start, self.depth = value, roots, owner, start, int(depth)

    def says(self, x):
        out = np.empty((len(x), len(self.start)))
        for a in range(0, len(x), 2048):
            part = x[a:a + 2048]
            row = np.arange(len(part))[:, None]
            at = np.broadcast_to(self.roots, (len(part), len(self.roots)))
            for _ in range(self.depth):
                at = np.where(part[row, self.feature[at]] <= self.threshold[at], self.left[at], self.right[at])
            value = self.value[at]
            for k in range(len(self.start)):
                out[a:a + 2048, k] = self.start[k] + value[:, self.owner == k].sum(1)
        return _log_shares(out if out.shape[1] > 1 else np.column_stack([np.zeros(len(out)), out]))


def _log_shares(z):
    p = np.exp(z - z.max(1, keepdims=True))
    return np.log(np.maximum(p / p.sum(1, keepdims=True), 1e-6))


class Models:
    """The trained models: the first stage, a second stage each for live and for a file, and live's third."""

    def __init__(self, path=MODEL_FILE):
        raw = Path(path).read_bytes()
        #: Names the exact models that gave an answer.
        self.version = hashlib.sha256(raw).hexdigest()[:12]
        with np.load(io.BytesIO(raw), allow_pickle=False) as f:
            self.first = Linear(*(f[f'first_{k}'] for k in ('mean', 'scale', 'coef', 'intercept')))
            self.second = {w: Trees(*(f[f'{w}_{k}'] for k in (
                'feature', 'threshold', 'left', 'right', 'value', 'roots', 'owner', 'start', 'depth')))
                for w in ('live', 'whole', 'joins')}
            self.third = self.second.pop('joins')
            self.prior = {w: f[f'{w}_prior'] for w in ('live', 'whole')}

    def votes(self, when, looked):
        return np.maximum(self.second[when].says(looked) - self.prior[when], -12)


def _chain(states):
    """Each state is a row of one-second steps, so it cannot be left before its shortest length;
    the last step repeats, at the rate that gives its usual length."""
    first, last, owner, size = {}, {}, [], 0
    for s in states:
        first[s], last[s] = size, size + MIN_LEN[s] - 1
        owner += [s] * MIN_LEN[s]
        size += MIN_LEN[s]
    move = np.full((size, size), -np.inf)
    for s in states:
        for i in range(first[s], last[s]):
            move[i, i + 1] = 0
        leave = 1 / max(MEAN_LEN[s] - MIN_LEN[s], 2)
        move[last[s], last[s]] = np.log(1 - leave)
        for other in states:
            if other != s:
                move[last[s], first[other]] = np.log(leave / (len(states) - 1))
    return move, np.array(owner)


def runs_whole(logp, states=STATES):
    """The state of every second of a finished file, from its log-probabilities."""
    move, owner = _chain(states)
    vote = logp[:, [states.index(o) for o in owner]] * VOTE
    n, k = vote.shape
    best, back = np.zeros(k), np.zeros((n, k), np.int16)
    for t in range(n):
        every = best[:, None] + move
        back[t] = every.argmax(0)
        best = every[back[t], np.arange(k)] + vote[t]
    at, out = int(np.argmax(best)), np.empty(n, int)
    for t in range(n - 1, -1, -1):
        out[t] = owner[at]
        at = back[t, at]
    return out


class Runs:
    """The same live: each second is answered once `ahead` more have been added."""

    def __init__(self, ahead=LOOK, states=STATES):
        move, self._owner = _chain(states)
        self._step, self._states, self._ahead = np.exp(move), states, ahead
        self._which = [states.index(o) for o in self._owner]
        self._p = np.full(len(self._owner), 1.0 / len(self._owner))
        self._waiting = deque()     # (where it could be, how well each fits) of each unanswered second

    def add(self, logp):
        vote = logp[self._which] * VOTE
        like = np.exp(vote - vote.max())
        self._p = (self._p @ self._step) * like
        self._p /= self._p.sum()
        self._waiting.append((self._p, like))
        return [self._oldest()] if len(self._waiting) > self._ahead else []

    def _oldest(self):
        p, _ = self._waiting.popleft()
        after = np.ones(len(p))
        for _, like in reversed(self._waiting):
            after = self._step @ (after * like)
            after /= after.max()
        post = p * after
        share = np.array([post[self._owner == s].sum() for s in self._states])
        return share / share.sum()

    def finish(self):
        return [self._oldest() for _ in range(len(self._waiting))]


def spans(on):
    edge = np.flatnonzero(np.diff(np.concatenate([[0], np.asarray(on).astype(int), [0]])))
    return [[float(a), float(b)] for a, b in edge.reshape(-1, 2)]


# ── A stream, second by second ──────────────────────────────────────────────

class Seconds:
    """Pairs a stream's pictures with its sound. picture() and sound() take them as they come;
    ready() gives every second both have reached: (picture's description, its gray, 10 rows of
    sound). A second takes the last picture that began before it ended.

    The sound says how far the stream has come, and usually runs a little ahead of the pictures. So a
    second waits for a picture that proves the last one is still the one on: for `patience` seconds
    of real time live, where nothing may hold an answer up for long, and for as long as it takes in
    a file (None), so the same file always gives the same answers."""

    def __init__(self, patience=None, clock=time.monotonic):
        self._patience, self._clock = patience, clock
        self._waited_from = None
        self._pictures = deque()    # (when, description, gray)
        self._last = None
        self._sound, self._rows, self._have = Sound(), deque(), 0
        self.n = 0                  # the next second to give
        self.newest_picture = None

    def picture(self, when, says, gray):
        self._pictures.append((when, says, gray))
        self.newest_picture = when

    def sound(self, data):
        rows = self._sound.feed(data)
        if len(rows):
            self._rows.append(rows)
            self._have += len(rows)

    @property
    def heard(self):
        """Seconds of sound so far."""
        return self.n + self._have / 10

    def waits(self):
        """Seconds of real time until ready() may give another with nothing new having come, None when
        only something new can bring one. Live channels come in lumps with up to 6 seconds between."""
        if self._waited_from is None or self._patience is None:
            return None
        return max(0.0, self._patience - (self._clock() - self._waited_from))

    def _ten(self):
        rows = np.concatenate(self._rows)
        self._rows.clear()
        if len(rows) > 10:
            self._rows.append(rows[10:])
        self._have -= 10
        return rows[:10]

    def ready(self, end=False):
        out = []
        while self._have >= 10:
            over = self.n + 1
            if self.newest_picture is None:
                break
            if self.newest_picture < over and not end:
                if self._waited_from is None:
                    self._waited_from = self._clock()
                if self._patience is None or self._clock() - self._waited_from < self._patience:
                    break
            self._waited_from = None
            while self._pictures and self._pictures[0][0] < over:
                self._last = self._pictures.popleft()
            # Before the first picture there is nothing to hold, so it stands for what led up to it.
            use = self._last or self._pictures[0]
            out.append((use[1], use[2], self._ten()))
            self.n += 1
        return out


class _Tail:
    """The newest `keep` rows of something, by their number since the start."""

    def __init__(self, keep):
        self._keep, self._rows, self._first = keep, [], 0

    def __len__(self):
        return self._first + len(self._rows)

    def add(self, row):
        self._rows.append(row)
        if len(self._rows) >= 2 * self._keep:
            self._first += len(self._rows) - self._keep
            self._rows = self._rows[-self._keep:]

    def rows(self, a, b):
        return np.stack(self._rows[max(a - self._first, 0):b - self._first])


class Live:
    """Answers a stream as it comes. add() takes the next second and gives the answers it settles,
    each (second, state, how likely each state is); finish() gives the last AHEAD of them."""

    def __init__(self, models):
        self._models = models
        self._logo, self._runs = Logo(), Runs()
        self._loud, self.n = 0.0, 0
        self._raw = _Tail(2 * SMOOTH + 1 + LOOK)
        self._clues, self._scaled = _Tail(USUAL + 1), _Tail(AHEAD + 1)
        self._few = _Tail(FAR // 3 + 1)
        self._lean = _Tail(max(BACKS) + AHEAD)
        # What third_look() reads. The second being answered is AHEAD back, and it looks further back still.
        self._pics, self._low, self._first, self._votes = (_Tail(JOIN_BACK + AHEAD + 1) for _ in range(4))
        self._joins = Joins()
        self._usual = None
        self._voted = self._answered = 0

    def add(self, says, gray, sound):
        n, self.n = self.n, self.n + 1
        level = sound[None, :, 0]
        self._loud += float(level.mean())
        row = np.concatenate([says * 8, sound_columns(
            level, sound[None, :, 1], sound[None, :, 2:], np.array([self._loud / self.n]))[0]]).astype(np.float32)
        self._raw.add(row)
        self._pics.add(says)
        self._low.add(level.min())
        self._first.add(ad_over_rest(self._models.first.says(row[None]))[0])
        if n % 3 == 0:
            self._few.add(says)
        many = len(self._few)
        first = max(0, many - (FAR // 3 + 1))
        seen = seen_before(says[None], np.array([n]), self._few.rows(first, many),
                           np.arange(first, many) * 3, True)[0]
        clues = np.concatenate([np.array(self._logo.add(gray)[0], np.float32), seen])
        self._clues.add(clues)
        if n % USUAL_EVERY == 0:
            self._usual = usual_range(self._clues.rows(max(0, n - USUAL), n + 1))
        self._scaled.add(np.concatenate([clues, against_usual(clues, self._usual)]))
        return self._go_on()

    def _go_on(self, end=False):
        out = []
        while len(self._lean) < (self.n if end else self.n - SMOOTH):
            m = len(self._lean)
            row = window(self._raw.rows(max(0, m - SMOOTH), min(m + SMOOTH + 1, self.n)), 2 * SMOOTH, 0)[-1:]
            self._lean.add(leaning(self._models.first.says(row), self._scaled.rows(m, m + 1))[0])
        while self._voted < (self.n if end else len(self._lean) - LOOK):
            m = self._voted
            a = max(0, m - max(BACKS))
            looked = second_look(self._lean.rows(a, min(m + LOOK + 1, len(self._lean))), LOOK)[m - a:m - a + 1]
            votes = self._models.votes('live', looked)
            self._votes.add(ad_over_rest(votes)[0])
            out += self._runs.add(votes[0])
            self._voted += 1
        if end:
            out += self._runs.finish()
        return [self._settled(share) for share in out]

    def _settled(self, share):
        m = self._answered
        self._answered += 1
        a = max(0, m - JOIN_BACK)
        looked = third_look(np.array([m - a]), *(
            t.rows(a, min(m + AHEAD + 1, len(t))) for t in (self._votes, self._first, self._pics, self._low)))
        return (m, *self._joins.add(share, float(np.exp(self._models.third.says(looked)[0, 1]))))

    def finish(self):
        return self._go_on(end=True)


class Whole:
    """Answers a finished file: add() every second, then finish() once."""

    def __init__(self, models):
        self._models = models
        self._logo, self._up = Logo(both=True), []
        self._says, self._sound = [], []

    def add(self, says, gray, sound):
        self._says.append(says)
        self._sound.append(sound)
        self._up += self._logo.add(gray)

    @property
    def level(self):
        """How loud each tenth of a second was."""
        return np.concatenate(self._sound)[:, 0] if self._sound else np.zeros(0, np.float32)

    def finish(self):
        """The state of every second."""
        self._up += self._logo.finish()
        n = len(self._says)
        if not n:
            return np.zeros(0, int)
        says, sound = np.stack(self._says), np.stack(self._sound)
        loud = sound[:, :, 0].mean(1)
        rows = np.concatenate([says * 8, sound_columns(
            sound[:, :, 0], sound[:, :, 1], sound[:, :, 2:], np.cumsum(loud) / np.arange(1, n + 1))], 1)
        first = self._models.first.says(window(rows.astype(np.float32), SMOOTH, SMOOTH))
        when = np.arange(n)
        seen = np.concatenate([seen_before(says[a:a + 512], when[a:a + 512], says[::3], when[::3], False)
                               for a in range(0, n, 512)])
        clues = np.concatenate([np.array(self._up, np.float32), seen], 1)
        clues = np.concatenate([clues, against_usual(clues, usual_range(clues))], 1)
        return runs_whole(self._models.votes('whole', second_look(leaning(first, clues), max(BACKS))))


# ── The exact join, in a finished file ──────────────────────────────────────

#: How far a real join is looked for from where a break seems to start or end, and the frames a
#: second it is looked at with.
SNAP_REACH, SNAP_FPS = 4.0, 30
#: The picture those frames are read at.
SNAP_W, SNAP_H = 64, 36


def snap(t, change, bright, level, start):
    """Move the edge `t` to the nearest real join: a silence, a black frame or a cut. `change` and
    `bright` are SNAP_FPS a second and `level` ten, all from second `start`: how much the picture
    changed, how much of it is not black, how loud it was."""
    joined = np.maximum((change > 12) * 1.0, (bright < 0.02) * 1.5)
    if len(level):
        quiet = np.repeat(np.convolve(level < -50, np.ones(3), 'same') > 0, SNAP_FPS // 10)[:len(joined)]
        joined[:len(quiet)] += quiet * 1.5
    when = start + np.arange(len(joined)) / SNAP_FPS
    near = np.abs(when - t) <= SNAP_REACH
    if not near.any() or joined[near].max() <= 0:
        return round(float(t), 2)
    joined, when = joined[near], when[near]
    return round(float(when[int(np.argmax(joined - np.abs(when - t) / SNAP_REACH))]), 2)


def frame_numbers(frames):
    """`change` and `bright` for snap(), from SNAP_W x SNAP_H gray frames."""
    flat = frames.reshape(len(frames), -1)
    change = np.abs(np.diff(np.concatenate([flat[:1], flat]).astype(np.int16), axis=0)).mean(1)
    return change, (flat > 40).mean(1)
