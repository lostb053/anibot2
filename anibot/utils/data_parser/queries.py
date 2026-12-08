"""AniList GraphQL query and mutation strings used by the data parser."""

from __future__ import annotations

ANIME_TEMPLATE = """{name}

**ID | MAL ID:** `{media_id}` | `{mal_id}`
{bullet}**{source_label}:** `{source}`
{bullet}**{type_label}:** `{media_format}`{score_line}{duration_line}{user_data}
{status_air}{genres_line}{tags_line}

🎬 {trailer_link}
📖 <a href="{synopsis_url}">Synopsis</a>
📺 <a href="https://t.me/{bot_username}?start=watchlinks_{media_id}">Where to watch</a>
📖 <a href="{site_url}">Official Site</a>
<a href="https://t.me/{bot_username}?start=anirec_{media_id}">Recommendations</a>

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
            title {
                romaji
            }
            format
        }
    }
}
"""

FAV_ANI_QUERY = """
query ($id: Int, $page: Int) {
    User (id: $id) {
        favourites {
            anime (page: $page, perPage: 10) {
                pageInfo {
                    lastPage
                    hasNextPage
                }
                edges {
                    node {
                        title {
                            romaji
                        }
                        siteUrl
                    }
                }
            }
        }
    }
}
"""

FAV_MANGA_QUERY = """
query ($id: Int, $page: Int) {
    User (id: $id) {
        favourites {
            manga (page: $page, perPage: 10) {
                pageInfo {
                    lastPage
                    hasNextPage
                }
                edges {
                    node {
                        title {
                            romaji
                        }
                        siteUrl
                    }
                }
            }
        }
    }
}
"""

FAV_CHAR_QUERY = """
query ($id: Int, $page: Int) {
    User (id: $id) {
        favourites {
            characters (page: $page, perPage: 10) {
                pageInfo {
                    lastPage
                    hasNextPage
                }
                edges {
                    node {
                        name {
                            full
                        }
                        siteUrl
                    }
                }
            }
        }
    }
}
"""

VIEWER_QUERY = """
query {
    Viewer {
        id
        name
        siteUrl
        statistics {
            anime {
                count
                minutesWatched
                episodesWatched
                meanScore
            }
            manga {
                count
                chaptersRead
                volumesRead
                meanScore
            }
        }
    }
}
"""

USER_QUERY = """
query ($search: String) {
    User (name: $search) {
        id
        name
        siteUrl
        statistics {
            anime {
                count
                minutesWatched
                episodesWatched
                meanScore
            }
            manga {
                count
                chaptersRead
                volumesRead
                meanScore
            }
        }
    }
}
"""

ANIME_MUTATION = """
mutation ($id: Int) {
    ToggleFavourite (animeId: $id) {
        anime {
            pageInfo {
                total
            }
        }
    }
}
"""

MANGA_MUTATION = """
mutation ($id: Int) {
    ToggleFavourite (mangaId: $id) {
        manga {
            pageInfo {
                total
            }
        }
    }
}
"""

STUDIO_MUTATION = """
mutation ($id: Int) {
    ToggleFavourite (studioId: $id) {
        studios {
            pageInfo {
                total
            }
        }
    }
}
"""

CHAR_MUTATION = """
mutation ($id: Int) {
    ToggleFavourite (characterId: $id) {
        characters {
            pageInfo {
                total
            }
        }
    }
}
"""

ANILIST_MUTATION = """
mutation ($id: Int, $status: MediaListStatus) {
    SaveMediaListEntry (mediaId: $id, status: $status) {
        media {
            title {
                romaji
            }
        }
    }
}
"""

ANILIST_MUTATION_UP = """
mutation ($id: [Int], $status: MediaListStatus) {
    UpdateMediaListEntries (ids: $id, status: $status) {
        media {
            title {
                romaji
            }
        }
    }
}
"""

ANILIST_MUTATION_DEL = """
mutation ($id: Int) {
    DeleteMediaListEntry (id: $id) {
        deleted
    }
}
"""

AIR_QUERY = """
query ($search: String, $page: Int) {
    Page (perPage: 1, page: $page) {
        pageInfo {
            total
            hasNextPage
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
        description (asHtml: false)
    }
}
"""

CHA_INFO_QUERY = """
query ($id: Int, $page: Int) {
    Media (id: $id, type: ANIME) {
        id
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
        relations {
            edges {
                node {
                    title {
                        romaji
                    }
                    type
                }
                relationType
            }
        }
    }
}
"""

PAGE_QUERY = """
query ($search: String, $page: Int) {
    Page (perPage: 1, page: $page) {
        pageInfo {
            total
            hasNextPage
        }
        media (search: $search, type: ANIME) {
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
                id
            }
            siteUrl
        }
    }
}
"""

CHARACTER_QUERY = """
query ($id: Int, $search: String, $page: Int) {
    Page (perPage: 1, page: $page) {
        pageInfo {
            total
            hasNextPage
        }
        characters (id: $id, search: $search) {
            id
            name {
                full
                native
            }
            image {
                large
            }
            media (type: ANIME) {
                edges {
                    node {
                        title {
                            romaji
                        }
                        type
                    }
                    voiceActors (language: JAPANESE) {
                        name {
                            full
                        }
                        siteUrl
                    }
                }
            }
            isFavourite
            siteUrl
        }
    }
}
"""

