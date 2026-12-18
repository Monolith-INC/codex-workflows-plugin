import json
import tempfile
import unittest
from pathlib import Path

from scripts.installer.bootstrap import configure_integrations


class LinearInstallerScope(unittest.TestCase):
    def test_explicit_config_preserves_team_and_project_on_rewire(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "input.json"
            source.write_text(
                json.dumps(
                    {
                        "schemaVersion": 1,
                        "branchTemplate": "{category}/{key}-{slug}",
                        "tracker": {
                            "adapter": "linear",
                            "scope": "workspace",
                            "team": "TEAM",
                            "project": "Project",
                        },
                        "scm": {"adapter": "github"},
                    }
                )
            )
            path = configure_integrations(
                root,
                tracker="linear",
                scm="github",
                branch_template=None,
                config_source=source,
                discover=False,
            )
            self.assertEqual(
                {
                    k: json.loads(path.read_text())["tracker"][k]
                    for k in ("scope", "team", "project")
                },
                {"scope": "workspace", "team": "TEAM", "project": "Project"},
            )
            path = configure_integrations(
                root,
                tracker="linear",
                scm="github",
                branch_template=None,
                discover=False,
            )
            self.assertEqual(
                {
                    k: json.loads(path.read_text())["tracker"][k]
                    for k in ("scope", "team", "project")
                },
                {"scope": "workspace", "team": "TEAM", "project": "Project"},
            )
