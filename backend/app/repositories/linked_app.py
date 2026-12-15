"""Linked app repository (PostgreSQL async)."""

from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import undefer

from app.db.models.linked_app import LinkedApp


async def list_for_org(db: AsyncSession, organization_id: UUID) -> list[LinkedApp]:
    """Every linked app of the organization, by title. Without the stored images."""
    result = await db.execute(
        select(LinkedApp)
        .where(LinkedApp.organization_id == organization_id)
        .order_by(LinkedApp.title, LinkedApp.name)
    )
    return list(result.scalars().all())


async def get_by_name(
    db: AsyncSession, *, organization_id: UUID, name: str, with_image: bool = False
) -> LinkedApp | None:
    """One linked app by name; `with_image` loads its stored screenshot too."""
    query = select(LinkedApp).where(
        LinkedApp.organization_id == organization_id, LinkedApp.name == name
    )
    if with_image:
        query = query.options(undefer(LinkedApp.thumbnail_image))
    result = await db.execute(query)
    return result.scalar_one_or_none()


async def create(db: AsyncSession, *, organization_id: UUID, name: str, **fields: Any) -> LinkedApp:
    linked_app = LinkedApp(organization_id=organization_id, name=name, **fields)
    db.add(linked_app)
    await db.flush()
    await db.refresh(linked_app)
    return linked_app


async def update(
    db: AsyncSession, *, db_linked_app: LinkedApp, update_data: dict[str, Any]
) -> LinkedApp:
    for field, value in update_data.items():
        setattr(db_linked_app, field, value)
    await db.flush()
    await db.refresh(db_linked_app)
    return db_linked_app


async def delete(db: AsyncSession, linked_app: LinkedApp) -> None:
    await db.delete(linked_app)
    await db.flush()
