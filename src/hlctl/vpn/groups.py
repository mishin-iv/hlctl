"""Who has moved from an old key to a subscription."""

from datetime import timedelta
from typing import Literal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from hlctl.api.db import ClientKind, Person, PersonStatus, Traffic, now

ACTIVE_WINDOW = timedelta(days=7)
MigrationGroup = Literal["migrated", "legacy_active", "idle"]


def migration_groups(db: Session) -> list[tuple[Person, MigrationGroup]]:
    """Which key each active person used in the last week."""
    busy = set(
        db.scalars(
            select(Traffic.client_id)
            .where(Traffic.day >= (now() - ACTIVE_WINDOW).date())
            .group_by(Traffic.client_id)
            .having(func.sum(Traffic.up_bytes + Traffic.down_bytes) > 0)
        )
    )
    groups: list[tuple[Person, MigrationGroup]] = []
    for person in db.scalars(select(Person).where(Person.status == PersonStatus.ACTIVE)):
        kinds = {c.kind for c in person.clients if c.id in busy}
        if ClientKind.CURRENT in kinds:
            groups.append((person, "migrated"))
        elif ClientKind.LEGACY in kinds:
            groups.append((person, "legacy_active"))
        else:
            groups.append((person, "idle"))
    return groups
