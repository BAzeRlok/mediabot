import asyncio
import time
from hashlib import sha256
from itertools import combinations
from pathlib import PurePosixPath, PureWindowsPath

CATEGORIES = {"movies": "Фильмы", "tv": "Сериалы", "animation": "Мультфильмы"}
ANIMATION_ROOTS = {"mult", "multfilm", "multfilmy", "multiki", "animation", "cartoons", "мультфильмы", "мультики"}
DISK_OBSERVATIONS = 8
MATCHING_FREE_VALUES = 3
FREE_SPACE_DRIFT = 64 * 1024**2
DIVERGENT_READINGS = 3
DIVERGENT_INTERVAL = 30


def catalog_path(value):
    if not isinstance(value, str) or not value:
        return None
    windows = PureWindowsPath(value)
    path = windows if windows.drive else PurePosixPath(value)
    return path if path.is_absolute() and ".." not in path.parts else None


def catalog_item_size(kind, item):
    if kind == "series":
        return (item.get("statistics") or {}).get("sizeOnDisk")
    size = item.get("sizeOnDisk")
    return (item.get("movieFile") or {}).get("size") if size is None else size


def catalog_disk_summary(reports):
    volumes = {}
    for kind, roots, disks, items in reports:
        capacities = {}
        for row in disks or []:
            path = catalog_path(row.get("path"))
            total, free = row.get("totalSpace"), row.get("freeSpace")
            if path and type(total) is int and type(free) is int and total > 0 and 0 <= free <= total:
                capacities[path] = total, free
        by_root = {}
        for row in roots or []:
            root = catalog_path(row.get("path"))
            if root is None or row.get("accessible") is False:
                continue
            mount = max((path for path in capacities if root.is_relative_to(path)),
                        key=lambda path: len(path.parts), default=None)
            if mount is not None:
                by_root[root] = mount
        if not by_root:
            continue
        sizes = dict.fromkeys(by_root, 0)
        ordered_roots = sorted(by_root, key=lambda path: len(path.parts), reverse=True)
        for item in items or []:
            path = catalog_path(item.get("path")) or catalog_path(item.get("rootFolderPath"))
            if path is None:
                continue
            root = next((root for root in ordered_roots if path.is_relative_to(root)), None)
            if root is None:
                continue
            size = catalog_item_size(kind, item)
            if type(size) is int and size >= 0:
                sizes[root] += size
        service = "sonarr" if kind == "series" else "radarr"
        for root, mount in by_root.items():
            total, free = capacities[mount]
            mount_id = f"{service}:{mount.as_posix()}"
            volume = volumes.setdefault(mount_id, {"total_bytes": total, "free_bytes": free,
                                                   "label": mount_id, "categories": {}})
            category = "tv" if kind == "series" else "movies"
            if root.name.casefold() in ANIMATION_ROOTS:
                category = "animation"
            categories = volume["categories"]
            previous = categories.get(category, 0)
            categories[category] = previous + sizes[root] if previous is not None and items is not None else None
    return {"disks": [{"id": disk_id, "label": disk["label"],
                       "mounts": [disk_id],
                       "total_bytes": disk["total_bytes"], "free_bytes": disk["free_bytes"],
                       "used_bytes": disk["total_bytes"] - disk["free_bytes"],
                       "categories": [{"name": label, "bytes": disk["categories"][key]}
                                      for key, label in CATEGORIES.items() if key in disk["categories"]]}
                      for disk_id, disk in volumes.items()]}


