"""Flowing ASCII streams: the terminal's backdrop.

Rows of backend / infra / agent tokens, with davemi-style '..::--++' ramps between
them, glide continuously from left to right. A soft elliptical mask anchored past
the right edge makes every glyph spawn fully transparent around the middle of the
window and grow opaque as it travels right.

Tuned for smoothness by measurement, not by eye:
  * Browsers update an animated SVG image on their own ~60 Hz timer, which drifts
    against the display: in Chrome about one frame in ten repeats. A repeat holds
    the picture one frame longer, so the rows drift slowly enough (<= 15 px/s)
    that a hitch moves them less than a quarter of a pixel.
  * That timer runs on the page's main thread, and its clock starts when the file
    loads, which is when the page is busiest: the hero's own first paint (~50 ms)
    and GitHub finishing its page (stalls of up to ~0.3 s within ~1.3 s of the
    image loading, measured on a fast Mac). So the field stays dark for the first
    1.2 s, then fades in while the rows ease up from rest to full speed over
    4.5 s, with no jolt at either end: a stall in that window changes nothing you
    can see. Later stalls (~50 ms, a few seconds in) still nudge the fastest rows
    by under a pixel, as they would any animation on the page.
  * The fade is each row's fill-opacity, on white text. A colour fade makes the
    engines step their glyph contrast (visible 3-5% jumps), and group opacity
    makes Safari paint through an offscreen layer (+6 ms a frame).
  * Speeds follow a laminar profile, fastest mid-stream, so neighbouring rows slide
    past each other gently instead of shearing.
  * Rows stay real <text> in the visitor's monospace font: Chrome places glyphs to
    1/4 px, and Safari, which paints SVG on the CPU, draws text several times
    faster than outlines.
Every row's text is periodic and, once at speed, travels exactly one period per loop,
so the motion never jumps. Pure Python, deterministic."""
import math
import random

FONT = "SFMono-Regular, ui-monospace, Menlo, Consolas, 'Liberation Mono', monospace"
TOKENS = [
    "GET /v1/users 200 OK", "kafka.poll(events)", "pod/api-7f9c 1/1 Running", "agent.tool_call()",
    "{}", "=>", "grpc", "k8s", "async", "ACK", "retry(3)", "SELECT 1", "llm.step()", "202 Accepted",
    "go", "py", "lag=0", "HPA 3->12", "ready", "200", "await", "[]", "ok", "stream.ack()",
]
RAMPS = ["..::--++", ".::--++", "::--++", "-++-", "..::", "--++", ".:-+"]
SPIN = ".5 0 .5 0"      # rest -> speed, with zero acceleration at both ends
FADE = ".37 0 .63 1"    # ease-in-out sine
LIN = "0 0 1 1"
_x1, _y1, _x2, _y2 = map(float, SPIN.split())
EXIT = (1 - _y2) / (1 - _x2)   # SPIN's slope at the end: the ramp covers v * spinup / EXIT


def _n(v):
    s = f"{v:.2f}".rstrip("0").rstrip(".")
    return "0" if s in ("-0", "") else s


def _esc(s):
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _text(cells, y, attrs, inner=""):
    """cells: [(x, glyph)] -> one <text> with an explicit x per glyph (exact grid)."""
    cells = [(x, g) for x, g in cells if g != " "]
    if not cells:
        return ""
    return (f'<text x="{" ".join(_n(x) for x, _ in cells)}" y="{_n(y)}"{attrs}>{inner}'
            f'{_esc("".join(g for _, g in cells))}</text>')


def streams(pid, x0, y0, x1, y1, lh, cw, fsz, cx, cy, rx, ry, seed=5, speed=(7.5, 15.0),
            period=(58, 84), ramp_op=.55, op_range=(.5, 1.0), spinup=4.5, dark=1.2, fade=2.0):
    """-> (defs, body). Rows fill [x0, x1) x [y0, y1); the mask is an ellipse centred
    at (cx, cy) with radii (rx, ry): opaque at its centre, clear at its rim.
    spinup: seconds from rest to full speed; dark, fade: the field stays clear for
    `dark` seconds, then fades in over `fade`."""
    rnd = random.Random(seed)
    rows = int((y1 - y0) // lh)
    defs = [
        f'<radialGradient id="{pid}g" cx="0" cy="0" r="1" gradientUnits="userSpaceOnUse" '
        f'gradientTransform="translate({_n(cx)} {_n(cy)}) scale({_n(rx)} {_n(ry)})">'
        '<stop offset="0" stop-color="#fff"/><stop offset=".42" stop-color="#fff" stop-opacity=".9"/>'
        '<stop offset=".68" stop-color="#fff" stop-opacity=".5"/>'
        '<stop offset=".86" stop-color="#fff" stop-opacity=".14"/>'
        '<stop offset="1" stop-color="#fff" stop-opacity="0"/></radialGradient>'
        f'<mask id="{pid}m" maskUnits="userSpaceOnUse" x="{_n(x0)}" y="{_n(y0)}" '
        f'width="{_n(x1 - x0)}" height="{_n(y1 - y0)}"><rect x="{_n(x0)}" y="{_n(y0)}" '
        f'width="{_n(x1 - x0)}" height="{_n(y1 - y0)}" fill="url(#{pid}g)"/></mask>'
    ]
    body = []
    hold = f"{dark / (dark + fade):.4f}".rstrip("0")

    def fade_in(o):                 # clear, held through the busy start, then eased up to o
        return (f'<animate attributeName="fill-opacity" values="0;0;{o}" keyTimes="0;{hold};1" '
                f'calcMode="spline" keySplines="{LIN};{FADE}" dur="{_n(dark + fade)}s" fill="freeze"/>')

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
        ot, orr = f"{op:.2f}", f"{op * ramp_op:.2f}"
        tok = _text([(x, g) for x, g, k in cells if k == "t"], base, f' fill-opacity="{ot}"', fade_in(ot))
        rmp = _text([(x, g) for x, g, k in cells if k == "r"], base, f' fill-opacity="{orr}"', fade_in(orr))
        body.append(f'<g><animateTransform attributeName="transform" type="translate" '
                    f'values="0 0;{_n(d0)} 0" keyTimes="0;1" calcMode="spline" keySplines="{SPIN}" '
                    f'dur="{_n(spinup)}s" fill="freeze"/>'
                    f'<animateTransform attributeName="transform" type="translate" from="{_n(d0)} 0" '
                    f'to="{_n(d0 + span)} 0" begin="{_n(spinup)}s" dur="{dur:.3f}s" repeatCount="indefinite"/>'
                    f'{tok}{rmp}</g>')
    art = (f'<g mask="url(#{pid}m)" fill="#fff" font-family="{FONT}" font-size="{_n(fsz)}" '
           f'xml:space="preserve">' + "".join(body) + "</g>")
    return "".join(defs), art
