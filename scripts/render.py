"""Films the hero's timeline into an animated AVIF that browsers play like a video.

Why a video, measured: a browser animates an SVG image on the page's main thread, on
a ~60 Hz timer that drifts against the display (in Chrome about one update in ten
repeats), and freezes it whenever the page is busy, which GitHub's page is for about
a second after it loads (stalls of up to ~0.3 s). Chrome plays an animated image on
its compositor instead, one frame per display refresh, and keeps playing through
those stalls; Safari and Firefox play it too.

    pip install playwright "pillow>=11.3"     # Pillow's wheels bundle libavif + aom
    # drives the installed Google Chrome (or Playwright's Chromium), headless

  * Each frame is the SVG timeline from build.py at one instant, captured at 2x or
    more, with every stream row at its exact sub-pixel offset (flow.offset). Frames
    go straight to the encoder; nothing is written to disk.
  * Chrome rasterizes in software (--disable-gpu): its GPU raster drew some edges two
    ways from one capture of a frame to the next (up to 29 levels at 2.5x), which a
    video would show as shimmer. Software raster gives the same pixels every time.
  * Every frame lasts exactly 1001/60000 s (59.94 fps). Chrome shows a frame on the
    display refresh in which it falls due and skips any frame shorter than one
    refresh, so each frame must last at least one: this does at 60, 59.94 and 120 Hz,
    for one repeated frame every ~16 s at 60 Hz. Pillow writes whole milliseconds,
    so the container's timing is rewritten afterwards.
  * A keyframe every SEGMENT frames (2.4 s). A browser that skips ahead (back to the
    tab, or the hero scrolled back into view) decodes forward from the nearest
    keyframe, ~2.6 ms a frame in Chrome on a fast laptop: from the start of a 20 s
    loop, the hero froze for ~1 s. Pillow cannot ask the encoder for keyframes, so
    each segment is encoded on its own and the segments are joined into one track
    (splice). A keyframe codes the still parts afresh, which shows as a faint step
    where nothing moves to hide it, so: none once the picture starts easing to rest
    (calm), and the segments in which the terminal prints (sharp) get QUALITY_SHARP,
    which leaves the next keyframe nothing visible to correct.
  * loop plays forever; once plays one time and rests on its last frame.
"""
import io
import os
import queue
import struct
import sys
import tempfile
import threading
import time

import flow as FL

TIMESCALE, TICK = 60000, 1001           # every frame lasts TICK / TIMESCALE s
FRAME = TICK / TIMESCALE
SEGMENT = 144                           # frames per keyframe: 2.4 s
QUALITY, SPEED = 80, 4                  # libaom: visually lossless on this art
QUALITY_SHARP = 88                      # where new text appears (step at the next keyframe: 155 px
                                        # off by > 8 levels at 80, 19 at 88, as many as between frames)
TUNING = (("tune-content", "screen"),)  # text on flat colour; with speed 4, half the size of speed 6
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"

_SETUP = """async ids => { const s = document.documentElement; s.pauseAnimations();
  window.__rows = ids.map(id => document.getElementById(id));
  await document.fonts.load("10px 'Geist Mono'"); await document.fonts.ready;
  return document.fonts.check("10px 'Geist Mono'"); }"""      # text stays hidden until its font loads
_FRAME = """([t, xs]) => { document.documentElement.setCurrentTime(t);
  xs.forEach((x, i) => window.__rows[i].setAttribute('transform', `translate(${x} 0)`));
  return new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done))); }"""
# (the two frames make sure the new state is painted before the capture: without them a
# capture under load once returned the previous frame)


# ------------------------------------------------------------------ container
_CONTAINERS = {b"moov", b"trak", b"mdia", b"minf", b"stbl", b"edts"}
_TABLES = {b"stsd", b"stts", b"stsc", b"stsz", b"stco", b"co64", b"stss"}


def _boxes(buf, start=0, end=None):
    """The boxes directly inside buf[start:end], as (type, start, payload, end)."""
    end = len(buf) if end is None else end
    out, i = [], start
    while i + 8 <= end:
        size, typ = struct.unpack(">I4s", buf[i:i + 8])
        hdr = 8
        if size == 1:
            size, hdr = struct.unpack(">Q", buf[i + 8:i + 16])[0], 16
        elif size == 0:
            size = end - i
        out.append((typ, i, i + hdr, i + size))
        i += size
    return out


