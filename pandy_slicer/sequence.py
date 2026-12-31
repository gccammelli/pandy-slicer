"""Checks sliced G-code, on its own and without trusting the slicer, for moves that would drive the toolhead into
what it has already printed: the same check as Pandy's (SequenceGcode.kt in the Pandy app), so a file sliced here and
sent straight to the printer is held to it too.

It follows every move and keeps, per object (the "start printing object" labels), the outline of the material laid at
each height on the plate. A move with the nozzle tip at height z must stay clear of all material above z:
- by the bare nozzle's width (4 mm, less for material only just above the tip, as the nozzle tapers), for material up
  to nozzle_height above it;
- by the toolhead's reach (extruder_clearance_max_radius) for material higher than that;
- in Y by extruder_clearance_dist_to_rod for material higher than the gantry rod, which spans the whole bed;
- entirely, for material higher than the top of the toolhead (extruder_clearance_height_to_lid).
Commands the printer carries out with moves of its own (a tool change, homing, probing, a scan, anything not known to
stay put) must find nothing above the nozzle anywhere. The printer's start sequence is the printer maker's: its moves
are not checked, and its purge lines count only where they are taller than 1 mm.

Printing by layer passes trivially; printing by object passes when the objects are far enough apart, short enough and
travelled between high enough. Clearances are the file's own, made no less safe by the table of Bambu printers.
Standard library only.
"""
import bisect
import json
import math
import re

# Bambu Studio 2.8's machine presets, by printer_model: reach, height to rod, height to lid, distance to rod, nozzle
# height, printable height (mm).
KNOWN = {
    "Bambu Lab X1 Carbon": (68, 34, 90, 33, 4.2, 250), "Bambu Lab X1": (68, 34, 90, 33, 4.2, 250),
    "Bambu Lab X1E": (68, 34, 90, 33, 4.2, 250), "Bambu Lab P1S": (68, 34, 90, 33, 4.2, 250),
    "Bambu Lab P1P": (68, 34, 90, 33, 4.2, 250), "Bambu Lab P2S": (72, 32.5, 141.5, 36.5, 4.2, 256),
    "Bambu Lab A1": (73, 25, 256, 56.5, 4.76, 256), "Bambu Lab A1 mini": (73, 25, 180, 56.5, 4.76, 180),
    "Bambu Lab A2L": (73, 25, 325, 56.5, 4.76, 325), "Bambu Lab H2D": (96, 47.4, 201, 50, 4, 325),
    "Bambu Lab H2D Pro": (96, 47.4, 201, 50, 4, 325), "Bambu Lab H2C": (96, 47.4, 201, 50, 4, 325),
    "Bambu Lab H2S": (81, 33, 187, 56, 4, 340), "Bambu Lab X2D": (60, 32.8, 133, 33, 4, 261),
}
KEYS = ("extruder_clearance_max_radius", "extruder_clearance_height_to_rod", "extruder_clearance_height_to_lid",
        "extruder_clearance_dist_to_rod", "nozzle_height", "printable_height")
# For each value, which way is safer: a wider reach and rod distance, lower heights.
SAFER = (max, min, min, max, min, min)
# A printer not in the table: the widest reach and lowest limits of them all.
CAUTIOUS = tuple(f(v[i] for v in KNOWN.values()) for i, f in enumerate(SAFER))

NOZZLE_RADIUS = 4.0   # Bambu Studio's MAX_OUTER_NOZZLE_RADIUS
LEVEL = 0.05          # material this little above the nozzle tip is the layer it is printing
SLACK = 3.0           # Bambu Studio's own moves stray this far outside an object's outline (spiral lift, wipes)
NOZZLE_SLACK = 0.5
PURGE_HEIGHT = 1.0
MAX_HOP = 5.0         # the highest Z hop either slicer allows
MAX_PROBLEMS = 5
START = "start"
# The nozzle's taper: (height above the tip, radius there, allowance), up to its full width.
TAPER = ((LEVEL, 0.6, 0.05), (0.25, 1.0, 0.05), (0.5, 1.5, 0.1), (1.0, 2.5, 0.25), (1.75, NOZZLE_RADIUS, NOZZLE_SLACK))
# Commands known to move nothing (settings, temperatures, fans, waits, the camera, labels, conditionals).
STAY = {
    "G4", "G21", "G29.1", "G29.2", "G90", "G91", "G392",
    "M17", "M18", "M73", "M73.2", "M82", "M83", "M84", "M104", "M105", "M106", "M107", "M109", "M140", "M141", "M142",
    "M190", "M191", "M201", "M201.2", "M203", "M204", "M205", "M220", "M221", "M400", "M412", "M500", "M620", "M620.11",
    "M621", "M622.1", "M624", "M625", "M628", "M629", "M900", "M960", "M971", "M975", "M981", "M991",
    "M993", "M1002", "M1003", "M1004", "M1006", "M1007", "M211",
}
# Commands that drive the nozzle down onto the bed (G38 probes, as G380 does: no slicer writes it).
TO_BED = {"G28", "G29", "G38", "G38.2", "G38.3", "G38.4", "G38.5", "G380"}
# The one printer whose maker's end code uses G380 to move away from the finished print. G380 is a move in Z that stops
# when it meets something; everywhere else it is part of the start sequence, where it also goes down.
G380_AWAY = "Bambu Lab P3C"
# That move exactly as Bambu Studio writes it; the group is the height.
AWAY = re.compile(r"\s*G380 S2 Z([0-9]{1,3}(?:\.[0-9]+)?) F900 P15000\s*")
# Commands that shift the coordinates of later moves (G29.1 is Bambu's Z trim, set in the start sequence).
OFFSET = {"G10", "G29.1", "G52", "G53", "M206", "M290"}
# Commands whose words each need a number: without one, printers may read a 0 or nothing.
NUMBERED = {"G0", "G1", "G2", "G3", "G92"}
# For lines without spaces between the words: see look().
GLUED_NUMBER = re.compile("[Nn][0-9]*")
GLUED_MODE = re.compile("([GgMm])([0-9]+)")
G_COMMAND = re.compile("[Gg]([0-9]+)")
HIDDEN = re.compile("(?<=[0-9.])[GgMm][0-9]")
SIGNED = re.compile("[GMTN][-+.]")
ANY_MATERIAL = re.compile("[Ee][-+.0-9]")
# Not within a name ("temperature-5").
MATERIAL = re.compile(r"(?<![^\W\d])[XYZIJKRFE]*E[-+.0-9]|(?<=[ 0-9])E(?= |$)", re.IGNORECASE)
# Commands that change how all later moves are read: the plane of arcs, inches, absolute or relative.
MODES = {"G17", "G18", "G19", "G20", "G21", "G90", "G91", "M82", "M83"}
# The M commands coordinates are read from; their words are checked like a G command's.
M_WITH_AXES = {"M206", "M290", "M620.1"}
# The printers whose prime tower Bambu Studio scrapes with the side of the nozzle (Walker.scraping).
SIDE_SCRAPE = {"Bambu Lab P3C", "Bambu Lab H3C"}
SCRAPE_DEPTH = 1.5    # how far such a scrape dips, and over what distance it rises again, in Bambu Studio's settings
SCRAPE_LENGTH = 2.0
ROUNDING = 0.002      # of the coordinates in the file: the same place can be written 0.001 mm apart
# How far the scrape's way down and up stays from the middle of the tower's lines, and its way out (Walker.beside).
WAY_UP = 0.1
WAY_OUT = 1.0
NEARBY = 10.0         # how far the next line may begin from filament laid on the spot that belongs to it
HUGE = 1e9            # beyond any place, length or speed a slicer writes
FAR = 1000.0          # past any plate
ASTRAY = 1e6          # further than any move goes: from here on numbers are too coarse to cut a line to the plate
DURING_SCRAPE = {"G1", "M73", "M106", "M204"}  # may fall into a scrape: the acceleration, the progress and a fan
# The printer that changes filament from the plate's very edge (Walker.follow_change).
PURGE_AT_EDGE = "Bambu Lab A1 mini"
# Why the height isn't known, as said where material is laid from it.
MOVED = ("material is laid from a height Pandy does not know (after homing, a G380, a move that may be a relative one, "
         "or a line not written as slicers write it).")
