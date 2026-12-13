import numpy as np
from scipy.linalg import null_space

def rotx(phi):
    """Rotation matrix around x-axis"""
    return np.array([
        [1, 0, 0],
        [0, np.cos(phi), -np.sin(phi)],
        [0, np.sin(phi), np.cos(phi)]
    ])

def roty(phi):
    """Rotation matrix around y-axis"""
    return np.array([
        [np.cos(phi), 0, np.sin(phi)],
        [0, 1, 0],
        [-np.sin(phi), 0, np.cos(phi)]
    ])

def rotz(phi):
    """Rotation matrix around z-axis"""
    return np.array([
        [np.cos(phi), -np.sin(phi), 0],
        [np.sin(phi), np.cos(phi), 0],
        [0, 0, 1]
    ])

def xy2thetaphi(xy: np.ndarray, width: int, height: int) -> tuple[np.ndarray, np.ndarray]:
    theta = xy[:, 0] * 2 * np.pi / width
    phi = xy[:, 1] * np.pi / height
    return theta, phi

def xy2alpha(xy: np.ndarray, width: int, height: int) -> np.ndarray:
    theta, phi = xy2thetaphi(xy, width, height)
    alpha = np.column_stack([
        np.cos(theta) * np.sin(phi),
        np.sin(theta) * np.sin(phi),
        np.cos(phi)
    ])
    return alpha

def tR2F(t, R):
    """Calculate fundamental matrix F from t and R"""

    def skew_symmetric(v):
        """Create skew-symmetric matrix from vector"""
        return np.array([
            [0, -v[2], v[1]],
            [v[2], 0, -v[0]],
            [-v[1], v[0], 0]
        ])

    Tx = skew_symmetric(t)
    return Tx @ R.T

def F2tR(F, tguess=None, Rguess=None):
    """
    Returns best estimate for t and R, given F (= Tx*R')

    Parameters:
    F : array_like
        The fundamental matrix
    tguess : array_like, optional
        Estimate for t useful to resolve ambiguities (default: [1, 0, 0])
    Rguess : array_like, optional
        Estimate for R useful to resolve ambiguities (default: identity matrix)

    Returns:
    dict : Dictionary containing 't', 'R', 'R1', 'R2', 'e1'
    """

    # Default values if not provided
    if tguess is None:
        tguess = np.array([1, 0, 0])
    if Rguess is None:
        Rguess = np.eye(3)

    # Make tguess vertical (column vector)
    tguess = np.array(tguess).reshape(-1, 1)

    # SVD decomposition
    U, _, V = np.linalg.svd(F)

    # W and Z matrices
    W = np.array([[0, -1,  0],
                  [1,  0,  0],
                  [0,  0,  1]])

    Z = np.array([[0,  1, 0],
                  [-1, 0, 0],
                  [0,  0, 0]])

    # Calculate S1, S2
    S1 = -U @ Z @ U.T
    S2 = U @ Z @ U.T

    # Calculate R1, R2 (following PDF equations 21-22)
    R1 = U @ W.T @ V.T
    R2 = U @ W @ V.T

    # Calculate e1 (null space of S1 = third column of U)
    e1 = U[:, 2].reshape(-1, 1)

    out = {'e1': e1}

    # Ensure proper rotations (det(R) = +1)
    if np.linalg.det(R1) < 0:
        out['R1'] = -R1
    else:
        out['R1'] = R1

    if np.linalg.det(R2) < 0:
        out['R2'] = -R2
    else:
        out['R2'] = R2

    # Choose best R based on guess
    if np.linalg.norm(out['R1'] - Rguess) < np.linalg.norm(out['R2'] - Rguess):
        out['R'] = out['R1']
    else:
        out['R'] = out['R2']

    # Choose best t based on guess
    if np.linalg.norm(e1 - tguess) < np.linalg.norm(-e1 - tguess):
        out['t'] = e1
    else:
        out['t'] = -e1

    return out
