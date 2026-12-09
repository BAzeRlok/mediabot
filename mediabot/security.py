import asyncio
import re
import socket
import time
from ipaddress import ip_address
from urllib.parse import parse_qs, urlsplit

from .clients.http import ServiceError


class RateLimit:
    def __init__(self):
        self.buckets = {}

    def allow(self, key, capacity, per_seconds):
        now = time.monotonic()
        tokens, last = self.buckets.get(key, (capacity, now))
        tokens = min(capacity, tokens + (now - last) * capacity / per_seconds)
        if len(self.buckets) > 4000:
            self.buckets = {k: v for k, v in self.buckets.items() if now - v[1] < 3600}
        self.buckets[key] = (max(0, tokens - 1) if tokens >= 1 else tokens, now)
        return tokens >= 1


def magnet_link(raw):
    try:
        split = urlsplit(raw)
        query = parse_qs(split.query, max_num_fields=40)
        tokens = query.get("xt", [])
        if (len(raw) > 3500 or split.scheme != "magnet" or split.netloc or split.path or split.fragment
                or any(c.isspace() or ord(c) < 32 for c in raw)
                or set(query) - {"xt", "dn", "tr", "xl", "ws"}
                or not tokens or not all(re.fullmatch(r"urn:(?:btih:(?:[a-f0-9]{40}|[a-z2-7]{32})|btmh:1220[a-f0-9]{64})", t,
                                                       re.I) for t in tokens)):
            raise ValueError
        hosts = source_hosts(query.get("tr", []), query.get("ws", []))
    except ValueError:
        raise ServiceError("qBittorrent", "ссылка magnet или её источники не разрешены") from None
    return hosts


def public_address(address):
    ip = ip_address(address)
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


def source_hosts(trackers, seeds):
    if len(trackers) + len(seeds) > 40:
        raise ValueError
    hosts = set()
    for sources, schemes in ((trackers, {"udp", "https", "http"}), (seeds, {"https", "http"})):
        for value in sources:
            parsed = urlsplit(value)
            host = (parsed.hostname or "").rstrip(".")
            if (parsed.scheme not in schemes or not host or parsed.username is not None
                    or parsed.port == 0 or parsed.fragment or "\\" in value
                    or any(ord(c) < 33 for c in value)):
                raise ValueError
            try:
                address = ip_address(host)
            except ValueError:
                domain = host.encode("idna").decode("ascii").lower()
                if not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9-]{2,63}", domain):
                    raise ValueError
                hosts.add(domain)
            else:
                if not public_address(address):
                    raise ValueError
    return tuple(sorted(hosts))


async def check_source_addresses(hosts):
    loop = asyncio.get_running_loop()
    try:
        async with asyncio.timeout(6):
            replies = await asyncio.gather(*(loop.getaddrinfo(host + ".", None, type=socket.SOCK_STREAM)
                                             for host in hosts), return_exceptions=True)
    except TimeoutError:
        raise ServiceError("qBittorrent", "истекло время проверки адресов трекеров или веб-источников") from None
    for result in replies:
        if isinstance(result, OSError):
            raise ServiceError("qBittorrent", "не удалось определить адрес трекера или веб-источника")
        if isinstance(result, BaseException):
            raise result
        if not result or any(not public_address(row[4][0]) for row in result):
            raise ServiceError("qBittorrent", "трекер или веб-источник указывает на непубличный адрес")


def torrent_file(data):
    position, nodes = 0, 0

    def parse(depth=0):
        nonlocal position, nodes
        nodes += 1
        if depth > 18 or nodes > 50_000 or position >= len(data):
            raise ValueError
        token = data[position:position + 1]
        if token in (b"d", b"l"):
            position += 1
            result = {} if token == b"d" else []
            while data[position:position + 1] != b"e":
                item = parse(depth + 1)
                if isinstance(result, dict):
                    if not isinstance(item, bytes) or item in result:
                        raise ValueError
                    result[item] = parse(depth + 1)
                else:
                    result.append(item)
            position += 1
            return result
        if token == b"i":
            end = data.index(b"e", position + 1, position + 24)
            value = int(data[position + 1:end])
            position = end + 1
            return value
        end = data.index(b":", position, position + 10)
        value = int(data[position:end])
        position = end + 1 + value
        if value < 0 or position > len(data):
            raise ValueError
        return data[end + 1:position]

    def path_component(value):
        return (isinstance(value, bytes) and value not in {b"", b".", b".."}
                and not any(x in value for x in (b"\x00", b"/", b"\\", b":")))

    def verify_tree(tree):
        for name, item in tree.items():
            if name and not path_component(name):
                raise ValueError
            if name:
                verify_tree(item)
            elif not isinstance(item, dict) or b"l" in item.get(b"attr", b""):
                raise ValueError

    try:
        torrent = parse()
        if position != len(data) or not isinstance(torrent, dict):
            raise ValueError
        info = torrent[b"info"]
        name = info.get(b"name.utf-8", info[b"name"])
        if not path_component(name) or not path_component(info[b"name"]) or b"l" in info.get(b"attr", b""):
            raise ValueError
        for row in info.get(b"files", []):
            paths = [row[b"path"]] + ([row[b"path.utf-8"]] if b"path.utf-8" in row else [])
            if b"l" in row.get(b"attr", b"") or any(not p or not all(map(path_component, p)) for p in paths):
                raise ValueError
        verify_tree(info.get(b"file tree", {}))
        trackers = [item for level in torrent.get(b"announce-list", []) for item in level]
        if torrent.get(b"announce"):
            trackers.append(torrent[b"announce"])
        if torrent.get(b"nodes"):
            raise ValueError
        seeds = []
        for key in (b"url-list", b"httpseeds"):
            value = torrent.get(key, [])
            seeds.extend([value] if isinstance(value, bytes) else value)
        hosts = source_hosts([item.decode() for item in trackers], [item.decode() for item in seeds])
        return name.decode(errors="replace")[:110], hosts
    except (ValueError, KeyError, AttributeError, TypeError, UnicodeError):
        raise ServiceError("qBittorrent", "файл .torrent или его источники не разрешены") from None