SKIPPABLE = ("the height is named only in a part of the file the printer may skip. If it is skipped, the nozzle prints "
             "at the wrong height.")
SMOOTH = ("the height is named only in a part of the file the printer may skip, such as the smooth time-lapse. If it is "
          "skipped, the nozzle prints too low. Slice again with the traditional time-lapse, or with a Z hop and "
          "retraction on every layer.")


# ---- plane geometry: convex hulls as lists of (x, y), counter-clockwise ----

def cross(o, a, b):
    return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])


def hull(points):
    pts = sorted(set(p for p in points if math.isfinite(p[0]) and math.isfinite(p[1])))
    if len(pts) < 3:
        return pts
    out = []
    for seq in (pts, pts[::-1]):
        start = len(out)
        for p in seq:
            while len(out) >= start + 2 and cross(out[-2], out[-1], p) <= 0:
                out.pop()
            out.append(p)
        out.pop()
    return out


def point_segment(p, a, b):
    dx, dy = b[0] - a[0], b[1] - a[1]
    l2 = dx * dx + dy * dy
    if l2 == 0:
        return math.hypot(p[0] - a[0], p[1] - a[1])
    t = max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / l2))
    return math.hypot(p[0] - a[0] - t * dx, p[1] - a[1] - t * dy)


def segments_intersect(a, b, c, d):
    d1, d2, d3, d4 = cross(c, d, a), cross(c, d, b), cross(a, b, c), cross(a, b, d)
    if ((d1 > 0 > d2) or (d1 < 0 < d2)) and ((d3 > 0 > d4) or (d3 < 0 < d4)):
        return True

    def on(p, q, r):
        return min(p[0], q[0]) <= r[0] <= max(p[0], q[0]) and min(p[1], q[1]) <= r[1] <= max(p[1], q[1])
    return (d1 == 0 and on(c, d, a)) or (d2 == 0 and on(c, d, b)) or (d3 == 0 and on(a, b, c)) or (d4 == 0 and on(a, b, d))


def segment_segment(a, b, c, d):
    if segments_intersect(a, b, c, d):
        return 0.0
    return min(point_segment(a, c, d), point_segment(b, c, d), point_segment(c, a, b), point_segment(d, a, b))


def inside(p, h):
    if len(h) < 3:
        return False
    return all(cross(h[i], h[(i + 1) % len(h)], p) >= 0 for i in range(len(h)))


def segment_hull(a, b, h):
    if not h:
        return math.inf
    if len(h) == 1:
        return point_segment(h[0], a, b)
    if len(h) == 2:
        return segment_segment(a, b, h[0], h[1])
    if inside(a, h) or inside(b, h):
        return 0.0
    return min(segment_segment(a, b, h[i], h[(i + 1) % len(h)]) for i in range(len(h)))


def path_distance(path, h):
    if len(path) == 1:
        return segment_hull(path[0], path[0], h)
    best = math.inf
    for k in range(len(path) - 1):
        best = min(best, segment_hull(path[k], path[k + 1], h))
        if best == 0:
            break
    return best


# ---- settings ----

def config(gcode: str) -> dict:
    """'; key = value' lines: the config block when there is one, otherwise the whole file."""
    start = gcode.find("; CONFIG_BLOCK_START")
    start = 0 if start < 0 else start
    end = gcode.find("; CONFIG_BLOCK_END", start)
    end = len(gcode) if end < 0 else end
    out = {}
    for m in re.finditer(r"^; ([^=\n]+?) = (.*)$", gcode[start:end], re.M):
        out.setdefault(m.group(1).strip(TRIMMED), m.group(2).strip(TRIMMED))
    return out


SPACES = " \t\n\x0b\x0c\r\x1c\x1d\x1e\x1f"
# What the app trims from a comment: every space but U+0085, which it takes for a character.
TRIMMED = "".join(c for c in map(chr, range(0x3001)) if c.isspace() and c != "\x85")
# What a command as slicers write it doesn't have: anything but printable ASCII and tabs.
CHECKSUM = re.compile(r"[0-9]+[ \t]*")  # what follows the "*" of a line number's checksum
FOREIGN = re.compile(r"[^\t -~]")
DECIMAL = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")


def number_of(text):
    """The number in text as the app reads one, or None: float() also takes "1_000", "inf" and digits of other scripts."""
    text = text.strip(SPACES)
    value = float(text) if DECIMAL.fullmatch(text) else math.inf
    return value if math.isfinite(value) else None


def printer_model(values: dict):
    """printer_model, or for a file sliced from a user preset, the system printer it inherits from."""
    model = values.get("printer_model", "").strip(TRIMMED).strip('"')
    if model:
        return model
    machine = values.get("inherits_group", "").split(";")[-1].strip(TRIMMED).strip('"')
    m = re.match(r"^(.*?) [0-9.]+ nozzle$", machine)
    return m.group(1) if m and (m.group(1) in KNOWN or m.group(1) in SIDE_SCRAPE) else None


def clearance(values: dict):
    """(reach, rod height, lid height, rod distance, nozzle height, printable height): the file's values made no less
    safe by the table (or the most cautious entry, for a printer not in it)."""
    base = KNOWN.get(printer_model(values) or "", CAUTIOUS)

    def value(key):
        v = number_of(re.split(r"[,;]", values.get(key, ""))[0])
        return v if v is not None and math.isfinite(v) and v > 0 else None
    out = []
    for key, b, safer in zip(KEYS, base, SAFER):
        v = value(key)
        if key == "extruder_clearance_max_radius":
            # OrcaSlicer writes the reach as extruder_clearance_radius (Bambu Studio's of that name is smaller).
            v = max([x for x in (v, value("extruder_clearance_radius")) if x is not None], default=None)
        out.append(safer(b, v) if v is not None else b)
    return tuple(out)


def hop(values: dict):
    """How far down a block that the printer may skip may move the nozzle without the height being lost: the file's
    highest Z hop, and nothing if it names none. OrcaSlicer's smooth time-lapse block ends a hop, and the prime tower goes
    on without naming the height: if the printer skips the block, one short pass is laid that far up."""
    def numbers(key):
        out = []
        for v in values[key].split(",") if key in values else []:
            n = number_of(v.strip(TRIMMED).strip('"'))
            out.append(n if n is not None and math.isfinite(n) else None)
        return out
    printer = max((n for n in numbers("z_hop") if n is not None), default=0.0)
    # A filament's own hop replaces the printer's; "nil" is a filament without its own.
    return max(0.0, min(MAX_HOP, max((printer if n is None else n for n in numbers("filament_z_hop")), default=printer)))


def printable_area(values: dict):
    """The plate's bounds; any point that is not two finite numbers makes the area unknown, and the plane the plate."""
    pts = []
    for p in values.get("printable_area", "").split(","):
        x, y = map(number_of, xy) if len(xy := p.strip(TRIMMED).split("x")) == 2 else (None, None)
        if x is None or y is None or not (math.isfinite(x) and math.isfinite(y)):
            return (-1e9, -1e9, 1e9, 1e9)
        pts.append((x, y))
    if len(pts) < 3:
        return (-1e9, -1e9, 1e9, 1e9)
    return (min(p[0] for p in pts), min(p[1] for p in pts), max(p[0] for p in pts), max(p[1] for p in pts))


