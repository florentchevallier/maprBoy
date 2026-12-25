"""Files dropped on the page: each one goes to the folder of what it is, whatever the drop zone."""
import json
import os
import tempfile
import threading
import unittest
import urllib.request
import zipfile
from unittest import mock

from wahoondrer.gui import scan, server, settings

WANDRER = ('<?xml version="1.0" encoding="UTF-8"?><kml xmlns="http://www.opengis.net/kml/2.2"><Document>'
           '<name>Wandrer Export 20261223-10:00:00</name></Document></kml>')
SQUADRATS = ('<?xml version="1.0" encoding="UTF-8"?><kml xmlns="http://www.opengis.net/kml/2.2"><Document>'
             '<Placemark><name>squadrats</name></Placemark></Document></kml>')


class KindTest(unittest.TestCase):
    def test_by_content_not_by_name(self):
        with tempfile.TemporaryDirectory() as d:
            kmz, kml, other = (os.path.join(d, n) for n in ("a.kmz", "wandrer-renamed.kml", "x.kml"))
            with zipfile.ZipFile(kmz, "w") as z:
                z.writestr("doc.kml", WANDRER)
            open(kml, "w").write(SQUADRATS)
            open(other, "w").write("<kml><Document><name>my trip</name></Document></kml>")
            self.assertEqual(scan.export_kind(kmz), "wandrer")
            self.assertEqual(scan.export_kind(kml), "squadrats")
            self.assertIsNone(scan.export_kind(other))


class UploadTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.wandrer, self.squadrats = os.path.join(d, "W"), os.path.join(d, "S")
        self.env = mock.patch.dict(os.environ, {"MAPRBOY_HOME": os.path.join(d, "state")})
        self.env.start()
        conf, real_load = os.path.join(d, "settings.json"), settings.load
        s = real_load(conf)
        s["folders"]["wandrer"], s["folders"]["squadrats"] = self.wandrer, self.squadrats
        s["geocode"] = False
        settings.save(s, conf)
        self.path = mock.patch.object(settings, "load", lambda path=conf: real_load(path))   # not the user's settings
        self.path.start()
        self.srv = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.path.stop()
        self.env.stop()
        self.tmp.cleanup()

    def send(self, name, data):
        req = urllib.request.Request(f"http://127.0.0.1:{self.srv.server_port}/api/upload?name={name}", data=data,
                                     headers={"X-Wahoondrer": "1"}, method="POST")
        try:
            with urllib.request.urlopen(req) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            return json.load(e)

    def test_a_renamed_squadrats_file_goes_to_the_squadrats_folder(self):
        r = self.send("wandrer-2026-12-24.kml", SQUADRATS.encode())
        self.assertEqual((r["kind"], r["saved"]), ("squadrats", "squadrats-2026-12-24.kml"))
        self.assertEqual(os.listdir(self.squadrats), ["squadrats-2026-12-24.kml"])
        self.assertFalse(os.path.exists(self.wandrer) and os.listdir(self.wandrer))

    def test_a_wandrer_export_goes_to_the_wandrer_folder(self):
        r = self.send("export.kml", WANDRER.encode())
        self.assertEqual(r["kind"], "wandrer")
        self.assertEqual(os.listdir(self.wandrer), [r["saved"]])

    def test_neither_is_refused_and_nothing_is_left(self):
        r = self.send("trip.kml", b"<kml><Document><name>trip</name></Document></kml>")
        self.assertIn("neither", r["error"])
        self.assertEqual([n for n in os.listdir(os.environ["MAPRBOY_HOME"]) if n.startswith(".upload")], [])


if __name__ == "__main__":
    unittest.main()