def _walk(buf, start=0, end=None, path=()):
    for typ, _, p, e in _boxes(buf, start, end):
        yield p, e, path + (typ,)
        if typ in _CONTAINERS:
            yield from _walk(buf, p, e, path + (typ,))


def _child(buf, box, typ):
    return next(b for b in _boxes(buf, box[2], box[3]) if b[0] == typ)


def _box(typ, payload):
    return struct.pack(">I4s", 8 + len(payload), typ) + payload


def _table(typ, fmt, *values):          # a full box, version 0, flags 0
    return _box(typ, b"\0\0\0\0" + struct.pack(">" + fmt, *values))


def _tracks(buf):
    """Each track of an AVIF sequence: its stbl, sample bytes and sync samples."""
    moov = next(b for b in _boxes(buf) if b[0] == b"moov")
    out = []
    for trak in (b for b in _boxes(buf, moov[2], moov[3]) if b[0] == b"trak"):
        stbl = _child(buf, _child(buf, _child(buf, trak, b"mdia"), b"minf"), b"stbl")
        kids = {b[0]: b for b in _boxes(buf, stbl[2], stbl[3])}
        if set(kids) - _TABLES:
            raise SystemExit(f"unexpected sample tables: {set(kids) - _TABLES}")
        p = kids[b"stsz"][2]
        fixed, n = struct.unpack(">II", buf[p + 4:p + 12])
        sizes = [fixed] * n if fixed else list(struct.unpack(f">{n}I", buf[p + 12:p + 12 + 4 * n]))
        p = kids[b"stsc"][2]
        runs = [struct.unpack(">III", buf[p + 8 + 12 * k:p + 20 + 12 * k])
                for k in range(struct.unpack(">I", buf[p + 4:p + 8])[0])]
        wide = b"co64" in kids
        p = kids[b"co64" if wide else b"stco"][2]
        nc = struct.unpack(">I", buf[p + 4:p + 8])[0]
        chunks = struct.unpack(f">{nc}{'Q' if wide else 'I'}", buf[p + 8:p + 8 + (8 if wide else 4) * nc])
        offsets = []
        for c, at in enumerate(chunks, 1):          # samples per chunk, from the run in force
            per = next(spc for first, spc, _ in reversed(runs) if first <= c)
            for _ in range(per):
                offsets.append(at)
                at += sizes[len(offsets) - 1]
        if len(offsets) != n:
            raise SystemExit(f"chunks hold {len(offsets)} samples, stsz lists {n}")
        if b"stss" in kids:
            p = kids[b"stss"][2]
            m = struct.unpack(">I", buf[p + 4:p + 8])[0]
            sync = list(struct.unpack(f">{m}I", buf[p + 8:p + 8 + 4 * m]))
        else:
            sync = list(range(1, n + 1))
        out.append(dict(trak=trak, stbl=stbl, kids=kids, stsd=buf[kids[b"stsd"][1]:kids[b"stsd"][3]],
                        samples=[buf[o:o + s] for o, s in zip(offsets, sizes)], sync=sync, at=offsets[0]))
    return out


def _seq_header(sample):
    """The sequence header OBU that opens an AV1 keyframe sample."""
    i = 0
    while i < len(sample):
        h = sample[i]
        typ, ext, has_size = (h >> 3) & 15, (h >> 2) & 1, (h >> 1) & 1
        j, size, shift = i + 1 + ext, 0, 0
        if not has_size:
            return None
        while True:
            b = sample[j]
            size |= (b & 127) << shift
            j, shift = j + 1, shift + 7
            if b < 128:
                break
        if typ == 1:
            return sample[i:j + size]
        i = j + size
    return None


