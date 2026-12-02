import json
import tempfile
import unittest
from pathlib import Path
from backend.publishing.publishing_pack import PublishingStore, details_text
from backend.publishing.youtube_publisher_packs import read_clip, catalog

JOB = '12345678-1234-4234-8234-123456789abc'

def pack_fixture(root):
    root = root.resolve()
    store = PublishingStore(root / 'generated'); folder = store.root / ('source--' + JOB); folder.mkdir(parents=True)
    pack = {'job_id': JOB, 'revision': 'a'*32, 'source': {'title': 'GTA gaming', 'url': 'https://youtu.be/synthetic01'},
            'created_at': '2026-11-18T00:00:00Z', 'clips': [{'index': 0, 'filename': 'clip-01.mp4', 'start': 0, 'end': 25,
            'details': {'title': 'My manual title', 'description': 'My manual description', 'hashtags': '#GTA #Gaming',
                        'tags': 'GTA, gaming', 'publishing_recommendation': '', 'status': 'user_edited'}}]}
    (folder / 'pack.json').write_text(json.dumps(pack)); (folder / 'YOUTUBE_UPLOAD_DETAILS.txt').write_text(details_text(pack))
    (folder / 'clip-01.mp4').write_bytes(b'\x00\x00\x00\x18ftypmp42' + b'x'*64)
    return store, folder, pack

class PublisherPackTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.store, self.folder, self.pack = pack_fixture(Path(self.temp.name))
    def tearDown(self): self.temp.cleanup()
    def read(self): return read_clip(self.store, JOB, 0, probe=lambda p: True)
    def test_preserves_manual_fields_and_fingerprints_without_writes(self):
        before = {p.name: p.read_bytes() for p in self.folder.iterdir()}
        row = self.read(); self.assertEqual(row['manifest']['title'], 'My manual title')
        self.assertFalse(row['conflict']); self.assertEqual(len(row['sha256']), 64)
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.folder.iterdir()})
    def test_text_conflict_explicit_not_silently_overwritten(self):
        p = self.folder / 'YOUTUBE_UPLOAD_DETAILS.txt'; p.write_text(p.read_text().replace('My manual title','Text edited title'))
        row = self.read(); self.assertTrue(row['conflict']); self.assertEqual(row['text']['title'], 'Text edited title')
        self.assertEqual(row['manifest']['title'], 'My manual title')
    def test_legacy_text_only_has_honest_identity(self):
        (self.folder / 'pack.json').unlink(); row = self.read()
        self.assertIsNone(row['revision']); self.assertEqual(row['manifest'], row['text'])
        self.assertIn(JOB, [r['job_id'] for r in catalog(self.store)])
    def test_rejects_duplicate_or_mismatched_sections_and_symlinks(self):
        p = self.folder / 'YOUTUBE_UPLOAD_DETAILS.txt'; original=p.read_text()
        for bad in (original.replace('clip-01.mp4', 'clip-02.mp4'), original + original):
            p.write_text(bad)
            with self.assertRaises(ValueError): self.read()
        p.write_text(original); media = self.folder / 'clip-01.mp4'; media.unlink(); media.symlink_to('/tmp/unrelated')
        with self.assertRaises((ValueError,OSError)): self.read()
    def test_invalid_media_and_changed_source_identity(self):
        first=self.read(); (self.folder/'clip-01.mp4').write_bytes(b'bad')
        with self.assertRaises(ValueError): read_clip(self.store, JOB, 0, probe=lambda p: False)
        (self.folder/'clip-01.mp4').write_bytes(b'different media')
        self.assertNotEqual(first['source_fingerprint'],self.read()['source_fingerprint'])

if __name__ == '__main__': unittest.main()