# ---- the walk ----

class Bucket:
    def __init__(self, label):
        self.label = label
        self.layers = {}
        self.compacted = {}
        self.max_top = -math.inf
        self.box = [math.inf, -math.inf, math.inf, -math.inf]
        self.dirty = False
        # suffix[i] is the outline of layer i and all above it, right from lowest up: a tall print has a thousand layers
        # below, which nothing asks for.
        self.keys, self.tops, self.suffix, self.lowest = [], [], [], 0

    def add(self, top, p):
        key = round(top * 1000) if math.isfinite(top) else 0
        lst = self.layers.setdefault(key, [])
        lst.append(p)
        if len(lst) > self.compacted.get(key, 0) + 256:
            h = hull(lst)
            lst[:] = h
            self.compacted[key] = len(h)
        self.max_top = max(self.max_top, top)
        b = self.box
        b[0], b[1], b[2], b[3] = min(b[0], p[0]), max(b[1], p[0]), min(b[2], p[1]), max(b[3], p[1])
        self.dirty = True

    def above(self, z):
        """The outline of everything here whose top is above z."""
        if self.dirty:
            if len(self.tops) != len(self.layers):
                self.keys = sorted(self.layers)
                self.tops = [k / 1000 for k in self.keys]
                self.suffix = [[]] * len(self.keys)
            self.lowest = len(self.keys)
            self.dirty = False
        lo = bisect.bisect_right(self.tops, z)
        while self.lowest > lo:
            above = self.suffix[self.lowest] if self.lowest < len(self.keys) else []
            self.lowest -= 1
            self.suffix[self.lowest] = hull(above + self.layers[self.keys[self.lowest]])
        return self.suffix[lo] if lo < len(self.tops) else []


def mm(v):
    if math.isnan(v):
        return "NaN mm"
    if math.isinf(v):  # as the app writes it
        return "9223372036854775807 mm" if v > 0 else "-9223372036854775808 mm"
    v = round(v * 10) / 10
    return f"{int(v)} mm" if v == int(v) else f"{v} mm"


def ordinal(n):
    return f"{n}" + ("th" if n % 100 in (11, 12, 13) else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th"))


# A number as slicers write it: "10", "-.4" or "30.", not "3e1" or "1,5".
NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)")
# A command as they write it: "G1", "M620.1", "T65535".
COMMAND = re.compile(r"[GMT][0-9]+(?:\.[0-9]+)?")


class Block:
    """M622 J... M623: a block the printer runs or skips as it decides at print time (the time-lapse's move to the chute,
    calibrations), with the height and the modes it began with. Moves in it may not happen, so afterwards where the head
    is is not known: in X and Y if the block moved it there, and in Z at the lower of before and after if it moved in Z.
    Blocks nest, and each may be run or skipped on its own."""
    def __init__(self, w):
        self.z0, self.abs0, self.e_abs0, self.xy0 = w.z, w.absolute, w.e_absolute, w.xy_plane
        self.xy = self.height = self.e = False


class Heights:
    """How high the plate is laid, square by square of 1 mm: enough to tell that the nozzle stays clear of something, and
    small however large the print is."""
    def __init__(self, x0, y0, x1, y1):
        self.x0, self.y0 = x0, y0
        self.w, self.h = int(x1 - x0) + 1, int(y1 - y0) + 1
        self.tops = [-math.inf] * (self.w * self.h)
        # Whether a line went so far that it can't be told where it crosses the plate; no slicer writes one.
        self.astray = False

    def add(self, a, b, top):
        if not all(abs(v) <= ASTRAY for v in (*a, *b)):  # also what is no number
            self.astray = True
            return
        # Only the part on the plate, however far the line goes: from the share start of it to end.
        start, end = 0.0, 1.0
        for p, d, size in ((a[0] - self.x0, b[0] - a[0], self.w), (a[1] - self.y0, b[1] - a[1], self.h)):
            if d == 0:
                if not 0 <= p <= size:
                    return
                continue
            start, end = max(start, min(-p / d, (size - p) / d)), min(end, max(-p / d, (size - p) / d))
        if start > end:
            return
        n = math.ceil(math.hypot(b[0] - a[0], b[1] - a[1]) * (end - start) * 2)
        for k in range(n + 1):
            f = start + (end - start) * k / n if n else start
            # Rounding can put the ends of the cut a hair past the plate: they count to its last square.
            i = min(max(math.floor(a[0] + (b[0] - a[0]) * f - self.x0), 0), self.w - 1)
            j = min(max(math.floor(a[1] + (b[1] - a[1]) * f - self.y0), 0), self.h - 1)
            if self.tops[j * self.w + i] < top + 0.001:
                self.tops[j * self.w + i] = top + 0.001

    def clear(self, a, b, z):
        """Whether the nozzle, moved from a to b with its tip at z, stays as far from everything as its taper asks."""
        if self.astray or not all(map(math.isfinite, (*a, *b))):
            return False
        reach = TAPER[-1][1] + 1
        rows = range(max(0, math.floor(min(a[1], b[1]) - reach - self.y0)), min(self.h - 1, math.floor(max(a[1], b[1]) + reach - self.y0)) + 1)
        columns = range(max(0, math.floor(min(a[0], b[0]) - reach - self.x0)), min(self.w - 1, math.floor(max(a[0], b[0]) + reach - self.x0)) + 1)
        for j in rows:
            for i in columns:
                top = self.tops[j * self.w + i]
                if top > z:
                    # From the middle of the square to its corner, and what lies between two steps of add.
                    d = point_segment((self.x0 + i + 0.5, self.y0 + j + 0.5), a, b) - 1.0
                    if any(top > z + up and d < r - allow for up, r, allow in TAPER):
                        return False
        return True


class Scrape:
    """A scrape of the prime tower with the nozzle's side, begun at this place. problem: what its dip is refused for if
    it doesn't end as one."""
    def __init__(self, x0, y0, z0):
        self.x0, self.y0, self.z0 = x0, y0, z0
        self.dipped, self.low, self.problem = False, z0, None


