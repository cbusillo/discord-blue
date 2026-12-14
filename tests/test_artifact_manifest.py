import json
import tempfile
import unittest
from pathlib import Path

from scripts.artifact_manifest import write_manifest
from scripts.image_metadata import image_metadata


class ArtifactManifestTests(unittest.TestCase):
    def test_published_digest_is_bound_to_source_and_repository(self) -> None:
        commit = "a" * 40
        digest = "sha256:" + "b" * 64
        published = image_metadata(commit, "CBusillo/Discord-Blue")
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "manifest.json"
            write_manifest(
                source_commit=commit,
                repository="CBusillo/Discord-Blue",
                image_reference=f"{published.image}@{digest}",
                destination=destination,
            )
            payload = json.loads(destination.read_text())
        self.assertEqual(payload["source_commit"], commit)
        self.assertEqual(payload["image"]["repository"], published.image)
        self.assertEqual(payload["image"]["digest"], digest)
        self.assertEqual(set(payload), {"schema_version", "kind", "source_commit", "image"})

    def test_failed_or_unbound_publication_writes_no_manifest(self) -> None:
        commit = "a" * 40
        digest = "sha256:" + "b" * 64
        for source, image in (
            (commit, ""),
            (commit, "ghcr.io/cbusillo/discord-blue:main"),
            (commit, "ghcr.io/cbusillo/discord-blue@sha256:short"),
            (commit, f"ghcr.io/cbusillo/other@{digest}"),
            ("main", f"ghcr.io/cbusillo/discord-blue@{digest}"),
        ):
            with self.subTest(source=source, image=image), tempfile.TemporaryDirectory() as directory:
                destination = Path(directory) / "manifest.json"
                with self.assertRaises(ValueError):
                    write_manifest(
                        source_commit=source,
                        repository="cbusillo/discord-blue",
                        image_reference=image,
                        destination=destination,
                    )
                self.assertFalse(destination.exists())

    def test_preview_identifies_both_the_submitted_head_and_the_tested_tree(self) -> None:
        head, merge, tree = ("a" * 40, "b" * 40, "c" * 40)
        repository = "cbusillo/discord-blue"
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "manifest.json"
            write_manifest(
                source_commit=head,
                repository=repository,
                image_reference=f"{image_metadata(head, repository).image}@sha256:{'d' * 64}",
                destination=destination,
                merge_commit=merge,
                merge_tree=tree,
            )
            proof = json.loads(destination.read_text())
        self.assertEqual(proof["source_commit"], head)
        self.assertEqual(proof["test_merge"], {"commit": merge, "tree": tree})

    def test_partial_or_malformed_preview_proof_writes_no_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "manifest.json"
            for commit, tree in (("", "a" * 40), ("b" * 40, ""), ("c" * 40, "not-a-tree")):
                with self.subTest(commit=commit, tree=tree), self.assertRaises(ValueError):
                    write_manifest(
                        source_commit="a" * 40,
                        repository="cbusillo/discord-blue",
                        image_reference=f"ghcr.io/cbusillo/discord-blue@sha256:{'d' * 64}",
                        destination=destination,
                        merge_commit=commit,
                        merge_tree=tree,
                    )
                self.assertFalse(destination.exists())
