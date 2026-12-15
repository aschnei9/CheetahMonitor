"""Rendering the evidence that goes with an alert.

Two pictures, both answering a question a number cannot:

  * channel amplitude over the last hour, so a deviation can be seen to be
    *persistent* rather than a single bad window, and *isolated* rather than
    something that moved every channel at once;
  * the camera scene before and after, so "did it move or did the animal?"
    can be settled from a phone.

Drawn into a raw RGB buffer and handed to ffmpeg for PNG encoding and text,
because there is no plotting library here and adding one would undo the point
of depending on nothing.

Palette: the data-viz reference palette, light mode, used in its documented
order. Channels that triggered take the fixed categorical slots; every other
channel is drawn in the muted token as context. Twelve distinct hues would
exceed the eight-slot categorical cap and be unreadable at phone size, and
the useful comparison is "the one that moved against the ones that did not".
"""
import os
import subprocess

from . import ncs, signalstats

CREATE_NO_WINDOW = 0x08000000
_NO_WINDOW = {"creationflags": CREATE_NO_WINDOW} if os.name == "nt" else {}

SURFACE = (252, 252, 251)
INK = (11, 11, 11)
SECONDARY = (82, 81, 78)
MUTED = (137, 135, 129)
GRID = (225, 224, 217)
AXIS = (195, 194, 183)
SERIOUS = (236, 131, 90)

# Categorical slots 1-8, light mode, in documented order.
SERIES = [(42, 120, 214), (235, 104, 52), (27, 175, 122), (237, 161, 0),
          (232, 123, 164), (0, 131, 0), (74, 58, 167), (227, 73, 72)]

FONT = "C:/Windows/Fonts/consola.ttf"
RECORD_PERIOD_US = 16000


# ------------------------------------------------------------ raw canvas

