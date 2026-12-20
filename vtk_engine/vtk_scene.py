"""
VtkScene - VTK 3D Scene Manager

Responsibilities:
  - Manage vtkRenderer / vtkRenderWindow
  - Expand GdmlNode tree into vtkActor and add to scene
  - Support mouse picking (selection highlight)
  - Support actor show/hide
  - Support placement updates (move/rotate)

Based on cad2gdml's occ_widget.py design style.
"""

from typing import Dict, Optional, List, Tuple, Callable, Sequence
import math

from vtkmodules.vtkRenderingCore import (
    vtkRenderer,
    vtkRenderWindow,
    vtkRenderWindowInteractor,
    vtkActor,
    vtkActorCollection,
    vtkPolyDataMapper,
    vtkLight,
    vtkCamera,
    vtkCellPicker,
)
from vtkmodules.vtkCommonCore import vtkCommand
from vtkmodules.vtkCommonDataModel import vtkPolyData
from vtkmodules.vtkCommonTransforms import vtkTransform
from vtkmodules.vtkFiltersGeneral import vtkTransformPolyDataFilter
from vtkmodules.vtkFiltersSources import vtkCubeSource, vtkSphereSource

from core.detector_factory import SPHERE
from core.gdml_tree import GdmlNode, GdmlNodeType, Placement
from core.placement import world_matrix
from vtk_engine import DETECTOR_COLOR, WORLD_BOX_COLOR
from vtk_engine.safe_trackball import SafeTrackballCamera
from vtk_engine.vtk_solid_factory import VtkSolidFactory


