import os
import tempfile
import unittest

from wahoondrer.gui import organise


def exp(name, ts, bbox=(11.0, 48.0, 12.0, 49.0), activity="foot", **counts):
    c = {"traveled": 10, "untraveled": 10, "unpaved": 5, "boundaries": 3}
    c.update(counts)
    return {"name": name, "path": name, "timestamp": ts, "bbox": list(bbox), "activity": activity, **c}


class CoverTest(unittest.TestCase):
    def test_a_newer_larger_export_with_everything_covers(self):
        old, new = exp("old.kmz", "20261101"), exp("new.kmz", "20261120", bbox=(10.9, 47.9, 12.1, 49.1))
        self.assertTrue(organise.covers(new, old))
        self.assertFalse(organise.covers(old, new))                             # older never covers newer
        self.assertEqual(organise.covered([old, new]), [(old, new)])

    def test_what_stops_it(self):
        old = exp("old.kmz", "20261101")
        self.assertFalse(organise.covers(exp("n", "20261120", activity="bike"), old))           # other type
        self.assertFalse(organise.covers(exp("n", "20261120", bbox=(11.0, 48.0, 12.0, 48.99)), old))  # area short
        self.assertFalse(organise.covers(exp("n", "20261120", unpaved=0), old))                 # made without unpaved
        self.assertFalse(organise.covers(exp("n", "20261120", boundaries=0), old))
        self.assertFalse(organise.covers(dict(exp("n", "20261120"), pending=True), old))       # not read yet
        self.assertFalse(organise.covers(exp("n", "20261101"), old))                            # same date
        self.assertTrue(organise.covers(exp("n", "20261120"), exp("o", "20261101", unpaved=0)))  # old had less

    def test_archive_then_undo(self):
        with tempfile.TemporaryDirectory() as d:
            paths = [os.path.join(d, n) for n in ("old.kmz", "new.kmz")]
            for p in paths:
                open(p, "w").close()
            old, new = dict(exp("old.kmz", "20261101"), path=paths[0]), dict(exp("new.kmz", "20261120"), path=paths[1])
            moved = organise.archive_covered(d, [old, new])
            self.assertEqual([m["name"] for m in moved], ["old.kmz"])
            self.assertTrue(os.path.isfile(os.path.join(d, "archive", "old.kmz")))
            self.assertEqual([f["name"] for f in organise.archived_exports(d)], ["old.kmz"])
            self.assertEqual(organise.undo(), [{"name": "old.kmz", "by": "new.kmz"}])
            self.assertTrue(os.path.isfile(paths[0]))
            self.assertEqual(organise.last(), [])
            self.assertEqual(organise.archive_covered(d, [old, new], keep=["old.kmz"]), [])   # put back: stays
            townless = "wandrer-2026-11-01-foot.kmz"                    # put back, then renamed with its town
            self.assertEqual(organise.archive_covered(d, [dict(old, timestamp="20261101-10:00:00"),
                                                          dict(new, timestamp="20261120-10:00:00")], keep=[townless]), [])

    def test_put_back_only_against_the_export_that_archived_it(self):
        with tempfile.TemporaryDirectory() as d:
            paths = [os.path.join(d, n) for n in ("old.kmz", "new.kmz", "newer.kmz")]
            for p in paths:
                open(p, "w").close()
            old, new, newer = (dict(exp(n, t), path=p) for n, t, p in
                               zip(("old.kmz", "new.kmz", "newer.kmz"), ("20261101", "20261120", "20261211"), paths))
            keep = [{"name": "old.kmz", "by": "new.kmz"}]                 # Cancel after new.kmz had archived it
            self.assertEqual(organise.archive_covered(d, [old, new], keep=keep), [])
            moved = organise.archive_covered(d, [old, new, newer], keep=keep)   # a newer export covers it: archived
            self.assertIn(("old.kmz", "newer.kmz"), [(m["name"], m["by"]) for m in moved])
            self.assertEqual(organise.kept_count(d, keep + ["gone.kmz"]), 0)     # old.kmz is no longer in the folder
            self.assertEqual(organise.kept_count(d, [{"name": "new.kmz", "by": "x"}, "newer.kmz"]), 1)   # new.kmz archived too

    def test_unused_squadrats(self):
        files = [{"name": n} for n in ("sq-11-15.kml", "sq-11-01.kml", "sq-10-23.kml")]
        self.assertEqual([f["name"] for f in organise.unused_squadrats(files)], ["sq-11-01.kml", "sq-10-23.kml"])
        self.assertEqual([f["name"] for f in organise.unused_squadrats(files, "sq-10-23.kml")], ["sq-11-01.kml"])


class AddTownTest(unittest.TestCase):
    """A dropped export named without its town (the online lookup failed) gets it once it is found."""
    def test_town_added_and_cache_follows(self):
        from unittest import mock
        from wahoondrer.gui import scan
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, scan.export_file_name("20261115-10:00:00", "", "foot", ".kmz"))
            open(p, "w").close()
            store = {"exports": {}, "places": {}}
            with mock.patch.object(scan, "_data", lambda: store), mock.patch.object(scan, "_save", lambda: None):
                store["exports"][scan._key(p)] = {"path": p, "name": os.path.basename(p)}
                info = {"path": p, "place": "Garmisch-Partenkirchen", "timestamp": "20261115-10:00:00", "activity": "foot"}
                new = scan.add_town(info)
                self.assertEqual(os.path.basename(new), "wandrer-2026-11-15-Garmisch-Partenkirchen-foot.kmz")
                self.assertTrue(os.path.isfile(new))
                self.assertEqual(list(store["exports"].values())[0]["path"], new)
                self.assertIsNone(scan.add_town(dict(info, path=new)))          # already has its town: left alone


class KnownTownTest(unittest.TestCase):
    def test_a_known_town_is_used_with_the_lookup_off(self):
        from unittest import mock
        from wahoondrer.gui import scan
        store = {"exports": {}, "places": {"47.48,11.07": "Garmisch-Partenkirchen"}}
        with mock.patch.object(scan, "_data", lambda: store), \
                mock.patch.object(scan, "lookup_place", side_effect=AssertionError("online request")):
            self.assertEqual(scan.known_place(11.075, 47.475), "Garmisch-Partenkirchen")
            self.assertIsNone(scan.known_place(2.35, 48.85))
