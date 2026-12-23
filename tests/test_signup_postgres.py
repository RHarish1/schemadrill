"""New users arriving at the same moment, against real PostgreSQL.

Each new user's setup runs the demo data scripts, and PostgreSQL refuses to change the same
permissions twice at once. Set TEST_DATABASE_ADMIN_URL to a disposable database to run this. The
users it creates are deleted; the demo tables stay.
"""

import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import psycopg
import pytest

from app.config import Settings
from app.tenant import provision_user

ADMIN_URL = os.environ.get("TEST_DATABASE_ADMIN_URL")
pytestmark = pytest.mark.skipif(not ADMIN_URL, reason="TEST_DATABASE_ADMIN_URL is not set")

USERS = 5


def test_new_users_arriving_together_are_all_set_up():
    settings = Settings(_env_file=None, database_url=ADMIN_URL)
    prefix = f"signup-test-{uuid4()}"
    user_ids = [f"{prefix}-{number}" for number in range(USERS)]
    start_together = Barrier(USERS)

    def sign_up(user_id: str) -> bool:
        start_together.wait()
        return provision_user(user_id, settings)

    try:
        with ThreadPoolExecutor(USERS) as pool:
            assert list(pool.map(sign_up, user_ids)) == [True] * USERS
        with psycopg.connect(ADMIN_URL) as connection:
            datasets = connection.execute(
                "SELECT user_id, count(*) FROM public.user_datasets"
                " WHERE user_id = ANY(%s) GROUP BY user_id",
                (user_ids,),
            ).fetchall()
        assert dict(datasets) == dict.fromkeys(user_ids, 4)
    finally:
        with psycopg.connect(ADMIN_URL) as connection:
            connection.execute("DELETE FROM public.users WHERE user_id = ANY(%s)", (user_ids,))