def splice(parts):
    """Join AVIF sequences that share one encoder setup into one sequence: each part's
    keyframes stay keyframes. Layout as libavif writes it: per track, one chunk."""
    first = parts[0]
    tracks = [_tracks(p) for p in parts]
    for k, t0 in enumerate(tracks[0]):
        hdr0 = _seq_header(t0["samples"][0])
        for t in tracks[1:]:
            if t[k]["stsd"] != t0["stsd"] or _seq_header(t[k]["samples"][0]) != hdr0 or hdr0 is None:
                raise SystemExit(f"track {k}: the parts were not encoded alike")
    merged = []
    for k in range(len(tracks[0])):
        samples, sync = [], []
        for t in tracks:
            sync += [len(samples) + s for s in t[k]["sync"]]
            samples += t[k]["samples"]
        merged.append((samples, sync))

    def moov(offsets):
        top = next(b for b in _boxes(first) if b[0] == b"moov")
        out, k = [], 0
        for typ, s, p, e in _boxes(first, top[2], top[3]):
            if typ != b"trak":
                out.append(first[s:e])
                continue
            samples, sync = merged[k]
            t = tracks[0][k]
            n = len(samples)
            new = {b"stts": _table(b"stts", "III", 1, n, TICK),
                   b"stsc": _table(b"stsc", "IIII", 1, 1, n, 1),
                   b"stsz": _table(b"stsz", f"II{n}I", 0, n, *map(len, samples)),
                   b"stco": _table(b"stco", "II", 1, offsets[k]),
                   b"stss": _table(b"stss", f"I{len(sync)}I", len(sync), *sync)}
            body = b"".join(t["stsd"] if c == b"stsd" else new[b"stco" if c == b"co64" else c]
                            for c in t["kids"])
            if b"stss" not in t["kids"]:
                body += new[b"stss"]
            stbl = _box(b"stbl", body)

            def wrap(box, path):            # rebuild the containers down to stbl
                if not path:
                    return stbl
                kids = _boxes(first, box[2], box[3])
                return _box(box[0], b"".join(wrap(c, path[1:]) if c[0] == path[0] else first[c[1]:c[3]]
                                             for c in kids))
            out.append(wrap((typ, s, p, e), (b"mdia", b"minf", b"stbl")))
            k += 1
        return _box(b"moov", b"".join(out))

    order = sorted(range(len(merged)), key=lambda k: tracks[0][k]["at"])   # keep libavif's order
    top = _boxes(first)
    size_moov = len(moov([0] * len(merged)))
    pos = sum(e - s for typ, s, p, e in top if typ not in (b"moov", b"mdat")) + size_moov + 8
    offsets, data = [0] * len(merged), []
    for k in order:
        offsets[k] = pos
        for smp in merged[k][0]:
            data.append(smp)
            pos += len(smp)
    data = b"".join(data)
    # the image items (the first frame, colour and alpha) share the tracks' first samples
    moved = {tracks[0][k]["at"]: offsets[k] for k in range(len(merged))}
    out = []
    for typ, s, p, e in top:
        if typ == b"moov":
            out.append(moov(offsets))
        elif typ == b"mdat":
            out.append(_box(b"mdat", data))
        elif typ == b"meta":
            out.append(_relocate(first[s:e], moved))
        else:
            out.append(first[s:e])
    res = b"".join(out)
    if len(res) >= 1 << 32:
        raise SystemExit("too big for 32-bit offsets")
    return res


def _relocate(meta, moved):
    """meta with every iloc extent moved from its old file offset to its new one."""
    buf = bytearray(meta)
    for typ, s, p, e in _boxes(buf, 12, len(buf)):          # meta: 8-byte header + version/flags
        if typ != b"iloc":
            continue
        ver = buf[p]
        o = p + 4
        osz, lsz = buf[o] >> 4, buf[o] & 15
        bsz, isz = buf[o + 1] >> 4, (buf[o + 1] & 15) if ver in (1, 2) else 0
        o += 2
        count, o = (struct.unpack(">I", buf[o:o + 4])[0], o + 4) if ver == 2 else \
                   (struct.unpack(">H", buf[o:o + 2])[0], o + 2)

        def get(at, n):
            return int.from_bytes(buf[at:at + n], "big") if n else 0
        for _ in range(count):
            o += 4 if ver == 2 else 2                         # item_ID
            if ver in (1, 2):
                if get(o, 2) & 15:
                    raise SystemExit("iloc: only file offsets are supported")
                o += 2
            o += 2                                            # data_reference_index
            base = get(o, bsz)
            o += bsz
            if get(o, 2) != 1:
                raise SystemExit("iloc: expected one extent per item")
            o += 2 + isz
            old = base + get(o, osz)
            if old not in moved:
                raise SystemExit(f"iloc points at {old}, not at a track's first sample")
            buf[o:o + osz] = (moved[old] - base).to_bytes(osz, "big")
            o += osz + lsz
    return bytes(buf)


