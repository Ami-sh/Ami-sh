"""Flowing ASCII streams: the terminal's backdrop.

Rows of backend / infra / agent tokens, with davemi-style '..::--++' ramps between
them, glide continuously from left to right. A soft elliptical mask anchored past
the right edge makes every glyph spawn fully transparent around the middle of the
window and grow opaque as it travels right. Speeds follow a laminar profile, fastest
mid-stream, so neighbouring rows slide past each other gently instead of shearing;
faster rows are brighter, as if nearer.

film() lays the rows out for the hero video; render.py places them frame by frame.
  * Every row moves exactly 1/2 or 1/3 of a video pixel per frame (15 or 10 px/s at
    2x and 59.94 fps): sub-pixel, so the glide is continuous, and identical from one
    frame to the next. Rows that hop whole pixels were tried and looked jittery: the
    hops come unevenly, every second frame, then every third. The even steps are
    cheap, too: each frame is an exact one-pixel shift of the frame two or three
    before it, which the codec predicts almost for free (free-running sub-pixel speeds
    made a file 2.5x bigger).
  * loop: each row's text is periodic and travels exactly one period per loop, so the
    video loops without a seam. once: rows cruise, then ease to rest.
  * Rows are built from whole tokens and padded to their period, so no token is ever
    cut where the text repeats.

streams() draws the same backdrop in SMIL, for browsers without AVIF. A browser
animates an SVG image on the page's main thread, on a ~60 Hz timer that drifts
against the display (Chrome repeats about one update in ten) and stops while the page
is busy, so there the rows drift slowly (<= 15 px/s: a hitch moves them less than a
quarter of a pixel) and start from rest, easing up to speed over 3 s while GitHub
finishes loading its page.
Pure Python, deterministic."""
import math
import random
from fractions import Fraction

FONT = "SFMono-Regular, ui-monospace, Menlo, Consolas, 'Liberation Mono', monospace"
FILM_FONT = "'Geist Mono', monospace"   # the video's frame source embeds it (build.py)
TOKENS = [
    "GET /v1/users 200 OK", "kafka.poll(events)", "pod/api-7f9c 1/1 Running", "agent.tool_call()",
    "{}", "=>", "grpc", "k8s", "async", "ACK", "retry(3)", "SELECT 1", "llm.step()", "202 Accepted",
    "go", "py", "lag=0", "HPA 3->12", "ready", "200", "await", "[]", "ok", "stream.ack()",
]
RAMPS = ["..::--++", ".::--++", "::--++", "-++-", "..::", "--++", ".:-+"]
STEPS = (Fraction(1, 3), Fraction(1, 2))   # film: video pixels per frame, slow and fast rows
SPIN = ".5 0 .5 0"      # rest -> speed, with zero acceleration at both ends
_x1, _y1, _x2, _y2 = map(float, SPIN.split())
EXIT = (1 - _y2) / (1 - _x2)   # SPIN's slope at the end: the ramp covers v * spinup / EXIT


def _n(v):
    s = f"{v:.2f}".rstrip("0").rstrip(".")
    return "0" if s in ("-0", "") else s


def _esc(s):
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _text(cells, y, attrs):
    """cells: [(x, glyph)] -> one <text> with an explicit x per glyph (exact grid)."""
    cells = [(x, g) for x, g in cells if g != " "]
    if not cells:
        return ""
    return (f'<text x="{" ".join(_n(x) for x, _ in cells)}" y="{_n(y)}"{attrs}>'
            f'{_esc("".join(g for _, g in cells))}</text>')


def _mask(pid, x0, y0, x1, y1, cx, cy, rx, ry):
    return (f'<radialGradient id="{pid}g" cx="0" cy="0" r="1" gradientUnits="userSpaceOnUse" '
            f'gradientTransform="translate({_n(cx)} {_n(cy)}) scale({_n(rx)} {_n(ry)})">'
            '<stop offset="0" stop-color="#fff"/><stop offset=".42" stop-color="#fff" stop-opacity=".9"/>'
            '<stop offset=".68" stop-color="#fff" stop-opacity=".5"/>'
            '<stop offset=".86" stop-color="#fff" stop-opacity=".14"/>'
            '<stop offset="1" stop-color="#fff" stop-opacity="0"/></radialGradient>'
            f'<mask id="{pid}m" maskUnits="userSpaceOnUse" x="{_n(x0)}" y="{_n(y0)}" '
            f'width="{_n(x1 - x0)}" height="{_n(y1 - y0)}"><rect x="{_n(x0)}" y="{_n(y0)}" '
            f'width="{_n(x1 - x0)}" height="{_n(y1 - y0)}" fill="url(#{pid}g)"/></mask>')


