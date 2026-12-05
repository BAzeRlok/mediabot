from collections import Counter


def rank(items, history, prefs, maximum):
    genres = Counter(genre.casefold() for item in history[:20] for genre in item.get("Genres", []))
    actors = Counter(actor["Name"].casefold() for item in history[:20] for actor in item.get("People", [])
                     if actor.get("Type") == "Actor" and actor.get("Name"))
    genres.update({genre.casefold(): 4 for genre in prefs.get("favorite_genres", [])})
    actors.update({actor.casefold(): 4 for actor in prefs.get("favorite_actors", [])})

    def score(item):
        found_genres = sum(genres[g.casefold()] for g in item.get("Genres", []))
        found_actors = sum(actors[a.get("Name", "").casefold()] for a in item.get("People", [])[:12])
        return (item.get("CommunityRating") or 0) + min(6, found_genres) * 0.4 + min(5, found_actors) * 0.25

    return [item for item in sorted(items, key=score, reverse=True)
            if not (item.get("UserData") or {}).get("Played")][:maximum]
