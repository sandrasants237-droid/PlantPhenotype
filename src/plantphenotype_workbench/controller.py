"""Display and analysis coordinates; no editing or persistence layer."""
from dataclasses import dataclass
from math import isfinite


@dataclass(frozen=True)
class CanvasMapping:
    """Invert the actual two raster dimensions, including integer resize rounding."""
    image_width: int
    image_height: int
    display_width: int
    display_height: int
    left: float = 20.0
    top: float = 20.0

    def __post_init__(self):
        if any(type(value) is not int or value <= 0 for value in
               (self.image_width, self.image_height, self.display_width, self.display_height)):
            raise ValueError("图像和显示尺寸须为正整数。")
        if any(type(value) not in (int, float) or not isfinite(value) for value in (self.left, self.top)):
            raise ValueError("显示偏移须为有限数。")

    def to_analysis(self, canvas_x, canvas_y, clamp=False):
        if any(type(value) not in (int, float) or not isfinite(value) for value in (canvas_x, canvas_y)):
            raise ValueError("指针坐标须为有限数。")
        x = (canvas_x - self.left) * self.image_width / self.display_width
        y = (canvas_y - self.top) * self.image_height / self.display_height
        if clamp:
            return [min(self.image_width, max(0.0, x)), min(self.image_height, max(0.0, y))]
        return [x, y] if 0 <= x <= self.image_width and 0 <= y <= self.image_height else None

    def to_canvas(self, point):
        if not isinstance(point, (list, tuple)) or len(point) != 2 or any(type(v) not in (int, float) or not isfinite(v) for v in point):
            raise ValueError("分析坐标须为两个有限数。")
        return [self.left + point[0] * self.display_width / self.image_width,
                self.top + point[1] * self.display_height / self.image_height]
