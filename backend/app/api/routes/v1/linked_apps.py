"""Linked app routes (nested under /orgs/{org_id}/linked-apps).

An organization's own web apps that run elsewhere, shown in its Apps gallery as
cards that open the app in a new tab. Any member reads the ones their audience
reaches (`artifacts:view`, the Apps gallery's own permission); an administrator
(`org:settings`) reads all of them and puts and removes them by name, which is
how a deployment's setup keeps the list in step with the apps it hosts.

The screenshot token is write-only, as every credential here is: it goes in,
it is sealed for this organization, and nothing here returns it.
"""

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Response, status

from app.api.deps import LinkedAppSvc, PathOrgAuth, require_in_path_org
from app.api.public_api import PUBLIC
from app.core.permissions import Perm
from app.schemas.linked_app import (
    LINKED_APP_NAME,
    LinkedAppList,
    LinkedAppPut,
    LinkedAppRead,
    LinkedAppThumbnailRead,
)
from app.services.linked_app import to_read

router = APIRouter(dependencies=[PUBLIC])

_VIEW = Depends(require_in_path_org(Perm.ARTIFACTS_VIEW))
_MANAGE = Depends(require_in_path_org(Perm.ORG_SETTINGS))

AppName = Annotated[str, Path(pattern=LINKED_APP_NAME, description="The app's name")]


@router.get("/{org_id}/linked-apps", response_model=LinkedAppList, dependencies=[_VIEW])
async def list_linked_apps(org_id: UUID, service: LinkedAppSvc, ctx: PathOrgAuth) -> Any:
    """The linked apps the caller may see, by title: all of them for an administrator."""
    items = [to_read(linked_app) for linked_app in await service.list_visible(ctx)]
    return LinkedAppList(items=items, total=len(items))


@router.put(
    "/{org_id}/linked-apps/{name}",
    response_model=LinkedAppRead,
    dependencies=[_MANAGE],
    responses={status.HTTP_201_CREATED: {"model": LinkedAppRead}},
)
async def put_linked_app(
    org_id: UUID,
    name: AppName,
    data: LinkedAppPut,
    response: Response,
    service: LinkedAppSvc,
    ctx: PathOrgAuth,
) -> Any:
    """Create the app called `name` (201), or replace it as a whole (200).

    A field left out is cleared - except `thumbnail_token`, which is kept when
    left out and cleared only by an explicit null. Putting what the app already
    holds changes nothing, so a sync may put every app on each run.
    """
    linked_app, created = await service.put(ctx, name, data)
    response.status_code = status.HTTP_201_CREATED if created else status.HTTP_200_OK
    return to_read(linked_app)


@router.delete(
    "/{org_id}/linked-apps/{name}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_model=None,
    dependencies=[_MANAGE],
)
async def delete_linked_app(
    org_id: UUID, name: AppName, service: LinkedAppSvc, ctx: PathOrgAuth
) -> None:
    """Remove the app called `name`; 404 when there is none."""
    await service.delete(ctx, name)


@router.get(
    "/{org_id}/linked-apps/{name}/thumbnail",
    response_model=LinkedAppThumbnailRead,
    dependencies=[_VIEW],
)
async def linked_app_thumbnail(
    org_id: UUID, name: AppName, service: LinkedAppSvc, ctx: PathOrgAuth
) -> Any:
    """The app's screenshot from its host, kept here and revalidated every few minutes.

    404 for an app the caller may not see, like the app itself. `version_id` is
    the image's `ETag`, so a client can tell a new screenshot from the one it holds.
    """
    return await service.thumbnail(ctx, name)
