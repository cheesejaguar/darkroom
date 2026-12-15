"""The plugin interface, exercised by the example plugin from outside the package."""
import os
import sys
import unittest

from helpers import Live

from darkroom.controller import Refused

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "examples", "hello_plugin"))


class ExamplePlugin(Live):
    def setUp(self):
        super().setUp()
        self.ctl.reg.load_module("darkroom_hello_plugin")
        self.ctl.cfg["plugins"]["hello"] = {"frozen": True}

    def test_kind_policy_and_records(self):
        self.assertIn("greet", self.ctl.reg.kinds)
        with self.assertRaisesRegex(Refused, "frozen"):
            self.ctl.submit(self.ctl.parse(text='[workflow]\nname="deploy-x"\n[[step]]\nname="a"\nrun="true"\n'))
        with self.assertRaisesRegex(Refused, "params.who"):
            self.ctl.parse(text='[workflow]\nname="g"\n[[step]]\nname="a"\nkind="greet"\n')
        self.worker()
        rid = self.ctl.submit(self.ctl.parse(text='''
[workflow]
name = "g"
[[step]]
name = "a"
kind = "greet"
params = { who = "plugins" }
outputs = ["greeting.txt"]
[[step]]
name = "b"
needs = ["a"]
run = 'echo "{\\"_type\\": \\"hello\\", \\"message\\": \\"hi\\"}" >> "$DARKROOM_METRICS"'
'''))
        self.assertEqual(self.wait_run(rid), "succeeded")
        (art,) = self.ctl.run_detail(rid)["artifacts"]
        with self.ctl.blobs.open(art["sha256"]) as f:
            self.assertEqual(f.read().strip(), b"hello, plugins")
        self.wait_for(lambda: any(e["type"] == "hello.said" for e in self.ctl.events(run_id=rid)), what="record")


if __name__ == "__main__":
    unittest.main()
