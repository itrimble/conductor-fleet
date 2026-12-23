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
                       "tools": ["xcode"], "holding": [{"name": "Private App", "bytes": 9}]}],
        }
        host = Mask({}).present(state)["hosts"][0]
        self.assertNotIn("detail", host)
        self.assertEqual(host["label"], "Notebook")
        self.assertEqual(host["tools"], [])
        self.assertNotIn("Private App", str(host))


class PlanPrivacy(unittest.TestCase):
    def test_model_text_never_names_a_real_machine(self):
        """The model writes the thought and notes freely, so both can repeat a machine name."""
        import json
        result = {"planner": "Ornith", "decision": {"lane": "LOCAL", "refused": False},
                  "thinking": "strix1 has the most free memory.", "notes": ["strix1 did not answer."],
                  "steps": [{"id": "test", "placement": {"selected": "strix1", "alternatives": [],
                                                          "explanation": "strix1 was chosen by the model"}}]}
        shown = Mask({}).plan(result)
        self.assertNotIn("strix1", json.dumps(shown))
        self.assertEqual(shown["steps"][0]["placement"]["selected"], "device-1")
