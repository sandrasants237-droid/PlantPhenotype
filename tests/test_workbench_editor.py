import unittest
from plantphenotype_workbench.controller import CanvasMapping


class CanvasMappingTests(unittest.TestCase):
    def test_nonuniform_integer_resize_rounding_roundtrips_exact_analysis_points(self):
        mapping = CanvasMapping(161, 123, 209, 160, 23, 17)
        for point in ([0, 0], [161, 123], [12.125, 79.25], [80.5, 61.5]):
            mapped = mapping.to_analysis(*mapping.to_canvas(point))
            for actual, expected in zip(mapped, point):
                self.assertAlmostEqual(actual, expected, delta=1e-12)

    def test_scroll_coordinates_are_separate_from_analysis_mapping(self):
        mapping = CanvasMapping(320, 200, 800, 500)
        pointer, scroll = (143, 82), (177, 138)
        self.assertEqual(mapping.to_analysis(pointer[0] + scroll[0], pointer[1] + scroll[1]), [120, 80])
        self.assertIsNone(mapping.to_analysis(19, 20))
        self.assertEqual(mapping.to_analysis(-200, 1000, clamp=True), [0, 200])

    def test_invalid_dimensions_and_nonfinite_pointer_rejected(self):
        for dimensions in ((0, 1, 1, 1), (True, 1, 1, 1), (1, 1, 2.1, 2)):
            with self.assertRaises(ValueError):
                CanvasMapping(*dimensions)
        for value in (float("nan"), float("inf"), True):
            with self.assertRaises(ValueError):
                CanvasMapping(10, 10, 20, 20).to_analysis(value, 0)
