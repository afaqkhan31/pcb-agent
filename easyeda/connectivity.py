
import json
import math


def distance(a, b):
    return math.hypot(a["x"] - b["x"], a["y"] - b["y"])


def point_to_segment(p, a, b):
    dx = b["x"] - a["x"]
    dy = b["y"] - a["y"]

    if dx == 0 and dy == 0:
        return distance(p, a)

    t = (
        (p["x"] - a["x"]) * dx
        + (p["y"] - a["y"]) * dy
    ) / (dx * dx + dy * dy)

    t = max(0.0, min(1.0, t))

    nearest = {
        "x": a["x"] + t * dx,
        "y": a["y"] + t * dy
    }

    return distance(p, nearest)


def tracks_touch(a, b):
    endpoints_a = [a["start"], a["end"]]
    endpoints_b = [b["start"], b["end"]]
    tolerance = (a["width"] + b["width"]) / 2

    for p in endpoints_a:
        if point_to_segment(p, b["start"], b["end"]) <= tolerance:
            return True

    for p in endpoints_b:
        if point_to_segment(p, a["start"], a["end"]) <= tolerance:
            return True

    return False


def _net_components(items):
    pads = [
        x for x in items
        if x.get("pcbItemPrimitiveType") == "Pad"
        and isinstance(x.get("center"), dict)
    ]

    tracks = [
        x for x in items
        if x.get("pcbItemPrimitiveType") == "Track"
        and x.get("layerId") == 2
        and isinstance(x.get("start"), dict)
        and isinstance(x.get("end"), dict)
    ]

    graph = {i: set() for i in range(len(tracks) + len(pads))}

    for i, track_a in enumerate(tracks):
        for j in range(i + 1, len(tracks)):
            if tracks_touch(track_a, tracks[j]):
                graph[i].add(j)
                graph[j].add(i)

    for i, pad in enumerate(pads, start=len(tracks)):
        center = pad["center"]
        radius = max(
            pad.get("bottomWidth", 0),
            pad.get("bottomHeight", 0)
        ) / 2

        for j, track in enumerate(tracks):
            if point_to_segment(
                center, track["start"], track["end"]
            ) <= radius + track.get("width", 0) / 2:
                graph[i].add(j)
                graph[j].add(i)

    visited = set()
    components = []

    for start in graph:
        if start in visited:
            continue

        stack = [start]
        visited.add(start)
        component = []

        while stack:
            current = stack.pop()
            component.append(current)

            for neighbour in graph[current]:
                if neighbour not in visited:
                    visited.add(neighbour)
                    stack.append(neighbour)

        components.append(component)

    pad_groups = []

    for component in components:
        group = [
            pads[index - len(tracks)]
            for index in component
            if index >= len(tracks)
        ]

        if group:
            pad_groups.append(group)

    return pads, tracks, components, pad_groups


def check_connectivity(nets):
    results = {}

    for net_name, items in nets.items():
        pads, tracks, components, pad_groups = _net_components(items)

        connected = (
            len(components) == 1
            and len(pad_groups) == 1
            and len(pads) > 0
            and len(tracks) > 0
        )

        results[net_name] = {
            "pads": len(pads),
            "tracks": len(tracks),
            "groups": len(components),
            "pad_groups": len(pad_groups),
            "preliminary_connected": connected
        }

        print(
            f"\n{net_name}: {len(pads)} pads, "
            f"{len(tracks)} bottom-layer tracks"
        )
        print("  Connected copper groups:", len(components))
        print("  Groups containing pads:", len(pad_groups))

        if connected:
            print("  Preliminary result: one connected network")
        else:
            print("  Result: connectivity needs inspection")

    return results


def _nearest_pad_pair(group_a, group_b):
    best = None

    for pad_a in group_a:
        for pad_b in group_b:
            point_a = pad_a["center"]
            point_b = pad_b["center"]
            length = distance(point_a, point_b)

            if best is None or length < best["distance"]:
                best = {
                    "from": {
                        "pad_number": str(pad_a.get("num", "")),
                        "parent_id": pad_a.get("parentId"),
                        "pad_id": pad_a.get("globalIndex"),
                        "x": point_a["x"],
                        "y": point_a["y"]
                    },
                    "to": {
                        "pad_number": str(pad_b.get("num", "")),
                        "parent_id": pad_b.get("parentId"),
                        "pad_id": pad_b.get("globalIndex"),
                        "x": point_b["x"],
                        "y": point_b["y"]
                    },
                    "distance": round(length, 3)
                }

    return best


def _minimum_jumper_tree(net_name, pad_groups):
    if len(pad_groups) < 2:
        return []

    visited = {0}
    edges = []

    while len(visited) < len(pad_groups):
        best_edge = None
        best_group = None

        for group_index in visited:
            for candidate_index in range(len(pad_groups)):
                if candidate_index in visited:
                    continue

                candidate = _nearest_pad_pair(
                    pad_groups[group_index],
                    pad_groups[candidate_index]
                )

                if candidate is not None and (
                    best_edge is None
                    or candidate["distance"] < best_edge["distance"]
                ):
                    best_edge = candidate
                    best_group = candidate_index

        if best_edge is None:
            break

        best_edge["net"] = net_name
        edges.append(best_edge)
        visited.add(best_group)

    return edges


def plan_manual_jumpers(nets, failed_nets, max_jumpers=3):
    plan = []
    unresolved = []
    required_count = 0

    for net_name in failed_nets:
        if not isinstance(net_name, str) or net_name not in nets:
            unresolved.append(str(net_name))
            continue

        _, _, _, pad_groups = _net_components(nets[net_name])
        edges = _minimum_jumper_tree(net_name, pad_groups)

        required_count += max(0, len(pad_groups) - 1)

        if len(pad_groups) < 2 or len(edges) != len(pad_groups) - 1:
            unresolved.append(net_name)
            continue

        remaining = max_jumpers - len(plan)
        plan.extend(edges[:max(0, remaining)])

        if len(edges) > max(0, remaining):
            unresolved.append(net_name)

    return {
        "jumpers": plan,
        "required_jumpers": required_count,
        "planned_jumpers": len(plan),
        "max_jumpers": max_jumpers,
        "unresolved_nets": unresolved
    }


def main():
    with open(
        "output/pcb_connectivity.json",
        encoding="utf-8"
    ) as f:
        nets = json.load(f)

    check_connectivity(nets)


if __name__ == "__main__":
    main()
