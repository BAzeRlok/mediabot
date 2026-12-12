from pathlib import PurePosixPath, PureWindowsPath

CATEGORIES = {"movies": "Фильмы", "tv": "Сериалы", "animation": "Мультфильмы"}
ANIMATION_ROOTS = {"mult", "multfilm", "multfilmy", "multiki", "animation", "cartoons", "мультфильмы", "мультики"}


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


def catalog_disk_summary(reports, aliases=None):
    volumes = {}
    aliases = aliases or {}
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
            alias = aliases.get(mount_id)
            disk_id = f"alias:{alias}" if alias else mount_id
            volume = volumes.setdefault(disk_id, {"total_bytes": total, "free_bytes": free,
                                                  "label": alias or mount_id, "categories": {}})
            volume["total_bytes"] = min(volume["total_bytes"], total)
            volume["free_bytes"] = min(volume["free_bytes"], free)
            category = "tv" if kind == "series" else "movies"
            if root.name.casefold() in ANIMATION_ROOTS:
                category = "animation"
            categories = volume["categories"]
            previous = categories.get(category, 0)
            categories[category] = previous + sizes[root] if previous is not None and items is not None else None
    return {"disks": [{"id": disk_id, "label": disk["label"],
                       "total_bytes": disk["total_bytes"], "free_bytes": disk["free_bytes"],
                       "used_bytes": disk["total_bytes"] - disk["free_bytes"],
                       "categories": [{"name": label, "bytes": disk["categories"][key]}
                                      for key, label in CATEGORIES.items() if key in disk["categories"]]}
                      for disk_id, disk in volumes.items()]}


def catalog_disk_rows(report):
    return [{"раздел": " / ".join(category["name"] for category in disk["categories"]),
             "занято_ГиБ": round(disk["used_bytes"] / 1024**3, 1),
             "свободно_ГиБ": round(disk["free_bytes"] / 1024**3, 1),
             "всего_ГиБ": round(disk["total_bytes"] / 1024**3, 1)} for disk in report["disks"]]