def retime(data, repeat):
    """Rewrite every track to TICK/TIMESCALE s per frame. repeat=None loops forever,
    repeat=0 plays once. Durations and flags as libavif writes them, and no creation
    or modification times, so the same frames always make the same file."""
    buf = bytearray(data)
    found = {}
    for o, _, path in _walk(buf):
        found.setdefault(path[-1], []).append((o, path))
    tracks = len(found.get(b"trak", []))
    frames = set()
    for o, _ in found[b"stts"]:
        n_entries = struct.unpack(">I", buf[o + 4:o + 8])[0]
        if n_entries != 1:
            raise SystemExit(f"stts has {n_entries} entries; expected one (equal frame durations)")
        n = struct.unpack(">I", buf[o + 8:o + 12])[0]
        frames.add(n)
        struct.pack_into(">I", buf, o + 12, TICK)
    if len(frames) != 1:
        raise SystemExit(f"tracks disagree on the frame count: {frames}")
    media = frames.pop() * TICK
    total = media * (repeat + 1) if repeat is not None else None
    for o, path in found[b"mvhd"] + found[b"mdhd"] + found[b"tkhd"]:
        if buf[o] == 1:
            struct.pack_into(">QQ", buf, o + 4, 0, 0)       # creation, modification time
        else:
            struct.pack_into(">II", buf, o + 4, 0, 0)
    for o, path in found[b"mvhd"] + found[b"mdhd"]:
        d = media if path[-1] == b"mdhd" else total         # mvhd: the whole play (None: forever)
        if buf[o] == 1:
            struct.pack_into(">IQ", buf, o + 20, TIMESCALE, 0xFFFFFFFFFFFFFFFF if d is None else d)
        else:
            struct.pack_into(">II", buf, o + 12, TIMESCALE, 0xFFFFFFFF if d is None else d)
    for o, _ in found[b"tkhd"]:
        if buf[o] == 1:
            struct.pack_into(">Q", buf, o + 28, 0xFFFFFFFFFFFFFFFF if total is None else total)
        else:
            struct.pack_into(">I", buf, o + 20, 0xFFFFFFFF if total is None else total)
    elst = found.get(b"elst", [])
    if len(elst) != tracks:
        raise SystemExit(f"{tracks} tracks but {len(elst)} edit lists")
    for o, _ in elst:
        buf[o + 1:o + 4] = (1 if repeat is None else 0).to_bytes(3, "big")   # loop: repeat the edit
        if buf[o] == 1:
            struct.pack_into(">Q", buf, o + 8, media)
        else:
            struct.pack_into(">I", buf, o + 8, media)
    return bytes(buf), media // TICK, tracks


# ------------------------------------------------------------------ render
def segments(frames, calm=None, sharp=None):
    """-> [(first, end, quality)]: a keyframe every SEGMENT frames, none after frame
    `calm`, never a segment of one frame (it would be written as a still image);
    QUALITY_SHARP for segments that overlap the frame range `sharp`."""
    starts = [i for i in range(0, frames, SEGMENT)
              if i == 0 or ((calm is None or i <= calm) and frames - i >= 2)]
    return [(a, b, QUALITY_SHARP if sharp and a < sharp[1] and b > sharp[0] else QUALITY)
            for a, b in zip(starts, starts[1:] + [frames])]


