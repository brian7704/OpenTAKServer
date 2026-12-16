"""UidDetails.color follows the TAK Server string wire type."""
import datetime
from types import SimpleNamespace
import unittest

from opentakserver.models.MissionUID import MissionUID


class MissionUidJsonTests(unittest.TestCase):
    def test_color_is_string_in_items_and_changes(self):
        for value, expected in ((None, "-1"), (0, "0"), ("-65536", "-65536")):
            with self.subTest(value=value):
                item = SimpleNamespace(
                    uid="marker", timestamp=datetime.datetime.now(datetime.timezone.utc),
                    creator_uid="creator", cot_type="a-f-G", callsign="test",
                    iconset_path=None, color=value, latitude=0.0, longitude=0.0,
                )
                self.assertEqual(MissionUID.to_json(item)["details"]["color"], expected)
                self.assertEqual(MissionUID.to_details_json(item)["color"], expected)


if __name__ == "__main__":
    unittest.main()