class Canvas(object):
    def __init__(self, w, h, bg=SURFACE):
        self.w, self.h = w, h
        self.buf = bytearray(bytes(bg) * (w * h))

    def px(self, x, y, c):
        if 0 <= x < self.w and 0 <= y < self.h:
            i = (y * self.w + x) * 3
            self.buf[i:i + 3] = bytes(c)

    def rect(self, x0, y0, x1, y1, c):
        for y in range(max(0, y0), min(self.h, y1)):
            row = y * self.w
            for x in range(max(0, x0), min(self.w, x1)):
                i = (row + x) * 3
                self.buf[i:i + 3] = bytes(c)

    def hline(self, x0, x1, y, c, dash=0):
        for x in range(max(0, x0), min(self.w, x1)):
            if dash and (x // dash) % 2:
                continue
            self.px(x, y, c)

    def vline(self, x, y0, y1, c, dash=0):
        for y in range(max(0, y0), min(self.h, y1)):
            if dash and (y // dash) % 2:
                continue
            self.px(x, y, c)

    def line(self, x0, y0, x1, y1, c, width=2):
        dx, dy = abs(x1 - x0), abs(y1 - y0)
        sx = 1 if x0 < x1 else -1
        sy = 1 if y0 < y1 else -1
        err = dx - dy
        half = width // 2
        while True:
            for ox in range(-half, half + 1):
                for oy in range(-half, half + 1):
                    self.px(x0 + ox, y0 + oy, c)
            if x0 == x1 and y0 == y1:
                break
            e2 = 2 * err
            if e2 > -dy:
                err -= dy
                x0 += sx
            if e2 < dx:
                err += dx
                y0 += sy

    def write_ppm(self, path):
        with open(path, "wb") as fh:
            fh.write(b"P6\n%d %d\n255\n" % (self.w, self.h))
            fh.write(bytes(self.buf))


def _esc(text):
    """Escape text for an ffmpeg drawtext filter."""
    out = str(text)
    for a, b in (("\\", "\\\\"), (":", "\\:"), ("'", ""), ("%", "\\%"),
                 ("[", "\\["), ("]", "\\]"), (",", "\\,")):
        out = out.replace(a, b)
    return out


def _hex(c):
    return "0x%02x%02x%02x" % c


def _font_arg(path):
    """ffmpeg parses ':' as an option separator, so the drive colon in a
    Windows font path has to be escaped inside the filter string."""
    return path.replace(":", "\\:")


def _render(canvas, labels, out_path, ffmpeg):
    """PPM + a drawtext chain -> PNG."""
    tmp = os.path.splitext(out_path)[0] + "_raw.ppm"
    canvas.write_ppm(tmp)
    chain = ",".join(
        "drawtext=fontfile='%s':text='%s':x=%d:y=%d:fontsize=%d:fontcolor=%s"
        % (_font_arg(FONT), _esc(t), x, y, size, _hex(col))
        for (t, x, y, size, col) in labels) or "null"
    cmd = [ffmpeg, "-v", "error", "-i", tmp, "-vf", chain, "-y", out_path]
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=120, **_NO_WINDOW)
        if p.returncode != 0:
            return None, p.stderr.decode("utf-8", "replace")[:300]
        return out_path, None
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


# -------------------------------------------------------- amplitude profile

def amplitude_profile(session, channels, span_minutes, n_points, stride=4,
                      probe_seconds=0.5):
    """Per-channel amplitude over the recent past.

    Returns {channel: [(minutes_before_now, sd_uv), ...]}. Cheap enough to do
    every alert: measured 0.2 s for 12 channels over 60 minutes, because each
    point reads half a second and subsamples it rather than decoding
    everything in between.
    """
    recs_per_s = 1e6 / RECORD_PERIOD_US
    probe = max(1, int(probe_seconds * recs_per_s))
    out = {}
    for name, path in sorted(channels.items()):
        try:
            total = ncs.record_count(os.path.getsize(path)) - 1
        except OSError:
            continue
        hdr = ncs.read_header(path)
        abv = ncs.adbitvolts(hdr)
        span = int(span_minutes * 60 * recs_per_s)
        start = max(0, total - span)
        usable = total - start - probe
        if usable <= 0:
            continue
        step = max(probe, usable // max(1, n_points - 1))
        pts = []
        pos = start
        while pos + probe <= total:
            _ts, s = ncs.read_window(path, pos, probe)
            sub = s[::stride]
            n = len(sub)
            if n > 1:
                tot = sum(sub)
                sq = sum(v * v for v in sub)
                mean = tot / n
                sd = max(0.0, sq / n - mean * mean) ** 0.5
                mins_before = (total - pos) / recs_per_s / 60.0
                pts.append((mins_before, sd * abv * 1e6))
            pos += step
        if pts:
            out[name] = pts
    return out


def render_amplitude_plot(out_path, ffmpeg, profile, baselines, flagged,
                          span_minutes, th, title=None, exempt=()):
    """Amplitude relative to each channel's own baseline, over time.

    One axis, as a ratio: the twelve channels here span 1.3 uV to 3100 uV, so
    raw microvolts on a shared axis would be unreadable and a second axis is
    never the answer. At a ratio, every channel sits at 1.0 when healthy and
    the alert thresholds are two fixed horizontal lines.
    """
    # Channels exempt from amplitude judging are not plotted. An episodic
    # stim trace swings from 0 to 2.6x by design, and drawing it as context
    # swamps the channels the alert is actually about.
    exempt = set(exempt or ())
    profile = {k: v for k, v in profile.items() if k not in exempt}

    W, H = 1100, 580
    L, R, T, B = 68, 250, 74, 56        # margins; R leaves room for the legend
    plot_w = W - L - R
    plot_h = H - T - B
    y_lo, y_hi = 0.0, 2.6               # covers both alert thresholds

    c = Canvas(W, H)
    labels = []

    def ypix(ratio):
        r = min(max(ratio, y_lo), y_hi)
        return int(T + plot_h - (r - y_lo) / (y_hi - y_lo) * plot_h)

    def xpix(mins_before):
        frac = 1.0 - min(mins_before, span_minutes) / float(span_minutes)
        return int(L + frac * plot_w)

    # grid, recessive
    for r in (0.5, 1.0, 1.5, 2.0, 2.5):
        y = ypix(r)
        c.hline(L, L + plot_w, y, GRID)
        labels.append(("%.1f" % r, 24, y - 8, 17, MUTED))
    for m in range(0, int(span_minutes) + 1, 10):
        x = xpix(m)
        c.vline(x, T, T + plot_h, GRID)
        labels.append(("-%d" % m if m else "now", x - (14 if m else 16),
                       T + plot_h + 10, 17, MUTED))

    # the two decision lines, dashed, in a status colour
    for r, _tag in ((th.get("sd_low_ratio", 0.5), "low"),
                    (th.get("sd_high_ratio", 2.0), "high")):
        y = ypix(r)
        c.hline(L, L + plot_w, y, SERIOUS, dash=6)

    # baseline at 1.0 reads stronger than the rest of the grid
    c.hline(L, L + plot_w, ypix(1.0), SECONDARY)
    c.vline(L, T, T + plot_h, AXIS)
    c.hline(L, L + plot_w + 1, T + plot_h, AXIS)

    # context channels first, so a flagged one is never hidden under them
    order = [ch for ch in sorted(profile) if ch not in flagged] + \
            [ch for ch in sorted(profile) if ch in flagged]
    colours = {}
    slot = 0
    for ch in sorted(profile):
        if ch in flagged:
            colours[ch] = SERIES[slot % len(SERIES)]
            slot += 1
        else:
            colours[ch] = MUTED

    for ch in order:
        base = (baselines.get(ch) or {}).get("sd_uv")
        if not base:
            continue
        pts = profile[ch]
        col = colours[ch]
        width = 2 if ch in flagged else 1
        prev = None
        for mins, sd in pts:
            p = (xpix(mins), ypix(sd / base))
            if prev:
                c.line(prev[0], prev[1], p[0], p[1], col, width=width)
            prev = p

    # legend: every channel named, so identity never rests on colour alone
    lx = L + plot_w + 18
    ly = T + 4
    labels.append(("channel   base   now", lx, ly, 16, SECONDARY))
    ly += 22
    for ch in sorted(profile, key=lambda k: (k not in flagged, k)):
        base = (baselines.get(ch) or {}).get("sd_uv") or 0
        cur = profile[ch][-1][1] if profile[ch] else 0
        ratio = (cur / base) if base else 0
        col = colours[ch]
        c.rect(lx, ly + 4, lx + 14, ly + 10, col)
        ink = INK if ch in flagged else MUTED
        labels.append((ch, lx + 20, ly - 2, 16, ink))
        labels.append(("%6.1f" % base, lx + 92, ly - 2, 16, MUTED))
        labels.append(("%4.2fx" % ratio, lx + 168, ly - 2, 16, ink))
        ly += 20
        if ly > H - B:
            break

    labels.append((title or "Channel amplitude vs baseline", L, 14, 21, INK))
    labels.append(("ratio to each channel's own baseline   -   1.0 = as at "
                   "start of recording   -   dashed lines are the alert "
                   "thresholds", L, 42, 15, MUTED))
    labels.append(("minutes before now", L + plot_w // 2 - 80, H - 26, 16, SECONDARY))
    if exempt:
        labels.append(("exempt, not plotted", L + plot_w + 18, H - 44, 14, MUTED))
        labels.append((", ".join(sorted(exempt)), L + plot_w + 18, H - 26, 14, MUTED))
    return _render(c, labels, out_path, ffmpeg)


# ------------------------------------------------------------ camera frames

def extract_frame(ffmpeg, video, frame_index, out_png, width=460):
    """One real frame from a chunk, in colour.

    The checks run on a grey median frame, but a person looking at an alert
    wants the actual picture: colour and full detail make the scene
    recognisable in a way the algorithm's working image does not.
    """
    vf = r"select='eq(n\,%d)',scale=%d:-1" % (frame_index, width)
    cmd = [ffmpeg, "-v", "error", "-f", "h264", "-r", "30", "-i", video,
           "-vf", vf, "-fps_mode", "passthrough", "-frames:v", "1",
           "-y", out_png]
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=300, **_NO_WINDOW)
        return out_png if p.returncode == 0 and os.path.exists(out_png) else None
    except Exception:
        return None


def render_camera_alert(ffmpeg, out_path, before_video, after_video,
                        before_label, after_label, diff_pgm=None,
                        frame_index=4500, width=460):
    """BEFORE | AFTER (real frames) and, when given, the difference panel.

    The two photographs say what the camera is looking at now versus then;
    the difference panel says whether the change is global (the camera moved -
    the whole frame including the arena wall lights up) or local (the animal
    moved - one patch lights up and the wall stays black).
    """
    base = os.path.splitext(out_path)[0]
    tmp = []
    try:
        a = extract_frame(ffmpeg, before_video, frame_index, base + "_b.png", width)
        b = extract_frame(ffmpeg, after_video, frame_index, base + "_a.png", width)
        if not a or not b:
            return None, "could not extract frames"
        tmp += [a, b]

        inputs = ["-i", a, "-i", b]
        n = 2
        if diff_pgm and os.path.exists(diff_pgm):
            inputs += ["-i", diff_pgm]
            n = 3
        pad = ("[0:v]scale=%d:-1,pad=iw:ih+30:0:30:color=white[a];"
               "[1:v]scale=%d:-1,pad=iw:ih+30:0:30:color=white[b];" % (width, width))
        if n == 3:
            pad += ("[2:v]scale=%d:-1,format=rgb24,pad=iw:ih+30:0:30:color=white[c];"
                    "[a][b][c]hstack=inputs=3[v]" % width)
        else:
            pad += "[a][b]hstack=inputs=2[v]"

        texts = [(before_label, 8, 6), (after_label, width + 8, 6)]
        if n == 3:
            texts.append(("difference x4", 2 * width + 8, 6))
        draw = ",".join(
            "drawtext=fontfile='%s':text='%s':x=%d:y=%d:fontsize=17:fontcolor=%s"
            % (_font_arg(FONT), _esc(t), x, y, _hex(INK)) for (t, x, y) in texts)

        cmd = [ffmpeg, "-v", "error"] + inputs + [
            "-filter_complex", pad + ";[v]" + draw + "[out]",
            "-map", "[out]", "-frames:v", "1", "-y", out_path]
        p = subprocess.run(cmd, capture_output=True, timeout=300, **_NO_WINDOW)
        if p.returncode != 0:
            return None, p.stderr.decode("utf-8", "replace")[:300]
        return out_path, None
    finally:
        for f in tmp:
            try:
                os.remove(f)
            except OSError:
                pass
