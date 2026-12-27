"""Store the individual users an agent is shared with."""

import sqlalchemy as sa
from alembic import op

revision = "0071_agent_user_shares"
down_revision = "0070_group_shared_agents"
branch_labels = None
depends_on = None

_TABLE = "agent_user_shares"


def upgrade() -> None:
    if not sa.inspect(op.get_bind()).has_table(_TABLE):
        op.create_table(
            _TABLE,
            sa.Column("agent_id", sa.String(64), sa.ForeignKey("agents.id", ondelete="CASCADE"), primary_key=True),
            sa.Column("user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
            sa.Column("agent_name", sa.String(128), nullable=False),
            sa.UniqueConstraint("user_id", "agent_name", name="uq_agent_user_shares_user_agent"),
        )


def downgrade() -> None:
    if sa.inspect(op.get_bind()).has_table(_TABLE):
        op.drop_table(_TABLE)