def render(svg, w, h, frames, mode, rows, scale, out, calm=None, sharp=None, log=print):
    """svg: the frame source (SMIL timeline, stream rows as <g id>); w, h: its size;
    frames: how many; rows: flow.film motion laws; scale: video pixels per unit;
    calm, sharp: see segments()."""
    from PIL import Image
    try:
        from PIL import _avif
    except ImportError:                 # pragma: no cover
        raise SystemExit('needs Pillow >= 11.3 with AVIF support: pip install "pillow>=11.3"')
    from playwright.sync_api import sync_playwright

    with tempfile.NamedTemporaryFile("w", suffix=".svg", delete=False, encoding="utf-8") as f:
        f.write(svg)
        src = f.name
    q, err, size, parts = queue.Queue(maxsize=6), [], [], []
    plan = segments(frames, calm, sharp)
    first, last = {a: qual for a, _, qual in plan}, {b - 1 for _, b, _ in plan}

    def encode():
        enc = None
        try:
            for i in range(frames):
                item = q.get()
                if item is None:
                    return
                if i in first:
                    enc = _avif.AvifEncoder(size[0], "4:4:4", first[i], SPEED, 8, "aom", "full", 0, 0,
                                            False, True, b"", b"", 1, b"", TUNING)
                enc.add(item, 17, size[0], "RGBA", False)
                if i in last:
                    parts.append(enc.finish())
        except Exception as e:          # pragma: no cover
            err.append(e)
            while q.get() is not None:
                pass

    worker = threading.Thread(target=encode, daemon=True)
    worker.start()
    t0 = time.time()
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(executable_path=CHROME, headless=True, args=["--disable-gpu"])
        except Exception:
            browser = p.chromium.launch(headless=True, args=["--disable-gpu"])
        page = browser.new_page(viewport={"width": w, "height": h}, device_scale_factor=scale)
        # a transparent page for the whole session: toggling it per capture (omit_background)
        # left the first capture's anti-aliased edges blended against white, now and then
        page.context.new_cdp_session(page).send("Emulation.setDefaultBackgroundColorOverride",
                                                {"color": {"r": 0, "g": 0, "b": 0, "a": 0}})
        page.goto("file://" + src)
        if not page.evaluate(_SETUP, [r["id"] for r in rows]):
            raise SystemExit("the streams' font (Geist Mono) did not load")

        def grab():
            return page.screenshot(clip={"x": 0, "y": 0, "width": w, "height": h})

        def shoot(i):
            """-> the frame as PNG. Two captures in a row must match exactly: one that
            still showed the previous frame would differ wherever the text moved."""
            page.evaluate(_FRAME, [i * FRAME, [FL.offset(r, i) for r in rows]])
            png = grab()
            for _ in range(4):
                again = grab()
                if again == png:
                    return png
                png = again
            raise SystemExit(f"frame {i} would not hold still across captures")

        shoot(0)                            # warm-up: the first capture after loading is discarded
        probe = sorted({0, frames // 3, frames // 2, frames - 1}, reverse=True)
        kept = {}
        for i in range(frames):
            png = shoot(i)
            if i in probe:
                kept[i] = png
            im = Image.open(io.BytesIO(png)).convert("RGBA")
            if not size:
                size.append(im.size)            # Chrome's size (a fractional edge rounds up)
            elif im.size != size[0]:
                raise SystemExit(f"frame is {im.size}, the first was {size[0]}")
            q.put(im.tobytes())
            if err:
                break
            if i % 200 == 199:
                el = time.time() - t0
                log(f"  {out}: {i + 1}/{frames} frames, {el:.0f}s, ~{el / (i + 1) * (frames - i - 1):.0f}s left")
        # every frame must depend on its index alone: re-shoot a few, out of order
        for i in probe if not err else ():
            if shoot(i) != kept[i]:
                raise SystemExit(f"frame {i} came out differently on a second render")
        browser.close()
    os.unlink(src)
    q.put(None)
    worker.join()
    if err:
        raise err[0]
    data, n, tracks = retime(splice(parts), None if mode == "loop" else 0)
    if n != frames:
        raise SystemExit(f"wrote {n} frames, filmed {frames}")
    _check(data, parts, Image)
    with open(out, "wb") as f:
        f.write(data)
    log(f"  {out}: {n} frames at {TIMESCALE / TICK:.2f} fps ({n * FRAME:.2f} s, {mode}), "
        f"{size[0][0]}x{size[0][1]}, {tracks} tracks, keyframes at {[a for a, _, _ in plan]}, "
        f"{len(data) / 1024:.0f} KB, {time.time() - t0:.0f}s")
    return data


def _check(data, parts, Image):
    """Decode the joined file across each seam: it must match its parts exactly."""
    whole = Image.open(io.BytesIO(data))
    if whole.n_frames != sum(Image.open(io.BytesIO(p)).n_frames for p in parts):
        raise SystemExit("the joined file has the wrong frame count")
    start = 0
    for p in parts:
        part = Image.open(io.BytesIO(p))
        for j in sorted({0, 1, part.n_frames - 1}):
            part.seek(j)
            whole.seek(start + j)
            if part.tobytes() != whole.tobytes():
                raise SystemExit(f"frame {start + j} decodes differently after joining")
        start += part.n_frames


if __name__ == "__main__":
    sys.exit("run scripts/build.py; it renders the hero through this module")