def _art(pid, font, fsz, body):
    return (f'<g mask="url(#{pid}m)" fill="#fff" font-family="{font}" font-size="{_n(fsz)}" '
            f'xml:space="preserve">' + "".join(body) + "</g>")


# ------------------------------------------------------------------ video
def _row(rnd, P, sparse):
    """Exactly P cells of whole pieces and gaps, with at least two spaces before the
    seam, so pieces never fuse or get cut where the text repeats."""
    s = kinds = ""
    while True:
        room = P - len(s)
        piece = rnd.choice(TOKENS) if rnd.random() < .7 else rnd.choice(RAMPS)
        if len(piece) + 2 > room:
            fits = [p for p in TOKENS + RAMPS if len(p) + 2 <= room]
            if not fits:
                break
            piece = rnd.choice(fits)
        gap = rnd.choice((6, 8, 10, 13)) if sparse else rnd.choice((3, 3, 4, 5, 6))
        gap = min(gap, room - len(piece))
        s += piece + " " * gap
        kinds += ("t" if piece in TOKENS else "r") * len(piece) + " " * gap
    return s.ljust(P), kinds.ljust(P)


def offset(row, i):
    """How far (user units) the row has travelled right at frame i."""
    s = row["step"]
    if row["mode"] == "loop":
        return float(i * s % row["span"])
    i1, T = row["i1"], row["T"]
    if i <= i1:
        return float(i * s)
    u = min(1.0, (i - i1) / T)
    # speed falls as 1 - smoothstep(u): no jolt when the slowdown starts or ends
    return float(i1 * s) + float(s) * T * (u - u ** 3 + u ** 4 / 2)