class DiskIdentity:
    def __init__(self, db, endpoints):
        ident = sha256("\0".join(endpoints).encode()).hexdigest()[:16]
        self.key = "disk-identities:" + ident
        self.db = db
        self.lock = asyncio.Lock()
        self.observed_at = 0.0

    async def merge(self, report, *, observed_at):
        disks = {disk["id"]: disk for disk in report["disks"]}
        if not disks:
            return report
        frame = {mount: [disk["total_bytes"], disk["free_bytes"]] for mount, disk in disks.items()}
        async with self.lock:
            saved = await self.db.snapshot(self.key) or {}
            samples = saved.get("samples", [])
            fresh = observed_at >= self.observed_at
            if fresh and (not samples or frame != samples[-1]):
                samples = [*samples, frame][-DISK_OBSERVATIONS:]
            self.observed_at = max(self.observed_at, observed_at)
            links = {(left, right): total for left, right, total in saved.get("links", [])}
            conflicts = {(left, right): (count, checked) for left, right, count, checked in saved.get("conflicts", [])}
            remembered = set().union(*(sample.keys() for sample in samples))
            links = {pair: total for pair, total in links.items() if set(pair) <= remembered}
            conflicts = {pair: reading for pair, reading in conflicts.items() if set(pair) <= remembered}
            groups = {mount: {mount} for mount in disks}
            blocked = set()
            now = int(time.time())
            for left, right in combinations(sorted(disks), 2):
                pair = left, right
                total, left_free = frame[left]
                right_total, right_free = frame[right]
                difference = abs(left_free - right_free)
                if total != right_total:
                    links.pop(pair, None)
                    conflicts.pop(pair, None)
                    blocked.add(pair)
                    continue
                if links.get(pair) != total:
                    links.pop(pair, None)
                    if fresh and difference <= FREE_SPACE_DRIFT and matching_space_changes(samples, left, right, total):
                        links[pair] = total
                        conflicts.pop(pair, None)
                if links.get(pair) == total and fresh:
                    if difference <= FREE_SPACE_DRIFT:
                        conflicts.pop(pair, None)
                    else:
                        count, checked = conflicts.get(pair, (0, 0))
                        if not count or now - checked >= DIVERGENT_INTERVAL:
                            conflicts[pair] = count + 1, now
                if conflicts.get(pair, (0, 0))[0] >= DIVERGENT_READINGS:
                    links.pop(pair, None)
                    blocked.add(pair)
            for left, right in sorted(links):
                if left not in groups or right not in groups or groups[left] is groups[right]:
                    continue
                joined = groups[left] | groups[right]
                if not any(a in joined and b in joined for a, b in blocked):
                    for mount in joined:
                        groups[mount] = joined
            state = {"samples": samples, "links": [[*pair, total] for pair, total in sorted(links.items())],
                     "conflicts": [[*pair, count, checked] for pair, (count, checked) in sorted(conflicts.items())]}
            if fresh and state != saved:
                await self.db.record_events(self.key, state, [])
        merged = []
        seen = set()
        for mount, disk in disks.items():
            members = sorted(groups[mount])
            if mount in seen:
                continue
            seen.update(members)
            if len(members) == 1:
                merged.append(disk)
                continue
            categories = {}
            for member in members:
                for item in disks[member]["categories"]:
                    previous = categories.get(item["name"], 0)
                    size = item["bytes"]
                    categories[item["name"]] = previous + size if previous is not None and size is not None else None
            paths = dict.fromkeys(member.split(":", 1)[1] for member in members)
            # The services can measure the same disk at slightly different times.
            free = min(disks[member]["free_bytes"] for member in members)
            merged.append(disk | {"id": members[0], "label": ", ".join(paths),
                                  "mounts": members, "free_bytes": free, "used_bytes": disk["total_bytes"] - free,
                                  "categories": [
                                      {"name": name, "bytes": categories[name]}
                                      for name in CATEGORIES.values() if name in categories]})
        return {"disks": merged}


def matching_space_changes(samples, left, right, total):
    matched = set()
    for sample in reversed(samples):
        if left not in sample or right not in sample:
            continue
        left_total, left_free = sample[left]
        right_total, right_free = sample[right]
        if left_total != total or right_total != total or abs(left_free - right_free) > FREE_SPACE_DRIFT:
            break
        if left_free == right_free:
            matched.add(left_free)
        if len(matched) >= MATCHING_FREE_VALUES:
            return True
    return False


def catalog_disk_rows(report):
    return [{"раздел": " / ".join(category["name"] for category in disk["categories"]),
             "занято_ГиБ": round(disk["used_bytes"] / 1024**3, 1),
             "свободно_ГиБ": round(disk["free_bytes"] / 1024**3, 1),
             "всего_ГиБ": round(disk["total_bytes"] / 1024**3, 1)} for disk in report["disks"]]
