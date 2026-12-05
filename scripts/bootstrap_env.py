"""Initialize the private MediaBot configuration from local media services."""

import argparse
import os
import re
import secrets
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import urlsplit


def options(path, directory):
    options = dict(line.split("=", 1) for line in path.read_text().splitlines()
                   if line and not line.startswith("#") and "=" in line)
    docker_home = directory.parent
    for name in ("SONARR", "RADARR", "PROWLARR"):
        try:
            root = ET.parse(docker_home / name.lower() / "config.xml").getroot()
            options[name + "_API_KEY"] = root.findtext("ApiKey") or ""
            port = int(root.findtext("Port") or urlsplit(options[name + "_URL"]).port)
            base = (root.findtext("UrlBase") or "").strip("/")
            options[name + "_URL"] = f"http://{name.lower()}:{port}" + ("/" + base if base else "")
        except (OSError, ET.ParseError, ValueError):
            options[name + "_API_KEY"] = os.environ.get(name + "_API_KEY", "")
    for name in ("JELLYFIN_API_KEY", "QB_USERNAME", "QB_PASSWORD", "TELEGRAM_BOT_TOKEN",
                 "TELEGRAM_ALLOWED_USERS", "TELEGRAM_ADMIN_USERS", "OPENAI_API_KEY"):
        options[name] = os.environ.get(name, "")
    options["HOME_ASSISTANT_API_TOKEN"] = secrets.token_urlsafe(36)
    return options


def env_line(name, value):
    if any(ord(c) < 32 for c in value):
        raise ValueError(f"{name}: недопустимое значение")
    if not value or re.fullmatch(r"[a-zA-Z0-9_.,:/@+-]+", value):
        return f"{name}={value}\n"
    return f"{name}='" + value.replace("'", "\\'") + "'\n"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    parser.add_argument("--template", type=Path)
    args = parser.parse_args()
    file = args.directory / ".env"
    if file.exists():
        return
    values = options(args.template or args.directory / ".env.example", args.directory)
    lines = "".join(env_line(name, value) for name, value in values.items())
    try:
        fd = os.open(file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return
    with os.fdopen(fd, "w") as stream:
        stream.write(lines)
    print("Создан .env с правами 0600. Значения скрыты.")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"Не удалось создать конфигурацию ({type(exc).__name__})", file=sys.stderr)
        raise SystemExit(1) from None
