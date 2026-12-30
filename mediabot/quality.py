import re


RESOLUTIONS = {"4k": "2160p", "2k": "1440p", "2160p": "2160p", "1440p": "1440p", "1080p": "1080p",
               "720p": "720p", "576p": "576p", "480p": "480p", "sd": "SD"}
HDR_FORMAT = re.compile(r"(?<!\w)(?:hdr(?:10\+?|10plus)?|dolby[ ._-]*vision|dovi|dv|hlg)(?!\w)", re.I)
SDR_FORMAT = re.compile(r"(?<!\w)(?:sdr|bt[ ._-]*709)(?!\w)", re.I)
QUALITY_PRESETS = ("2160p HDR", "2160p SDR", "1440p HDR", "1440p SDR", "1080p HDR", "1080p SDR",
                   "2160p", "1440p", "1080p", "720p", "SD")


def quality_rules(values):
    rules = []
    for value in values:
        parts = value.casefold().replace("к", "k").replace("р", "p").split()
        if not parts or parts[0] not in RESOLUTIONS or parts[1:] not in ([], ["hdr"], ["sdr"]):
            raise ValueError("Укажите разрешение и, при необходимости, HDR или SDR.")
        rule = " ".join((RESOLUTIONS[parts[0]], *map(str.upper, parts[1:])))
        if rule not in rules:
            rules.append(rule)
    return rules


def video_range(text):
    if HDR_FORMAT.search(text):
        return "HDR"
    if SDR_FORMAT.search(text):
        return "SDR"
    return ""


def quality_rank(rules, resolution, dynamic_range):
    specific = f"{resolution} {dynamic_range}"
    return next((len(rules) - index for index, rule in enumerate(rules) if rule in {resolution, specific}), 0)
