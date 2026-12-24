from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from zipfile import ZipFile
from plantphenotype_portable.contracts import FORMAT, VERSION, PortableError, digest_members, loads, safe_path
from plantphenotype_portable.package import _zip_members, publish_bytes


class InterchangeTests(unittest.TestCase):
    def test_container_and_payload_integrity_are_distinct(self):
        parts = {f"part{i}": bytes([i]) for i in range(5)}
        manifest = dict(format=FORMAT, schema_version=VERSION, privacy="private",
                        files=[dict(path=k, bytes=len(v), sha256=sha256(v).hexdigest())
                               for k, v in parts.items()])

        def pack(files):
            buf = BytesIO()
            with ZipFile(buf, "w") as archive:
                archive.writestr("manifest.json", json.dumps(manifest))
                for name, value in files.items():
                    archive.writestr(name, value)
            return buf.getvalue()

        self.assertEqual(_zip_members(pack(parts)), parts)
        with self.assertRaises(PortableError) as caught:
            _zip_members(pack(dict(parts, part1=b"X")))
        self.assertEqual(caught.exception.code, "PORTABLE_HASH")

    def test_publish_never_overwrites_a_previous_result(self):
        with TemporaryDirectory() as folder:
            output = Path(folder) / "run.csv"
            publish_bytes(output, b"first")
            with self.assertRaises(PortableError):
                publish_bytes(output, b"second")
            self.assertEqual(output.read_bytes(), b"first")

    def test_member_order_does_not_matter_but_content_does(self):
        first = {"sample": b"S1", "measurement": b"70.0"}
        reverse = dict(reversed(list(first.items())))
        self.assertEqual(digest_members(first), digest_members(reverse))
        reverse["measurement"] = b"71.0"
        self.assertNotEqual(digest_members(first), digest_members(reverse))

    def test_ambiguous_numbers_and_overwritten_fields_rejected(self):
        for doc in [b'{"x":1, "x":2}', b'[NaN]', b'[1e999]']:
            with self.subTest(doc=doc), self.assertRaises(PortableError):
                loads(doc)

    def test_portable_paths(self):
        self.assertEqual(safe_path("samples/01.png"), "samples/01.png")
        for path in ["../test", "samples/NUL.png", "/sample", "sample. "]:
            with self.subTest(path=path), self.assertRaises(PortableError):
                safe_path(path)
