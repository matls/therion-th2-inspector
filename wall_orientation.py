"""Orientation checks for simple, explicitly connected TH2 wall contours."""
from collections import defaultdict


def trace(rows, close):
    points = [rows[0][-2:]]
    for row in rows[1:]:
        if len(row) == 6:
            a = points[-1]
            b, c, d = row[:2], row[2:4], row[4:]
            for step in range(1, 17):
                t = step / 16
                u = 1 - t
                points.append(tuple(u**3*x + 3*u*u*t*y + 3*u*t*t*z + t**3*w
                                    for x, y, z, w in zip(a, b, c, d)))
        else:
            points.append(row)
    if close and points[0] != points[-1]:
        points.append(points[0])
    return points


def cross(a, b, c):
    return (b[0]-a[0])*(c[1]-a[1]) - (b[1]-a[1])*(c[0]-a[0])


def simple(points):
    edges = [(a, b) for a, b in zip(points, points[1:]) if a != b]
    for i, (a, b) in enumerate(edges):
        for j in range(i+2, len(edges)):
            if i == 0 and j == len(edges)-1:
                continue
            c, d = edges[j]
            if any(max(a[k], b[k]) < min(c[k], d[k]) or max(c[k], d[k]) < min(a[k], b[k])
                   for k in (0, 1)):
                continue
            if cross(a,b,c)*cross(a,b,d) <= 0 and cross(c,d,a)*cross(c,d,b) <= 0:
                return False
    return True


def enclosed(point, ring):
    x, y = point
    return sum((a[1] > y) != (b[1] > y) and
               x < a[0] + (b[0]-a[0])*(y-a[1])/(b[1]-a[1])
               for a, b in zip(ring, ring[1:])) % 2 == 1


def inspect(group):
    endpoints = defaultdict(list)
    for i, (_, _, p) in enumerate(group):
        endpoints[p[0]].append(i)
        endpoints[p[-1]].append(i)
    remaining = set(range(len(group)))
    contours, skipped = [], 0
    while remaining:
        start = min(remaining)
        component, pending = set(), [start]
        while pending:
            i = pending.pop()
            if i in component:
                continue
            component.add(i)
            p = group[i][2]
            pending.extend(endpoints[p[0]] + endpoints[p[-1]])
        remaining -= component
        if any(len(endpoints[end]) != 2 for i in component for end in (group[i][2][0], group[i][2][-1])):
            skipped += len(component)
            continue
        i, forward = start, True
        used, order, points = set(), [], []
        while i not in used:
            used.add(i)
            _, _, p = group[i]
            p = p if forward else p[::-1]
            points.extend(p if not points else p[1:])
            order.append((i, forward))
            candidates = [k for k in endpoints[p[-1]] if k not in used]
            if not candidates:
                break
            i = candidates[0]
            forward = group[i][2][0] == p[-1]
        if used != component or points[0] != points[-1] or not simple(points):
            skipped += len(component)
            continue
        area = sum(a[0]*b[1]-b[0]*a[1] for a,b in zip(points,points[1:]))
        if abs(area) < 1e-8:
            skipped += len(component)
            continue
        contours.append((points, area, order))

    findings = []
    for points, area, order in contours:
        for i, forward in order:
            line, options, _ = group[i]
            outline = options.get("-outline", "out")
            if outline not in ("in", "out"):
                skipped += 1
                continue
            # A nested contour without a declared role is ambiguous.
            if "-outline" not in options and any(ring is not points and enclosed(points[0], ring)
                                                for ring, _, _ in contours):
                skipped += 1
                continue
            left_is_inside = (area > 0) == forward
            if options.get("-reverse") == "on":
                left_is_inside = not left_is_inside
            findings.append({"line": line, "outline": outline,
                             "status": "ok" if left_is_inside == (outline == "out") else "review"})
    return findings, skipped