class Walker:
    def __init__(self, values):
        self.c = clearance(values)
        self.area = printable_area(values)
        self.model = printer_model(values)
        self.hop = hop(values)
        self.smooth = values.get("timelapse_type") == "1"
        self.scrapes = self.model in SIDE_SCRAPE and values.get("prime_tower_side_scrape") == "1"
        # Without the plate's size, or with an odd one, there is no telling what a scrape comes near.
        self.scrapes = self.scrapes and 0 <= self.area[2] - self.area[0] < FAR and 0 <= self.area[3] - self.area[1] < FAR
        # Whether the slicer has said that it lays the prime tower; the lines of it a scrape can reach (from, to, top); all
        # else without a label; and what was laid on the spot.
        self.on_tower, self.tower_lines, self.tower_top = False, [], -math.inf
        self.rest = Heights(*self.area) if self.scrapes else None
        self.spots = []
        self.buckets, self.order = {}, []
        self.top = -math.inf
        self.out, self.seen = [], set()
        self.x = self.y = self.z = self.e = 0.0
        self.kx = self.ky = self.kz = False
        self.absolute = self.e_absolute = True
        self.label = ""
        self.printing = self.started = False
        self.xy_plane = True
        self.blocks = []
        # Whether a skippable block changed G90/G91, M82/M83 or the arcs' plane, until a command outside any says it.
        self.abs_unsure = self.e_unsure = self.plane_unsure = False
        # Whether the extruder's coordinate is known; until a G92 E outside any block says it, every absolute E counts.
        self.e_known = True
        self.away_to = None  # the height in this line, if it is a G380 in the P3C's own form (AWAY)
        # After homing, a G380 (which may stop early) or a skippable block that moved further than a hop in Z, until a
        # move names a height: material laid there has no known top.
        self.height_lost = None
        # Whether a line in the start sequence that isn't written as slicers write it has left the head no known height, until
        # a move names one. The printer makers' own start codes lay material before they name the height again after
        # homing, so that alone is not refused there; after such a line it is, and a height named later doesn't make up for it.
        self.astray = False
        # The highest the nozzle can be: z is the lowest. They differ after a G380 and after blocks that may be skipped.
        self.z_high = math.inf
        self.scrape = None
        self.change = None   # a filament change at the plate's right edge: None, "at edge", then "done" (follow_change)
        self.line_no = 0

    def bucket(self, label):
        if label not in self.buckets:
            if label != START:
                self.order.append(label)
            self.buckets[label] = Bucket(label)
        return self.buckets[label]

    def name(self, label):
        if label == START:
            return "the purge line"
        if not label:
            return "material outside any object (a skirt or prime tower)"
        return f"the {ordinal(self.order.index(label) + 1)} object printed"

    def report(self, kind, label, text, line=None):
        if len(self.out) < MAX_PROBLEMS and (kind, label) not in self.seen:
            self.seen.add((kind, label))
            self.out.append(f"Line {line or self.line_no}: {text}")

    def counts(self, b):
        return b.label != START or b.max_top > PURGE_HEIGHT

    def run(self, gcode):
        # Line by line from the text itself: a copy of it (io.StringIO) takes four times its size, 400 MB for a large plate.
        start, n = 0, len(gcode)
        while start < n and len(self.out) < MAX_PROBLEMS:
            end = gcode.find("\n", start)
            end = n if end < 0 else end
            self.line_no += 1
            self.line(gcode[start:end])
            start = end + 1
        self.end_scrape()
        return self.out

    def line(self, raw):
        code, semicolon, comment = raw.partition(";")
        if semicolon:
            self.comment(comment.strip() if comment.isascii() else comment.strip(TRIMMED))
        whole = code
        code, star, checksum = code.partition("*")  # a checksum ends the command
        plain = code.isascii() and (code.isprintable() or not FOREIGN.search(code))
        parts = code.split() if plain else [w for w in re.split(f"[{SPACES}]+", code) if w]
        # Whether what comes before the arguments has a character outside ASCII.
        foreign = not plain and bool(parts) and bool(FOREIGN.search(code[:code.index(parts[0]) + len(parts[0])]))
        # A line number ("N120 G1 X5*71") goes, with its checksum.
        if parts and len(parts[0]) > 1 and parts[0][0] in "Nn" and parts[0][1:].isdigit() and parts[0].isascii():
            parts = parts[1:]
            foreign = foreign or not plain and bool(parts) and bool(FOREIGN.search(parts[0]))
        if not parts:
            return
        written = parts[0].upper()
        # "G1Z0" or "G1 X10Z0", without the spaces, or "Z3e1": printers may follow what is read as nothing here. So may
        # "N5G1", whose line number isn't apart from its command.
        odd = len(written) > 1 and written[1].isdigit() and (
            written[0] == "N" or written[0] in "GMT" and not COMMAND.fullmatch(written))
        cmd = canonical(written)
        args = {}
        g = cmd[0] == "G"
        strict, numbered = g or cmd in M_WITH_AXES, cmd in NUMBERED
        # A control character, or a letter, digit or space outside ASCII, is read one way here and another by a printer: what
        # follows it may be a command of its own. Only a message for the display may have one.
        # The same goes for a letter without its number: "M 104 S400". And for "N-5 G1" and "G+1", where some printers read one.
        # And for what follows a "*" without being a checksum: "M190*S351".
        strange = foreign or not plain and cmd != "M117" or written in ("G", "M", "T", "N") or SIGNED.match(written) or (
            star != "" and cmd != "M117" and not CHECKSUM.fullmatch(checksum))
        if strange:
            odd = True
        glued = odd or written[0].isdigit()  # whether a word may hold more than a letter and its number
        for w in parts[1:]:
            letter, number = w[0].upper(), w[1:]
            good = NUMBER.fullmatch(number)
            glued = glued or number != "" and not good
            if strict and (not "A" <= letter <= "Z" or number and not good) or g and letter in args or numbered and not number:
                odd = True
            if not number:
                if letter.isalpha():
                    args[letter] = math.nan
            elif letter.isalpha():
                value = float(number) if good else number_of(number)
                if value is not None and abs(value) <= HUGE:
                    args[letter] = value
                elif strict:
                    odd = True
        lays = False
        if (glued or odd) and cmd != "M117":
            lays, hidden = look(" ".join(parts))
            odd, strange = odd or hidden, strange or hidden
        # In the start sequence, which is the printer maker's, it isn't refused; but there, too, material is laid nowhere
        # unknown, and nothing is written with strange characters.
        if odd and (self.printing or strange or lays):
            self.report("written", "", f'"{code.strip()[:40]}" is not written as slicers write it, and Pandy does not follow it.')
        away = AWAY.fullmatch(whole) if cmd == "G380" else None
        self.away_to = float(away.group(1)) if away else None
        self.command(cmd, args)
        # Before the print it isn't refused, but it may have moved the head anywhere, down to the bed too.
        if odd and not self.printing:
            self.lose()
            # Also where "G92 Z" has left no number.
            self.x, self.y = (v if math.isfinite(v) else 0.0 for v in (self.x, self.y))
            self.e_known, self.z = False, self.z if self.z < 0 else 0.0
            self.height_lost, self.z_high, self.astray = MOVED, math.inf, True

    def comment(self, text):
        if text.startswith("start printing object, unique label id:"):
            self.end_scrape()
            if self.scrapes:
                self.settle()
            self.label = text.split(":", 1)[1].strip()
            self.printing = self.started = True
        elif text in ("CHANGE_LAYER", "LAYER_CHANGE"):
            self.printing = self.started = True
        elif text.startswith("stop printing object"):
            self.label = ""
        elif text.startswith("FEATURE: "):
            self.on_tower = text == "FEATURE: Prime tower"
        elif text == "CP TOOLCHANGE SIDE SCRAPE":
            self.end_scrape()
            if self.scrapes and self.printing and not self.label and not self.blocks and self.kx and self.ky and self.kz and self.absolute:
                self.scrape = Scrape(self.x, self.y, self.z)

    def scraping(self, nx, ny, nz, lays):
        """Whether a move to (nx, ny, nz) is the dip or the rise of the scrape under way. After a filament change, Bambu
        Studio wipes the nozzle on the P3C's and H3C's prime tower: straight down beside it by up to 1.5 mm, and back up
        to the same height within 2 mm, over its edge, laying nothing. The nozzle is meant to touch the tower there, so
        this is let past the check of the nozzle against the tower (check). The comment and the setting that announce it
        are only text, so what makes it safe is its form: it stays within 2 mm of a place the nozzle had already reached
        at a height above all of the tower, it goes down beside the tower and not into it (beside), and it ends at that
        height. Objects, the toolhead and the rod are checked as ever, and a dip that doesn't rise again is refused
        after all (end_scrape)."""
        now = self.scrape
        far = math.hypot(nx - now.x0, ny - now.y0)
        # Speed alone, or the place it is at.
        if not now.dipped and not lays and far <= ROUNDING and abs(nz - now.z0) <= ROUNDING:
            return False
        dips = far <= ROUNDING and now.z0 - SCRAPE_DEPTH - ROUNDING <= nz < now.z0
        if not lays and not now.dipped and dips and self.beside(nx, ny, nz):
            now.dipped, now.low = True, nz
            return True
        rises = far <= SCRAPE_LENGTH + ROUNDING and abs(nz - now.z0) <= ROUNDING
        if not lays and now.dipped and far > ROUNDING and rises and self.beside(nx, ny, now.low):
            return True
        self.end_scrape()
        return False

    def laid(self, path, top):
        """Notes what is laid along path up to top without a label, for beside."""
        if all(p == path[0] for p in path):
            self.spots.append((path[0], top, self.on_tower))
            return
        self.settle(path[0])
        for a, b in zip(path, path[1:]):
            self.lay(a, b, top, self.on_tower)
        # No scrape begins lower than what is laid (check), so what lies further below than it dips is out of reach.
        if self.on_tower and top > self.tower_top + 0.5:
            self.tower_top = top
            self.tower_lines = [q for q in self.tower_lines if q[2] >= top - SCRAPE_DEPTH - 0.5]

    def lay(self, a, b, top, tower):
        if tower:
            self.tower_lines.append((a, b, top))
        else:
            self.rest.add(a, b, top)

    def settle(self, following=None):
        """Says what the spots laid belong to. If the next line begins nearby (following), they belong to that: the filament
        comes forward again before the slicer says what it lays next, and up to 9 mm from there in its files. Otherwise they
        are what was being laid then."""
        for p, top, tower in self.spots:
            if following is not None and math.hypot(p[0] - following[0], p[1] - following[1]) <= NEARBY:
                tower = self.on_tower
            self.lay(p, p, top, tower)
        self.spots.clear()

    def beside(self, x, y, z):
        """Whether the scrape's way from where it began to (x, y), down to z, is one in front of the prime tower. No line of
        the tower that is higher than z lies on it, nor on the straight way out past the plate, away from (x, y): the nozzle
        then comes from outside, also into the gap between two ribs, and not from inside the tower. The middle of a real
        tower's lines is at least 0.12 mm from the way up and 1.2 mm from the way out. What else has no label, which in a
        file without labels is all of the print, stays as far from the nozzle as anywhere (Heights.clear). At the dip the
        direction isn't known yet, and only the place counts."""
        self.settle()
        a, b = (self.scrape.x0, self.scrape.y0), (x, y)
        far = math.hypot(x - a[0], y - a[1])
        ux, uy = ((a[0] - x) / far, (a[1] - y) / far) if far > ROUNDING else (0.0, 0.0)
        out = a[0] + ux * FAR, a[1] + uy * FAR
        for c, d, top in self.tower_lines:
            if top > z:
                # Quickly past what lies to one side of both ways.
                if far > ROUNDING:
                    s1 = (c[0] - a[0]) * uy - (c[1] - a[1]) * ux
                    s2 = (d[0] - a[0]) * uy - (d[1] - a[1]) * ux
                    if s1 > WAY_OUT and s2 > WAY_OUT or s1 < -WAY_OUT and s2 < -WAY_OUT:
                        continue
                if segment_segment(a, b, c, d) <= WAY_UP or segment_segment(a, out, c, d) <= WAY_OUT:
                    return False
        return self.rest.clear(a, b, z)

    def end_scrape(self):
        """The scrape is over: a dip that didn't end as one is refused as any other move would have been."""
        if self.scrape and self.scrape.problem:
            line, text = self.scrape.problem
            self.report("nozzle", "", text, line)
        self.scrape = None

    def follow_change(self, cmd, a):
        """Follows a filament change of the A1 mini up to its purge, which isn't laid on the plate. The change moves to
        X 180, exactly the plate's edge, and gives the tool command. The printer then changes the filament with moves of its
        own, which end at the chute left of the plate, and the file purges there before it names an X again. Taken at the
        last X named, that purge would be a pile on the plate's edge. While this is "done", what is laid is left out. That is
        safe because the nozzle isn't at that X any more and only the extruder moves: anything the slicers don't write on the
        way ends it, above all a move that names X or Z, or one that lays material along Y."""
        if self.model != PURGE_AT_EDGE:
            return
        is_move = cmd in ("G0", "G1")
        if not self.printing or self.blocks or not self.absolute or self.abs_unsure:
            self.change = None
        elif is_move and a.get("X", -math.inf) >= self.area[2]:
            self.change = "at edge"
        elif is_tool(cmd):
            self.change = "done" if self.change == "at edge" else None
        elif is_move and "X" not in a and "Z" not in a and not ("Y" in a and "E" in a):
            pass
        elif cmd in STAY or cmd in ("G92", "M620.10") or cmd == "M620.1" and not axes(a):
            pass
        else:
            self.change = None

    def lose(self):
        self.kx = self.ky = self.kz = False

    def command(self, cmd, a):
        self.follow_change(cmd, a)
        if self.scrape and cmd not in DURING_SCRAPE:
            self.end_scrape()
        if cmd in ("G0", "G1"):
            self.move(a, 0)
        elif cmd in ("G2", "G3"):
            if self.xy_plane:
                self.move(a, -1 if cmd == "G2" else 1)
            else:  # an arc in XZ or YZ is not followed: refused once something is printed, and its path is unknown
                if self.printing and self.top > LEVEL:
                    self.report("plane", "", f"{cmd} turns an arc outside the XY plane, which Pandy does not follow.")
                self.anywhere(cmd)
                self.lose()
                self.height_lost, self.z_high = MOVED, math.inf
                if "E" in a:
                    self.e_known = False
                    if self.printing:
                        self.report("plane", "", f"{cmd} lays material along an arc outside the XY plane, which Pandy "
                                                 "does not follow.")
        elif cmd in ("G17", "G18", "G19"):
            self.xy_plane = cmd == "G17"
            if not self.blocks:
                self.plane_unsure = False
        elif cmd == "G20":
            self.report("inch", "", "G20 switches to inches; Pandy checks files in millimetres only.")
        elif cmd in ("G90", "G91"):
            self.absolute = cmd == "G90"
            if not self.blocks:
                self.abs_unsure = False
        elif cmd in ("M82", "M83"):
            self.e_absolute = cmd == "M82"
            if not self.blocks:
                self.e_unsure = False
        # G92 says where the head is, without moving it; from the first layer on, what is printed stays where it was in
        # the old coordinates, which is not followed. A file without markers begins with a start sequence that can't be told
        # apart: there, once something is printed.
        elif cmd == "G92":
            block = self.blocks[-1] if self.blocks else None
            if axes(a) and self.printing and (self.started or any(self.counts(b) for b in self.buckets.values())):
                self.report("g92", "", "G92 moves the coordinates once the print has begun; Pandy cannot follow the print there.")
            if "E" in a:
                self.e = a["E"]
                if block:
                    block.e = True
                else:
                    self.e_known = True
            if "X" in a:
                self.x, self.kx = a["X"], True
            if "Y" in a:
                self.y, self.ky = a["Y"], True
            if "Z" in a:
                self.z, self.kz = a["Z"], True
                self.z_high = math.inf if block else a["Z"]
            if block:
                block.xy = block.xy or "X" in a or "Y" in a
                block.height = block.height or "Z" in a
        # An offset, too, moves the coordinates; without an axis G10 is a retraction and the others change nothing.
        elif cmd in OFFSET and self.printing and axes(a):
            self.report("offset", "", f"{cmd} moves the coordinates once the print has begun; Pandy cannot follow the print there.")
        elif cmd == "M622":
            self.blocks.append(Block(self))
        elif cmd == "M623":
            if self.blocks:
                self.skipped(self.blocks.pop())
        # Homing X or Y alone moves the head at its height, as a tool change does; homing Z lowers it to the bed.
        elif cmd == "G28" and ("X" in a or "Y" in a) and "Z" not in a:
            self.anywhere(cmd)
            if "X" in a:
                self.kx = False
            if "Y" in a:
                self.ky = False
        # It may stop anywhere on its way, so the head counts as no higher than before, and as lost.
        elif cmd == "G380" and self.printing and self.away_from_print():
            self.lose()
            self.height_lost, self.z_high = MOVED, self.away_to
        elif cmd in TO_BED:
            # Any print at all (a first layer too); the start sequence's purge lines only where tall.
            if self.printing and any(b.max_top > LEVEL and self.counts(b) for b in self.buckets.values()):
                self.report("bed", "", f"{cmd} drives the nozzle down to the bed after {mm(self.top)} of print is on it.")
            self.lose()
            # Reported only where something is printed; also before that, the height it leaves the head at isn't known.
            self.height_lost, self.z_high = MOVED, math.inf
        # A tool change, the AMS's travel points and the first-layer scan move the head themselves: afterwards it is
        # not known in X and Y until a move names them.
        elif is_tool(cmd) or cmd == "M976" or (cmd == "M620.1" and ("X" in a or "Y" in a)):
            self.anywhere(cmd)
            self.kx = self.ky = False
        elif cmd == "M620.1":
            pass
        elif cmd in STAY:
            pass
        else:
            self.anywhere(cmd)
            self.lose()

    def skipped(self, b):
        """After block b: what is no longer known, as the printer may have skipped it."""
        if self.blocks:
            o = self.blocks[-1]
            o.xy, o.height, o.e = o.xy or b.xy, o.height or b.height, o.e or b.e
        if b.xy:
            self.kx = self.ky = False
        if b.height:
            # A block that ends higher than it began leaves the nozzle too low if it is skipped: in OrcaSlicer's files for
            # the P1 and X1 printers, only the smooth time-lapse climbs to a layer that begins without a Z hop.
            climbs = self.z > b.z0 + LEVEL
            self.z, self.kz = min(self.z, b.z0), False
            if climbs or self.z_high - self.z > self.hop + LEVEL:
                self.height_lost = self.height_lost or (SMOOTH if climbs and self.smooth else SKIPPABLE)
        self.abs_unsure = self.abs_unsure or self.absolute != b.abs0
        self.plane_unsure = self.plane_unsure or self.xy_plane != b.xy0
        if self.e_absolute != b.e_abs0:
            self.e_unsure = True
        if b.e or self.e_unsure:
            self.e_known = False
        # From the first layer on: a height, extrusion or arc read in the wrong mode goes unnoticed later.
        if self.abs_unsure or self.e_unsure or self.plane_unsure:
            self.modes_unsure()

    def modes_unsure(self):
        if self.printing:
            self.report("modes", "", "a block the printer may skip changes the coordinate modes, which Pandy then does not know.")

    def away_from_print(self):
        """Whether a G380 is the P3C's own at the end of a print, which takes the plate further from the nozzle: written as
        Bambu Studio writes it, in absolute coordinates, to a height above any the nozzle can be at, which is already above
        all that is printed. Any other (another printer or form, a block that may be skipped) is refused."""
        to = self.away_to
        return (to is not None and self.model == G380_AWAY and self.absolute and not self.abs_unsure and not self.blocks
                and to > self.z and to > self.z_high and to > self.top and self.top <= self.z + LEVEL)

    def highest_above(self, z):
        found = [b for b in self.buckets.values() if b.max_top > z + LEVEL and self.counts(b)]
        return max(found, key=lambda b: b.max_top, default=None)  # nothing is above a height that is no number

    def lost(self, z_low):
        if not self.printing or self.top <= z_low + LEVEL:
            return
        b = self.highest_above(z_low)
        if not b:
            return
        self.report("lost", b.label, f"a move from where the head's position is not known reaches Z {mm(z_low)}, "
                                     f"below {self.name(b.label)} ({mm(b.max_top)} tall).")

    def anywhere(self, cmd):
        if not self.printing or self.top <= self.z + LEVEL:
            return
        b = self.highest_above(self.z)
        if not b:
            return
        what = ("The printer's first-layer scan (M976), which moves the head where Pandy cannot follow it,"
                if cmd == "M976" else f"{cmd} may move the toolhead and")
        self.report("anywhere", b.label, f"{what} starts with the nozzle at Z {mm(self.z)}, below "
                                         f"{self.name(b.label)} ({mm(b.max_top)} tall).")

    def move(self, a, arc):
        def target(axis, cur):
            v = a.get(axis)
            if v is None or not math.isfinite(v):
                return cur
            return v if self.absolute else cur + v
        nx, ny, nz = target("X", self.x), target("Y", self.y), target("Z", self.z)
        ev = a.get("E")
        ev = ev if ev is not None and math.isfinite(ev) else None
        # Absolute E with the coordinate unknown: any E may be an extrusion.
        extruding = ev is not None and ((not self.e_known or ev > self.e + 1e-9) if self.e_absolute else ev > 1e-9)
        if arc and ("I" in a or "J" in a):
            turns = a.get("P", 0.0)
            path = self.arc_points(nx, ny, a.get("I", 0.0), a.get("J", 0.0), arc, int(turns) if math.isfinite(turns) else 0)
        elif arc and "R" in a:
            path = self.radius_arc(nx, ny, a["R"], arc)
        else:
            path = [(self.x, self.y), (nx, ny)]
        # Left unsure by the start sequence, which is the printer maker's: the print's own moves need the modes.
        if self.abs_unsure or self.e_unsure and ev is not None or self.plane_unsure and arc:
            self.modes_unsure()
        if self.blocks:
            o = self.blocks[-1]
            o.xy = o.xy or nx != self.x or ny != self.y or not self.kx and "X" in a or not self.ky and "Y" in a
            o.height = o.height or nz != self.z or not self.kz and "Z" in a
            o.e = o.e or ev is not None
        names_z = math.isfinite(a.get("Z", math.nan))
        if names_z:
            there = a["Z"] if self.absolute else self.z_high + a["Z"]
            self.z_high = math.inf if self.abs_unsure else max(self.z_high, there) if self.blocks else there
            if self.abs_unsure:
                self.height_lost = MOVED
        if self.height_lost:
            if extruding and self.printing:
                self.report("height", "", self.height_lost)
            # Not by a move in a block that may be skipped.
            if self.absolute and not self.abs_unsure and not self.blocks and names_z:
                self.height_lost = None
        if self.abs_unsure:
            self.lose()
        # Where the move starts, before it names anything.
        from_x, from_y = self.kx, self.ky
        if extruding and self.printing and not self.absolute and (not from_x and "X" in a or not from_y and "Y" in a):
            self.report("place", "", "material is laid at a place Pandy does not know.")
        known = self.kx and self.ky and self.kz
        scrapes = self.scrape is not None and self.scraping(nx, ny, nz, ev is not None)
        if not known:
            # Where the head is not known, the move's path is not either: it may cross the plate anywhere, so nothing
            # printed may be above it, and where it ends is checked once that is known.
            self.lost(min(self.z, nz))
            if self.absolute and not self.abs_unsure:
                self.kx, self.ky, self.kz = self.kx or "X" in a, self.ky or "Y" in a, self.kz or "Z" in a
            if self.kx and self.ky and self.kz:
                self.check([(nx, ny)], nz)
        else:
            self.check(path, min(self.z, nz), scrapes)
        if scrapes and nz > self.z:
            self.scrape = None
        if extruding and self.change != "done":
            top = max(self.z, nz)
            if self.scrapes and self.printing and not self.label:
                self.laid(path, top)
            b = self.bucket(self.label if self.printing else START)
            x0, y0, x1, y1 = self.area

            def on_plate(p):
                return x0 <= p[0] <= x1 and y0 <= p[1] <= y1
            # The path counts also from a height that isn't known; only without a start there is but its end.
            points = [(nx, ny)] if not (from_x and from_y) else path if all(map(on_plate, path)) else densify(path)
            if self.astray and any(map(on_plate, points)):
                self.report("height", "", MOVED)
            # The start sequence's low purge lines are left out altogether: only its tall deposits count.
            if not self.printing and top <= PURGE_HEIGHT:
                points = []
            for p in points:
                if on_plate(p):
                    b.add(top, p)
                    self.top = max(self.top, top)
        if not self.height_lost:
            self.astray = False
        self.x, self.y, self.z = nx, ny, nz
        if ev is not None:  # relative E moves the coordinate on too, for a later switch to absolute E
            self.e = ev if self.e_absolute else self.e + ev

    def arc_points(self, nx, ny, i, j, d, turns):
        cx, cy = self.x + i, self.y + j
        r = math.hypot(i, j)
        a0, a1 = math.atan2(self.y - cy, self.x - cx), math.atan2(ny - cy, nx - cx)
        sweep = a1 - a0
        if d > 0:
            while sweep <= 1e-9:
                sweep += 2 * math.pi
        else:
            while sweep >= -1e-9:
                sweep -= 2 * math.pi
        sweep += d * 2 * math.pi * max(0, min(100, turns))
        steps = abs(sweep) * max(r, 1.0) / 0.5
        steps = 4 if math.isnan(steps) else max(4, math.ceil(min(2000, steps)))
        pts = [(cx + r * math.cos(a0 + sweep * k / steps), cy + r * math.sin(a0 + sweep * k / steps)) for k in range(steps + 1)]
        pts[0], pts[-1] = (self.x, self.y), (nx, ny)
        return pts

    def radius_arc(self, nx, ny, r, d):
        dx, dy = nx - self.x, ny - self.y
        dist = math.hypot(dx, dy)
        if not math.isfinite(r) or r == 0 or dist == 0 or dist > 2 * abs(r) + 1e-6:
            self.anywhere("G2" if d < 0 else "G3")
            return [(self.x, self.y), (nx, ny)]
        h = math.sqrt(max(0.0, r * r - dist * dist / 4))
        side = (1.0 if d > 0 else -1.0) * (1.0 if r > 0 else -1.0)
        cx, cy = self.x + dx / 2 - side * h * dy / dist, self.y + dy / 2 + side * h * dx / dist
        return self.arc_points(nx, ny, cx - self.x, cy - self.y, d, 0)

    def check(self, path, z_low, scrapes=False):
        """scrapes: the move is a part of the prime tower's side scrape, where the nozzle may touch the tower."""
        if not self.printing or self.top <= z_low + LEVEL:
            return
        reach, rod, lid, dist_rod, nozzle_h, _ = self.c
        # Level in Y for the rod: the wider of Bambu Studio's dist_to_rod and OrcaSlicer's half the reach.
        rod_reach = max(dist_rod, reach / 2)
        px0, px1 = min(p[0] for p in path), max(p[0] for p in path)
        py0, py1 = min(p[1] for p in path), max(p[1] for p in path)
        for b in self.buckets.values():
            if b.max_top <= z_low + LEVEL or not self.counts(b):
                continue
            gx = max(0.0, b.box[0] - px1, px0 - b.box[1])
            gy = max(0.0, b.box[2] - py1, py0 - b.box[3])
            if math.hypot(gx, gy) >= reach and (b.max_top <= z_low + rod or gy >= rod_reach) and b.max_top <= z_low + lid:
                continue
            for h_above, radius, allow in TAPER:
                h = b.above(z_low + h_above)
                if not h:
                    break
                d = path_distance(path, h)
                if d < radius - allow:
                    text = (f"the nozzle, at Z {mm(z_low)}, comes within {mm(d)} of {self.name(b.label)}, which is "
                            f"{mm(b.max_top)} tall.")
                    tower = self.scrape if scrapes and not b.label else None
                    if tower and b.max_top <= tower.z0 + LEVEL:
                        tower.problem = tower.problem or (self.line_no, text)
                    else:
                        self.report("nozzle", b.label, text)
                    break
            h = b.above(z_low + nozzle_h)
            if h:
                d = path_distance(path, h)
                if d < reach - SLACK:
                    self.report("toolhead", b.label, f"the toolhead, {mm(reach)} round the nozzle at Z {mm(z_low)}, "
                                                     f"comes within {mm(d)} of {self.name(b.label)}, which is {mm(b.max_top)} tall.")
            h = b.above(z_low + rod)
            if h:
                ys0, ys1 = min(p[1] for p in h), max(p[1] for p in h)
                if max(ys0 - py1, py0 - ys1) < rod_reach - SLACK:
                    self.report("rod", b.label, f"the gantry rod, {mm(rod)} above the nozzle at Z {mm(z_low)}, passes "
                                                f"over {self.name(b.label)}, which is {mm(b.max_top)} tall.")
            if b.above(z_low + lid):
                self.report("lid", b.label, f"the toolhead, {mm(lid)} tall above the nozzle at Z {mm(z_low)}, is lower "
                                            f"than {self.name(b.label)}, which is {mm(b.max_top)} tall.")


