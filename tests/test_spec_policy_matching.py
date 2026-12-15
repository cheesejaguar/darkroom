import unittest

from helpers import wf

from darkroom import matching, plugins, policy, spec

KINDS = plugins.load({"plugins": {"load": ["darkroom.ext.ml"]}}, entry_points=False).kinds


def load(text, **ov):
    return spec.load_text(wf(text), overrides=ov, kinds=KINDS)


class SpecTests(unittest.TestCase):
    def test_matrix_needs_and_inputs(self):
        p = load('''
[workflow]
name = "w"
[[step]]
name = "train-{{lr}}"
matrix = { lr = ["0.1", "0.2"] }
run = "echo {{lr}}"
outputs = ["m.json"]
[[step]]
name = "eval"
inputs = ["train:m.json"]
run = "ls"
''')
        names = [t["name"] for t in p["tasks"]]
        self.assertEqual(names, ["train-0.1", "train-0.2", "eval"])
        ev = p["tasks"][2]
        self.assertEqual(ev["needs"], ["train-0.1", "train-0.2"])     # inputs imply needs
        self.assertEqual(p["tasks"][0]["run"], "echo 0.1")

    def test_matrix_name_without_placeholder_gets_suffix(self):
        p = load('[workflow]\nname="w"\n[[step]]\nname="a"\nmatrix={x=[1,2]}\nrun="echo {{x}}"')
        self.assertEqual([t["name"] for t in p["tasks"]], ["a-1", "a-2"])

    def test_vars_override_and_unknown_var(self):
        p = load('[workflow]\nname="w"\n[vars]\nwho="a"\n[[step]]\nname="s"\nrun="echo {{who}}"', who="b")
        self.assertEqual(p["tasks"][0]["run"], "echo b")
        with self.assertRaisesRegex(spec.SpecError, "unknown template variable"):
            load('[workflow]\nname="w"\n[[step]]\nname="s"\nrun="echo {{nope}}"')

    def test_cycle_unknown_field_and_dup(self):
        with self.assertRaisesRegex(spec.SpecError, "cycle"):
            load('[workflow]\nname="w"\n[[step]]\nname="a"\nrun="x"\nneeds=["b"]\n[[step]]\nname="b"\nrun="x"\nneeds=["a"]')
        with self.assertRaisesRegex(spec.SpecError, "unknown field"):
            load('[workflow]\nname="w"\n[[step]]\nname="a"\nrun="x"\ncolour="red"')
        with self.assertRaisesRegex(spec.SpecError, "duplicate"):
            load('[workflow]\nname="w"\n[[step]]\nname="a"\nrun="x"\n[[step]]\nname="a"\nrun="y"')

    def test_secret_needs_grant_and_paths_stay_inside(self):
        with self.assertRaisesRegex(spec.SpecError, "not granted"):
            load('[workflow]\nname="w"\n[[step]]\nname="a"\nrun="x"\nsecrets=["TOKEN"]')
        with self.assertRaisesRegex(spec.SpecError, "leaves"):
            load('[workflow]\nname="w"\n[[step]]\nname="a"\nrun="x"\noutputs=["../etc/passwd"]')
        with self.assertRaisesRegex(spec.SpecError, "relative"):
            load('[workflow]\nname="w"\n[[step]]\nname="a"\nrun="x"\noutputs=["/etc/passwd"]')

    def test_kind_validation_comes_from_plugins(self):
        with self.assertRaisesRegex(spec.SpecError, "must say where it may run"):
            load('[workflow]\nname="w"\n[[step]]\nname="t"\nkind="ml.train"\nrun="x"')
        with self.assertRaisesRegex(spec.SpecError, "unknown kind"):
            load('[workflow]\nname="w"\n[[step]]\nname="t"\nkind="nope"\nrun="x"')
        p = load('[workflow]\nname="w"\n[[step]]\nname="g"\nprompt="ok?"')
        self.assertEqual(p["tasks"][0]["kind"], "approval")

    def test_budget_keys_checked(self):
        with self.assertRaisesRegex(spec.SpecError, "unknown budget"):
            load('[workflow]\nname="w"\n[[step]]\nname="a"\nrun="x"\nbudget={dollars=1}')

    def test_templates_parse(self):
        reg = plugins.load({"plugins": {"load": ["darkroom.ext.ml"]}}, entry_points=False)
        for name, path in reg.templates.items():
            with self.subTest(name):
                p = spec.load_file(path, kinds=reg.kinds)
                self.assertTrue(p["tasks"])


class PolicyTests(unittest.TestCase):
    def test_grant_patterns(self):
        self.assertTrue(policy.grant_matches("shell:*", "shell:git"))
        self.assertTrue(policy.grant_matches("shell:git,ls", "shell:ls"))
        self.assertFalse(policy.grant_matches("shell:git", "shell:rm"))
        self.assertTrue(policy.grant_matches("fs.*", "fs.write"))
        self.assertFalse(policy.grant_matches("fs.read", "fs.write"))
        self.assertTrue(policy.grant_matches("net:*.example.com", "net:api.example.com"))
        self.assertEqual(policy.over_ceiling(["fs.read", "net:evil.test"], ["fs.read", "net:*.example.com"]),
                         ["net:evil.test"])

    def test_allows(self):
        g = ["fs.read", "shell:wc,ls", "net:api.example.com"]
        self.assertTrue(policy.allows(g, "fs.read"))
        self.assertFalse(policy.allows(g, "fs.write"))
        self.assertTrue(policy.allows(g, "shell", "wc"))
        self.assertFalse(policy.allows(g, "shell", "rm"))
        self.assertTrue(policy.allows(g, "net", "api.example.com"))
        self.assertFalse(policy.allows(g, "net", "example.com"))

    def test_budget(self):
        self.assertEqual(policy.budget_exceeded({"usd": 1, "tokens": 100}, {"usd": 1.0, "tokens": 5}), ["usd"])
        self.assertEqual(policy.add_usage({"usd": 0.1}, {"usd": 0.2, "x": "s"}), {"usd": 0.3})


class MatchingTests(unittest.TestCase):
    caps = {"os": "linux", "accel": "cuda", "memory_gb": 64, "labels": ["fast-disk"], "class": "rtx"}

    def test_constraints(self):
        self.assertEqual(matching.unmet({"os": "Linux", "accel": ["cuda", "metal"], "memory_gb": ">=32",
                                         "labels": ["fast-disk"], "class": "*"}, self.caps), [])
        self.assertTrue(matching.unmet({"memory_gb": ">=128"}, self.caps))
        self.assertTrue(matching.unmet({"labels": ["big"]}, self.caps))
        self.assertTrue(matching.unmet({"container": "*"}, self.caps))

    def test_fit_and_choose(self):
        free = {"slots": 2, "gpu": 0}
        task = {"requires": {}, "resources": {}, "on": [
            {"match": {"accel": "cuda"}, "resources": {"gpu": 1}, "run": "gpu", "env": {}, "params": {}},
            {"match": {}, "resources": {}, "run": "cpu", "env": {}, "params": {}}], "run": None}
        idx, r = matching.choose(task, self.caps, free)
        self.assertEqual((idx, r["run"]), (1, "cpu"))          # the GPU is busy, so the CPU placement
        idx, r = matching.choose(task, self.caps, {"slots": 2, "gpu": 1})
        self.assertEqual((idx, r["run"]), (0, "gpu"))
        idx, why = matching.choose(task, self.caps, free, affinity_class="apple")
        self.assertIsNone(idx)
        self.assertIn("affinity", why[0])


if __name__ == "__main__":
    unittest.main()
