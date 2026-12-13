# =============================================================================
# trajectorize.py - Concatenate flash positions into streaks and trajectories
# =============================================================================

import numpy as np
from scipy import sparse
from scipy.sparse.csgraph import connected_components
from orbit import Orbit

def add_trajectories(orb: Orbit) -> Orbit:

    xyzt = orb.xyzt
    link_radius = orb.config.trajectory.streak_link_radius_m

    xyztk, k, stat = xyzt2strk(xyzt, link_radius)

    trajectory_link_radius = orb.config.trajectory.trajectory_link_radius
    frame_rate = orb.config.video.frame_rate
    min_lag_frame = int(orb.config.trajectory.trajectory_min_gap_sec * frame_rate)
    max_lag_frame = int(orb.config.trajectory.trajectory_max_gap_sec * frame_rate)

    xyztkj = strk2traj(strk, trajectory_link_radius, min_lag_frame, max_lag_frame)

    orb.xyzt = xyztkj

    return orb

def xyzt2strk(xyzt: np.ndarray, link_radius: float):
    """
    xyzt: (N, 4) int array [x, y, z, t] with t as frame numbers (integers)
    link_radius: float, spatial linking radius
    """
    xyzt = np.asarray(xyzt)
    assert xyzt.ndim == 2 and xyzt.shape[1] == 4, "xyzt must be (N,4)"

    strk_kernel = _determine_strk_kernel(xyzt)
    adj = _build_sparse_strk_adj(xyzt, strk_kernel, link_radius)

    # adjacency -> directed graph -> weakly connected components
    # weakly connected components = connected components on undirected graph
    U = ((adj + adj.T) > 0).tocsr()
    n_comp, labels = connected_components(U, directed=False)

    # concatenate label, sort by (label, t) like sortrows(xyzti,[5 4])
    xyzti = np.column_stack([xyzt, labels])
    xyzti = xyzti[np.lexsort((xyzti[:, 3], xyzti[:, 4]))]  # sort by col 5 then col 4 (0-indexed)

    # split into streaks according to durations (sizes of components, ordered by cid)
    # build mapping cid -> rows (preserve the sorted-by-time within each cid)
    k = []
    stat = {}

    # durations in the order of cid = 1..K
    durations = np.array([np.count_nonzero(labels == cid) for cid in range(1, n_comp + 1)], dtype=int)

    # slice xyzti by durations in order (just like mat2cell with strkDuration)
    offsets = np.cumsum(np.r_[0, durations])
    for i in range(len(durations)):
        sl = slice(offsets[i], offsets[i + 1])
        k.append(xyzti[sl])

    # --- stats (operate per streak array) ---
    def _nf(a): return a.shape[0]
    def _ti(a): return int(a[0, 3])
    def _tf(a): return int(a[-1, 3])
    def _ri(a): return a[0, :3]
    def _rf(a): return a[-1, :3]
    def _v(a):
        if a.shape[0] < 2:
            return 0.0
        dif = np.diff(a[:, :3], axis=0)
        return float(np.mean(np.linalg.norm(dif, axis=1)))
    def _z(a): return float(np.mean(a[:, 2]))
    def _dz(a): return float(a[-1, 2] - a[0, 2])
    def _dxy(a):
        d = a[-1, :2] - a[0, :2]
        return float(np.linalg.norm(d))
    def _q(a):
        return float(np.mean(np.linalg.norm(a[:, :3], axis=1)))

    stat = {
        "nf": np.array([_nf(a) for a in k], dtype=int),
        "ti": np.array([_ti(a) for a in k], dtype=int),
        "tf": np.array([_tf(a) for a in k], dtype=int),
        "ri": np.vstack([_ri(a) for a in k]),
        "rf": np.vstack([_rf(a) for a in k]),
        "v":  np.array([_v(a) for a in k], dtype=float),
        "z":  np.array([_z(a) for a in k], dtype=float),
        "dz": np.array([_dz(a) for a in k], dtype=float),
        "dxy":np.array([_dxy(a) for a in k], dtype=float),
        "q":  np.array([_q(a) for a in k], dtype=float),
    }

    return {
        "xyzti": xyzti,   # (N,5) [x y z t streak_id]
        "k": k,           # list of per-streak arrays (each (ni,5))
        "stat": stat,     # dict of arrays
    }