def look(code):
    """Looks at a line that isn't written as slicers write it for what a printer that needs no spaces may read there. Returns
    whether a G command lays material, and whether a word hides a command.

    "G1 X110Y110Z10E100" lays material, and so may "G1 Z3e1" and "G1 X5SE1": in a move every E with a number counts. In other G
    commands one within a name doesn't ("G9111 extruderTemp=220 size_e5=1"). A second command within a word ("M400G1",
    "G1 X5M104 S400") would go unseen, and so would a mode the later moves depend on ("G91X0", "N5G91")."""
    numbered = GLUED_NUMBER.match(code)
    if numbered:
        code = code[numbered.end():]
    mode = GLUED_MODE.match(code)
    hidden = bool(HIDDEN.search(code) or mode and mode.group(1).upper() + mode.group(2).lstrip("0") in MODES and (
        numbered or code[mode.end():mode.end() + 1] not in ("", " ")))
    g = next((m for m in G_COMMAND.finditer(code) if m.group(1).lstrip("0") != "92"), None)
    move = next((m for m in G_COMMAND.finditer(code) if m.group(1).lstrip("0") in ("", "1", "2", "3")), None)
    return bool(g and MATERIAL.search(code, g.end()) or move and ANY_MATERIAL.search(code, move.end())), hidden


