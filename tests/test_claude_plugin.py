"""Checks for the Claude Code plugin manifest, marketplace, and auditor agent."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
CLAUDE_DIR = REPO_ROOT / ".claude-plugin"


def _split_frontmatter(path: Path) -> tuple[str, str]:
    _, frontmatter, body = path.read_text(encoding="utf-8").split("---\n", 2)
    return frontmatter, body


class ClaudePluginTests(unittest.TestCase):
    def test_marketplace_lists_this_plugin(self) -> None:
        plugin = json.loads((CLAUDE_DIR / "plugin.json").read_text(encoding="utf-8"))
        market = json.loads((CLAUDE_DIR / "marketplace.json").read_text(encoding="utf-8"))
        self.assertTrue(market["name"] and market["owner"]["name"])
        self.assertEqual([p["name"] for p in market["plugins"]], [plugin["name"]])
        entry = market["plugins"][0]
        self.assertEqual(entry["source"], "./")
        self.assertEqual(entry["description"], plugin["description"])
        # plugin.json is the only version source; a second copy here could go stale.
        self.assertNotIn("version", entry)

    def test_manifest_agents_use_claude_read_only_tools(self) -> None:
        plugin = json.loads((CLAUDE_DIR / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(plugin["agents"], ["./.claude-plugin/agents/study-auditor.md"])
        frontmatter, _ = _split_frontmatter(REPO_ROOT / plugin["agents"][0])
        self.assertIn("name: study-auditor\n", frontmatter)
        self.assertIn("tools: Read, Grep, Glob\n", frontmatter)

    def test_auditor_body_matches_antigravity_version(self) -> None:
        _, shared = _split_frontmatter(REPO_ROOT / "agents" / "study-auditor.md")
        _, claude = _split_frontmatter(CLAUDE_DIR / "agents" / "study-auditor.md")
        self.assertEqual(claude, shared.replace("`read_file`", "`Read`, `Grep`, `Glob`"))


if __name__ == "__main__":
    unittest.main()
