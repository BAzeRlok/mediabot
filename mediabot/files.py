import os
import shutil
import stat
from collections import defaultdict
from pathlib import Path, PurePosixPath, PureWindowsPath

ROOTS = {"movies": "Фильмы", "tv": "Сериалы", "downloads": "Загрузки"}
CATEGORIES = {"movies": ROOTS["movies"], "tv": ROOTS["tv"], "animation": "Мультфильмы",
              "music": "Музыка", "downloads": ROOTS["downloads"]}
VIDEO = {".mkv", ".mp4", ".avi", ".mov", ".m4v", ".wmv", ".webm", ".ts"}
ANIMATION_ROOTS = {"mult", "multfilm", "multfilmy", "multiki", "animation", "cartoons", "мультфильмы", "мультики"}


def mounted(root: Path, categories=ROOTS):
    return {name: root / name for name in categories if (root / name).is_dir() and not (root / name).is_symlink()}


def present_sonarr_files(tv_mount: Path, series_path: str, records):
    root = tv_mount.resolve(strict=True)
    sonarr_root = PurePosixPath("/tv")
    series = PurePosixPath(series_path)
    ids = set()
    for row in records:
        filename = PurePosixPath(row["path"]) if row.get("path") else series / (row.get("relativePath") or "")
        if filename == series or ".." in filename.parts or not filename.is_relative_to(series):
            raise ValueError("файл за пределами каталога сериала")
        local = root.joinpath(*filename.relative_to(sonarr_root).parts)
        try:
            resolved = local.resolve(strict=True)
            if not resolved.is_relative_to(root):
                raise ValueError("файл за пределами подключённого каталога")
            info = resolved.stat()
        except (FileNotFoundError, NotADirectoryError):
            continue
        if stat.S_ISREG(info.st_mode) and info.st_size > 0:
            ids.add(row["id"])
    return ids


def disk(root: Path):
    result = []
    for key, path in mounted(root).items():
        usage = shutil.disk_usage(path)
        result.append({"раздел": ROOTS[key], "занято_ГиБ": round(usage.used / 1024**3, 1),
                       "свободно_ГиБ": round(usage.free / 1024**3, 1),
                       "всего_ГиБ": round(usage.total / 1024**3, 1)})
    return result


def disk_summary(root: Path, inventory):
    volumes = {}
    for key, path in mounted(root, CATEGORIES).items():
        statvfs = os.statvfs(path)
        fs_id = statvfs.f_fsid or path.stat().st_dev
        if fs_id not in volumes:
            usage = shutil.disk_usage(path)
            volumes[fs_id] = {"total_bytes": usage.total, "used_bytes": usage.used,
                              "free_bytes": usage.free, "categories": []}
        category = inventory.get(key, {})
        volumes[fs_id]["categories"].append({"name": CATEGORIES[key], "bytes": category.get("занято_байт"),
                                             "partial": category.get("частичный_обход", False)})
    return {"disks": list(volumes.values()), "shared_files": inventory["общие_файлы"]}


def catalog_path(value):
    if not isinstance(value, str) or not value:
        return None
    windows = PureWindowsPath(value)
    path = windows if windows.drive else PurePosixPath(value)
    return path if path.is_absolute() and ".." not in path.parts else None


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
                by_root[root] = capacities[mount]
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
            size = ((item.get("statistics") or {}).get("sizeOnDisk") if kind == "series"
                    else item.get("sizeOnDisk"))
            if size is None and kind == "movie":
                size = (item.get("movieFile") or {}).get("size")
            if type(size) is int and size >= 0:
                sizes[root] += size
        for root, (total, free) in by_root.items():
            volume = volumes.setdefault((total, free), {"total_bytes": total, "free_bytes": free, "categories": {}})
            category = "tv" if kind == "series" else "movies"
            if root.name.casefold() in ANIMATION_ROOTS:
                category = "animation"
            categories = volume["categories"]
            previous = categories.get(category, 0)
            categories[category] = previous + sizes[root] if previous is not None and items is not None else None
    return {"disks": [{"total_bytes": disk["total_bytes"], "free_bytes": disk["free_bytes"],
                       "used_bytes": disk["total_bytes"] - disk["free_bytes"],
                       "categories": [{"name": label, "bytes": disk["categories"][key], "partial": False}
                                      for key, label in CATEGORIES.items() if key in disk["categories"]]}
                      for disk in volumes.values()],
            "shared_files": False, "catalog": True}


def catalog_disk_rows(report):
    return [{"раздел": " / ".join(category["name"] for category in disk["categories"]),
             "занято_ГиБ": round(disk["used_bytes"] / 1024**3, 1),
             "свободно_ГиБ": round(disk["free_bytes"] / 1024**3, 1),
             "всего_ГиБ": round(disk["total_bytes"] / 1024**3, 1)} for disk in report["disks"]]


def inventory(root: Path, limit=50000):
    result, groups = {}, defaultdict(list)
    owners = {}
    shared = False
    for name, folder in mounted(root, CATEGORIES).items():
        total, allocated, count, examined, big, media = 0, 0, 0, 0, [], []
        incomplete = False

        def skipped(_):
            nonlocal incomplete
            incomplete = True

        for current, dirs, files in os.walk(folder, followlinks=False, onerror=skipped):
            dirs[:] = [d for d in dirs if not Path(current, d).is_symlink()]
            for filename in files:
                examined += 1
                if examined > limit:
                    break
                path = Path(current, filename)
                try:
                    info = path.stat(follow_symlinks=False)
                except OSError:
                    incomplete = True
                    continue
                if not stat.S_ISREG(info.st_mode):
                    continue
                count += 1
                total += info.st_size
                if info.st_nlink <= 1:
                    allocated += info.st_blocks * 512
                else:
                    identity = (info.st_dev, info.st_ino)
                    if identity not in owners:
                        owners[identity] = name
                        allocated += info.st_blocks * 512
                    elif owners[identity] != name:
                        shared = True
                rel = str(path.relative_to(folder))
                if info.st_size >= 100 * 1024**2:
                    big.append((info.st_size, rel))
                if path.suffix.casefold() in VIDEO:
                    item = (name, rel, info.st_ino, info.st_dev)
                    groups[(filename.casefold(), info.st_size)].append(item)
                    media.append((rel, info.st_ino, info.st_dev))
            if examined > limit:
                break
        result[name] = {"файлов": count, "размер_ГиБ": round(total / 1024**3, 2), "занято_байт": allocated,
                        "частичный_обход": incomplete or examined > limit,
                        "крупные": [{"файл": rel, "ГиБ": round(size / 1024**3, 2)}
                                   for size, rel in sorted(big, reverse=True)[:12]], "media": media}
    duplicates = [[f"{name}/{rel}" for name, rel, *_ in rows] for rows in groups.values()
                  if len({(inode, device) for _, _, inode, device in rows}) > 1]
    result["потенциальные_дубликаты"] = duplicates[:15]
    result["общие_файлы"] = shared
    return result


def unimported(result):
    known = {(inode, dev) for section in ("movies", "tv") for _, inode, dev in result.get(section, {}).get("media", [])}
    names = {Path(path).name.casefold() for section in ("movies", "tv")
             for path, *_ in result.get(section, {}).get("media", [])}
    return [path for path, inode, dev in result.get("downloads", {}).get("media", [])
            if (inode, dev) not in known and Path(path).name.casefold() not in names][:25]
