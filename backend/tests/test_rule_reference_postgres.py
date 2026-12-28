import asyncio

import pytest
from sqlalchemy import func, select

pytestmark = pytest.mark.asyncio


@pytest.fixture
def clean_db(postgres_sessions):
    """Each test gets a new schema."""


@pytest.fixture
async def session(postgres_sessions):
    async with postgres_sessions() as session:
        yield session
        await session.rollback()


async def test_rule_collision(
    postgres_sessions, session, test_user, test_workspace, test_categories
):
    from app.models.rule import Rule
    from app.schemas.rule import RuleCreate
    from app.services import rule_service

    async def create(name):
        async with postgres_sessions() as db:
            data = RuleCreate.model_validate(
                dict(
                    name=name,
                    external_source="feed",
                    external_id="007",
                    conditions=[dict(field="description", op="contains", value=name)],
                    actions=[dict(op="set_category", value=str(test_categories[1].id))],
                )
            )
            try:
                await rule_service.create_rule(db, test_workspace.id, test_user.id, data)
            except rule_service.ReferenceConflict:
                return False
            return True

    results = await asyncio.gather(create("A"), create("B"))
    assert sorted(results) == [False, True]
    assert await session.scalar(select(func.count()).select_from(Rule)) == 1
