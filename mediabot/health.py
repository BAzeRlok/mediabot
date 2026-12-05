import json
from urllib.request import urlopen


def main():
    with urlopen("http://127.0.0.1:8077/health", timeout=3) as response:
        payload = json.load(response)
    if payload.get("status") != "ok":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
