"""Trackball camera style with a degenerate-camera guard.

The stock vtkInteractorStyleTrackballCamera lets repeated mouse-wheel dolly
steps move the camera exactly onto its focal point.  A subsequent rotation then
builds vectors from a zero-length view direction, which can crash VTK.
Observers registered here clamp the camera-to-focal distance before and after
camera-changing interaction events and restore a valid direction if an
external caller left the camera degenerate.
"""

import math

from vtkmodules.vtkCommonCore import vtkCommand
from vtkmodules.vtkInteractionStyle import vtkInteractorStyleTrackballCamera


class SafeTrackballCamera(vtkInteractorStyleTrackballCamera):
    """Trackball style that never lets the camera collapse onto its focal point."""

    MIN_DISTANCE_FRACTION = 1e-4
    MAX_MIN_DISTANCE = 0.05

    GUARDED_EVENTS = (
        vtkCommand.MouseWheelForwardEvent,
        vtkCommand.MouseWheelBackwardEvent,
        vtkCommand.LeftButtonPressEvent,
        vtkCommand.LeftButtonReleaseEvent,
        vtkCommand.RightButtonPressEvent,
        vtkCommand.RightButtonReleaseEvent,
        vtkCommand.MiddleButtonPressEvent,
        vtkCommand.MiddleButtonReleaseEvent,
        vtkCommand.MouseMoveEvent,
    )

    def __init__(self):
        super().__init__()
        self._last_dir = (0.0, 0.0, 1.0)

    def install_guards(self, interactor) -> None:
        """Attach before/after observers around the stock style handlers."""
        def before(_obj, _event):
            self.ensure_camera_safe()

        def after(_obj, _event):
            if self.ensure_camera_safe():
                render_window = interactor.GetRenderWindow()
                if render_window is not None:
                    render_window.Render()

        for event in self.GUARDED_EVENTS:
            interactor.AddObserver(event, before, 10.0)
            interactor.AddObserver(event, after, -10.0)

    def _min_distance(self, renderer) -> float:
        bounds = renderer.ComputeVisiblePropBounds()
        if bounds and bounds[1] >= bounds[0]:
            dx = bounds[1] - bounds[0]
            dy = bounds[3] - bounds[2]
            dz = bounds[5] - bounds[4]
            diag = math.sqrt(dx * dx + dy * dy + dz * dz)
            if math.isfinite(diag) and diag > 0.0:
                return max(1e-6,
                           min(diag * self.MIN_DISTANCE_FRACTION,
                               self.MAX_MIN_DISTANCE))
        return 1e-6

    @staticmethod
    def _unit(v):
        n = math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])
        if not math.isfinite(n) or n <= 1e-15:
            return None
        return (v[0] / n, v[1] / n, v[2] / n)

    def ensure_camera_safe(self) -> bool:
        """Clamp the active camera away from its focal point.

        Returns True when the camera was adjusted.
        """
        renderer = self.GetCurrentRenderer()
        if renderer is None:
            return False
        cam = renderer.GetActiveCamera()
        if cam is None:
            return False

        focal = cam.GetFocalPoint()
        pos = cam.GetPosition()
        delta = (focal[0] - pos[0], focal[1] - pos[1], focal[2] - pos[2])
        dist = math.sqrt(delta[0] ** 2 + delta[1] ** 2 + delta[2] ** 2)
        min_dist = self._min_distance(renderer)

        if math.isfinite(dist) and dist >= min_dist:
            unit = self._unit(delta)
            if unit is not None:
                self._last_dir = unit
            return False

        unit = self._unit(delta) if math.isfinite(dist) else None
        if unit is None:
            unit = self._last_dir
        new_pos = (
            focal[0] - unit[0] * min_dist,
            focal[1] - unit[1] * min_dist,
            focal[2] - unit[2] * min_dist,
        )
        cam.SetPosition(*new_pos)

        vu = cam.GetViewUp()
        vunit = self._unit(vu)
        if vunit is None or abs(
                vunit[0] * unit[0] + vunit[1] * unit[1] +
                vunit[2] * unit[2]) > 0.999999:
            fallback = (0.0, 1.0, 0.0)
            if abs(unit[1]) > 0.999:
                fallback = (1.0, 0.0, 0.0)
            cam.SetViewUp(*fallback)
        cam.OrthogonalizeViewUp()
        renderer.ResetCameraClippingRange()
        return True