def canonical(w):
    """'G01' is 'G1', 'M620.01' is 'M620.1': leading zeros of the numbers go."""
    if ".0" in w:
        whole, _, part = w.partition(".")
        w = f"{whole}.{part.lstrip('0') or '0'}"
    if len(w) < 3 or w[0] not in "GM" or w[1] != "0":
        return w
    digits = w[1:].lstrip("0")
    return w[0] + ("0" + digits if not digits or digits[0] == "." else digits)


def is_tool(cmd):
    return cmd[0] == "T" and cmd[1:].isdigit()


def axes(a):
    return "X" in a or "Y" in a or "Z" in a


def densify(path):
    if len(path) != 2:
        return path
    (px, py), (qx, qy) = path
    n = math.hypot(qx - px, qy - py)
    if n <= 5:
        return path
    if math.isnan(n):  # after "G92 X", which is refused already
        return [(math.nan, math.nan)]
    k = min(1000, math.ceil(n / 5))
    return [(px + (qx - px) * i / k, py + (qy - py) * i / k) for i in range(k + 1)]


def problems(gcode: str):
    """What is wrong with the plate's G-code (at most five problems; none for a safe file). A file with none of the
    markers that end the start sequence (an object label or a layer change) is checked from its first line instead."""
    if "\r" in gcode:  # a CR alone ends a line, too, in the settings as well
        gcode = gcode.replace("\r\n", "\n").replace("\r", "\n")
    values = config(gcode)
    w = Walker(values)
    out = w.run(gcode)
    if w.started:
        return out
    w = Walker(values)
    w.printing = True
    return w.run(gcode)


