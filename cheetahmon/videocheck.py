"""Static-scene analysis of .h264 chunks, to catch camera bumps and occlusion.

Approach, and why:

The animal is often asleep. Over a 5-minute chunk it may not move at all, so
a median frame does NOT reliably erase it - the sleeping mouse becomes part
of the "static scene". A naive whole-frame difference would therefore fire
every time the animal finally moves.

Two signals separate a real camera fault from normal behaviour:

  * a camera BUMP translates the whole image coherently -> estimate a global
    shift and alarm on its magnitude, not on raw pixel difference;
  * OCCLUSION (something covering the lens) collapses contrast and changes
    brightness over a large area of the static background.

Both are measured on the bucket wall / rim region rather than the floor,
because the animal, the bedding and the nesting material all live on the
floor and legitimately change, while the wall should never move.

Needs ffmpeg for decoding; everything else is stdlib.
"""
import os
import subprocess

# Launched from a windowless parent (pythonw under the Scheduled Task), each
# ffmpeg call would otherwise open its own console for as long as it decodes -
# an unexplained black window appearing every few minutes, which is both
# distracting and a fair thing for a colleague to find suspicious.
CREATE_NO_WINDOW = 0x08000000
_NO_WINDOW = {"creationflags": CREATE_NO_WINDOW} if os.name == "nt" else {}


def probe_size(ffprobe, path):
    out = subprocess.run(
        [ffprobe, "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height", "-of", "csv=p=0:s=x", path],
        capture_output=True, text=True, timeout=120, **_NO_WINDOW)
    try:
        w, h = out.stdout.strip().split("x")[:2]
        return int(w), int(h)
    except (ValueError, IndexError):
        return None, None


