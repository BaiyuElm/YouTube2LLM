import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

import httpx

from setup_key import KEY, LocalSetup, install


class KeyTests(unittest.TestCase):
    def test_owner_input(self):
        with TemporaryDirectory() as tmp, LocalSetup(Path(tmp)) as app:
            serving = Thread(target=app.serve_forever, daemon=True)
            serving.start()
            try:
                origin = "http://" + app.host
                with httpx.Client(base_url=origin, trust_env=False) as c:
                    self.assertEqual(c.get("/", headers={"Host": "other.invalid"}).status_code, 404)
                    form = c.get("/")
                    self.assertIn(app.csrf, form.text)
                    self.assertEqual(form.headers["Referrer-Policy"], "same-origin")
                    self.assertEqual(form.headers["Cache-Control"], "no-store")
                    fields = {"key": "X" * 39, "csrf": app.csrf}
                    self.assertEqual(c.post("/", data=fields).status_code, 403)
                    c.headers["Origin"] = origin
                    self.assertEqual(c.post("/", data={**fields, "csrf": "stale"}).status_code, 403)
                    self.assertFalse((Path(tmp) / KEY).exists())
                    reply = c.post("/", data=fields)
                    self.assertEqual(reply.status_code, 200)
                    self.assertNotIn(fields["key"], reply.text)
                    self.assertTrue(app.saved)
                    self.assertEqual((Path(tmp) / KEY).stat().st_mode & 0o777, 0o600)
                    self.assertEqual((Path(tmp) / KEY).read_text(), fields["key"])
                    with self.assertRaises(FileExistsError):
                        install(Path(tmp), "Y" * 39)
            finally:
                app.shutdown()
                serving.join(2)

    def test_bad_key(self):
        with TemporaryDirectory() as tmp, self.assertRaises(ValueError):
            install(Path(tmp), "not a key")
