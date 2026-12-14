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
import io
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
TO_BED = {"G28", "G29", "G380"}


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
        out.setdefault(m.group(1).strip(), m.group(2).strip())
    return out


def printer_model(values: dict):
    """printer_model, or for a file sliced from a user preset, the system printer it inherits from."""
    model = values.get("printer_model", "").strip().strip('"')
    if model:
        return model
    machine = values.get("inherits_group", "").split(";")[-1].strip().strip('"')
    m = re.match(r"^(.*?) [0-9.]+ nozzle$", machine)
    return m.group(1) if m and m.group(1) in KNOWN else None


def clearance(values: dict):
    """(reach, rod height, lid height, rod distance, nozzle height, printable height): the file's values made no less
    safe by the table (or the most cautious entry, for a printer not in it)."""
    base = KNOWN.get(printer_model(values) or "", CAUTIOUS)

    def value(key):
        try:
            v = float(re.split(r"[,;]", values.get(key, ""))[0])
            return v if math.isfinite(v) and v > 0 else None
        except ValueError:
            return None
    out = []
    for key, b, safer in zip(KEYS, base, SAFER):
        v = value(key)
        if key == "extruder_clearance_max_radius":
            # OrcaSlicer writes the reach as extruder_clearance_radius (Bambu Studio's of that name is smaller).
            v = max([x for x in (v, value("extruder_clearance_radius")) if x is not None], default=None)
        out.append(safer(b, v) if v is not None else b)
    return tuple(out)


def printable_area(values: dict):
    """The plate's bounds; any point that is not two finite numbers makes the area unknown, and the plane the plate."""
    pts = []
    for p in values.get("printable_area", "").split(","):
        xy = p.strip().split("x")
        try:
            x, y = (float(xy[0]), float(xy[1])) if len(xy) == 2 else (math.nan, math.nan)
        except ValueError:
            x = y = math.nan
        if not (math.isfinite(x) and math.isfinite(y)):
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
        self.tops, self.suffix = [], []

    def add(self, top, p):
        key = round(top * 1000)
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
            keys = sorted(self.layers)
            self.tops = [k / 1000 for k in keys]
            acc, hulls = [], [None] * len(keys)
            for i in range(len(keys) - 1, -1, -1):
                acc = hull(acc + self.layers[keys[i]])
                hulls[i] = acc
            self.suffix = hulls
            self.dirty = False
        lo, hi = 0, len(self.tops)
        while lo < hi:
            mid = (lo + hi) // 2
            if self.tops[mid] > z:
                hi = mid
            else:
                lo = mid + 1
        return self.suffix[lo] if lo < len(self.tops) else []


def mm(v):
    v = round(v * 10) / 10
    return f"{int(v)} mm" if v == int(v) else f"{v} mm"


