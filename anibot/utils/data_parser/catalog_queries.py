"""AniList GraphQL query strings for characters, staff, studios, top lists, tags and genres."""

from __future__ import annotations

CHARACTER_QUERY = """
query ($id: Int, $search: String, $page: Int) {
    Page (perPage: 1, page: $page) {
        pageInfo {
            total
            hasNextPage
            lastPage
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

TOP_QUERY = """
query ($gnr: String, $page: Int, $isAdult: Boolean) {
    Page (perPage: 15, page: $page) {
        pageInfo {
            lastPage
            total
            hasNextPage
        }
        media (genre: $gnr, sort: SCORE_DESC, type: ANIME, isAdult: $isAdult) {
            id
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
            id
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
            id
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

# Genres and tags in one request: the bot's /top and /gettags and the Mini App's
# filter pickers all read the same cached copy (see `_core.get_taxonomy_response`).
GET_TAGS = """
query {
    GenreCollection
    MediaTagCollection {
        name
        category
        isAdult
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

STUDIO_QUERY = """
query ($search: String, $page: Int) {
    Page (page: $page, perPage: 1) {
        pageInfo {
            total
            hasNextPage
            lastPage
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
                    id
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
            isFavourite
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
                        type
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
