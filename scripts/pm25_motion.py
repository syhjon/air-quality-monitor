"""Research-only gridding and displacement diagnostics."""

from dataclasses import dataclass

import numpy as np
from scipy.ndimage import binary_erosion, shift
from scipy.spatial import cKDTree
from skimage.registration import optical_flow_tvl1, phase_cross_correlation


@dataclass(frozen=True)
class GridSpec:
    spacing_m: int = 1000
    radius_m: int = 10000
    neighbor_radius_m: int = 2000
    nearest_limit_m: int = 1250
    minimum_neighbors: int = 3
    power: int = 2

    @property
    def axis(self):
        return np.arange(-self.radius_m, self.radius_m + 1, self.spacing_m)


def interpolate(points, values, queries, spec):
    """IDW from distinct spatial groups, with explicit unsupported values."""
    result = np.full(len(queries), np.nan)
    if len(points) < spec.minimum_neighbors:
        return result
    distances, indices = cKDTree(points).query(
        queries, k=min(8, len(points)), distance_upper_bound=spec.neighbor_radius_m)
    neighbors = np.isfinite(distances)
    supported = ((neighbors.sum(axis=1) >= spec.minimum_neighbors)
                 & (distances[:, 0] <= spec.nearest_limit_m))
    weights = np.maximum(distances[supported], 50) ** (-spec.power)
    readings = np.append(values, 0.0)[indices[supported]]
    result[supported] = (weights * readings).sum(axis=1) / weights.sum(axis=1)
    return result


def concentration_grid(points, values, spec):
    """Return a north/east grid. NaN marks cells without sensor support."""
    east, north = np.meshgrid(spec.axis, spec.axis)
    inside = east ** 2 + north ** 2 <= spec.radius_m ** 2
    result = np.full(east.shape, np.nan)
    result[inside] = interpolate(points, values, np.column_stack((east[inside], north[inside])), spec)
    return result


def band_normalize(field, support):
    values = field[support]
    return (field - np.mean(values)) / np.std(values)


def displacement(first, second):
    """Return image displacements as (north, east) cells and support diagnostics."""
    first_support, second_support = np.isfinite(first), np.isfinite(second)
    common = first_support & second_support
    interior = binary_erosion(common, structure=np.ones((3, 3)), iterations=2)
    details = {'common_cells': int(common.sum()), 'local_cells': int(interior.sum())}
    if details['common_cells'] < 40 or details['local_cells'] < 12:
        return dict(details, status='insufficient_support')
    if min(np.std(first[common]), np.std(second[common])) < 0.25:
        return dict(details, status='weak_contrast')
    before = band_normalize(first, common)
    after = band_normalize(second, common)
    alignment, _, _ = phase_cross_correlation(
        np.where(first_support, before, 0), np.where(second_support, after, 0),
        reference_mask=first_support, moving_mask=second_support, overlap_ratio=0.5)
    # Phase correlation aligns the second grid toward the first.
    global_vector = -np.asarray(alignment)
    # Identical neutral padding keeps unsupported edges from changing between frames.
    flow = optical_flow_tvl1(np.where(common, before, 0), np.where(common, after, 0))
    local_vectors = flow[:, interior].T
    local_vector = np.median(local_vectors, axis=0)
    moved = shift(before, global_vector, order=0, mode='constant', cval=np.nan)
    evaluation = common & np.isfinite(moved)
    if evaluation.any():
        zero_mae = float(np.mean(np.abs(before[evaluation] - after[evaluation])))
        shifted_mae = float(np.mean(np.abs(moved[evaluation] - after[evaluation])))
    else:
        zero_mae = shifted_mae = None
    return dict(details, status='estimated', global_ne=global_vector.tolist(),
                local_ne=local_vector.tolist(), comparison_cells=int(evaluation.sum()),
                zero_mae=zero_mae, shifted_mae=shifted_mae,
                local_spread_cells=float(np.median(
                    np.linalg.norm(local_vectors - local_vector, axis=1))))


def motion_screen(results):
    """Conservative repeatability screen fixed before the archived replay."""
    for name, result in results.items():
        if result['status'] != 'estimated':
            return f"{name}:{result['status']}"
    reference = np.asarray(results['primary']['global_ne'])
    if not 1 <= np.linalg.norm(reference) <= 4:
        return 'primary:stationary_or_out_of_range'
    for name, result in results.items():
        vector = np.asarray(result['global_ne'])
        local = np.asarray(result['local_ne'])
        if np.linalg.norm(vector - reference) > 1 or np.dot(vector, reference) <= 0:
            return f'{name}:global_disagreement'
        if np.linalg.norm(local) < 0.5 or np.dot(local, reference) <= 0:
            return f'{name}:weak_or_conflicting_local_motion'
        if np.linalg.norm(local - reference) > 1.5 or result['local_spread_cells'] > 1.5:
            return f'{name}:local_disagreement'
        if (result['comparison_cells'] < 30 or not result['zero_mae']
                or result['shifted_mae'] > 0.9 * result['zero_mae']):
            return f'{name}:insufficient_alignment_improvement'
    return 'repeatable'