class VtkScene:
    """
    VTK 3D Scene Manager

    Manages all VTK render object states, provides node-to-actor mapping.
    """

    def __init__(self):
        self._renderer = vtkRenderer()
        self._render_window: Optional[vtkRenderWindow] = None
        self._interactor: Optional[vtkRenderWindowInteractor] = None

        self._solid_factory = VtkSolidFactory()

        # entry_id -> vtkActor mapping
        self._actor_map: Dict[str, vtkActor] = {}

        # World reference box actors: one per WORLD_NODE, plus the single
        # unified box drawn in multi-file mode. Kept separately so the
        # "Redefine World" preview can re-size just the world box instead of
        # rebuilding the whole tree (a full rebuild is expensive on big scenes).
        self._world_box_actors: List[vtkActor] = []

        # Ghost detector shown while the Add Detector dialog is open (dict of
        # shape + sources + actors, see show_detector_preview).  Deliberately
        # kept out of _actor_map: it corresponds to no tree node, so picking
        # skips it and no rebuild bookkeeping has to know about it.
        self._detector_preview: Optional[dict] = None

        # Selected entry_id
        self._selected_id: Optional[str] = None
        self._selected_actor: Optional[vtkActor] = None
        self._highlighted_ids: set = set()

        # Placement override provider: callable(entry_id) -> Optional[Placement]
        # Used by GdmlAgent to override physvol placements from the edit overlay
        self._override_provider: Optional[Callable[[str], Optional[Placement]]] = None

        # Picking
        self._pick_handler: Optional[Callable[[str], None]] = None
        self._picker = vtkCellPicker()

        # Progress callback for large scene builds: callable(done_nodes: int),
        # plain Python (no Qt), injected by the UI layer to keep the window
        # responsive while importing big files.
        self._build_progress_cb: Optional[Callable[[int], None]] = None
        self._build_counter = 0

        # Set gradient background
        self._renderer.SetBackground(0.12, 0.12, 0.15)
        self._renderer.SetBackground2(0.25, 0.25, 0.30)
        self._renderer.GradientBackgroundOn()

        # ── Lighting: 3-point setup for depth and shine ──
        # Remove any default lights
        self._renderer.RemoveAllLights()

        # 1) Headlight (camera key light) — main illumination
        key = vtkLight()
        key.SetLightTypeToHeadlight()
        key.SetIntensity(0.85)
        key.SetColor(1.0, 1.0, 0.95)  # slightly warm
        self._renderer.AddLight(key)

        # 2) Fill light — from the right, softer
        fill = vtkLight()
        fill.SetLightTypeToSceneLight()
        fill.SetPosition(100, 50, -50)
        fill.SetFocalPoint(0, 0, 0)
        fill.SetIntensity(0.40)
        fill.SetColor(0.90, 0.90, 1.0)  # slightly cool
        self._renderer.AddLight(fill)

        # 3) Back / rim light — from behind left, subtle
        rim = vtkLight()
        rim.SetLightTypeToSceneLight()
        rim.SetPosition(-80, 60, 80)
        rim.SetFocalPoint(0, 0, 0)
        rim.SetIntensity(0.25)
        rim.SetColor(0.85, 0.85, 1.0)
        self._renderer.AddLight(rim)

        # Two-sided lighting (see inside transparent/clipped surfaces)
        self._renderer.SetTwoSidedLighting(True)

    def set_render_window(self, render_window: vtkRenderWindow):
        """Set render window"""
        self._render_window = render_window
        self._render_window.AddRenderer(self._renderer)

    def set_interactor(self, interactor: vtkRenderWindowInteractor):
        """Set interactor and wire up picking observer."""
        self._interactor = interactor
        style = SafeTrackballCamera()
        self._interactor.SetInteractorStyle(style)
        style.install_guards(interactor)
        self._interactor_style = style
        # Observer for picking on left click
        self._interactor.AddObserver(
            vtkCommand.LeftButtonPressEvent, self._on_left_click
        )

    # ==================== Node management ====================

    def add_node(self, node: GdmlNode) -> Optional[vtkActor]:
        """
        Add a single node to the scene.

        Only creates actor for VOLUME_NODE / WORLD_NODE (with solid_params).

        Args:
            node: GdmlNode

        Returns:
            Created vtkActor, or None
        """
        if node.node_type not in (GdmlNodeType.VOLUME_NODE,
                                   GdmlNodeType.WORLD_NODE):
            return None

        if not node.solid_params:
            return None

        actor = self._solid_factory.create_actor(node)
        if actor is None:
            return None

        # Compute and apply placement
        self._apply_node_placement(actor, node)

        self._actor_map[node.entry_id] = actor
        self._renderer.AddActor(actor)
        if node.node_type == GdmlNodeType.WORLD_NODE:
            self._world_box_actors.append(actor)
        return actor

    def remove_node(self, entry_id: str) -> bool:
        """Remove node from scene"""
        actor = self._actor_map.pop(entry_id, None)
        if actor:
            self._renderer.RemoveActor(actor)
            return True
        return False

    def set_visibility(self, entry_id: str, visible: bool):
        """Set node visibility"""
        actor = self._actor_map.get(entry_id)
        if actor:
            actor.SetVisibility(visible)

    def clear(self):
        """Clear scene"""
        self._actor_map.clear()
        self._world_box_actors.clear()
        # RemoveAllViewProps() below also drops the Add Detector ghost, so
        # forget it here: clearing the reference keeps a rebuild from having to
        # know about it, and stops a later clear_detector_preview() from
        # removing an actor that is no longer ours.
        self._detector_preview = None
        self._renderer.RemoveAllViewProps()
        self._selected_id = None
        self._selected_actor = None

    @property
    def world_box_actors(self) -> List[vtkActor]:
        """World reference box actors (per WORLD_NODE boxes / unified box)."""
        return list(self._world_box_actors)

    # ==================== Selection & Highlight ====================

    def get_world_polydata(self, entry_id: str):
        """Get world-space transformed polydata for mesh-level checks.

        Returns a deep copy of the actor's polydata with position+orientation
        baked in, or None if the entry has no actor.
        """
        actor = self._actor_map.get(entry_id)
        if actor is None:
            return None

        poly = vtkPolyData.SafeDownCast(
            actor.GetMapper().GetInputAsDataSet()
        )
        if poly is None:
            return None

        # actor.GetMatrix() carries the composed placement (user matrix), so
        # the baked mesh is by construction what the viewport shows.
        t = vtkTransform()
        t.SetMatrix(actor.GetMatrix())
        tpd = vtkTransformPolyDataFilter()
        tpd.SetInputData(poly)
        tpd.SetTransform(t)
        tpd.Update()
        return tpd.GetOutput()

    def highlight_intersection(self, entry_a: str, entry_b: str,
                               color=(1.0, 0.0, 0.0)):
        """Compute and highlight the mesh intersection of two volumes.

        Adds the intersection mesh to the scene as a semi-transparent red actor.
        Returns the intersection mesh polydata.
        """
        poly_a = self.get_world_polydata(entry_a)
        poly_b = self.get_world_polydata(entry_b)
        if poly_a is None or poly_b is None:
            return None

        from vtkmodules.vtkFiltersModeling import vtkIntersectionPolyDataFilter
        intersect = vtkIntersectionPolyDataFilter()
        intersect.SetInputData(0, poly_a)
        intersect.SetInputData(1, poly_b)
        # Only the intersection lines (output port 0) are needed.  The default
        # split outputs walk the line graph in Impl::GetSingleLoop(), whose
        # `while (nextPt != startPt)` can spin forever — see interference_panel.
        intersect.SetSplitFirstOutput(False)
        intersect.SetSplitSecondOutput(False)
        intersect.SetCheckMesh(False)
        intersect.Update()
        result = intersect.GetOutput()
        if result.GetNumberOfPoints() == 0:
            return None

        mapper = vtkPolyDataMapper()
        mapper.SetInputData(result)
        mapper.ScalarVisibilityOff()
        actor = vtkActor()
        actor.SetMapper(mapper)
        actor.GetProperty().SetColor(*color)
        actor.GetProperty().SetOpacity(0.6)
        self._renderer.AddActor(actor)

        # Store for cleanup
        if not hasattr(self, '_intersection_actors'):
            self._intersection_actors = []
        self._intersection_actors.append(actor)

        self._renderer.ResetCameraClippingRange()
        return result

    def clear_intersections(self):
        """Remove intersection overlay actors from scene."""
        for a in getattr(self, '_intersection_actors', []):
            self._renderer.RemoveActor(a)
        self._intersection_actors = []

    def highlight_volumes(self, entry_ids: List[str],
                          color: Tuple[float, float, float] = (1.0, 0.2, 0.2)):
        """Highlight specific volumes with colored edges (for interference display).

        Args:
            entry_ids: list of entry_id to highlight
            color: RGB tuple, default red (1.0, 0.2, 0.2)
        """
        # Clear previous highlights
        self.clear_highlights()

        for eid in entry_ids:
            actor = self._actor_map.get(eid)
            if actor is None:
                continue
            self._highlighted_ids.add(eid)
            actor.GetProperty().SetEdgeColor(*color)
            actor.GetProperty().SetEdgeVisibility(True)
            actor.GetProperty().SetLineWidth(4.0)

    def clear_highlights(self):
        """Clear interference highlights (restore selection if any)."""
        for eid in self._highlighted_ids:
            actor = self._actor_map.get(eid)
            if actor is None:
                continue
            actor.GetProperty().SetEdgeVisibility(False)
        self._highlighted_ids.clear()
        # Re-apply normal selection highlight if something was selected
        if self._selected_actor:
            self._selected_actor.GetProperty().SetEdgeVisibility(True)
            self._selected_actor.GetProperty().SetEdgeColor(1.0, 0.8, 0.0)
            self._selected_actor.GetProperty().SetLineWidth(3.0)

    def select_node(self, entry_id: str):
        """Select node (highlight)"""
        if self._selected_actor:
            self._selected_actor.GetProperty().SetEdgeVisibility(False)

        self._selected_id = entry_id
        self._selected_actor = self._actor_map.get(entry_id)

        if self._selected_actor:
            self._selected_actor.GetProperty().SetEdgeColor(1.0, 0.8, 0.0)
            self._selected_actor.GetProperty().SetEdgeVisibility(True)
            self._selected_actor.GetProperty().SetLineWidth(3.0)

    def deselect_all(self):
        """Deselect all nodes"""
        if self._selected_actor:
            self._selected_actor.GetProperty().SetEdgeVisibility(False)
        self._selected_id = None
        self._selected_actor = None

    def get_selected_id(self) -> Optional[str]:
        return self._selected_id

    def set_override_provider(
            self,
            provider: Optional[Callable[[str], Optional[Placement]]]
    ):
        """
        Set a provider function that returns placement overrides by entry_id.

        The provider is called during _apply_node_placement for each PHYVOL_NODE
        encountered in the parent chain. If it returns a Placement, that value
        is used instead of the node's own placement.

        Args:
            provider: callable(entry_id) -> Optional[Placement], or None to disable
        """
        self._override_provider = provider

    # ==================== Placement operations ====================

    def move_node(self, entry_id: str, dx: float, dy: float, dz: float):
        """Move node (relative displacement)"""
        actor = self._actor_map.get(entry_id)
        if actor is None:
            return
        actor.AddPosition(dx, dy, dz)

    def set_node_position(self, entry_id: str, x: float, y: float, z: float):
        """Set node absolute position"""
        actor = self._actor_map.get(entry_id)
        if actor is None:
            return
        actor.SetPosition(x, y, z)

    def rotate_node(self, entry_id: str, rx: float, ry: float, rz: float):
        """Rotate node (degrees)"""
        actor = self._actor_map.get(entry_id)
        if actor is None:
            return
        actor.SetOrientation(rx, ry, rz)

    def _apply_node_placement(self, actor: vtkActor, node: GdmlNode):
        """
        Collect all placement info from the node's parent chain.

        Accumulates placement from:
        - PHYVOL_NODE ancestors: individual physvol placements
          (with override support via _override_provider)
        - GDML_FILE ancestors: file-level transform (translates/rotates
          the entire imported file as a single group)

        The WORLD_NODE (world box) is intentionally excluded from file_transform
        so it stays fixed at the origin. Only the content geometry inside it
        moves/rotates. This lets users see geometry poking out of the world
        box after transform, and then Redefine World to re-envelop.

        The chain is composed as real matrices (see core.placement). Summing
        angles/offsets - the old behaviour - is only right when a single
        ancestor is rotated, and even then only for one rotation axis.
        """
        matrix = world_matrix(node, self._override_provider)
        actor.SetPosition(0.0, 0.0, 0.0)
        actor.SetOrientation(0.0, 0.0, 0.0)
        actor.SetUserMatrix(matrix.GetMatrix())

    def update_placement(self, node: GdmlNode):
        """Update node placement"""
        actor = self._actor_map.get(node.entry_id)
        if actor is None:
            return
        self._apply_node_placement(actor, node)

    def refresh_placement(self, node: GdmlNode) -> int:
        """
        Re-apply placements for `node` and all its descendants, in place.

        Changing a physvol placement (or a file-level transform) only moves
        actors that have this node in their ancestor chain - because
        _apply_node_placement accumulates placements by walking parents - so
        the affected set is exactly this subtree. Geometry (polydata/mapper)
        is reused and the camera is left alone, which makes this cheap enough
        to run on every spinbox change even on large scenes, unlike a full
        build_from_tree() rebuild.

        Args:
            node: the node whose subtree is affected (PHYVOL_NODE for a
                physvol placement override, GDML_FILE for a file transform).

        Returns:
            Number of actors whose placement was updated.
        """
        updated = 0
        actor = self._actor_map.get(node.entry_id)
        if actor is not None:
            self._apply_node_placement(actor, node)
            updated += 1
        # get_all_descendants() excludes the node itself, hence the above.
        for child in node.get_all_descendants():
            child_actor = self._actor_map.get(child.entry_id)
            if child_actor is not None:
                self._apply_node_placement(child_actor, child)
                updated += 1
        return updated

    # ==================== Picking ====================

    @property
    def pick_handler(self) -> Optional[Callable[[str], None]]:
        """Callback invoked when a node is picked (called with entry_id)."""
        return self._pick_handler

    @pick_handler.setter
    def pick_handler(self, handler: Optional[Callable[[str], None]]):
        self._pick_handler = handler

    def _on_left_click(self, obj, event):
        """Handle left click: pick actor and call pick_handler."""
        if not self._interactor or not self._pick_handler:
            return
        style = getattr(self, "_interactor_style", None)
        if style is not None:
            style.ensure_camera_safe()
        click_pos = self._interactor.GetEventPosition()
        self._picker.Pick(click_pos[0], click_pos[1], 0, self._renderer)
        actor = self._picker.GetActor()
        if actor:
            entry_id = self._find_entry_id_by_actor(actor)
            if entry_id:
                self._pick_handler(entry_id)

    def _find_entry_id_by_actor(self, actor: vtkActor) -> Optional[str]:
        """Reverse lookup: actor -> entry_id."""
        for eid, a in self._actor_map.items():
            if a == actor:
                return eid
        return None

    # ==================== View control ====================

    def reset_camera(self):
        """Reset camera to a position that views all objects"""
        self._renderer.ResetCamera()
        # Pull camera back slightly
        cam = self._renderer.GetActiveCamera()
        cam.Dolly(1.2)
        self._renderer.ResetCameraClippingRange()

    def set_background_color(self, r: float, g: float, b: float):
        """Set scene background color (single color, no gradient)"""
        self._renderer.SetBackground(r, g, b)
        self._renderer.GradientBackgroundOff()

    def render(self):
        """Refresh rendering"""
        if self._render_window:
            self._render_window.Render()

    # ==================== Scene building ====================

    def set_build_progress_callback(self, cb: Optional[Callable[[int], None]]):
        """Set the large-scene build progress callback; None clears it."""
        self._build_progress_cb = cb

    def _bump_build_progress(self):
        """Count processed tree nodes; report roughly every 256 of them."""
        cb = self._build_progress_cb
        if cb is None:
            return
        self._build_counter += 1
        if self._build_counter % 256 == 0:
            cb(self._build_counter)

    def build_from_tree(self, root_node: GdmlNode, *, render_all_volumes: bool = False):
        """
        Recursively build scene from GdmlNode tree.
        Traverses all nodes and creates actors for volumes with solid params.

        Args:
            root_node: Root node
            render_all_volumes: If True, render every VOLUME_NODE that has
                solid_params (used for solid preview). If False (default),
                only render WORLD_NODE and PHYVOL_NODE instance volumes,
                skipping LogicalVolumeStore definitions.
        """
        self.clear()
        self._build_counter = 0
        # Full tree rebuild: drop the geometry cache first, otherwise reused
        # object ids from destroyed tree nodes can map to stale actors.
        self._solid_factory.clear_cache()

        if not root_node.children:
            return

        file_nodes = [c for c in root_node.children
                      if c.node_type == GdmlNodeType.GDML_FILE]
        multi_file = len(file_nodes) > 1
        # "Redefine World" sets all world nodes to the same size.
        # When that's been done, replace individual worlds with a unified box.
        unified = multi_file and self._detect_unified_world(root_node)

        # Build geometry (suppress individual WORLD_NODEs in unified mode)
        for file_node in file_nodes:
            self._build_node_recursive(
                file_node, render_all_volumes=render_all_volumes,
                _world_rendered=[True] if unified else None)

        # In unified mode: replace the per-file world boxes with a single one
        # using the Redefine World size (all world nodes share it).
        if unified:
            first_world = self._find_first_world(root_node)
            rdx = rdy = rdz = 1000.0
            if first_world and first_world.solid_params:
                p = first_world.solid_params
                rdx = p.get('x', 1000)
                rdy = p.get('y', 1000)
                rdz = p.get('z', 1000)

            # The unified box is centred on the origin because:
            #  - that matches the exported GDML (a box solid is always
            #    origin-centred);
            #  - it matches where a WORLD_NODE box is drawn in single-file mode;
            #  - it matches the RedefineWorldDialog contract of
            #    half = max_distance_from_origin * factor, which guarantees the
            #    box encloses every piece of geometry.
            self._add_world_box(rdx, rdy, rdz)

        self.reset_camera()
        self.render()

    @staticmethod
    def _find_first_world(root: GdmlNode) -> Optional[GdmlNode]:
        """Find the first WORLD_NODE anywhere in the tree."""
        for node in root.get_all_descendants():
            if node.node_type == GdmlNodeType.WORLD_NODE:
                return node
        return None

    @staticmethod
    def _detect_unified_world(root: GdmlNode) -> bool:
        """
        Return True when ALL world nodes share the same solid_params,
        which means "Redefine World" has been applied.
        """
        worlds = [n for n in root.get_all_descendants()
                  if n.node_type == GdmlNodeType.WORLD_NODE]
        if len(worlds) < 2:
            return False
        base = worlds[0].solid_params
        for w in worlds[1:]:
            if w.solid_params != base:
                return False
        return True

    @staticmethod
    def _is_under_world(node: GdmlNode) -> bool:
        """Check if a node belongs to the physical world hierarchy.

        Walks up the parent chain to see if any ancestor is WORLD_NODE.
        This distinguishes instances under the world tree from instances
        under definition volumes (which are part of the LogicalVolumeStore
        and should NOT be rendered directly).
        """
        parent = node.parent
        while parent is not None:
            if parent.node_type == GdmlNodeType.WORLD_NODE:
                return True
            parent = parent.parent
        return False

    def _build_node_recursive(self, node: GdmlNode, *, render_all_volumes: bool = False,
                               _world_rendered: Optional[List[bool]] = None):
        """
        Recursively build scene nodes from the GdmlNode tree.

        Normal mode (render_all_volumes=False):
        - VOLUME_NODE definitions (direct children of GDML_FILE) are the
          "LogicalVolumeStore" — they are NOT rendered directly.
        - Only two types create actors:
          1. WORLD_NODE — the top-level reference from <setup>.
             When multiple files are loaded, only the FIRST world node
             is rendered to avoid overlapping world boxes.
          2. Instance VOLUME_NODEs — clones created under PHYVOL_NODEs
             that are part of the WORLD_NODE subtree, representing
             G4PVPlacements with their own spatial transform.

        Preview mode (render_all_volumes=True):
        - Any VOLUME_NODE with solid_params is rendered, regardless of parent.
          This is used for the single-solid preview window.
        """
        if _world_rendered is None:
            _world_rendered = [False]

        self._bump_build_progress()

        if node.solid_params:
            if render_all_volumes:
                self.add_node(node)
            else:
                is_world = (node.node_type == GdmlNodeType.WORLD_NODE
                            and not _world_rendered[0])
                is_instance = (node.node_type == GdmlNodeType.VOLUME_NODE
                               and node.parent
                               and node.parent.node_type == GdmlNodeType.PHYVOL_NODE
                               and self._is_under_world(node))
                if is_world:
                    _world_rendered[0] = True
                if is_world or is_instance:
                    self.add_node(node)

        for child in node.children:
            self._build_node_recursive(child, render_all_volumes=render_all_volumes,
                                       _world_rendered=_world_rendered)

    def _add_world_box(self, sx: float, sy: float, sz: float,
                       cx: float = 0.0, cy: float = 0.0, cz: float = 0.0):
        """Add a unified world reference box (wireframe)."""
        cube = vtkCubeSource()
        cube.SetXLength(sx)
        cube.SetYLength(sy)
        cube.SetZLength(sz)
        cube.Update()
        mapper = vtkPolyDataMapper()
        mapper.SetInputData(cube.GetOutput())
        actor = vtkActor()
        actor.SetMapper(mapper)
        actor.GetProperty().SetRepresentationToWireframe()
        actor.GetProperty().SetColor(*WORLD_BOX_COLOR)
        actor.GetProperty().SetLineWidth(2)
        transform = vtkTransform()
        transform.Translate(cx, cy, cz)
        actor.SetUserTransform(transform)
        self._renderer.AddActor(actor)
        self._world_box_actors.append(actor)

    # ==================== Add Detector ghost ====================

    def show_detector_preview(self, shape: str, params_mm: Dict[str, float],
                              world_size: Sequence[float]) -> None:
        """Draw the detector the Add Detector dialog is currently defining.

        The dialog has no viewport of its own: the ghost is drawn into the main
        scene instead, so it is seen in place - same camera, same project
        geometry, against the world box the new file will actually get - and
        can be panned / zoomed while the sizes are tuned.

        Only the ghost's own geometry is rebuilt, so a size edit never touches
        the project geometry.  The camera is left alone too, except for the very
        first fit of an empty scene - there the default camera starts inside the
        ghost, which makes the wall unreadable.

        Args:
            shape: BOX or SPHERE.
            params_mm: The shape's dimensions in millimetres.
            world_size: (x, y, z) mm of the world box the detector is placed in.
        """
        preview = self._detector_preview
        if preview is None or preview["shape"] != shape:
            self.clear_detector_preview()
            preview = self._build_detector_preview(shape)
            self._detector_preview = preview

        det = preview["detector"]
        mapper = preview["detector_actor"].GetMapper()
        if shape == SPHERE:
            rmax = max(float(params_mm.get("rmax", 1.0)), 1e-6)
            rmin = float(params_mm.get("rmin", 0.0))
            if rmin >= rmax:
                rmin = 0.0          # still being typed / not accepted yet
            if rmin > 0:
                # A sphere source only has one radius: feed the ghost the same
                # shell mesh the committed solid gets, so the wall is visible.
                mapper.SetInputData(self._solid_factory._create_sphere(
                    {**params_mm, "rmin": rmin, "rmax": rmax}))
            else:
                det.SetRadius(rmax)
                det.Update()
                mapper.SetInputData(det.GetOutput())
        else:
            det.SetXLength(max(float(params_mm.get("x", 1.0)), 1e-6))
            det.SetYLength(max(float(params_mm.get("y", 1.0)), 1e-6))
            det.SetZLength(max(float(params_mm.get("z", 1.0)), 1e-6))
            det.Update()
            mapper.SetInputData(det.GetOutput())
        mapper.Modified()

        world = preview["world"]
        if world is not None:
            world.SetXLength(float(world_size[0]))
            world.SetYLength(float(world_size[1]))
            world.SetZLength(float(world_size[2]))
            world.Update()

        # The ghost can be far outside the current clipping range (empty scene,
        # or a detector much bigger than the project), which leaves it invisible
        # until something else nudges the camera.
        if preview.pop("fit_pending", False):
            self._renderer.ResetCamera()
        self._renderer.ResetCameraClippingRange()
        self.render()

    def clear_detector_preview(self) -> None:
        """Drop the Add Detector ghost (dialog cancelled / accepted / closed)."""
        preview = self._detector_preview
        if preview is None:
            return
        self._renderer.RemoveActor(preview["detector_actor"])
        world_actor = preview.get("world_actor")
        if world_actor is not None:
            self._renderer.RemoveActor(world_actor)
        self._detector_preview = None
        self.render()

    def _build_detector_preview(self, shape: str) -> dict:
        """Create the ghost detector (plus a world frame when needed)."""
        preview: dict = {"shape": shape}

        # The scene already draws the project's world box, and the detector file
        # inherits that exact size - so a frame of our own is only needed when
        # there is none to reuse (project without a world volume yet).  Drawing
        # a second, identical wireframe on top of it would only z-fight.
        world_src = None
        if not self._world_box_actors:
            world_src = vtkCubeSource()
            world_src.Update()
            world_mapper = vtkPolyDataMapper()
            world_mapper.SetInputConnection(world_src.GetOutputPort())
            world_actor = vtkActor()
            world_actor.SetMapper(world_mapper)
            world_actor.GetProperty().SetRepresentationToWireframe()
            world_actor.GetProperty().SetColor(*WORLD_BOX_COLOR)
            world_actor.GetProperty().SetLineWidth(2)
            self._renderer.AddActor(world_actor)
            preview["world_actor"] = world_actor
        preview["world"] = world_src

        if shape == SPHERE:
            det_src = vtkSphereSource()
            det_src.SetThetaResolution(48)
            det_src.SetPhiResolution(48)
        else:
            det_src = vtkCubeSource()
        det_src.Update()
        det_mapper = vtkPolyDataMapper()
        # Feed the mapper with data, never with a connection: a sphere ghost
        # switches between a source and a hand-built shell mesh, and a mapper
        # that still holds a connection may keep drawing the source output.
        det_mapper.SetInputData(det_src.GetOutput())
        det_actor = vtkActor()
        det_actor.SetMapper(det_mapper)
        prop = det_actor.GetProperty()
        prop.SetColor(*DETECTOR_COLOR)
        prop.SetEdgeVisibility(True)
        prop.SetEdgeColor(0.05, 0.05, 0.05)
        prop.SetLineWidth(1)
        self._renderer.AddActor(det_actor)
        preview["detector"] = det_src
        preview["detector_actor"] = det_actor
        # Nothing else is drawn in an empty scene, so the default camera sits
        # *inside* the ghost: the user then sees the inside of the wall, which
        # looks like a smaller sphere. Frame once, in show_detector_preview,
        # after the real sizes are applied.
        preview["fit_pending"] = "world_actor" in preview
        return preview

    def get_actor_for_node(self, entry_id: str) -> Optional[vtkActor]:
        """Get actor for a given node"""
        return self._actor_map.get(entry_id)

    def get_geometry_bounds(
        self,
        exclude_entry_ids: Optional[set] = None,
    ) -> Optional[Tuple[float, float, float, float, float, float]]:
        """
        World-space AABB of everything currently rendered.

        Uses the bounds VTK already computed per actor, so every solid type
        (box / tube / tessellated / ...) is handled the same way and the
        result already includes physvol placements, rotations and GDML
        file transforms.  Nothing is re-derived from solid_params.

        Args:
            exclude_entry_ids: entry_ids to skip. Pass the WORLD_NODE ids so
                the world box does not measure itself.

        Returns:
            (xmin, xmax, ymin, ymax, zmin, zmax), or None if nothing is drawn.
        """
        skip = exclude_entry_ids or ()
        world_actors = {id(a) for a in self._world_box_actors}
        bounds = [float('inf'), float('-inf'),
                  float('inf'), float('-inf'),
                  float('inf'), float('-inf')]
        has_geo = False
        for entry_id, actor in self._actor_map.items():
            if entry_id in skip or id(actor) in world_actors:
                continue
            b = actor.GetBounds()
            if not b or b[1] < b[0]:
                continue
            has_geo = True
            for k in range(6):
                if k % 2 == 0:
                    bounds[k] = min(bounds[k], b[k])
                else:
                    bounds[k] = max(bounds[k], b[k])
        if not has_geo:
            return None
        return (bounds[0], bounds[1], bounds[2],
                bounds[3], bounds[4], bounds[5])

    @property
    def renderer(self) -> vtkRenderer:
        return self._renderer
