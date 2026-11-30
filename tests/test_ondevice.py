import os
import struct
import tempfile
import unittest
from unittest import mock

from wahoondrer import ondevice

JAR = os.environ.get("MKGMAP_JAR", "")

OSM = """<?xml version="1.0" encoding="UTF-8"?><osm version="0.6">
<node id="{a}" lat="{la}" lon="{lo}"/><node id="{b}" lat="{la2}" lon="{lo2}"/>
<way id="{w}"><nd ref="{a}"/><nd ref="{b}"/><tag k="wandrer" v="unvisited"/></way></osm>"""


def mapsforge_head(s, w, n, e, millis=1764288000000):
    return (b"mapsforge binary OSM" + struct.pack(">IIqq", 0, 5, 0, millis)
            + struct.pack(">4i", *(round(v * 1e6) for v in (s, w, n, e))))


class ZoneTest(unittest.TestCase):
    def test_mapsforge_header(self):
        bbox, date = ondevice.mapsforge_header(mapsforge_head(47.5, 11.0, 48.5, 12.25))
        self.assertEqual(bbox, (11.0, 47.5, 12.25, 48.5))
        self.assertEqual(date, "2025-11-28")
        self.assertEqual(ondevice.mapsforge_header(b"not a map" * 10), (None, ""))

    def test_tile_bbox(self):
        w, s, e, n = ondevice.tile_bbox(136, 88)
        self.assertAlmostEqual(w, 11.25)
        self.assertAlmostEqual(e, 12.65625)
        self.assertTrue(47.0 < s < n < 49.0)

    def test_not_an_img(self):
        with tempfile.NamedTemporaryFile(suffix=".img", delete=False) as f:
            f.write(b"\0" * 4096)
        try:
            self.assertIsNone(ondevice.img_zone(f.name))
        finally:
            os.remove(f.name)

    @unittest.skipUnless(JAR and os.path.isfile(JAR), "set MKGMAP_JAR to the mkgmap jar to run the mkgmap test")
    def test_img_zone_two_tiles(self):
        from wahoondrer.garmin import build
        with tempfile.TemporaryDirectory() as d:
            files = []
            for i, (la, lo) in enumerate([(48.10, 11.50), (48.40, 11.90)]):
                p = os.path.join(d, f"6324000{i}.osm")
                with open(p, "w") as f:
                    f.write(OSM.format(a=1 + 2 * i, b=2 + 2 * i, w=10 + i, la=la, lo=lo, la2=la + .01, lo2=lo + .02))
                files.append(p)
            out = os.path.join(d, "maprboy-test-2026-11-28-overlay.img")
            build.build_img(files, out, JAR, log=lambda *_: None)
            w, s, e, n = ondevice.img_zone(out)
            self.assertAlmostEqual(w, 11.50, 3)
            self.assertAlmostEqual(s, 48.10, 3)
            self.assertAlmostEqual(e, 11.92, 3)
            self.assertAlmostEqual(n, 48.41, 3)


class IndexTest(unittest.TestCase):
    def test_new_and_changed_maps_only(self):
        with tempfile.TemporaryDirectory() as d:
            for n in ("maprboy-a-2026-01-01-base.img", "other.img"):
                with open(os.path.join(d, n), "wb") as f:
                    f.write(b"x")
            calls = []
            reader = lambda p: calls.append(os.path.basename(p)) or (1, 2, 3, 4)
            idx = ondevice.update_index(d, reader=reader)
            self.assertEqual(list(idx), ["maprboy-a-2026-01-01-base.img"])
            ondevice.update_index(d, reader=reader)                  # same size: not read again
            self.assertEqual(calls, ["maprboy-a-2026-01-01-base.img"])
            os.remove(os.path.join(d, "maprboy-a-2026-01-01-base.img"))
            self.assertIn("maprboy-a-2026-01-01-base.img", ondevice.update_index(d, reader=reader))   # kept


class CoveredTest(unittest.TestCase):
    def entry(self, name, bbox):
        return ondevice.garmin_entry(name, 10, list(bbox))

    def test_names(self):
        e = ondevice.garmin_entry("maprboy-munich-bike-2026-11-28-overlay.img", 1, None)
        self.assertEqual((e["place"], e["activity"], e["kind"], e["date"], e["group"]),
                         ("munich", "bike", "overlay", "2026-11-28", "overlay-bike"))
        self.assertEqual(ondevice.garmin_entry("maprboy-munich-2026-11-28-base.img", 1, None)["group"], "base")
        o = ondevice.garmin_entry("otm-dach.img", 1, None)
        self.assertFalse(o["ours"] or o["can_delete"])

    def test_older_covered_by_newer_of_same_group(self):
        maps = [self.entry("maprboy-a-bike-2026-01-01-overlay.img", (11, 48, 12, 49)),
                self.entry("maprboy-b-bike-2026-06-01-overlay.img", (10.9, 47.9, 13, 49.1)),
                self.entry("maprboy-c-foot-2026-09-01-overlay.img", (10, 47, 14, 50)),      # another activity
                self.entry("maprboy-d-bike-2026-09-01-overlay.img", (12.9, 48, 14, 49))]    # hardly overlaps
        ondevice.mark_covered(maps)
        self.assertEqual(maps[0]["covered_by"], "maprboy-b-bike-2026-06-01-overlay.img")
        self.assertEqual(maps[0]["covered"], 1.0)
        self.assertNotIn("covered", maps[1])
        self.assertNotIn("covered", maps[2])
        self.assertNotIn("covered", maps[3])

    def test_share(self):
        self.assertAlmostEqual(ondevice.share_covered((0, 0, 2, 2), (1, 0, 3, 2)), 0.5)
        self.assertEqual(ondevice.share_covered((0, 0, 1, 1), (2, 2, 3, 3)), 0.0)