# The lines of a plate that matter for the prime tower: moves, what they are measured from, layers and features.
TOWER_LINE = re.compile(r"^(?:G0*([0-3]|9[012])(?![\d.])([^;\n]*)|(M8[23])(?!\d)|; (CHANGE_LAYER|WIPE_TOWER_START|WIPE_TOWER_END)|; FEATURE:([^\n]*))", re.M)
TOWER_WORD = re.compile(r"([XYEIJ])([-+]?(?:\d+\.?\d*|\.\d+))")
CELL = 0.4            # mm: the squares in which the tower's lines and all others are compared
LOW = -50.0           # where the squares are counted from
SHARED = 3            # this many squares of a layer may have both: lines that only touch
NOT_OBJECTS = ("", "Custom", "Skirt")  # what comes before the first feature, the printer's own code, the line round everything


def in_tower(plate, gcode: str):
    """What is wrong when a sliced plate prints something where it prints the prime tower, or None: the same rule as
    Pandy's (TowerLines.kt). [plate]: the bytes of its Metadata/plate_N.json, or None. The slicers refuse an object that
    crosses the tower's outline, but not one that is wholly within it: with several filaments the two print in the same
    place. A plate that lists a tower but can't be checked is refused."""
    try:
        box = tower_box(plate)
    except (ArithmeticError, AttributeError, KeyError, MemoryError, RecursionError, TypeError, ValueError):
        return ("Pandy Slicer couldn't check that nothing prints where the prime tower does: the plate's list of objects "
                "can't be read. Slice again.")
    if box is None:
        return None
    where = f"X {box[0]:.0f} to {box[2]:.0f} mm, Y {box[1]:.0f} to {box[3]:.0f} mm"
    area = printable_area(config(gcode))  # the whole plane when the settings don't say
    # The place is worked out before slicing; a tower that came out larger than that must not be printed off the plate.
    if not (box[0] >= area[0] - 0.05 and box[1] >= area[1] - 0.05 and box[2] <= area[2] + 0.05 and box[3] <= area[3] + 0.05):
        return f"The prime tower reaches past the edge of the plate: {where}. Use fewer filaments or a lower plate and slice again."
    try:
        found = prints_into(box, gcode)
    except (ArithmeticError, MemoryError, ValueError):
        found = None
    if found is None:
        return (f"Pandy Slicer couldn't check whether something prints in the prime tower's place: {where}. "
                "Keep that place free and slice again.")
    return f"An object stands where the prime tower prints: {where}. Move it away from there and slice again." if found else None


