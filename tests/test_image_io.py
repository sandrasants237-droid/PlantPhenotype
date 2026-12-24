"""Independent pixel/edge fixtures for image ingestion; all images synthetic."""
from __future__ import annotations

import base64
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch
import zlib

from PIL import Image, ImageFile
from PIL.PngImagePlugin import PngInfo
from PIL.TiffImagePlugin import IFDRational

from plantphenotype_image.image_io import (
    ImageInputError, ImportedImage, crop_image, load_image, map_point, save_clean_png,
)


class ImageInputTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="pp-image-test-")
        self.root = Path(self.temporary.name)
        self.colors = [(240, 10, 10), (20, 230, 20), (30, 30, 220),
                       (210, 210, 40), (200, 50, 200), (60, 190, 190)]
        self.raw = Image.new("RGB", (3, 2))
        self.raw.putdata(self.colors)

    def tearDown(self):
        self.temporary.cleanup()

    def save(self, image=None, name="input.png", **options):
        path = self.root / name
        (image if image is not None else self.raw).save(path, **options)
        return path

    def assert_code(self, code, operation, *args):
        with self.assertRaises(ImageInputError) as caught:
            operation(*args)
        self.assertEqual(caught.exception.code, code)

    def test_all_exif_orientations_pixel_raster_and_edge_corners(self):
        # Explicit manual permutations, independent of Pillow transpose or the
        # module's matrices: original rows ABC / DEF.
        pixel_orders = {
            1: (3, 2, "ABCDEF"), 2: (3, 2, "CBAFED"),
            3: (3, 2, "FEDCBA"), 4: (3, 2, "DEFABC"),
            5: (2, 3, "ADBECF"), 6: (2, 3, "DAEBFC"),
            7: (2, 3, "FCEBDA"), 8: (2, 3, "CFBEAD"),
        }
        expected_corners = {
            1: [[0, 0], [3, 0], [3, 2], [0, 2]],
            2: [[3, 0], [0, 0], [0, 2], [3, 2]],
            3: [[3, 2], [0, 2], [0, 0], [3, 0]],
            4: [[0, 2], [3, 2], [3, 0], [0, 0]],
            5: [[0, 0], [0, 3], [2, 3], [2, 0]],
            6: [[2, 0], [2, 3], [0, 3], [0, 0]],
            7: [[2, 3], [2, 0], [0, 0], [0, 3]],
            8: [[0, 3], [0, 0], [2, 0], [2, 3]],
        }
        raw_corners = [[0, 0], [3, 0], [3, 2], [0, 2]]
        for orientation, (width, height, letters) in pixel_orders.items():
            with self.subTest(orientation=orientation):
                exif = Image.Exif()
                exif[274] = orientation
                path = self.save(name=f"orientation_{orientation}.png", exif=exif)
                imported = load_image(path)
                meta = imported.metadata
                self.assertEqual(imported.rgb.size, (width, height))
                self.assertEqual(list(imported.rgb.get_flattened_data()), [self.colors[ord(x) - ord("A")] for x in letters])
                self.assertEqual(meta["original_size"], [3, 2])
                self.assertEqual(meta["oriented_size"], [width, height])
                self.assertEqual(meta["orientation"], orientation)
                for point, expected in zip(raw_corners, expected_corners[orientation]):
                    actual = map_point(point, meta["raw_pixel_edges_to_oriented"])
                    self.assertEqual(actual, expected)
                    self.assertEqual(map_point(actual, meta["oriented_pixel_edges_to_raw"]), point)
                for y in range(2):
                    for x in range(3):
                        centre = [x + 0.5, y + 0.5]
                        target = map_point(centre, meta["raw_pixel_edges_to_oriented"])
                        self.assertEqual(imported.rgb.getpixel((int(target[0]), int(target[1]))), self.raw.getpixel((x, y)))
                        self.assertEqual(map_point(target, meta["oriented_pixel_edges_to_raw"]), centre)
                self.assertEqual(imported.rgb.info, {})
                self.assertFalse(meta["resampled"])

    def test_missing_orientation_is_explicit_identity(self):
        result = load_image(self.save())
        self.assertEqual(result.metadata["orientation"], 1)
        self.assertFalse(result.metadata["exif_orientation_present"])
        self.assertEqual(result.rgb.tobytes(), self.raw.tobytes())
        self.assertFalse(result.metadata["perspective_correction_applied"])
        self.assertFalse(result.metadata["lens_distortion_correction_applied"])

    def test_invalid_orientation_is_rejected(self):
        for invalid in (0, 9, 65535):
            with self.subTest(orientation=invalid):
                exif = Image.Exif()
                exif[274] = invalid
                path = self.save(name=f"invalid_{invalid}.png", exif=exif)
                self.assert_code("INVALID_EXIF_ORIENTATION", load_image, path)

    def test_xmp_only_orientation_is_not_misreported_as_exif(self):
        for value in ("6", "10"):
            with self.subTest(xmp_orientation=value):
                metadata = PngInfo()
                metadata.add_itxt("XML:com.adobe.xmp", '<rdf tiff:Orientation="' + value + '"/>')
                path = self.save(name="xmp_orientation.png", pnginfo=metadata)
                self.assert_code("UNSUPPORTED_ORIENTATION_METADATA", load_image, path)
        metadata = PngInfo()
        metadata.add_itxt("XML:com.adobe.xmp", "synthetic XMP without an orientation")
        accepted = load_image(self.save(name="xmp_no_orientation.png", pnginfo=metadata))
        self.assertFalse(accepted.metadata["exif_present"])
        self.assertEqual(accepted.metadata["orientation_source"], "absent_assumed_identity")
        self.assertEqual(accepted.rgb.tobytes(), self.raw.tobytes())

    def test_multivalued_or_string_orientation_is_rejected(self):
        exif = Image.Exif()
        exif[274] = 1
        original = exif.tobytes()
        self.assertEqual(original[6:8], b"MM")
        malformed = bytearray(original)
        malformed[20:24] = (2).to_bytes(4, "big")
        malformed[24:28] = b"\x00\x01\x00\x02"
        self.assert_code("INVALID_EXIF", load_image, self.save(name="exif_multi.png", exif=bytes(malformed)))
        malformed[18:20] = (2).to_bytes(2, "big")  # ASCII instead of integer SHORT
        malformed[24:28] = b"6\x00\x00\x00"
        self.assert_code("INVALID_EXIF_ORIENTATION", load_image, self.save(name="exif_string.png", exif=bytes(malformed)))

    def test_truncated_exif_is_not_accepted_as_missing_orientation(self):
        for raw in (b"Exif\x00\x00", b"garbage", b"Exif\x00\x00MM\x00*\x00\x00\x00\x08",
                    b"Exif\x00\x00II*\x00\xff\xff\xff\xff"):
            with self.subTest(exif_bytes=raw.hex()):
                self.assert_code("INVALID_EXIF", load_image, self.save(name="exif_truncated.png", exif=raw))

    def test_private_exif_is_json_safe_and_public_allowlist_has_no_private_values(self):
        exif = Image.Exif()
        exif[274] = 6
        exif[270] = "SYNTHETIC-PRIVATE-DESCRIPTION"
        exif[34853] = {1: "N", 2: (IFDRational(12, 1), IFDRational(34, 1), IFDRational(56, 1)),
                       3: "E", 4: (IFDRational(123, 1), IFDRational(45, 1), IFDRational(6, 1))}
        exif[34665] = {42033: "SYNTHETIC-PRIVATE-SERIAL", 37500: b"SYNTHETIC-PRIVATE-MAKER"}
        path = self.save(exif=exif, icc_profile=b"SYNTHETIC-NOT-A-REAL-ICC-PROFILE")
        result = load_image(path)
        private = json.dumps(result.private_exif, ensure_ascii=False, allow_nan=False)
        public = json.dumps(result.metadata, ensure_ascii=False, allow_nan=False)
        self.assertIn("GPSInfo", private)
        self.assertIn("GPSLatitude", private)
        self.assertIn("SYNTHETIC-PRIVATE-SERIAL", private)
        self.assertIn(base64.b64encode(b"SYNTHETIC-PRIVATE-MAKER").decode(), private)
        self.assertNotIn("SYNTHETIC", public)
        self.assertNotIn("GPSLatitude", public)
        self.assertNotIn("BodySerialNumber", public)
        self.assertTrue(result.metadata["icc_profile_present"])
        self.assertTrue(result.private_exif["complete_raw_metadata_preserved_in_original_bytes"])
        self.assertEqual(result.original_bytes, path.read_bytes())
        self.assertEqual(result.metadata["original_sha256"], sha256(path.read_bytes()).hexdigest())
        self.assertEqual(result.rgb.info, {})

    def test_original_png_bytes_preserved_exactly(self):
        path = self.save()
        before = path.read_bytes()
        result = load_image(path)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(result.original_bytes, before)
        self.assertEqual(result.metadata["source_size_bytes"], len(before))

    def test_jpeg_decodes_and_retains_lossy_original_without_accuracy_claim(self):
        exif = Image.Exif()
        exif[274] = 6
        path = self.save(name="sample.jpg", exif=exif, quality=95)
        result = load_image(path)
        self.assertEqual(result.metadata["format"], "JPEG")
        self.assertEqual(result.rgb.size, (2, 3))
        self.assertEqual(result.original_bytes, path.read_bytes())
        self.assertEqual(result.rgb.info, {})

    def test_grayscale_and_one_bit_are_explicitly_expanded_to_rgb(self):
        for mode in ("1", "L"):
            with self.subTest(mode=mode):
                image = Image.new(mode, (2, 1), 0)
                image.putpixel((1, 0), 255)
                imported = load_image(self.save(image=image, name=f"gray_{mode}.png"))
                self.assertEqual(list(imported.rgb.get_flattened_data()), [(0, 0, 0), (255, 255, 255)])
                self.assertEqual(imported.metadata["source_mode"], mode)

    def test_fully_opaque_alpha_is_accepted_without_compositing(self):
        for mode, value, expected in (("RGBA", (25, 50, 75, 255), (25, 50, 75)),
                                       ("LA", (25, 255), (25, 25, 25))):
            with self.subTest(mode=mode):
                imported = load_image(self.save(Image.new(mode, (2, 2), value), name=f"opaque_{mode}.png"))
                self.assertEqual(imported.rgb.getpixel((0, 0)), expected)

    def test_any_nonopaque_alpha_is_rejected(self):
        for mode, color, pixel in (("RGBA", (25, 50, 75, 255), (25, 50, 75, 254)),
                                   ("LA", (25, 255), (25, 0))):
            with self.subTest(mode=mode):
                image = Image.new(mode, (2, 2), color)
                image.putpixel((1, 1), pixel)
                self.assert_code("TRANSPARENT_IMAGE", load_image, self.save(image, name=f"alpha_{mode}.png"))

    def test_palette_transparency_is_checked_on_actual_pixels(self):
        image = Image.new("P", (2, 1), 1)
        palette = [0, 0, 0, 20, 80, 30] + [0] * 762
        image.putpalette(palette)
        accepted = load_image(self.save(image, name="unused_transparency.png", transparency=0))
        self.assertEqual(accepted.rgb.getpixel((0, 0)), (20, 80, 30))
        image.putpixel((1, 0), 0)
        self.assert_code("TRANSPARENT_IMAGE", load_image, self.save(image, name="used_transparency.png", transparency=0))

    def test_rgb_and_grayscale_transparency_keys_are_not_ignored(self):
        image = Image.new("RGB", (2, 1), (3, 4, 5))
        self.assert_code("TRANSPARENT_IMAGE", load_image, self.save(image, name="key_rgb.png", transparency=(3, 4, 5)))
        image = Image.new("L", (2, 1), 8)
        self.assert_code("TRANSPARENT_IMAGE", load_image, self.save(image, name="key_l.png", transparency=8))

    def test_animated_png_rejected_instead_of_selecting_first_frame(self):
        path = self.save(name="animated.png", save_all=True, append_images=[Image.new("RGB", (3, 2), "white")], duration=100, loop=0)
        self.assert_code("MULTIFRAME_IMAGE", load_image, path)

    def test_unsupported_formats_are_rejected(self):
        for suffix in ("bmp", "gif", "tiff"):
            with self.subTest(format=suffix):
                self.assert_code("UNSUPPORTED_IMAGE_FORMAT", load_image, self.save(name=f"image.{suffix}"))

    def test_cmyk_and_sixteen_bit_are_not_silently_converted(self):
        self.assert_code("UNSUPPORTED_IMAGE_MODE", load_image, self.save(Image.new("CMYK", (2, 2)), name="cmyk.jpg"))
        self.assert_code("UNSUPPORTED_IMAGE_MODE", load_image, self.save(Image.new("I;16", (2, 2)), name="sixteen.png"))

    def test_sixteen_bit_rgb_png_is_rejected_even_if_pillow_mode_is_rgb(self):
        def chunk(kind, body):
            return len(body).to_bytes(4, "big") + kind + body + (zlib.crc32(kind + body) & 0xFFFFFFFF).to_bytes(4, "big")
        raw = (b"\x89PNG\r\n\x1a\n"
               + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 16, 2, 0, 0, 0))
               + chunk(b"IDAT", zlib.compress(b"\x00\x12\x34\x56\x78\x9a\xbc"))
               + chunk(b"IEND", b""))
        path = self.root / "rgb16.png"
        path.write_bytes(raw)
        with Image.open(path) as decoder:
            self.assertEqual(decoder.mode, "RGB")
        self.assert_code("UNSUPPORTED_IMAGE_MODE", load_image, path)

    def test_empty_nonexistent_and_unrecognized_files_are_reported(self):
        empty = self.root / "empty.png"
        empty.write_bytes(b"")
        self.assert_code("EMPTY_IMAGE_FILE", load_image, empty)
        self.assert_code("IMAGE_READ_ERROR", load_image, self.root / "missing.png")
        self.assert_code("IMAGE_READ_ERROR", load_image, self.root)
        unknown = self.root / "text.png"
        unknown.write_bytes(b"this is a synthetic text, not pixels")
        self.assert_code("CORRUPT_IMAGE", load_image, unknown)

    def test_truncated_jpeg_is_rejected(self):
        path = self.save(name="truncated.jpg")
        path.write_bytes(path.read_bytes()[:-2])
        self.assert_code("TRUNCATED_IMAGE", load_image, path)

    def test_png_truncated_iend_crc_is_rejected(self):
        path = self.save()
        path.write_bytes(path.read_bytes()[:-1])
        self.assert_code("TRUNCATED_IMAGE", load_image, path)

    def test_png_bad_crc_and_trailing_content_are_rejected(self):
        path = self.save()
        raw = path.read_bytes()
        corrupt = bytearray(raw)
        corrupt[-1] ^= 1
        path.write_bytes(corrupt)
        self.assert_code("CORRUPT_IMAGE", load_image, path)
        path.write_bytes(raw + b"unexpected trailer")
        self.assert_code("CORRUPT_IMAGE", load_image, path)

    def test_decoder_permissive_truncation_setting_is_not_trusted(self):
        path = self.save()
        with patch.object(ImageFile, "LOAD_TRUNCATED_IMAGES", True):
            self.assert_code("UNSAFE_DECODER_CONFIG", load_image, path)

    def test_byte_resource_limit_reads_only_bounded_file_prefix(self):
        path = self.save()
        with patch("plantphenotype_image.image_io.MAX_FILE_BYTES", 16):
            self.assert_code("IMAGE_RESOURCE_LIMIT", load_image, path)

    def test_original_dimension_and_pixel_limits_checked_before_decode(self):
        path = self.save()
        original = path.read_bytes()
        for width, height in ((16385, 1), (5000, 5000)):
            with self.subTest(size=(width, height)):
                raw = bytearray(original)
                # Change IHDR dimensions and its CRC only.  The small original
                # pixel stream cannot satisfy these headers, so this verifies
                # resource rejection happens before attempted pixel decoding.
                raw[16:20] = width.to_bytes(4, "big")
                raw[20:24] = height.to_bytes(4, "big")
                raw[29:33] = (zlib.crc32(raw[12:29]) & 0xFFFFFFFF).to_bytes(4, "big")
                path.write_bytes(raw)
                self.assert_code("IMAGE_RESOURCE_LIMIT", load_image, path)

    def test_crop_is_exact_pixel_subset_with_reversible_coordinates(self):
        exif = Image.Exif()
        exif[274] = 6
        imported = load_image(self.save(exif=exif))
        cropped, meta = crop_image(imported, [0, 1, 2, 3])
        self.assertEqual(cropped.size, (2, 2))
        self.assertEqual(list(cropped.get_flattened_data()), [self.colors[i] for i in (4, 1, 5, 2)])
        self.assertEqual(meta["crop_box"], [0, 1, 2, 3])
        self.assertEqual(map_point([0, 1], meta["oriented_to_analysis"]), [0, 0])
        self.assertEqual(map_point([2, 2], meta["analysis_to_oriented"]), [2, 3])
        raw_point = [2.5, 0.5]
        oriented = map_point(raw_point, imported.metadata["raw_pixel_edges_to_oriented"])
        local = map_point(oriented, meta["oriented_to_analysis"])
        self.assertEqual(local, [1.5, 1.5])
        self.assertEqual(map_point(map_point(local, meta["analysis_to_oriented"]), imported.metadata["oriented_pixel_edges_to_raw"]), raw_point)
        self.assertFalse(meta["resampled"])
        self.assertTrue(meta["pixel_size_unchanged"])

    def test_default_crop_is_explicit_full_canvas_copy(self):
        imported = load_image(self.save())
        cropped, meta = crop_image(imported)
        self.assertEqual(cropped.tobytes(), imported.rgb.tobytes())
        self.assertIsNot(cropped, imported.rgb)
        self.assertEqual(meta["crop_box"], [0, 0, 3, 2])
        cropped.putpixel((0, 0), (1, 2, 3))
        self.assertNotEqual(cropped.getpixel((0, 0)), imported.rgb.getpixel((0, 0)))

    def test_crop_bounds_and_integer_requirements(self):
        imported = load_image(self.save())
        bad_boxes = [[-1, 0, 2, 2], [0, 0, 4, 2], [0, 0, 3, 3],
                     [1, 1, 1, 2], [2, 1, 1, 2], [0.0, 0, 2, 2],
                     [False, 0, 2, 2], [0, 1], "all"]
        for box in bad_boxes:
            with self.subTest(box=box):
                self.assert_code("INVALID_CROP", crop_image, imported, box)

    def test_large_original_requires_explicit_crop_without_resize(self):
        image = Image.new("RGB", (1025, 1024), (17, 28, 39))
        imported = load_image(self.save(image))
        self.assert_code("ANALYSIS_RESOURCE_LIMIT", crop_image, imported)
        cropped, meta = crop_image(imported, [1, 0, 1025, 1024])
        self.assertEqual(cropped.size, (1024, 1024))
        self.assertEqual(meta["analysis_size"], [1024, 1024])
        self.assertEqual(cropped.getpixel((0, 0)), (17, 28, 39))
        thin = ImportedImage(b"synthetic", Image.new("RGB", (4097, 1)), {}, {})
        self.assert_code("ANALYSIS_RESOURCE_LIMIT", crop_image, thin)

    def test_map_point_validates_finiteness_types_and_shape(self):
        identity = [[1, 0, 0], [0, 1, 0], [0, 0, 1]]
        for point in ([True, 0], [float("nan"), 1], [1, float("inf")], [1], "xy", [10 ** 1000, 0]):
            with self.subTest(point_type=str(type(point))):
                self.assert_code("INVALID_POINT", map_point, point, identity)
        for matrix in ([], [[1, 0, 0]] * 2, [[1, 0, 0], [0, 1, 0], [0, 0, 0]],
                       [[1, 0, 0], [0, 1, 0], [0, 0, float("nan")]],
                       [[True, 0, 0], [0, 1, 0], [0, 0, 1]]):
            with self.subTest(matrix=matrix):
                self.assert_code("INVALID_TRANSFORM", map_point, [1, 2], matrix)
        self.assert_code("INVALID_TRANSFORM", map_point, [1e308, 1e308], [[1e308, 0, 0], [0, 1, 0], [0, 0, 1]])

    def test_map_point_retains_edge_convention_and_general_affine_translation(self):
        self.assertEqual(map_point([10, 20], [[1, 0, -2], [0, 1, -3], [0, 0, 1]]), [8, 17])
        self.assertEqual(map_point([0.5, 0.5], [[1, 0, -2], [0, 1, -3], [0, 0, 1]]), [-1.5, -2.5])

    def test_save_clean_png_strips_exif_text_and_icc_without_pixel_change(self):
        image = self.raw.copy()
        exif = Image.Exif()
        exif[274] = 6
        image.info.update(exif=exif.tobytes(), icc_profile=b"fake-profile", comment="synthetic private comment",
                          description="synthetic private text")
        path = self.root / "clean.png"
        save_clean_png(image, path)
        with Image.open(path) as reopened:
            reopened.load()
            self.assertEqual(reopened.tobytes(), image.tobytes())
            self.assertEqual(reopened.info, {})
            self.assertEqual(dict(reopened.getexif()), {})
        self.assertIn("exif", image.info)  # helper did not mutate the caller

    def test_save_clean_png_preserves_palette_channel_values(self):
        image = Image.new("P", (1, 1), 1)
        image.putpalette([0, 0, 0, 12, 34, 56] + [0] * 762)
        path = self.root / "palette_clean.png"
        save_clean_png(image, path)
        with Image.open(path) as loaded:
            self.assertEqual(loaded.convert("RGB").getpixel((0, 0)), (12, 34, 56))
            self.assertEqual(loaded.info, {})

    def test_save_clean_png_error_is_explicit(self):
        self.assert_code("UNSUPPORTED_IMAGE_MODE", save_clean_png, Image.new("I;16", (1, 1)), self.root / "bad.png")
        self.assert_code("IMAGE_WRITE_ERROR", save_clean_png, self.raw, self.root / "missing" / "bad.png")


if __name__ == "__main__":
    unittest.main()
