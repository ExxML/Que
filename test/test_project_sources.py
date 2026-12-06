"""Verify which files of a linked folder are sent and which folders send them."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from core.project_sources import (
    MAX_DATA_BYTES,
    MAX_FILE_BYTES,
    estimate_tokens,
    format_sources,
    plan_sources,
    source_files,
    source_tokens,
)


class SourceFilesTests(unittest.TestCase):
    """Read a folder's text sources and skip what is not worth sending."""

    def setUp(self) -> None:
        """Create a project folder with sources, dependencies, secrets and binaries."""
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.project = self.root / "project"
        files = {
            "README.md": "Overview",
            "src/app.py": "print('hi')",
            "src/b/util.py": "x = 1",
            "node_modules/lib/index.js": "dependency",
            "package-lock.json": "{}",
            ".env": "SECRET=1",
            ".git/config": "[core]",
            "logs/run.log": "ignored by name",
            "out_dir/gen.txt": "ignored by path",
            "static/app.min.js": "minified",
            ".gitignore": "# comment\n*.log\n/out_dir/\n!keep.log\n",
        }
        for name, text in files.items():
            path = self.project / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        (self.project / "logo.png").write_bytes(b"\x89PNG")
        (self.project / "data.bin").write_bytes(b"ab\0cd")
        (self.project / "latin.txt").write_bytes("caf\xe9".encode("latin-1"))
        (self.project / "huge.txt").write_text("x" * (MAX_FILE_BYTES + 1))

    def test_only_text_sources_are_read_in_name_order(self) -> None:
        """Send text files depth first by name, skipping dependencies, secrets, ignored and binary files."""
        # Binary despite a text extension
        (self.project / "nul.txt").write_bytes(b"ab\0cd")
        files = source_files(self.project)
        self.assertEqual(
            [path for path, _text in files],
            ["README.md", "src/app.py", "src/b/util.py"],
        )
        self.assertEqual(files[1][1], "print('hi')")
        self.assertEqual(
            format_sources(files[:1]), '<file path="README.md">\nOverview\n</file>'
        )

    def test_generated_temporary_and_large_data_files_are_left_out(self) -> None:
        """Skip lockfiles, generated code, temporary copies and large data, keeping their sources."""
        project = self.root / "generated"
        large = "x" * (MAX_DATA_BYTES + 1)
        files = {
            "pubspec.lock": "packages",
            "pubspec.yaml": "name: app",
            "protos/feed.proto": "message Feed {}",
            "lib/feed.pb.dart": "generated",
            "lib/model.freezed.dart": "generated",
            "feed_pb2.py": "generated",
            "App.jsx.backup": "old copy",
            "scene.tmp": "temporary",
            "icon.png.import": "[remap]",
            "player.gd.uid": "uid://abc",
            "player.gd": "extends Node",
            "menu.tscn": "[node name='Menu']",
            "world.tscn": large,
            "config.json": "{}",
            "fixtures.json": large,
            "LOG_DATABASE": large,
            "LICENSE": "MIT License",
            "main.py": large,
        }
        for name, text in files.items():
            path = project / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        self.assertEqual(
            [path for path, _text in source_files(project)],
            [
                "LICENSE",
                "config.json",
                "main.py",
                "menu.tscn",
                "player.gd",
                "pubspec.yaml",
                "protos/feed.proto",
            ],
        )

    def test_changed_files_are_read_again(self) -> None:
        """Reuse unchanged files and notice an edit, an added file and a removed one."""
        first = source_files(self.project)
        self.assertIs(source_files(self.project), first)
        readme = self.project / "README.md"
        readme.write_text("Rewritten", encoding="utf-8")
        later = readme.stat().st_mtime + 10
        os.utime(readme, (later, later))
        self.assertEqual(source_files(self.project)[0], ("README.md", "Rewritten"))
        (self.project / "src" / "app.py").unlink()
        (self.project / "new.py").write_text("y = 2", encoding="utf-8")
        self.assertEqual(
            [path for path, _text in source_files(self.project)],
            ["README.md", "new.py", "src/b/util.py"],
        )

    def test_size_estimate_matches_the_sent_text(self) -> None:
        """Estimate tokens from file sizes alone, counting unreadable files, and matching ASCII files."""
        self.assertGreater(
            source_tokens(self.project),
            estimate_tokens(format_sources(source_files(self.project))),
        )
        (self.project / "data.bin").unlink()
        (self.project / "latin.txt").unlink()
        self.assertEqual(
            source_tokens(self.project),
            estimate_tokens(format_sources(source_files(self.project))),
        )
        self.assertEqual(estimate_tokens("abcde"), 2)
        self.assertEqual(source_tokens(self.root / "missing"), 0)

    def test_unreadable_entries_and_the_file_cap(self) -> None:
        """Skip folders and files that cannot be read, and stop at the file limit."""
        broken = MagicMock()
        broken.name = "broken.py"
        broken.is_dir.side_effect = OSError("denied")
        listing = os.scandir
        with patch(
            "core.project_sources.os.scandir",
            side_effect=lambda path: (
                [broken, *listing(path)]
                if Path(path) == self.project
                else (_ for _ in ()).throw(OSError("denied"))
            ),
        ):
            self.assertEqual(
                [path for path, _text in source_files(self.project)], ["README.md"]
            )
        with patch.object(Path, "read_bytes", side_effect=OSError("locked")):
            (self.project / "README.md").write_text("Locked", encoding="utf-8")
            self.assertNotIn("README.md", dict(source_files(self.project)))
        with patch("core.project_sources.MAX_FILES", 1):
            self.assertEqual(len(source_files(self.project)), 1)


class PlanSourcesTests(unittest.TestCase):
    """Decide which linked folders send their source files."""

    def test_skips_empty_folders_files_and_repeats(self) -> None:
        """Send every folder with files, never skipped or empty ones, and ignore files and repeats."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, size in (("a", 400), ("b", 400), ("c", 40)):
                (root / name).mkdir()
                (root / name / "f.txt").write_text("x" * size, encoding="utf-8")
            (root / "empty").mkdir()
            (root / "notes.md").write_text("n", encoding="utf-8")
            paths = [str(root / name) for name in ("notes.md", "a", "b", "c", "empty")]
            size = source_tokens(root / "a")
            plan = plan_sources([*paths, paths[1]], [paths[2]])
            self.assertEqual(
                plan,
                {
                    paths[1]: (size, True),
                    paths[2]: (size, False),
                    paths[3]: (source_tokens(root / "c"), True),
                    paths[4]: (0, False),
                },
            )


if __name__ == "__main__":
    unittest.main()