def tower_box(plate):
    """Where the prime tower stands (left, front, right, back), or None when there is no list of objects or it lists no
    tower. Raises when the list, or the tower's entry in it, can't be read: then nobody knows where the tower is."""
    if plate is None:
        return None
    for entry in json.loads(plate)["bbox_objects"]:
        if entry.get("name") == "wipe_tower" and int(entry.get("id") or 0) >= 1000:
            left, front, right, back = map(float, entry["bbox"])
            return left, front, right, back
    return None


def prints_into(box, gcode: str):
    """Whether anything prints where the prime tower does, on the same layer; None when no line of the tower is there."""
    left, front, right, back = box
    if not (0 <= right - left <= 1000 and 0 <= back - front <= 1000):
        return None
    left, front, right, back = left - 2, front - 2, right + 2, back + 2
    tower, others = [], []  # the lines of this layer that come near the tower
    seen = own = relative = relative_e = False
    feature = ""
    x = y = e = 0.0
    for m in TOWER_LINE.finditer(gcode):
        command, text, mode, mark, name = m.groups()
        if mark:
            if mark == "CHANGE_LAYER":
                if meet(tower, others):
                    return True
                tower, others = [], []
            else:
                own = mark == "WIPE_TOWER_START"
        elif name is not None:
            feature = name.strip()
        elif mode:
            relative_e = mode == "M83"
        elif command in ("90", "91"):
            relative = command == "91"
        else:
            words = {k: float(v) for k, v in TOWER_WORD.findall(text)}
            if command == "92":
                x, y, e = words.get("X", x), words.get("Y", y), words.get("E", e)
                continue
            to_x = x + words.get("X", 0.0) if relative else words.get("X", x)
            to_y = y + words.get("Y", 0.0) if relative else words.get("Y", y)
            pushed = words.get("E", 0.0) if relative_e else words.get("E", e) - e
            e = e + words.get("E", 0.0) if relative_e else words.get("E", e)
            is_tower = own or feature == "Prime tower"
            if pushed > 0 and command != "0" and ("X" in words or "Y" in words) and (is_tower or feature not in NOT_OBJECTS):
                if command != "1" and ("I" in words or "J" in words):
                    i, j = words.get("I", 0.0), words.get("J", 0.0)
                    cx, cy, radius = x + i, y + j, math.hypot(i, j)
                    reach = cx - radius, cy - radius, cx + radius, cy + radius
                    line = reach, x, y, to_x, to_y, (cx, cy, radius, command == "2")
                else:
                    reach = min(x, to_x), min(y, to_y), max(x, to_x), max(y, to_y)
                    line = reach, x, y, to_x, to_y, None
                if reach[2] >= left and reach[0] <= right and reach[3] >= front and reach[1] <= back:
                    seen = seen or is_tower
                    (tower if is_tower else others).append(line)
            x, y = to_x, to_y
    return True if meet(tower, others) else False if seen else None


def meet(tower, others):
    """Whether more than SHARED squares have a line of the [tower] and one of the [others]."""
    if not tower or not others:
        return False
    theirs = set()
    for line in others:
        theirs.update(squares_of(*line))
    # A square's width more: a line may end in the next one.
    left, right = (f(q[0] for q in theirs) * CELL + LOW + d for f, d in ((min, -CELL), (max, 2 * CELL)))
    front, back = (f(q[1] for q in theirs) * CELL + LOW + d for f, d in ((min, -CELL), (max, 2 * CELL)))
    both = set()
    for line in tower:
        reach = line[0]
        if reach[2] >= left and reach[0] <= right and reach[3] >= front and reach[1] <= back:
            both |= theirs & squares_of(*line)
            if len(both) > SHARED:
                return True
    return False


def squares_of(_, x, y, to_x, to_y, arc):
    """The squares a printed line goes through; [arc]: its centre, its radius and whether it goes clockwise."""
    if arc is None:
        steps = min(max(math.ceil(math.hypot(to_x - x, to_y - y) / (CELL / 2)), 1), 100000)
        points = [(x + (to_x - x) * k / steps, y + (to_y - y) * k / steps) for k in range(steps + 1)]
    else:
        cx, cy, radius, clockwise = arc
        start = math.atan2(y - cy, x - cx)
        turn = math.atan2(to_y - cy, to_x - cx) - start
        if clockwise:
            turn -= 2 * math.pi if turn >= -1e-9 else 0
        else:
            turn += 2 * math.pi if turn <= 1e-9 else 0
        steps = min(max(math.ceil(abs(turn) * radius / (CELL / 2)), 1), 100000)
        points = [(cx + radius * math.cos(start + turn * k / steps), cy + radius * math.sin(start + turn * k / steps)) for k in range(steps + 1)]
    return {(math.floor((a - LOW) / CELL), math.floor((b - LOW) / CELL)) for a, b in points}
