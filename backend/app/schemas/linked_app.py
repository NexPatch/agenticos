"""Linked apps: an organization's own web apps, listed in its Apps gallery.

The token for the app's screenshot is write-only: `LinkedAppPut` takes it, it
is sealed in the vault, and no read schema has a field that could return it -
only whether one is held.
"""

from datetime import datetime
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator

from app.schemas.base import BaseSchema

LINKED_APP_NAME = r"^[a-z][a-z0-9-]{1,29}$"
"""What an app's name may be: its host name label, and its identity in the organization."""


def https_url(value: str) -> str:
    """An absolute `https` address with a host and no credentials in it.

    Raises:
        ValueError: Anything else - a plain `http` address would send the token
            unencrypted, and one with a user name would carry a credential in the
            clear wherever it is shown.
    """
    parts = urlsplit(value)
    if parts.scheme != "https" or not parts.hostname:
        raise ValueError("Must be an https:// address with a host")
    if parts.username is not None or parts.password is not None:
        raise ValueError("Must not contain a user name or password")
    return value


class LinkedAppOrganizationAudience(BaseSchema):
    """Every member of the organization sees the app."""

    kind: Literal["organization"]


class LinkedAppGroupAudience(BaseSchema):
    """The members of one group see the app, and the organization's administrators."""

    kind: Literal["group"]
    group: str = Field(
        min_length=1,
        max_length=128,
        description=(
            "The group's name in the organization. A name no group has yet shows the app "
            "to the administrators only, until a group of that name exists"
        ),
    )


class LinkedAppAdminsAudience(BaseSchema):
    """Only the organization's administrators (`org:settings`) see the app."""

    kind: Literal["admins"]


LinkedAppAudience = Annotated[
    LinkedAppOrganizationAudience | LinkedAppGroupAudience | LinkedAppAdminsAudience,
    Field(discriminator="kind"),
]


class LinkedAppPut(BaseSchema):
    """A linked app as a whole: what `PUT` creates, or replaces an existing one with."""

    title: str = Field(min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    icon: str | None = Field(
        default=None,
        pattern=r"^[a-z0-9][a-z0-9-]{0,63}$",
        description="An icon name, drawn where the console knows it",
    )
    url: str = Field(max_length=2048, description="Opened in a new tab; https only")
    audience: LinkedAppAudience
    thumbnail_url: str | None = Field(
        default=None,
        max_length=2048,
        description="Where the app's host serves its screenshot (JPEG, PNG or WebP); https only",
    )
    thumbnail_token: SecretStr | None = Field(
        default=None,
        min_length=1,
        max_length=4096,
        description=(
            "Sent as `Authorization: Bearer` to `thumbnail_url` only. Write-only: sealed "
            "in the vault and never returned. Left out of a replace, the stored token is "
            "kept; an explicit null clears it"
        ),
    )

    @field_validator("url")
    @classmethod
    def _url_is_https(cls, value: str) -> str:
        return https_url(value)

    @field_validator("thumbnail_url")
    @classmethod
    def _thumbnail_url_is_https(cls, value: str | None) -> str | None:
        return None if value is None else https_url(value)


class LinkedAppRead(BaseSchema):
    """A linked app as a member who may see it reads it."""

    name: str
    title: str
    description: str | None
    icon: str | None
    url: str
    audience: LinkedAppAudience
    thumbnail_url: str | None
    has_thumbnail_token: bool = Field(description="Whether a token for `thumbnail_url` is held")
    created_at: datetime
    updated_at: datetime | None = None


class LinkedAppList(BaseSchema):
    """The linked apps the caller may see, by name."""

    items: list[LinkedAppRead]
    total: int


class LinkedAppThumbnailRead(BaseSchema):
    """A linked app's screenshot, shaped like `ArtifactThumbnailRead`.

    `version_id` is the image's `ETag` from the app's host, so a client can tell
    a new screenshot from the one it holds; null when there is no image.
    """

    version_id: str | None
    state: Literal["ready", "unavailable"]
    image: str | None = Field(description="A `data:` URI of the image; never a document")
    retryable: bool = Field(
        default=False,
        description="The app's host could not be asked just now; asking again later may help",
    )
