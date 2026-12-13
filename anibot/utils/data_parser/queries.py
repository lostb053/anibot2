"""AniList GraphQL query strings for anime and manga: cards, info sections, browse and schedule."""

from __future__ import annotations

ANIME_TEMPLATE = """{name}

**ID | MAL ID:** `{media_id}` | `{mal_id}`
{bullet}**{source_label}:** `{source}`
{bullet}**{type_label}:** `{media_format}`{score_line}{duration_line}{user_data}
{status_air}{genres_line}{tags_line}

🎬 {trailer_link}
📖 <a href="{synopsis_url}">Synopsis</a>
📺 <a href="https://t.me/{bot_username}?start=watchlinks_{media_id}">Where to watch</a>
🌐 <a href="{site_url}">Official Site</a>
✨ <a href="https://t.me/{bot_username}?start=anirec_{media_id}">Recommendations</a>

{relation_lines}"""

# GraphQL Queries.
ANIME_QUERY = """
query ($id: Int, $idMal:Int, $search: String) {
    Media (id: $id, idMal: $idMal, search: $search, type: ANIME) {
        id
        idMal
        title {
            romaji
            english
            native
        }
        format
        status
        episodes
        duration
        countryOfOrigin
        source (version: 2)
        trailer {
            id
            site
        }
        genres
        tags {
            name
        }
        averageScore
        relations {
            edges {
                node {
                    title {
                        romaji
                        english
                    }
                    id
                    type
                }
                relationType
            }
        }
        nextAiringEpisode {
            timeUntilAiring
            episode
        }
        isAdult
        isFavourite
        mediaListEntry {
            status
            score
            progress
            id
        }
        siteUrl
        externalLinks { site url type language isDisabled }
    }
}
"""

ISADULT = """
query ($id: Int) {
    Media (id: $id) {
        isAdult
    }
}
"""

BROWSE_QUERY = """
query ($s: MediaSeason, $y: Int, $sort: [MediaSort], $isAdult: Boolean) {
    Page {
        media (season: $s, seasonYear: $y, sort: $sort, isAdult: $isAdult) {
            id
            title {
                romaji
            }
            format
        }
    }
}
"""

AIR_QUERY = """
query ($search: String, $page: Int) {
    Page (perPage: 1, page: $page) {
        pageInfo {
            total
            hasNextPage
            lastPage
        }
        media (search: $search, type: ANIME) {
            id
            title {
                romaji
                english
            }
            status
            countryOfOrigin
            nextAiringEpisode {
                timeUntilAiring
                episode
            }
            siteUrl
            isFavourite
            isAdult
            mediaListEntry {
                status
                id
            }
        }
    }
}
"""

DES_INFO_QUERY = """
query ($id: Int) {
    Media (id: $id) {
        id
        isAdult
        description (asHtml: false)
    }
}
"""

CHA_INFO_QUERY = """
query ($id: Int, $page: Int) {
    Media (id: $id, type: ANIME) {
        id
        isAdult
        characters (page: $page, perPage: 25, sort: ROLE) {
            pageInfo {
                hasNextPage
                lastPage
                total
            }
            edges {
                node {
                    name {
                        full
                    }
                }
                role
            }
        }
    }
}
"""

REL_INFO_QUERY = """
query ($id: Int) {
    Media (id: $id, type: ANIME) {
        id
        isAdult
        relations {
            edges {
                node {
                    title {
                        romaji
                    }
                    type
                    isAdult
                }
                relationType
            }
        }
    }
}
"""

PAGE_QUERY = """
query ($id: Int, $search: String, $page: Int) {
    Page (perPage: 1, page: $page) {
        pageInfo {
            total
            hasNextPage
            lastPage
        }
        media (id: $id, search: $search, type: ANIME) {
            id
            idMal
            title {
                romaji
                english
                native
            }
            format
            status
            episodes
            duration
            countryOfOrigin
            source (version: 2)
            trailer {
                id
                site
            }
            genres
            tags {
                name
            }
            averageScore
            relations {
                edges {
                    node {
                        title {
                            romaji
                            english
                        }
                        id
                        type
                    }
                    relationType
                }
            }
            nextAiringEpisode {
                timeUntilAiring
                episode
            }
            isAdult
            isFavourite
            mediaListEntry {
                status
                score
                progress
                id
            }
            siteUrl
            externalLinks { site url type language isDisabled }
        }
    }
}
"""

MANGA_QUERY = """
query ($id: Int, $search: String, $page: Int) {
    Page (perPage: 1, page: $page) {
        pageInfo {
            total
            hasNextPage
            lastPage
        }
        media (id: $id, search: $search, type: MANGA) {
            id
            title {
                romaji
                english
                native
            }
            format
            type
            countryOfOrigin
            source (version: 2)
            status
            description(asHtml: true)
            chapters
            isFavourite
            mediaListEntry {
                status
                score
                progress
                id
            }
            volumes
            averageScore
            siteUrl
            externalLinks { site url type language isDisabled }
            isAdult
        }
    }
}
"""

DESC_INFO_QUERY = """
query ($id: Int) {
    Character (id: $id) {
        image {
            large
        }
        description(asHtml: false)
    }
}
"""

WATCH_LINKS_QUERY = """
query ($id: Int) {
    Media (id: $id) {
        id
        title {
            romaji
            english
        }
        siteUrl
        externalLinks {
            site
            url
            type
            language
            isDisabled
        }
    }
}
"""

RECOMMENDATIONS_QUERY = """
query ($id: Int) {
    Media (id: $id) {
        recommendations (perPage: 25) {
            edges {
                node {
                    mediaRecommendation {
                        title {
                            romaji
                        }
                        id
                        siteUrl
                    }
                }
            }
        }
    }
}
"""

ARCHIVE_QUERY = """
query ($page: Int, $season: MediaSeason, $seasonYear: Int, $isAdult: Boolean) {
    Page (page: $page, perPage: 10) {
        pageInfo {
            total
            currentPage
            lastPage
            hasNextPage
        }
        media (type: ANIME, seasonYear: $seasonYear, season: $season, sort: POPULARITY_DESC, isAdult: $isAdult) {
            id
            title {
                romaji
                english
            }
            format
            episodes
            averageScore
            isAdult
            siteUrl
        }
    }
}
"""

AIRING_SCHEDULE_QUERY = """
query ($start: Int, $end: Int, $page: Int) {
    Page (page: $page, perPage: 50) {
        pageInfo {
            hasNextPage
        }
        airingSchedules (airingAt_greater: $start, airingAt_lesser: $end, sort: TIME) {
            airingAt
            episode
            media {
                id
                isAdult
                title {
                    romaji
                    english
                    native
                }
            }
        }
    }
}
"""