class GarminDiskTest(unittest.TestCase):
    def test_read_and_delete(self):
        with tempfile.TemporaryDirectory() as vol, tempfile.TemporaryDirectory() as out:
            g = os.path.join(vol, "Garmin")
            os.makedirs(g)
            with open(os.path.join(g, "GarminDevice.xml"), "w") as f:
                f.write("<Device><Model><Description>Edge 830</Description></Model></Device>")
            names = ("maprboy-a-2026-01-01-base.img", "maprboy-b-2026-06-01-base.img", "otm-dach.img",
                     "._maprboy-a-2026-01-01-base.img")
            for n in names:
                with open(os.path.join(g, n), "wb") as f:
                    f.write(b"y")
            zones = {names[0]: (11, 48, 12, 49), names[1]: (10, 47, 13, 50)}
            with mock.patch.object(ondevice, "img_zone", lambda p: zones.get(os.path.basename(p))):
                r = ondevice.read_garmin("disk:" + vol, out)
            self.assertEqual(r["device"], "Edge 830")
            by = {m["name"]: m for m in r["maps"]}
            self.assertEqual(by[names[0]]["covered_by"], names[1])
            self.assertFalse(by["otm-dach.img"]["can_delete"])
            self.assertNotIn("._maprboy-a-2026-01-01-base.img", by)        # macOS metadata, not a map
            ondevice.delete_garmin("disk:" + vol, [names[0], "otm-dach.img", "../x.img"], log=lambda *_: None)
            self.assertEqual(sorted(os.listdir(g)), ["._maprboy-a-2026-01-01-base.img", "GarminDevice.xml", names[1],
                                                     "otm-dach.img"])


class WahooTest(unittest.TestCase):
    LS = """/sdcard/maps/tiles/8:
total 8
drwxrwx--x 2 root sdcard_rw 4096 2026-10-12 14:03 136

/sdcard/maps/tiles/8/136:
total 3
-rw-rw---- 1 root sdcard_rw 123456 2026-11-20 10:31 88.map.lzma
-rw-rw---- 1 root sdcard_rw 12 2026-11-20 10:31 88_Munich.txt
-rw-rw---- 1 root sdcard_rw 99999 2025-01-01 08:00 89.map.lzma
"""

    def test_our_tiles_by_their_txt(self):
        dev = mock.Mock()
        dev.shell.side_effect = lambda cmd, check=True: "ELEMNT BOLT\n" if cmd.startswith("getprop") else self.LS
        with mock.patch.object(ondevice, "_adb", return_value=(dev, "ABC")):
            r = ondevice.read_wahoo("")
        self.assertEqual(r["others"], 1)
        self.assertEqual((r["model"], r["device"]), ("ELEMNT BOLT", "ELEMNT BOLT (ABC)"))
        (m,) = r["maps"]
        self.assertEqual((m["name"], m["tiles"], m["size"], m["date"]), ("Munich", ["136/88"], 123456, "2026-11-20"))
        self.assertFalse(m["can_delete"])


class AdbTest(unittest.TestCase):
    def test_not_plugged_and_not_authorised_differ(self):
        with mock.patch.object(ondevice.devcopy, "find_adb", return_value="adb"):
            for devs, words in (([], "No device found"), ([{"serial": "A", "state": "unauthorized"}], "not authorised")):
                with mock.patch.object(ondevice.devcopy, "devices", return_value=devs):
                    with self.assertRaises(ondevice.DeviceReadError) as e:
                        ondevice._adb("")
                    self.assertIn(words, str(e.exception))


class KarooTest(unittest.TestCase):
    def test_zone_from_local_copy_or_device(self):
        with tempfile.TemporaryDirectory() as out:
            with open(os.path.join(out, "maprboy-a-2026-01-01.map"), "wb") as f:
                f.write(mapsforge_head(48, 11, 49, 12))
            dev = mock.Mock()
            dev.sizes.return_value = {"maprboy-a-2026-01-01.map": 60, "maprboy-b-2026-06-01.map": 60, "bavaria.map": 9}
            with mock.patch.object(ondevice, "_adb", return_value=(dev, "K2")), \
                    mock.patch.object(ondevice, "_head", return_value=mapsforge_head(47, 10, 50, 13)):
                r = ondevice.read_karoo("", out)
            self.assertEqual(r["others"], 1)
            a, b = r["maps"]
            self.assertEqual(a["bbox"], [11, 48, 12, 49])
            self.assertEqual(b["bbox"], [10, 47, 13, 50])
            self.assertEqual(a["covered_by"], "maprboy-b-2026-06-01.map")

    def test_delete_moves_the_local_copy(self):
        with tempfile.TemporaryDirectory() as out:
            with open(os.path.join(out, "maprboy-a-2026-01-01.map"), "wb") as f:
                f.write(b"m")
            dev = mock.Mock()
            with mock.patch.object(ondevice, "_adb", return_value=(dev, "K2")):
                ondevice.delete_karoo("", ["maprboy-a-2026-01-01.map", "bavaria.map"], out, log=lambda *_: None)
            self.assertEqual(dev.shell.call_count, 1)
            self.assertTrue(os.path.isfile(os.path.join(out, "removed", "maprboy-a-2026-01-01.map")))


if __name__ == "__main__":
    unittest.main()
