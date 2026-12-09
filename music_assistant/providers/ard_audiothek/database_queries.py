"""Helper to provide the GraphQL Queries."""

from gql import gql

image_list = """
imagesList {
  title
  url
  width
  aspectRatio
}
"""


audio_list = """
audioList {
  audioBitrate
  href
  audioCodec
  availableFrom
  availableTo
}
"""


publication_service_metadata = """
    title
    genre
    synopsis
    homepageUrl
    socialMediaAccounts {
      url
      service
    }
"""


# the fields of a show in a list, as _parse_podcast reads them
show_list_fields = (
    """
        coreId
        title
        synopsis
        items {
          totalCount
        }
        publicationService {"""
    + publication_service_metadata
    + """
        }
        editorialCategoriesList {
          title
        }"""
    + image_list
)


organizations_query = gql(
    """
query Organizations {
  organizations {
    nodes {
      coreId
      name
      title
      publicationServicesByOrganizationName {
        nodes {
          coreId
          title"""
    + image_list
    + """
        }
      }
    }
  }
}
"""
)


publication_services_query = gql(
    """
query PublicationServices ($coreId: String!) {
  organizationByCoreId(coreId: $coreId) {
    publicationServicesByOrganizationName {
      nodes {
          coreId
          title
          synopsis"""
    + image_list
    + """
      }
    }
  }
}
"""
)


publications_list_query = gql(
    """
query Publications($coreId: String!) {
  publicationServiceByCoreId(coreId: $coreId) {
    permanentLivestreams {
      nodes {
        title
        coreId
        publicationService {"""
    + publication_service_metadata
    + """
        }"""
    + image_list
    + """
      }
    }
    shows {
      nodes {"""
    + show_list_fields
    + """
      }
    }
  }
}
"""
)


# without the id field ARD answers with an empty list of categories
editorial_categories_query = gql(
    """
query EditorialCategories {
  editorialCategories {
    nodes {
      id
      coreId
      title
      image {
        url
        url1X1
      }
    }
  }
}
"""
)


editorial_category_shows_query = gql(
    """
query EditorialCategoryShows($coreId: String!, $first: Int!) {
  editorialCategoryByCoreId(coreId: $coreId) {
    programSets(first: $first) {
      nodes {"""
    + show_list_fields
    + """
      }
    }
  }
}
"""
)


livestream_query = gql(
    """
query Livestream($coreId: String!) {
  permanentLivestreamByCoreId(coreId: $coreId) {
    publisherCoreId
    summary
    current
    title
    publicationService {"""
    + publication_service_metadata
    + """
    }"""
    + image_list
    + audio_list
    + """
  }
}
"""
)


show_length_query = gql("""
query Show($showId: ID!, $filter: ItemFilter) {
  show(id: $showId) {
    items(filter: $filter) {
      totalCount
    }
  }
}
""")


show_query = gql(
    """
query Show($showId: ID!, $first: Int, $offset: Int, $filter: ItemFilter) {
  show(id: $showId) {
    synopsis
    title
    showType
    items(first: $first, offset: $offset, filter: $filter) {
      totalCount
      nodes {
        duration
        title
        status
        episodeNumber
        publishDate
        coreId
        assetId
        summary"""
    + audio_list
    + image_list
    + """
      }
    }
    editorialCategoriesList {
      title
    }
    publicationService {"""
    + publication_service_metadata
    + """
    }"""
    + image_list
    + """
  }
}
"""
)


show_episode_query = gql(
    """
query ShowEpisode($coreId: String!) {
  itemByCoreId(coreId: $coreId) {
    show {
      title
    }
    duration
    title
    episodeNumber
    publishDate
    coreId
    assetId
    showId
    synopsis
    summary"""
    + audio_list
    + image_list
    + """
  }
}
"""
)


search_shows_query = gql(
    """
query Search($query: String, $limit: Int) {
  search(query: $query, limit: $limit) {
    shows {
      totalCount
      title
      nodes {
        synopsis
        title
        coreId"""
    + image_list
    + """
        publicationService {"""
    + publication_service_metadata
    + """
    }
        items {
          totalCount
        }
        showType
        editorialCategoriesList {
          title
        }
      }
    }
  }
}
"""
)


search_radios_query = gql(
    """
query RadioSearch($filter: PermanentLivestreamFilter, $first: Int) {
  permanentLivestreams(filter: $filter, first: $first) {
    nodes {
      coreId
      title"""
    + image_list
    + """
        publicationService {"""
    + publication_service_metadata
    + """
      }
    }
  }
}
"""
)


check_login_query = gql(
    """
query CheckLogin($loginId: String!) {
  allEndUsers(filter: { loginId: { eq: $loginId } }) {
    count
    nodes {
      id
      syncSuccessful
    }
  }
}
"""
)


episode_asset_id_query = gql(
    """
query EpisodeAssetId($coreId: String!) {
  itemByCoreId(coreId: $coreId) {
    assetId
    duration
  }
}
"""
)