def sample_gray(ffmpeg, path, n_frames, total_frames, width, height, timeout=300):
    """Decode every Nth frame as downscaled 8-bit gray. Returns list of bytes."""
    step = max(1, total_frames // max(1, n_frames))
    vf = "select='not(mod(n\\,%d))',scale=%d:%d" % (step, width, height)
    cmd = [ffmpeg, "-v", "error", "-f", "h264", "-r", "30", "-i", path,
           "-vf", vf, "-fps_mode", "passthrough",
           "-f", "rawvideo", "-pix_fmt", "gray", "-"]
    p = subprocess.run(cmd, capture_output=True, timeout=timeout, **_NO_WINDOW)
    if p.returncode != 0:
        raise RuntimeError("ffmpeg failed: %s" % p.stderr.decode("utf-8", "replace")[:300])
    size = width * height
    raw = p.stdout
    return [raw[i:i + size] for i in range(0, len(raw) - size + 1, size)]


def median_frame(frames):
    """Per-pixel median across sampled frames -> the static scene."""
    if not frames:
        return None
    n, size = len(frames), len(frames[0])
    mid = n // 2
    out = bytearray(size)
    for i in range(size):
        col = sorted(f[i] for f in frames)
        out[i] = col[mid]
    return bytes(out)


def temporal_sd(frames):
    """Per-pixel SD over the sampled frames.

    Low SD means that pixel held still for the whole chunk: wall, rim, rod.
    High SD means it legitimately changes: bedding the animal disturbs, the
    animal itself when awake, nesting material. Only the stable pixels are
    worth asking "has the camera moved?" about.
    """
    if not frames:
        return None
    n, size = len(frames), len(frames[0])
    out = bytearray(size)
    for i in range(size):
        total = 0
        sq = 0
        for f in frames:
            v = f[i]
            total += v
            sq += v * v
        mean = total / n
        sd = max(0.0, sq / n - mean * mean) ** 0.5
        out[i] = 255 if sd > 255 else int(sd)
    return bytes(out)


def gradient(img, w, h):
    """Forward-difference edge magnitude; structure, not absolute brightness."""
    g = bytearray(w * h)
    for y in range(h - 1):
        row = y * w
        for x in range(w - 1):
            i = row + x
            d = abs(img[i + 1] - img[i]) + abs(img[i + w] - img[i])
            g[i] = 255 if d > 255 else d
    return bytes(g)


def find_arena(tsd, w, h, cfg):
    """Locate the arena floor: the region where things legitimately change.

    Everything that moves on its own lives inside the arena - bedding, the
    animal, the rotor, and the floor progressively exposed as bedding is
    pushed aside. None of it says anything about whether the camera moved,
    and a slowly spreading patch of bare floor drags the alignment estimate
    with it. Excluding the arena leaves the wall and rim, which only move if
    the camera does.

    Fitted from where the reference chunk showed motion, so it needs no
    hand-measured geometry and follows the cage if it is repositioned.
    Returns (cx, cy, radius) or None.
    """
    vcfg = cfg["camera"]["video"]
    if not vcfg.get("exclude_arena", True):
        return None
    order = sorted(tsd)
    cut = order[int(len(order) * vcfg.get("arena_motion_percentile", 0.70))]
    pts = [(i % w, i // w) for i in range(w * h) if tsd[i] > cut]
    if len(pts) < vcfg.get("arena_min_pixels", 200):
        return None
    cx = sum(p[0] for p in pts) / float(len(pts))
    cy = sum(p[1] for p in pts) / float(len(pts))
    d = sorted(((p[0] - cx) ** 2 + (p[1] - cy) ** 2) ** 0.5 for p in pts)
    r = d[int(len(d) * vcfg.get("arena_radius_quantile", 0.90))]
    return cx, cy, r * vcfg.get("arena_margin", 1.0)


def build_wall_mask(img, tsd, w, h, cfg):
    """Pixels worth watching, derived from the reference chunk then frozen.

      1 = smooth wall   - low texture and temporally still. Its brightness
                          falling off a cliff means the lens got covered.
      2 = stable edge   - strong structure (bucket rim, rod) that also held
                          still. These carry the position information a bump
                          would disturb.

    Brightness deliberately plays no part in choosing the wall: measured on
    this rig the pale wall and the green bedding land at nearly the same
    grey level, so texture - not brightness - is what separates them.
    Temporal stability then drops bedding the animal disturbs.
    """
    vcfg = cfg["camera"]["video"]
    grad = gradient(img, w, h)

    gvals = sorted(grad)
    smooth_cut = gvals[int(len(gvals) * vcfg["wall_smoothness_percentile"])]
    edge_cut = gvals[int(len(gvals) * vcfg["edge_percentile"])]
    svals = sorted(tsd)
    stable_cut = max(vcfg["min_stable_sd"],
                     svals[int(len(svals) * vcfg["stability_percentile"])])

    mask = bytearray(w * h)
    for i in range(w * h):
        if tsd[i] > stable_cut:
            continue                  # it moves on its own; not evidence
        if grad[i] <= smooth_cut:
            mask[i] = 1
        elif grad[i] >= edge_cut:
            mask[i] = 2

    # A sleeping animal is smooth and, while it sleeps, perfectly stable, so
    # it passes both tests above and lands in the wall class - and then every
    # later chunk where it has moved looks like a change. It is however much
    # darker than the wall, so drop candidates far below the wall's own
    # typical brightness. (Brightness is useless for *finding* the wall here,
    # but fine for rejecting something this far outside its range.)
    cand = [img[i] for i in range(w * h) if mask[i] == 1]
    if cand:
        cand.sort()
        wall_level = cand[len(cand) // 2]
        floor = wall_level * vcfg["wall_brightness_floor_ratio"]
        ceil = wall_level * vcfg["wall_brightness_ceil_ratio"]
        dark_edges = []
        for i in range(w * h):
            if mask[i] == 1 and not (floor <= img[i] <= ceil):
                mask[i] = 0
            # Dark edges usually belong to things that move on their own - the
            # animal's outline, the black tether - and would masquerade as
            # scene change the moment they shift.
            elif mask[i] == 2 and img[i] < floor:
                dark_edges.append(i)

        # ...but only drop them while plenty of bright structure remains to
        # track. On a rig whose landmarks happen to be dark, discarding them
        # would leave too few reference points and blind the shift estimate,
        # so in that case keep them and accept the extra noise.
        kept = sum(1 for m in mask if m == 2) - len(dark_edges)
        if kept >= vcfg["min_edge_pixels"]:
            for i in dark_edges:
                mask[i] = 0

    # Erode the wall class only. Scattered single pixels out in the bedding
    # pass the smooth-and-stable test by luck, and bedding shifts when the
    # animal digs - keeping only pixels inside a solid neighbourhood leaves
    # the actual wall and drops the speckle. Edges stay untouched: they are
    # one pixel wide by nature and erosion would erase them.
    need = vcfg["wall_erode_neighbours"]
    eroded = bytearray(mask)
    for y in range(1, h - 1):
        for x in range(1, w - 1):
            i = y * w + x
            if mask[i] != 1:
                continue
            k = 0
            for dy in (-w, 0, w):
                for dx in (-1, 0, 1):
                    if dy == 0 and dx == 0:
                        continue
                    if mask[i + dy + dx] == 1:
                        k += 1
            if k < need:
                eroded[i] = 0
    # Border pixels have no full neighbourhood; drop them from the wall class.
    for x in range(w):
        if eroded[x] == 1:
            eroded[x] = 0
        if eroded[(h - 1) * w + x] == 1:
            eroded[(h - 1) * w + x] = 0
    for y in range(h):
        if eroded[y * w] == 1:
            eroded[y * w] = 0
        if eroded[y * w + w - 1] == 1:
            eroded[y * w + w - 1] = 0

    # Drop everything inside the arena, whichever class it landed in.
    arena = find_arena(tsd, w, h, cfg)
    if arena:
        cx, cy, r = arena
        r2 = r * r
        for i in range(w * h):
            dx = (i % w) - cx
            dy = (i // w) - cy
            if dx * dx + dy * dy <= r2:
                eroded[i] = 0
    return bytes(eroded)


def masked_stats(img, mask, want):
    n = 0
    total = 0
    sq = 0
    for i, m in enumerate(mask):
        if m == want:
            v = img[i]
            n += 1
            total += v
            sq += v * v
    if n == 0:
        return 0, 0.0, 0.0
    mean = total / n
    var = max(0.0, sq / n - mean * mean)
    return n, mean, var ** 0.5


def best_shift(ref, cur, w, h, max_shift, weight=None):
    """Global translation between two static frames, by minimising mean
    absolute difference over a coarse search. Mean-normalised first so a
    lighting change cannot masquerade as motion.

    Returns (dx, dy, score_at_best, score_at_zero).
    """
    rm = sum(ref) / len(ref)
    cm = sum(cur) / len(cur)
    best = None
    zero = None
    for dy in range(-max_shift, max_shift + 1):
        for dx in range(-max_shift, max_shift + 1):
            total = 0.0
            n = 0
            for y in range(max_shift, h - max_shift, 2):      # stride 2: 4x cheaper
                ry = y * w
                cy = (y + dy) * w
                for x in range(max_shift, w - max_shift, 2):
                    if weight is not None and not weight[ry + x]:
                        continue
                    total += abs((ref[ry + x] - rm) - (cur[cy + x + dx] - cm))
                    n += 1
            if n == 0:
                continue
            score = total / n
            if dx == 0 and dy == 0:
                zero = score
            if best is None or score < best[2]:
                best = (dx, dy, score)
    if best is None:
        return 0, 0, 0.0, 0.0
    return best[0], best[1], best[2], (zero if zero is not None else best[2])


def consensus_shift(ref, cur, w, h, mask, max_shift, tile=30, min_tile_px=120):
    """Estimate the shift independently per tile and see whether they agree.

    A camera that moved translates every part of the scene by the same
    amount. So the test for "did it move" is not how big the estimate is but
    whether independent regions produce the *same* estimate.

    This matters because the wall is low in texture: matching it is
    ill-conditioned, and a single whole-mask estimate happily returns a
    confident-looking number that is really an average of unrelated local
    minima. Measured on a camera that had not moved, tiles returned
    (-3,+6), (+6,-6), (-1,+6), (+1,+6) - no translation explains that. On an
    injected shift, 8-9 of 10 tiles agreed and the median recovered the
    applied value exactly.

    Returns (dx, dy, agreement, n_tiles) with agreement in 0..1.
    """
    tiles = []
    for ty in range(0, h, tile):
        for tx in range(0, w, tile):
            wgt = bytearray(w * h)
            n = 0
            for i in range(w * h):
                if mask[i] and tx <= i % w < tx + tile and ty <= i // w < ty + tile:
                    wgt[i] = 1
                    n += 1
            if n >= min_tile_px:
                tiles.append(bytes(wgt))
    if len(tiles) < 3:
        return 0, 0, 0.0, len(tiles)

    est = [best_shift(ref, cur, w, h, max_shift, weight=t)[:2] for t in tiles]
    dxs = sorted(e[0] for e in est)
    dys = sorted(e[1] for e in est)
    mx, my = dxs[len(dxs) // 2], dys[len(dys) // 2]
    agree = sum(1 for e in est if abs(e[0] - mx) <= 1 and abs(e[1] - my) <= 1)
    return mx, my, agree / float(len(est)), len(est)


def masked_sad(ref, cur, weight):
    """Mean absolute difference at zero offset over the weighted pixels.

    Mean-normalised first, so a uniform brightness change does not read as
    structural change. No shift search: this answers "did this region change",
    which is separate from "did the camera move".
    """
    rm = sum(ref) / len(ref)
    cm = sum(cur) / len(cur)
    total = 0.0
    n = 0
    for i, w in enumerate(weight):
        if not w:
            continue
        total += abs((ref[i] - rm) - (cur[i] - cm))
        n += 1
    return (total / n) if n else 0.0


def render_alert_image(ffmpeg, out_path, w, h, ref, cur, amplify=4, scale_w=1260):
    """Three panels - reference, now, and amplified difference - as one PNG.

    Attached to camera alerts so they can be judged from a phone. The whole
    question on receiving one is "has the camera moved, or is that just the
    animal?", and the difference panel answers it at a glance: a bump lights
    up the whole frame including the arena wall, while an animal moving
    lights up one patch and leaves the wall black.
    """
    diff = bytearray(w * h)
    for i in range(w * h):
        d = abs(ref[i] - cur[i]) * amplify
        diff[i] = 255 if d > 255 else d

    tmp = []
    try:
        base = os.path.splitext(out_path)[0]
        for name, img in (("_ref", ref), ("_cur", cur), ("_diff", bytes(diff))):
            p = base + name + ".pgm"
            write_pgm(p, img, w, h)
            tmp.append(p)
        cmd = [ffmpeg, "-v", "error",
               "-i", tmp[0], "-i", tmp[1], "-i", tmp[2],
               "-filter_complex",
               "[0:v][1:v][2:v]hstack=inputs=3,scale=%d:-1" % scale_w,
               "-y", out_path]
        p = subprocess.run(cmd, capture_output=True, timeout=120, **_NO_WINDOW)
        if p.returncode != 0 or not os.path.exists(out_path):
            return None
        return out_path
    except Exception:
        return None
    finally:
        for p in tmp:
            try:
                os.remove(p)
            except OSError:
                pass


def write_pgm(path, img, w, h):
    """Debug dump - viewable, and no image library needed."""
    with open(path, "wb") as fh:
        fh.write(b"P5\n%d %d\n255\n" % (w, h))
        fh.write(bytes(img))
