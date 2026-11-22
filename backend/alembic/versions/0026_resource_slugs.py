"""Add stable organization and project slugs for task references.

Revision ID: 0026_resource_slugs
Revises: 0025_email_change
"""

import sqlalchemy as sa

from alembic import op

revision = "0026_resource_slugs"
down_revision = "0025_email_change"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("organizations", sa.Column("slug", sa.String(length=240), nullable=True))
    op.add_column("projects", sa.Column("slug", sa.String(length=240), nullable=True))
    op.execute(
        """UPDATE organizations SET slug = coalesce(nullif(trim(both '-' from
        regexp_replace(lower(name), '[^[:alnum:]]+', '-', 'g')), ''), 'org') || '-' ||
        replace(id::text, '-', '')"""
    )
    op.execute(
        """UPDATE projects SET slug = coalesce(nullif(trim(both '-' from
        regexp_replace(lower(name), '[^[:alnum:]]+', '-', 'g')), ''), 'project') || '-' ||
        replace(id::text, '-', '')"""
    )
    op.alter_column("organizations", "slug", nullable=False)
    op.alter_column("projects", "slug", nullable=False)
    op.create_unique_constraint("uq_organizations_slug", "organizations", ["slug"])
    op.create_unique_constraint(
        "uq_projects_org_slug", "projects", ["organization_id", "slug"]
    )


def downgrade() -> None:
    op.drop_constraint("uq_projects_org_slug", "projects", type_="unique")
    op.drop_constraint("uq_organizations_slug", "organizations", type_="unique")
    op.drop_column("projects", "slug")
    op.drop_column("organizations", "slug")