def ordinal(n):
    return f"{n}" + ("th" if n % 100 in (11, 12, 13) else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th"))


WORD = re.compile(r"([A-Za-z])(\S*)")


class Walker:
    def __init__(self, values):
        self.c = clearance(values)
        self.area = printable_area(values)
        self.buckets, self.order = {}, []
        self.top = -math.inf
        self.out, self.seen = [], set()
        self.x = self.y = self.z = self.e = 0.0
        self.kx = self.ky = self.kz = False
        self.absolute = self.e_absolute = True
        self.label = ""
        self.printing = self.started = False
        self.xy_plane = True
        # Inside M622 J... M623: a block the printer runs or skips at print time. Moves in it may not happen.
        self.depth, self.block_xy, self.block_z, self.pre_z = 0, False, False, 0.0
        self.pre_modes = (True, True, True)
        # E changed inside a block the printer may skip: absolute E is unknown until a G92 E outside any block.
        self.block_e, self.e_known = False, True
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

    def report(self, kind, label, text):
        if len(self.out) < MAX_PROBLEMS and (kind, label) not in self.seen:
            self.seen.add((kind, label))
            self.out.append(f"Line {self.line_no}: {text}")

    def counts(self, b):
        return b.label != START or b.max_top > PURGE_HEIGHT

    def run(self, gcode):
        for raw in io.StringIO(gcode, newline="\n"):
            raw = raw.rstrip("\n")
            self.line_no += 1
            if len(self.out) >= MAX_PROBLEMS:
                break
            self.line(raw)
        return self.out

    def line(self, raw):
        code, _, comment = raw.partition(";")
        if _:
            self.comment(comment.strip())
        code = code.split("*", 1)[0]  # a checksum ends the command
        parts = code.split()
        # A line number ("N120 G1 X5*71") goes, with its checksum.
        if parts and len(parts[0]) > 1 and parts[0][0] in "Nn" and parts[0][1:].isdigit():
            parts = parts[1:]
        if not parts:
            return
        cmd = canonical(parts[0].upper())
        args = {}
        for w in parts[1:]:
            m = WORD.match(w)
            if not m:
                continue
            try:
                args[m.group(1).upper()] = float(m.group(2).split("*")[0])
            except ValueError:
                if not m.group(2):
                    args[m.group(1).upper()] = math.nan
        self.command(cmd, args)

    def comment(self, text):
        if text.startswith("start printing object, unique label id:"):
            self.label = text.split(":", 1)[1].strip()
            self.printing = self.started = True
        elif text in ("CHANGE_LAYER", "LAYER_CHANGE"):
            self.printing = self.started = True
        elif text.startswith("stop printing object"):
            self.label = ""

    def lose(self):
        self.kx = self.ky = self.kz = False

    def command(self, cmd, a):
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
        elif cmd == "G17":
            self.xy_plane = True
        elif cmd in ("G18", "G19"):
            self.xy_plane = False
        elif cmd == "G20":
            self.report("inch", "", "G20 switches to inches; Pandy checks files in millimetres only.")
        elif cmd == "G90":
            self.absolute = True
        elif cmd == "G91":
            self.absolute = False
        elif cmd == "M82":
            self.e_absolute = True
        elif cmd == "M83":
            self.e_absolute = False
        elif cmd == "M622":
            if self.depth == 0:
                self.block_xy, self.block_z, self.block_e, self.pre_z = False, False, False, self.z
                self.pre_modes = (self.absolute, self.e_absolute, self.xy_plane)
            self.depth += 1
        elif cmd == "M623":
            if self.depth > 0:
                self.depth -= 1
                if self.depth == 0:
                    if self.block_e:
                        self.e_known = False
                    if (self.absolute, self.e_absolute, self.xy_plane) != self.pre_modes and self.printing and self.top > LEVEL:
                        self.report("modes", "", "a block the printer may skip changes the coordinate modes, which Pandy "
                                                 "then does not know.")
                    if self.block_xy:
                        self.kx = self.ky = False
                    if self.block_z:
                        self.z, self.kz = min(self.z, self.pre_z), False
        elif cmd == "G92":
            if ("X" in a or "Y" in a or "Z" in a) and self.printing and self.top > PURGE_HEIGHT:
                self.report("g92", "", f"G92 moves the coordinates after {mm(self.top)} of print is on it; Pandy cannot "
                                       "follow the print there.")
            if "E" in a:
                self.e = a["E"]
                if self.depth:
                    self.block_e = True
                else:
                    self.e_known = True
            if "X" in a:
                self.x, self.kx = a["X"], True
            if "Y" in a:
                self.y, self.ky = a["Y"], True
            if "Z" in a:
                self.z, self.kz = a["Z"], True
        elif cmd == "G28" and ("X" in a or "Y" in a) and "Z" not in a:
            self.anywhere(cmd)
            if "X" in a:
                self.kx = False
            if "Y" in a:
                self.ky = False
        elif cmd in TO_BED:
            # Any print at all (a first layer too); the start sequence's purge lines only where tall.
            if self.printing and any(b.max_top > LEVEL and self.counts(b) for b in self.buckets.values()):
                self.report("bed", "", f"{cmd} drives the nozzle down to the bed after {mm(self.top)} of print is on it.")
            self.lose()
        # A tool change, the AMS's travel points and the first-layer scan move the head themselves: afterwards it is
        # not known in X and Y until a move names them.
        elif (cmd.startswith("T") and len(cmd) > 1 and cmd[1:].isdigit()) or cmd == "M976" or (cmd == "M620.1" and ("X" in a or "Y" in a)):
            self.anywhere(cmd)
            self.kx = self.ky = False
        elif cmd == "M620.1":
            pass
        elif cmd in STAY:
            pass
        else:
            self.anywhere(cmd)
            self.lose()

    def highest_above(self, z):
        found = [b for b in self.buckets.values() if b.max_top > z + LEVEL and self.counts(b)]
        # Called only with something printed above z: every deposit recorded counts (low purge lines are not kept).
        return max(found, key=lambda b: b.max_top)

    def lost(self, z_low):
        if not self.printing or self.top <= z_low + LEVEL:
            return
        b = self.highest_above(z_low)
        self.report("lost", b.label, f"a move from where the head's position is not known reaches Z {mm(z_low)}, "
                                     f"below {self.name(b.label)} ({mm(b.max_top)} tall).")

    def anywhere(self, cmd):
        if not self.printing or self.top <= self.z + LEVEL:
            return
        b = self.highest_above(self.z)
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
        if self.depth:
            self.block_xy = self.block_xy or nx != self.x or ny != self.y
            self.block_z = self.block_z or nz != self.z
            self.block_e = self.block_e or ev is not None
        known = self.kx and self.ky and self.kz
        if not known:
            self.lost(min(self.z, nz))
            if self.absolute:
                self.kx, self.ky, self.kz = self.kx or "X" in a, self.ky or "Y" in a, self.kz or "Z" in a
            if self.kx and self.ky and self.kz:
                self.check([(nx, ny)], nz)
        else:
            self.check(path, min(self.z, nz))
        if extruding:
            top = max(self.z, nz)
            b = self.bucket(self.label if self.printing else START)
            x0, y0, x1, y1 = self.area

            def on_plate(p):
                return x0 <= p[0] <= x1 and y0 <= p[1] <= y1
            points = [(nx, ny)] if not known else path if all(map(on_plate, path)) else densify(path)
            # The start sequence's low purge lines are left out altogether: only its tall deposits count.
            if not self.printing and top <= PURGE_HEIGHT:
                points = []
            for p in points:
                if on_plate(p):
                    b.add(top, p)
                    self.top = max(self.top, top)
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
        steps = max(4, min(2000, math.ceil(abs(sweep) * max(r, 1.0) / 0.5)))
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

    def check(self, path, z_low):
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
                    self.report("nozzle", b.label, f"the nozzle, at Z {mm(z_low)}, comes within {mm(d)} of "
                                                   f"{self.name(b.label)}, which is {mm(b.max_top)} tall.")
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


def canonical(w):
    """'G01' is 'G1': leading zeros of the number go."""
    if len(w) < 3 or w[0] not in "GM" or w[1] != "0":
        return w
    digits = w[1:].lstrip("0")
    return w[0] + ("0" + digits if not digits or digits[0] == "." else digits)


def densify(path):
    if len(path) != 2:
        return path
    (px, py), (qx, qy) = path
    n = math.hypot(qx - px, qy - py)
    if n <= 5:
        return path
    k = min(1000, math.ceil(n / 5))
    return [(px + (qx - px) * i / k, py + (qy - py) * i / k) for i in range(k + 1)]


def problems(gcode: str):
    """What is wrong with the plate's G-code (at most five problems; none for a safe file). A file with none of the
    markers that end the start sequence (an object label or a layer change) is checked from its first line instead."""
    values = config(gcode)
    w = Walker(values)
    out = w.run(gcode)
    if w.started:
        return out
    w = Walker(values)
    w.printing = True
    return w.run(gcode)
