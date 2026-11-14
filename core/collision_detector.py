"""
AABB-based collision detection — pure computation, no Qt dependency.
"""
import random
from typing import Dict, List, Optional, Tuple, Callable
from vtkmodules.vtkCommonTransforms import vtkTransform
from core.gdml_tree import GdmlNode, GdmlNodeType, Placement
from core.placement import euler_from_matrix, world_matrix

AABB = Tuple[float, float, float, float, float, float]  # xmin,xmax,ymin,ymax,zmin,zmax


def local_bounds(node: GdmlNode) -> AABB:
    """Bounds of the solid in its own frame (xmin..zmax).

    Tessellated/xtru solids carry real vertex data: their mesh is not
    necessarily centred on the volume origin (CAD exports keep the CAD
    coordinates), so both the centre and the extents have to come from the
    vertices.  Parametric solids are symmetric about the origin.
    """
    p = node.solid_params or {}
    tag = node.gdml_tag

    vertices = p.get('vertices')
    if isinstance(vertices, dict) and vertices:
        xs = [v[0] for v in vertices.values()]
        ys = [v[1] for v in vertices.values()]
        zs = [v[2] for v in vertices.values()]
        return (min(xs), max(xs), min(ys), max(ys), min(zs), max(zs))

    hx = hy = hz = 0.0
    if tag == 'box':                      # GDML box attributes are full lengths
        hx, hy, hz = p.get('x', 0.0) / 2, p.get('y', 0.0) / 2, p.get('z', 0.0) / 2
    elif tag in ('sphere', 'orb'):
        hx = hy = hz = p.get('rmax', 0.0)
    elif tag in ('tube', 'tubs', 'twistedtube'):
        hx = hy = p.get('rmax', 0.0)
        hz = p.get('z', 0.0) * 0.5
    elif tag in ('cone', 'twistedcone', 'cons'):
        hx = hy = max(p.get('rmax1', 0.0), p.get('rmax2', 0.0))
        hz = p.get('z', 0.0) * 0.5
    elif tag in ('polycone', 'genericPolycone'):
        zplanes = p.get('zplanes', [])
        if zplanes:
            zs = [zp['z'] for zp in zplanes]
            hx = hy = max(max(zp.get('rmax', 0), zp.get('rmin', 0))
                          for zp in zplanes)
            hz = (max(zs) - min(zs)) * 0.5
    elif tag == 'ellipsoid':
        hx, hy, hz = p.get('ax', 0.0), p.get('by', 0.0), p.get('cz', 0.0)
    elif tag == 'torus':
        hx = hy = hz = p.get('rmax', p.get('rtor', 0.0))
    else:
        nums = [v for v in p.values() if isinstance(v, (int, float))]
        hx = float(nums[0]) if len(nums) > 0 else 0.0
        hy = float(nums[1]) if len(nums) > 1 else 0.0
        hz = float(nums[2]) if len(nums) > 2 else 0.0

    return (-hx, hx, -hy, hy, -hz, hz)


def compute_half_size(node: GdmlNode) -> Tuple[float, float, float]:
    """Half extents (hx, hy, hz) of the solid's local bounds."""
    xmin, xmax, ymin, ymax, zmin, zmax = local_bounds(node)
    return ((xmax - xmin) * 0.5, (ymax - ymin) * 0.5, (zmax - zmin) * 0.5)


def compute_world_transform(
    node: GdmlNode,
    override_provider: Optional[Callable[[str], Optional[Placement]]] = None,
) -> Tuple[float, float, float, float, float, float]:
    """World-space (tx, ty, tz, rx, ry, rz) of the node's own frame."""
    m = world_matrix(node, override_provider)
    tx, ty, tz = m.GetPosition()
    rx, ry, rz = euler_from_matrix(m.GetMatrix())
    return tx, ty, tz, rx, ry, rz


def compute_world_aabb(
    node: GdmlNode,
    override_provider: Optional[Callable[[str], Optional[Placement]]] = None,
) -> AABB:
    """World-space AABB for a volume node, from its real local bounds."""
    xmin, xmax, ymin, ymax, zmin, zmax = local_bounds(node)
    corners = [(x, y, z) for x in (xmin, xmax)
               for y in (ymin, ymax) for z in (zmin, zmax)]

    t = vtkTransform()
    t.SetMatrix(world_matrix(node, override_provider).GetMatrix())

    xs, ys, zs = [], [], []
    for cx, cy, cz in corners:
        wx, wy, wz = t.TransformPoint(cx, cy, cz)
        xs.append(wx); ys.append(wy); zs.append(wz)
    return (min(xs), max(xs), min(ys), max(ys), min(zs), max(zs))


def aabb_overlap(aabb1: AABB, aabb2: AABB) -> Optional[Tuple[float, float, float]]:
    """Return (ox, oy, oz) overlap dims, or None if no overlap."""
    ox = min(aabb1[1], aabb2[1]) - max(aabb1[0], aabb2[0])
    oy = min(aabb1[3], aabb2[3]) - max(aabb1[2], aabb2[2])
    oz = min(aabb1[5], aabb2[5]) - max(aabb1[4], aabb2[4])
    return (ox, oy, oz) if ox > 0 and oy > 0 and oz > 0 else None


def generate_full_pairs(indices: List[int]) -> List[Tuple[int, int]]:
    """All unique (i,j) pairs, i<j."""
    n = len(indices)
    return [(indices[i], indices[j]) for i in range(n) for j in range(i + 1, n)]


def generate_sampled_pairs(
    indices: List[int],
    file_ids: Optional[Dict[int, str]] = None,
) -> List[Tuple[int, int]]:
    """Randomly sample up to 5% (min 2, max 50) of total pairs.

    If file_ids is provided and multiple files exist, guarantees at least
    one cross-file pair among the sampled results.
    """
    n = len(indices)
    total = n * (n - 1) // 2
    n_sample = min(max(2, int(total * 0.05)), 50)
    if total <= n_sample:
        return generate_full_pairs(indices)

    all_pairs = generate_full_pairs(indices)

    # Ensure at least one cross-file pair
    if file_ids:
        unique_files = set(file_ids.values())
        if len(unique_files) > 1:
            cross = [(i, j) for i, j in all_pairs
                     if file_ids.get(i) != file_ids.get(j)]
            if cross:
                # Pick one forced cross-file pair, rest random
                forced = [random.choice(cross)]
                remaining = [p for p in all_pairs if p not in forced]
                sampled = forced + random.sample(remaining, n_sample - 1)
                random.shuffle(sampled)
                return sampled

    return random.sample(all_pairs, n_sample)
