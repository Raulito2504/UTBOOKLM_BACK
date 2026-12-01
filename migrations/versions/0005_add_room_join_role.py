"""Add the role granted to members who join a study room.

Revision ID: 0005_add_room_join_role
Revises: 0004_add_study_practice_scope
Create Date: 2026-11-30
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision: str = "0005_add_room_join_role"
down_revision: str | None = "0004_add_study_practice_scope"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "study_rooms",
        sa.Column(
            "join_role",
            postgresql.ENUM(
                "owner",
                "editor",
                "reader",
                name="room_role",
                create_type=False,
            ),
            server_default="reader",
            nullable=False,
        ),
    )
    op.create_check_constraint(
        "ck_study_rooms_join_role_not_owner",
        "study_rooms",
        "join_role <> 'owner'",
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_study_rooms_join_role_not_owner",
        "study_rooms",
        type_="check",
    )
    op.drop_column("study_rooms", "join_role")
