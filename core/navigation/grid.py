"""RobotAgentBench metric map, revealed only through the measured head camera frustum."""
import io
import math

import numpy as np
from PIL import Image, ImageDraw
from scipy.ndimage import distance_transform_edt


class ExploredGrid:
    def __init__(self, floor, radius):
        self.radius, self.resolution = radius, floor.resolution
        self.terrain_height = floor.height
        self.occupied = floor.obstacle
        self.height, self.width = floor.height.shape
        x, y = floor.origin
        self.bounds = (x, y, x + self.width * self.resolution, y + self.height * self.resolution)
        self.known = np.zeros_like(self.occupied)
        # Upper layers use separate masks for physical obstacles and the base's .02 m margin.
        self.blocked = (distance_transform_edt(~self.occupied) <= (radius + .02) / self.resolution
                        if self.occupied.any() else np.zeros_like(self.occupied))
        self.trajectory = []

    def cell(self, xy):
        return (int((xy[1] - self.bounds[1]) / self.resolution),
                int((xy[0] - self.bounds[0]) / self.resolution))

    def reveal(self, base_xy, eye, forward, hfov, vfov):
        """Cast 121 camera rays up to 5 m, marking cells up to and including the first occluder."""
        heading = math.atan2(forward[1], forward[0])
        pitch = -math.asin(float(np.clip(forward[2], -1., 1.)))
        z = max(.3, eye[2])
        top = pitch - vfov / 2
        far = 5. if top <= math.radians(2) else min(5., z / math.tan(top))
        distance = np.arange(self.resolution / 2, far, self.resolution / 2)
        angles = heading + np.linspace(-hfov / 2, hfov / 2, 121)
        x = ((eye[0] + np.cos(angles)[:, None] * distance - self.bounds[0]) / self.resolution).astype(int)
        y = ((eye[1] + np.sin(angles)[:, None] * distance - self.bounds[1]) / self.resolution).astype(int)
        inside = (x >= 0) & (x < self.width) & (y >= 0) & (y < self.height)
        x, y = np.clip(x, 0, self.width - 1), np.clip(y, 0, self.height - 1)
        wall = (self.terrain_height[y, x] >= round(z * 10) / 10 - .05) | ~inside
        visible = inside & ((wall.cumsum(axis=1) - wall) == 0)
        self.known[y[visible], x[visible]] = True
        row, col = self.cell(base_xy)
        radius = int(.55 / self.resolution)
        r0, r1 = max(0, row - radius), min(self.height, row + radius + 1)
        c0, c1 = max(0, col - radius), min(self.width, col + radius + 1)
        if r0 < r1 and c0 < c1:
            yy, xx = np.ogrid[r0:r1, c0:c1]
            self.known[r0:r1, c0:c1] |= (yy - row)**2 + (xx - col)**2 <= radius**2
        xy = list(base_xy)
        if not self.trajectory or xy != self.trajectory[-1]:
            self.trajectory.append(xy)

    def packet(self, pose):
        # RobotAgentBench ExploredMap.render convention. Grid row zero is env south.
        colors = np.full((*self.known.shape, 3), 118, dtype=np.uint8)
        colors[self.known] = (244, 241, 232)
        colors[self.known & self.blocked] = (226, 220, 204)
        colors[self.known & self.occupied] = (52, 56, 66)
        # Publish the same explored cells before grid lines and icons obscure them.
        cells = np.full(self.known.shape, b"?", dtype="S1")
        cells[self.known] = b"."
        cells[self.known & self.blocked] = b"+"
        cells[self.known & self.occupied] = b"#"
        scale = 3
        image = Image.fromarray(colors[::-1]).resize(
            (self.width * scale, self.height * scale), Image.Resampling.NEAREST
        )
        draw = ImageDraw.Draw(image)
        x0, y0, x1, y1 = self.bounds

        def pixel(x, y):
            return ((x - x0) / self.resolution * scale,
                    (self.height - (y - y0) / self.resolution) * scale)

        grid_color, label_color = (150, 160, 175), (20, 60, 140)
        for x in range(math.ceil(x0), math.ceil(x1)):
            u, _ = pixel(x, y0)
            draw.line((u, 0, u, image.height), fill=grid_color)
            draw.text((u + 2, 2), f"x={x}", fill=label_color)
        for y in range(math.ceil(y0), math.ceil(y1)):
            _, v = pixel(x0, y)
            draw.line((0, v, image.width, v), fill=grid_color)
            draw.text((2, v + 2), f"y={y}", fill=label_color)
        if len(self.trajectory) > 1:
            draw.line([pixel(*xy) for xy in self.trajectory], fill=(30, 110, 220), width=2)
        x, y, yaw = pose
        u, v = pixel(x, y)
        radius = self.radius / self.resolution * scale
        robot_color = (215, 40, 40)
        draw.ellipse((u - radius, v - radius, u + radius, v + radius),
                     outline=robot_color, width=2)
        draw.line((u, v, u + math.cos(yaw) * radius * 2, v - math.sin(yaw) * radius * 2),
                  fill=robot_color, width=3)
        buf = io.BytesIO()
        image.save(buf, format="PNG")
        return (
            dict(
                origin_m=[x0, y0],
                resolution_m=self.resolution,
                pixels_per_cell=scale,
                shape=list(self.known.shape),
                known_cells=int(self.known.sum()),
                cells=[row.tobytes().decode("ascii") for row in cells],
                base_pose=pose,
                footprint_radius_m=self.radius,
                axes="env +x right, +y up; origin at lower left",
            ),
            buf.getvalue(),
        )
