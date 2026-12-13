"""The launcher's Mongo preflight: regular sign-in never starts without the bootstrap admin (fails closed)."""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "cloudflare"))
import start  # noqa: E402
from pymongo.errors import PyMongoError  # noqa: E402

HELLO = {"hosts": [start.MONGO_ADDRESS], "me": start.MONGO_ADDRESS, "primary": start.MONGO_ADDRESS}
ADMIN = {"_id": "a", "username": "rcadmin", "type": "user", "active": True, "roles": ["admin"]}


class Users:
    def __init__(self, docs, error=None):
        self.docs, self.error, self.queries = docs, error, []

    def find_one(self, query, projection):
        self.queries.append(query)
        if self.error and query:
            raise self.error
        # Mongo semantics for these queries: equality, or membership for the array field "roles".
        return next((d for d in self.docs if all(
            v in d.get(k, ()) if isinstance(d.get(k), list) else d.get(k) == v for k, v in query.items())), None)


def preflight(users, sign_in):
    client = mock.MagicMock()
    client.__enter__.return_value = client
    client.admin.command.return_value = HELLO
    client.get_default_database.return_value.users = users
    with mock.patch("pymongo.MongoClient", return_value=client):
        start.check_mongo_route("mongodb://x", sign_in=sign_in)


class Preflight(unittest.TestCase):
    def test_sign_in_needs_the_active_bootstrap_admin(self):
        preflight(Users([ADMIN]), sign_in=True)
        for docs in ([], [{**ADMIN, "active": False}], [{**ADMIN, "roles": ["user"]}], [{**ADMIN, "type": "bot"}],
                     [{**ADMIN, "username": "someone"}]):
            with self.assertRaises(start.StartupFailure) as failure:
                preflight(Users(docs), sign_in=True)
            self.assertEqual(failure.exception.code, 32)

    def test_lookup_error_fails_closed(self):
        with self.assertRaises(start.StartupFailure) as failure:
            preflight(Users([ADMIN], error=PyMongoError("down")), sign_in=True)
        self.assertEqual(failure.exception.code, 23)

    def test_guest_only_and_bootstrap_do_not_look(self):
        users = Users([])
        preflight(users, sign_in=False)
        self.assertEqual(users.queries, [{}])


if __name__ == "__main__":
    unittest.main()
