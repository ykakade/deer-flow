"""The revision adds the ORM's table, keeps the group shares, and reverses."""

import asyncio
import os
import uuid

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import inspect, select, text
from sqlalchemy.ext.asyncio import create_async_engine
from support.postgres import asyncpg_test_url

from deerflow.persistence import bootstrap
from deerflow.persistence.agents.model import AgentRow, AgentShareRow, AgentUserShareRow
from deerflow.persistence.base import Base
from deerflow.persistence.postgres_schema import build_asyncpg_connect_args
from deerflow.persistence.user.model import UserRow

TABLE = "agent_user_shares"
PREVIOUS = "0070_group_shared_agents"
REVISION = "0071_agent_user_shares"


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
async def test_upgrade_downgrade_and_schema(tmp_path, backend):
    schema = None
    if backend == "sqlite":
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'migration.db'}")
    else:
        uri = os.environ.get("TEST_POSTGRES_URI")
        if not uri:
            pytest.skip("requires TEST_POSTGRES_URI")
        schema = "user_share_migration_" + uuid.uuid4().hex
        engine = create_async_engine(asyncpg_test_url(uri), connect_args=build_asyncpg_connect_args(schema))
    config = bootstrap._get_alembic_config(engine, postgres_schema=schema or "")

    async def assert_group_share_kept():
        async with engine.connect() as conn:
            assert (await conn.execute(select(AgentShareRow.agent_id, AgentShareRow.group_name))).all() == [("a1", "/team")]

    try:
        if schema:
            async with engine.begin() as conn:
                await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        await asyncio.to_thread(command.upgrade, config, PREVIOUS)
        async with engine.begin() as conn:
            await conn.execute(UserRow.__table__.insert().values(id="bob", email="bob@example.com"))
            await conn.execute(AgentRow.__table__.insert().values(id="a1", user_id="alice", name="reviewer", config={}, soul="soul"))
            await conn.execute(AgentShareRow.__table__.insert().values(agent_id="a1", provider="oidc", group_name="/team", agent_name="reviewer"))

        await asyncio.to_thread(command.upgrade, config, REVISION)
        await assert_group_share_kept()
        async with engine.begin() as conn:

            def schema_diff(sync):
                context = MigrationContext.configure(sync, opts={"compare_type": True, "include_object": lambda obj, name, type_, reflected, compare_to: type_ != "table" or name == TABLE})
                return compare_metadata(context, Base.metadata)

            assert await conn.run_sync(schema_diff) == []
            await conn.execute(AgentUserShareRow.__table__.insert().values(agent_id="a1", user_id="bob", agent_name="reviewer"))

        await asyncio.to_thread(command.downgrade, config, PREVIOUS)
        await assert_group_share_kept()
        async with engine.connect() as conn:
            assert not await conn.run_sync(lambda sync: inspect(sync).has_table(TABLE))
        await asyncio.to_thread(command.upgrade, config, REVISION)
    finally:
        if schema:
            async with engine.begin() as conn:
                await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await engine.dispose()
