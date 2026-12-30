"""Optional compiled multilinear interpolation for large radiation queries."""

import numpy as np
from numba import njit


@njit
def interpolate(axes, values, query):
    """Accumulate corners in SciPy order, with no reassociation or fast math."""
    n, ndim = query.shape
    output = np.zeros((n, values.shape[1]))
    weights = np.empty(1 << ndim)
    indices = np.empty(1 << ndim, dtype=np.int64)
    for row in range(n):
        weights[0] = 1.
        indices[0] = 0
        for d in range(ndim):
            axis = axes[d]
            x = query[row, d]
            if not axis[0] <= x <= axis[-1]:
                raise ValueError("Interpolation coordinate outside grid")
            i = 0
            while i + 2 < len(axis) and axis[i+1] <= x:
                i += 1
            part = (x - axis[i]) / (axis[i+1] - axis[i])
            # Extend each partial corner in place, from the end to avoid overlap.
            for j in range((1 << d) - 1, -1, -1):
                base = indices[j] * len(axis) + i
                weight = weights[j]
                indices[2*j] = base
                indices[2*j+1] = base + 1
                weights[2*j] = weight * (1 - part)
                weights[2*j+1] = weight * part
        for j in range(1 << ndim):
            pos = indices[j]
            w = weights[j]
            for k in range(values.shape[1]):
                output[row, k] += values[pos, k] * w
    return output