MANGA_QUERY = """
query ($search: String, $page: Int) {
    Page (perPage: 1, page: $page) {
        pageInfo {
            total
            hasNextPage
        }
        media (search: $search, type: MANGA) {
            id
            title {
                romaji
                english
                native
            }
            format
            countryOfOrigin
            source (version: 2)
            status
            description(asHtml: true)
            chapters
            isFavourite
            mediaListEntry {
                status
                score
                id
            }
            volumes
            averageScore
            siteUrl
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

LS_INFO_QUERY = """
query ($id: Int) {
    Character (id: $id) {
        image {
            large
        }
        media (page: 1, perPage: 25) {
            nodes {
                title {
                    romaji
                    english
                }
                type
            }
        }
    }
}
"""

ACTIVITY_QUERY = """
query ($id: Int) {
    Page (perPage: 12) {
        activities (userId: $id, type: MEDIA_LIST, sort: ID_DESC) {
            ...kek
        }
    }
}
fragment kek on ListActivity {
    type
    media {
        title {
            romaji
        }
        siteUrl
    }
    progress
    status
}
"""

TOP_QUERY = """
query ($gnr: String, $page: Int, $isAdult: Boolean) {
    Page (perPage: 15, page: $page) {
        pageInfo {
            lastPage
            total
            hasNextPage
        }
        media (genre: $gnr, sort: SCORE_DESC, type: ANIME, isAdult: $isAdult) {
            title {
                romaji
            }
        }
    }
}
"""

TOPT_QUERY = """
query ($gnr: String, $page: Int, $isAdult: Boolean) {
    Page (perPage: 15, page: $page) {
        pageInfo {
            lastPage
            total
            hasNextPage
        }
        media (tag: $gnr, sort: SCORE_DESC, type: ANIME, isAdult: $isAdult) {
            title {
                romaji
            }
        }
    }
}
"""

ALLTOP_QUERY = """
query ($page: Int, $isAdult: Boolean) {
    Page (perPage: 15, page: $page) {
        pageInfo {
            lastPage
            total
            hasNextPage
        }
        media (sort: SCORE_DESC, type: ANIME, isAdult: $isAdult) {
            title {
                romaji
            }
        }
    }
}
"""

GET_GENRES = """
query {
    GenreCollection
}
"""

GET_TAGS = """
query {
    MediaTagCollection {
        name
        isAdult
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

BIRTHDAY_CHARACTERS_QUERY = """
query {
    Page (page: 1, perPage: 25) {
        characters (isBirthday: true, sort: FAVOURITES_DESC) {
            id
            name {
                full
            }
            favourites
            media (perPage: 1, sort: POPULARITY_DESC) {
                nodes {
                    title {
                        romaji
                        english
                    }
                    isAdult
                }
            }
        }
    }
}
"""

SCORE_MUTATION = """
mutation ($id: Int, $scoreRaw: Int) {
    SaveMediaListEntry (mediaId: $id, scoreRaw: $scoreRaw) {
        id
        status
        score (format: POINT_10_DECIMAL)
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

STUDIO_QUERY = """
query ($search: String, $page: Int) {
    Page (page: $page, perPage: 1) {
        pageInfo {
            total
            hasNextPage
        }
        studios (search: $search) {
            id
            name
            siteUrl
            isFavourite
        }
    }
}
"""

STUDIO_ANI_QUERY = """
query ($id: Int, $page: Int) {
    Studio (id: $id) {
        name
        media (page: $page, sort: SCORE_DESC) {
            pageInfo {
                total
                lastPage
                hasNextPage
            }
            edges {
                node {
                    title {
                        romaji
                    }
                    seasonYear
                }
            }
        }
    }
}
"""

PROGRESS_QUERY = """
query ($id: Int, $type: MediaType) {
    Media (id: $id, type: $type) {
        id
        type
        title {
            romaji
            english
        }
        episodes
        chapters
        mediaListEntry {
            id
            status
            progress
        }
    }
}
"""

PROGRESS_MUTATION = """
mutation ($id: Int, $progress: Int, $status: MediaListStatus) {
    SaveMediaListEntry (mediaId: $id, progress: $progress, status: $status) {
        id
        status
        progress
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

STAFF_QUERY = """
query ($id: Int, $search: String, $page: Int) {
    Page (page: $page, perPage: 1) {
        pageInfo {
            total
            currentPage
            lastPage
            hasNextPage
        }
        staff (id: $id, search: $search) {
            id
            age
            name {
                full
                native
                alternative
            }
            image {
                large
            }
            gender
            siteUrl
            homeTown
            bloodType
            description
            dateOfBirth {
                year
                month
                day
            }
            dateOfDeath {
                year
                month
                day
            }
            staffMedia (perPage: 10, sort: POPULARITY_DESC) {
                pageInfo {
                    total
                }
                edges {
                    node {
                        id
                        title {
                            romaji
                        }
                        siteUrl
                    }
                    staffRole
                }
            }
            characters (perPage: 10, sort: FAVOURITES_DESC) {
                pageInfo {
                    total
                }
                edges {
                    node {
                        id
                        name {
                            full
                        }
                        siteUrl
                    }
                    role
                    media {
                        title {
                            romaji
                        }
                    }
                }
            }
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
