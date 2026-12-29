from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.api.dashboard import net_worth_history


class _ScalarResult:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


class _Database:
    def __init__(self, rows):
        self.rows = rows
        self.statement = None

    async def scalars(self, statement):
        self.statement = statement
        return _ScalarResult(self.rows)


@pytest.mark.asyncio
async def test_net_worth_returns_the_latest_window_in_chronological_order():
    database = _Database(["newest", "middle", "oldest-in-window"])
    auth = SimpleNamespace(household_id=uuid4())

    result = await net_worth_history(auth=auth, db=database)

    assert result == ["oldest-in-window", "middle", "newest"]
    compiled = str(database.statement.compile(compile_kwargs={"literal_binds": True}))
    assert "snapshot_date DESC" in compiled
    assert "LIMIT 730" in compiled
