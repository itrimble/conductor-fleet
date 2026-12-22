import unittest

from conductor_fleet.mask import Mask


class Privacy(unittest.TestCase):
    def test_machine_detail_stays_off_the_public_view(self):
        state = {
            "local": "mbp", "unavailable": [], "controllers": [], "editors": [],
            "space": {"moves": []}, "tasks": [], "projects": [], "sync": [],
            "volumes": [], "archives": [], "models": [],
            "hosts": [{"name": "mbp", "kind": "laptop", "label": "M4 Max 36 GB",
                       "detail": "14-inch M4 Max, 36 GB", "models": [], "online": True,
                       "tools": ["xcode"]}],
        }
        host = Mask({}).present(state)["hosts"][0]
        self.assertNotIn("detail", host)
        self.assertEqual(host["label"], "Notebook")
        self.assertEqual(host["tools"], [])
