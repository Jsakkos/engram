"""A TMDB DVD episode group organized by retail volume (GitHub #1008).

Shape of TMDB's DVD group for Teenage Mutant Ninja Turtles (1987, show 160):
entries named "Volume N (DVD)", where volumes 3 to 5 split aired season 3 into
twelve-episode discs. Volume 4 holds S03E13-E24 and volume 5 S03E25-E36, which is
the exact renumbering the reporter's jobs show. Group names and ranges are
TMDB's; the rest of the payload is reduced to the fields the projection reads.
"""

TMNT = 160
TMNT_DVD_GROUP = "5c309fb20e0a2666043a03d3"

_VOLUMES = {3: range(1, 13), 4: range(13, 25), 5: range(25, 37)}

GROUP_LIST = [
    {"id": TMNT_DVD_GROUP, "name": "DVD", "type": 3, "episode_count": 36, "group_count": 3}
]
GROUP_DETAIL = {
    "id": TMNT_DVD_GROUP,
    "type": 3,
    "groups": [
        {
            "name": f"Volume {volume} (DVD)",
            "order": volume,
            "episodes": [
                {"season_number": 3, "episode_number": number, "order": position}
                for position, number in enumerate(numbers)
            ],
        }
        for volume, numbers in _VOLUMES.items()
    ],
}


def patch_tmdb(monkeypatch) -> None:
    """Serve the volume-based group from the TMDB fetchers."""
    monkeypatch.setattr(
        "app.core.episode_ordering.tmdb_client.fetch_episode_groups",
        lambda show_id, api_key: GROUP_LIST,
    )
    monkeypatch.setattr(
        "app.core.episode_ordering.tmdb_client.fetch_episode_group",
        lambda group_id, api_key: GROUP_DETAIL if group_id == TMNT_DVD_GROUP else None,
    )
