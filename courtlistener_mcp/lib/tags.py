"""Tags: argument schemas and error messages for the tag tools."""

from courtlistener.exceptions import CourtListenerAPIError
from courtlistener.models.tags import TagsCreate

_NAME_SCHEMA = TagsCreate.model_json_schema()["properties"]["name"]

TAG_ID_PROPERTY = {
    "type": "integer",
    "description": (
        "ID of one of the user's tags (the `id` from `create_tag`, or from "
        '`call_endpoint` with endpoint_id "tags").'
    ),
}

DOCKET_ID_PROPERTY = {"type": "integer", "description": "ID of the docket."}

TAG_PROPERTIES = {
    "name": {
        "type": "string",
        "pattern": _NAME_SCHEMA["pattern"],
        "maxLength": _NAME_SCHEMA["maxLength"],
        "description": (
            "Short name, unique among the user's tags: letters, numbers, "
            "hyphens and underscores only, e.g. `patent-cases`. It appears "
            "in the tag's URL."
        ),
    },
    "title": {"type": "string", "description": "A longer, readable title."},
    "description": {
        "type": "string",
        "description": "What the tag collects, in Markdown.",
    },
    "published": {
        "type": "boolean",
        "description": (
            "Whether anyone can see the tag and its dockets. Tags are "
            "private unless published."
        ),
    },
}

OTHER_USERS_TAG = (
    "Tag {tag_id} belongs to another user. You can only change your own tags."
)

# Another user's published tag is visible, so changing it is a 403;
# anyone else's private tag is invisible, a 404.
TAG_ACCESS_MESSAGES = {
    403: OTHER_USERS_TAG,
    404: "No tag found with id {tag_id}.",
}


def is_duplicate(e: CourtListenerAPIError) -> bool:
    """Whether a 400 is the API refusing a duplicate (a unique set)."""
    return e.status_code == 400 and "unique set" in str(e.detail)
