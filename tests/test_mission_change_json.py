"""Mission change wire-format regressions; run without database fixtures."""
import datetime
from types import SimpleNamespace
import unittest

from opentakserver.models.MissionChange import MissionChange


class MissionChangeJsonTests(unittest.TestCase):
    def change(self, change_type, content_uid=None, mission_uid=None):
        now = datetime.datetime.now(datetime.timezone.utc)
        return SimpleNamespace(
            isFederatedChange=False, change_type=change_type,
            content_uid=content_uid, mission_uid=mission_uid,
            mission_name="test-mission", timestamp=now, server_time=now,
            creator_uid="creator", mission=SimpleNamespace(guid="parent-guid"),
            content_resource=None, uid=None,
        )

    def test_marker_add_and_remove_have_content_identity(self):
        for kind in (MissionChange.ADD_CONTENT, MissionChange.REMOVE_CONTENT):
            with self.subTest(kind=kind):
                result = MissionChange.to_json(self.change(kind, mission_uid="marker-uid"))
                self.assertEqual(result["contentUid"], "marker-uid")
                self.assertEqual(result["missionGuid"], "parent-guid")

    def test_file_add_and_remove_keep_file_identity_and_resource(self):
        for kind in (MissionChange.ADD_CONTENT, MissionChange.REMOVE_CONTENT):
            with self.subTest(kind=kind):
                change = self.change(kind, content_uid="file-uid")
                change.content_resource = SimpleNamespace(to_json=lambda: {"data": {"uid": "file-uid"}})
                result = MissionChange.to_json(change)
                self.assertEqual(result["contentUid"], "file-uid")
                self.assertEqual(result["contentResource"]["uid"], "file-uid")
                self.assertEqual(result["missionGuid"], "parent-guid")

    def test_mission_lifecycle_has_no_content_identity(self):
        for kind in (MissionChange.CREATE_MISSION, MissionChange.DELETE_MISSION):
            with self.subTest(kind=kind):
                result = MissionChange.to_json(self.change(kind))
                self.assertIsNone(result["contentUid"])
                self.assertEqual(result["missionGuid"], "parent-guid")


if __name__ == "__main__":
    unittest.main()
