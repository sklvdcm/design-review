import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import access


class AccessTests(unittest.TestCase):
    def test_auth_key_creation_is_atomic_across_starters(self):
        with tempfile.TemporaryDirectory() as folder, ThreadPoolExecutor(max_workers=8) as pool:
            keys = list(pool.map(lambda _: access.auth_key(folder), range(32)))
            self.assertEqual(len(set(keys)), 1)
            self.assertEqual(len(keys[0]), 32)
            self.assertEqual(list(Path(folder).glob("*.tmp")), [])

    def test_code_login_and_project_membership(self):
        with tempfile.TemporaryDirectory() as folder:
            db = sqlite3.connect(str(Path(folder) / "auth.sqlite3"))
            db.row_factory = sqlite3.Row
            access.setup_schema(db)
            key = access.auth_key(folder)
            user_id, code = access.issue_code(db, key, "Developer")
            self.assertEqual(len(code.split()), 6)
            self.assertTrue(all(len(word) == 6 for word in code.split()[:5]))
            self.assertEqual(len(code.split()[-1]), 6)
            self.assertEqual(access.authenticate(db, key, code)["id"], user_id)
            self.assertIsNone(access.authenticate(db, key, code[:-1] + "0" if code[-1] != "0" else code[:-1] + "1"))
            token = access.create_session(db, user_id)
            self.assertEqual(access.session_user(db, token)["id"], user_id)
            self.assertTrue(access.can_access(db, user_id, "default"))
            self.assertFalse(access.can_access(db, user_id, "other"))
            db.execute("UPDATE users SET active=0 WHERE id=?", (user_id,))
            self.assertIsNone(access.session_user(db, token))
            db.close()


if __name__ == "__main__":
    unittest.main()
