"""add library_downloaded audit type

Revision ID: 29b8dc7bf6f6
Revises: 5e0be0cfa106
Create Date: 2026-12-03 09:24:52.974697

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '29b8dc7bf6f6'
down_revision = '5e0be0cfa106'
branch_labels = None
depends_on = None


def upgrade():
    op.execute("ALTER TYPE auditlogtype ADD VALUE IF NOT EXISTS 'library_downloaded'")


def downgrade():
    # PostgreSQL does not support removing values from the auditlogtype enum.
    pass
