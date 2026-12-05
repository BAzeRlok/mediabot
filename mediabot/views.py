def compact(row, keys):
    return {key: row[key] for key in keys.split() if row.get(key) is not None}


def arr_view(row, more=False):
    data = compact(row, "id title originalTitle year tmdbId tvdbId monitored hasFile status qualityProfileId "
                   "seriesType airDate airDateUtc seasonNumber episodeNumber inCinemas digitalRelease physicalRelease")
    if row.get("statistics"):
        data.update(compact(row["statistics"], "episodeCount episodeFileCount totalEpisodeCount sizeOnDisk"))
    if row.get("seasons"):
        data["seasons"] = [
            compact(s, "seasonNumber monitored")
            | compact(s.get("statistics") or {}, "episodeFileCount totalEpisodeCount")
            for s in row["seasons"][:80]
        ]
    if row.get("overview"):
        data["описание"] = row["overview"][:700 if more else 240]
    if row.get("series"):
        data["сериал"] = row["series"].get("title")
    if row.get("alternateTitles"):
        data["названия"] = [x.get("title") for x in row["alternateTitles"][:6]]
    return data


def jelly_view(row, more=False):
    data = compact(row, "Id Name Type ProductionYear CommunityRating OfficialRating Genres DateCreated SeriesName "
                   "ParentIndexNumber IndexNumber Status")
    if row.get("RunTimeTicks"):
        data["минуты"] = round(row["RunTimeTicks"] / 600_000_000)
    if row.get("People"):
        data["актёры"] = [p.get("Name") for p in row["People"] if p.get("Type") == "Actor"][:10 if more else 4]
    if row.get("Overview"):
        data["описание"] = row["Overview"][:800 if more else 180]
    if row.get("UserData"):
        data["просмотр"] = compact(row["UserData"], "Played PlayedPercentage LastPlayedDate IsFavorite")
    if more:
        data["дорожки"] = [compact(s, "Type Language Codec Width Height DisplayTitle IsExternal")
                           for s in row.get("MediaStreams", [])][:25]
    return data


def qb_view(row):
    result = compact(row, "hash name state size category tags priority num_seeds num_leechs num_complete num_incomplete "
                     "dlspeed upspeed amount_left")
    if row.get("progress") is not None:
        result["процент"] = round(row["progress"] * 100, 1)
    eta = row.get("eta")
    if isinstance(eta, int) and 0 <= eta < 8640000:
        result["ETA_сек"] = eta
    return result