def _build_sparse_strk_adj(xyzt: np.ndarray, strk_kernel: int, link_radius: float):
    x = xyzt[:, 0].astype(float)
    y = xyzt[:, 1].astype(float)
    z = xyzt[:, 2].astype(float)
    t = xyzt[:, 3].astype(int)
    p = t.size

    # banded structure like spdiags(ones(...), -k:k, p, p)
    offs = np.arange(-strk_kernel, strk_kernel + 1)
    band = sparse.spdiags(np.ones((p, offs.size), dtype=bool), offs, p, p, format="csr")
    row, col = band.nonzero()

    # dt == 1 (only link consecutive frames)
    dt = np.abs(t[row] - t[col])
    adjt = (dt == 1)

    # distances
    eps = np.finfo(float).eps  # to avoid being dropped as exact sparse zeros
    dx = (x[row] - x[col]) + eps
    dy = (y[row] - y[col]) + eps
    dz = (z[row] - z[col]) + eps
    dr = np.sqrt(dx * dx + dy * dy + dz * dz)
    adjr = (dr < link_radius)

    mask = adjt & adjr
    if not np.any(mask):
        return sparse.csr_array((p, p), dtype=bool)

    data = np.ones(np.count_nonzero(mask), dtype=bool)
    adj = sparse.coo_array((data, (row[mask], col[mask])), shape=(p, p)).tocsr()
    return adj

def _determine_strk_kernel(xyzt: np.ndarray) -> int:
    # max number of flashes in any frame (t is integer frame index)
    t = xyzt[:, 3].astype(int)
    if t.size == 0:
        return 0
    # ensure non-negative indices
    tmin = t.min()
    if tmin < 0:
        t = t - tmin
    counts = np.bincount(t)
    return int(counts.max() if counts.size else 0)

def build_trajectory_adjacency_matrix(strk, link_radius: float, min_lag: int, max_lag: int):
    """
    Build sparse adjacency without a fixed band:
      edge c -> r iff min_lag < ti[r] - tf[c] < max_lag and ||ri[r]-rf[c]|| < link_radius
    Returns CSR bool matrix of shape (n_streaks, n_streaks).
    """
    ti = np.asarray(strk['stat']['ti'], dtype=int)      # (S,)
    tf = np.asarray(strk['stat']['tf'], dtype=int)      # (S,)
    ri = np.asarray(strk['stat']['ri'], dtype=float)    # (S, 3)
    rf = np.asarray(strk['stat']['rf'], dtype=float)    # (S, 3)

    S = ti.size
    if S == 0:
        return sparse.csr_array((0, 0), dtype=bool)

    # sort streak indices by ti once for fast window lookups
    order = np.argsort(ti, kind='stable')
    ti_sorted = ti[order]

    rows, cols = [], []
    r2 = float(link_radius) ** 2

    for c in range(S):  # c = "earlier" streak (using its tf and rf)
        # time window: ti in (tf[c] + min_lag, tf[c] + max_lag)
        lo = tf[c] + min_lag + 1            # strict >
        hi_excl = tf[c] + max_lag           # strict <  -> exclusive upper bound
        if lo >= hi_excl:
            continue

        a = np.searchsorted(ti_sorted, lo, side='left')
        b = np.searchsorted(ti_sorted, hi_excl, side='left')
        if a >= b:
            continue

        cand = order[a:b]                    # candidate successor streak indices
        # vectorized distance check between rf[c] and ri[cand]
        d = ri[cand] - rf[c]
        ok = np.einsum('ij,ij->i', d, d) < r2
        if np.any(ok):
            rows.extend(cand[ok].tolist())   # edges to "later" streaks
            cols.extend([c] * int(np.count_nonzero(ok)))

    if rows:
        data = np.ones(len(rows), dtype=bool)
        adj = sparse.coo_array((data, (rows, cols)), shape=(S, S)).tocsr()
    else:
        adj = sparse.csr_array((S, S), dtype=bool)

    return adj

def strk2traj(strk, link_radius: float, min_lag: int, max_lag: int) -> np.ndarray:
    """
    Concatenate streaks into trajectories based on adjacency matrix
    """
    # Build adjacency by exact time window + distance
    adj = build_trajectory_adjacency_matrix(strk, link_radius, min_lag, max_lag)

    # Weak components = connected components on undirected adjacency
    U = ((adj + adj.T) > 0).tocsr()
    n_comp, labels0 = connected_components(U, directed=False)  # labels 0..K-1

    # Concatenate the streak arrays per trajectory, sort by time, append traj_id
    traj_rows = []
    for j in range(n_comp):
        idx = np.flatnonzero(labels0 == j)
        if idx.size == 0:
            continue
        cat = np.vstack([strk['k'][s] for s in idx])      # (*,5): [x y z t streak_id]
        cat = cat[np.argsort(cat[:, 3], kind='stable')]   # sort by t within traj
        traj_id_col = np.full((cat.shape[0], 1), j + 1, dtype=cat.dtype)
        traj_rows.append(np.hstack([cat, traj_id_col]))   # [x y z t streak_id traj_id]

    if len(traj_rows) == 0:
        return np.zeros((0, 6))

    xyztkj = np.vstack(traj_rows)
    # sort by (traj_id, t): primary traj_id (col 5), secondary time (col 3)
    order = np.lexsort((xyztkj[:, 3], xyztkj[:, 5]))
    xyztkj = xyztkj[order]
    return xyztkj