def film(pid, x0, y0, x1, y1, lh, cw, fsz, cx, cy, rx, ry, frames, mode, scale, settle=180,
         seed=5, speed=(7.5, 15.0), period=(58, 84), ramp_op=.55, op_range=(.5, 1.0)):
    """-> (defs, body, rows) for a video of `frames` frames, `scale` video pixels per
    unit. Rows fill [x0, x1) x [y0, y1); the mask is an ellipse centred at (cx, cy)
    with radii (rx, ry): opaque at its centre, clear at its rim. speed: the SVG's
    laminar profile (units/s); a row above its midpoint takes the fast step, and
    brightness follows the profile. loop: a row's period is the distance it travels
    in one loop, so slow rows repeat sooner (216 units at 2x and 1296 frames, fast
    rows 324). once: rows ease to rest over the last `settle` frames.
    rows: one motion law per <g id>, for offset()."""
    rnd = random.Random(seed)
    nrows = int((y1 - y0) // lh)
    scale, cw = Fraction(str(scale)), Fraction(str(cw))
    body, rows = [], []
    vmin, vmax = speed
    lo, hi = op_range
    for r in range(nrows):
        base = round(y0 + (r + 1) * lh - lh * .27)
        u = (r + .5) / nrows * 2 - 1                        # -1 top .. +1 bottom
        lam = 1 - u * u                                     # laminar: fastest mid-stream
        v = vmin + (vmax - vmin) * min(1.0, max(0.0, lam * rnd.uniform(.86, 1.08)))
        step = STEPS[v >= (vmin + vmax) / 2] / scale        # units per frame
        if mode == "loop":
            P = frames * step / cw                          # one period per loop, exactly
            if P.denominator != 1:
                raise ValueError(f"{frames} frames move a row {P} cells: not a whole period")
            P = int(P)
        else:
            P = rnd.randint(*period)
        s, kinds = _row(rnd, P, rnd.random() < .3)          # some rows carry less, so it breathes
        row = dict(id=f"{pid}r{r}", mode=mode, step=step, span=P * cw, i1=frames - 1 - settle, T=settle)
        reach = float(P * cw) if mode == "loop" else offset(row, frames - 1)
        k0 = -(math.ceil(reach / float(cw)) + 1)            # text covers every offset reached
        cells = [(float(x0 + k * cw), s[k % P], kinds[k % P]) for k in range(k0, int((x1 - x0) / cw) + 2)]
        op = lo + (hi - lo) * (v - vmin) / (vmax - vmin)    # brighter = nearer, by the profile
        tok = _text([(x, g) for x, g, k in cells if k == "t"], base, f' fill-opacity="{op:.2f}"')
        rmp = _text([(x, g) for x, g, k in cells if k == "r"], base, f' fill-opacity="{op * ramp_op:.2f}"')
        body.append(f'<g id="{row["id"]}">{tok}{rmp}</g>')
        rows.append(row)
    return _mask(pid, x0, y0, x1, y1, cx, cy, rx, ry), _art(pid, FILM_FONT, fsz, body), rows


# ------------------------------------------------------------------ SVG fallback
def streams(pid, x0, y0, x1, y1, lh, cw, fsz, cx, cy, rx, ry, seed=5, speed=(7.5, 15.0),
            period=(58, 84), ramp_op=.55, op_range=(.5, 1.0), spinup=3.0):
    """-> (defs, body). Rows fill [x0, x1) x [y0, y1); the mask is an ellipse centred
    at (cx, cy) with radii (rx, ry): opaque at its centre, clear at its rim.
    spinup: seconds from rest to full speed."""
    rnd = random.Random(seed)
    rows = int((y1 - y0) // lh)
    body = []
    vmin, vmax = speed
    lo, hi = op_range
    for r in range(rows):
        base = round(y0 + (r + 1) * lh - lh * .27)
        u = (r + .5) / rows * 2 - 1                         # -1 top .. +1 bottom
        lam = 1 - u * u                                     # laminar: fastest mid-stream
        v = vmin + (vmax - vmin) * min(1.0, max(0.0, lam * rnd.uniform(.86, 1.08)))
        P = rnd.randint(*period)
        s, kinds = "", ""
        sparse = rnd.random() < .3                          # some rows carry less, so it breathes
        while len(s) < P:
            piece = rnd.choice(TOKENS) if rnd.random() < .7 else rnd.choice(RAMPS)
            kind = "t" if piece in TOKENS else "r"
            gap = " " * (rnd.choice((6, 8, 10, 13)) if sparse else rnd.choice((3, 3, 4, 5, 6)))
            s += piece + gap
            kinds += kind * len(piece) + " " * len(gap)
        s, kinds = s[:P], kinds[:P]
        if s[-1] != " ":                                    # pieces never fuse across the seam
            s, kinds = s[:-1] + " ", kinds[:-1] + " "
        span = P * cw
        dur = round(span / v, 3)
        d0 = round(span / dur * spinup / EXIT, 2)           # distance covered while spinning up
        k0 = -(P + math.ceil(d0 / cw) + 1)                  # cover every offset in [0, d0 + span]
        cells = [(x0 + k * cw, s[k % P], kinds[k % P]) for k in range(k0, int((x1 - x0) / cw) + 2)]
        op = lo + (hi - lo) * (v - vmin) / (vmax - vmin)    # faster rows read as nearer
        tok = _text([(x, g) for x, g, k in cells if k == "t"], base, f' fill-opacity="{op:.2f}"')
        rmp = _text([(x, g) for x, g, k in cells if k == "r"], base, f' fill-opacity="{op * ramp_op:.2f}"')
        body.append(f'<g><animateTransform attributeName="transform" type="translate" '
                    f'values="0 0;{_n(d0)} 0" keyTimes="0;1" calcMode="spline" keySplines="{SPIN}" '
                    f'dur="{_n(spinup)}s" fill="freeze"/>'
                    f'<animateTransform attributeName="transform" type="translate" from="{_n(d0)} 0" '
                    f'to="{_n(d0 + span)} 0" begin="{_n(spinup)}s" dur="{dur:.3f}s" repeatCount="indefinite"/>'
                    f'{tok}{rmp}</g>')
    return _mask(pid, x0, y0, x1, y1, cx, cy, rx, ry), _art(pid, FONT, fsz, body)
