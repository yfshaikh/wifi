"""
rti.py -- turn per-link disturbance into a map of the room.

Variance-based radio tomographic imaging (Wilson & Patwari, IEEE TMC 2010/2011)
applied to CSI motion scores. Each transmitter->receiver pair is a link. A
person moving near a link's line raises that link's motion score. The room is
divided into grid cells; each link is modelled as sensitive to the cells inside
a thin ellipse around its line. Solving for the cell values that best explain
which links are disturbed gives an image whose bright spot is the person.

Layout file (JSON, distances in metres, origin at one corner of the room):
  {"room": [width, depth],
   "boards": {"tx-1": [x, y], "tx-2": [x, y], "rx-1": [x, y], ...}}
"""

import json

import numpy as np

# Ellipse width: a cell belongs to a link if the path transmitter -> cell ->
# receiver is at most this much longer than the direct path (metres). RTI uses
# about 0.02-0.3 m; wider suits few links, narrower gives sharper images.
EXCESS_PATH = 0.3
# Regularization: larger = smoother, more stable image with few links.
ALPHA = 2.0


def load_layout(path):
    with open(path) as f:
        layout = json.load(f)
    room = tuple(layout["room"])
    boards = {name: tuple(xy) for name, xy in layout["boards"].items()}
    for name, (x, y) in boards.items():
        if not (0 <= x <= room[0] and 0 <= y <= room[1]):
            raise ValueError(f"{name} at ({x}, {y}) is outside the {room[0]} x {room[1]} m room")
    return room, boards


class RoomMap:
    def __init__(self, room, boards, cell=0.2):
        self.room, self.boards, self.cell = room, boards, cell
        nx, ny = max(1, round(room[0] / cell)), max(1, round(room[1] / cell))
        self.shape = (ny, nx)
        xs = (np.arange(nx) + 0.5) * room[0] / nx
        ys = (np.arange(ny) + 0.5) * room[1] / ny
        gx, gy = np.meshgrid(xs, ys)
        self.cells = np.column_stack([gx.ravel(), gy.ravel()])     # (P, 2)
        self._proj = {}                                            # link set -> projection matrix

    def weights(self, link):
        """Sensitivity of one (rx, tx) link to every cell: 1/sqrt(length) inside the ellipse."""
        rx, tx = (np.array(self.boards[name]) for name in link)
        d = np.linalg.norm(rx - tx)
        d1 = np.linalg.norm(self.cells - tx, axis=1)
        d2 = np.linalg.norm(self.cells - rx, axis=1)
        return np.where(d1 + d2 < d + EXCESS_PATH, 1 / np.sqrt(max(d, 1e-3)), 0.0)

    def projection(self, links):
        """Tikhonov-regularized inverse, cached per set of active links."""
        key = tuple(links)
        if key not in self._proj:
            W = np.array([self.weights(l) for l in links])                  # (L, P)
            self._proj[key] = np.linalg.solve(W.T @ W + ALPHA * np.eye(W.shape[1]), W.T)
        return self._proj[key]

    def image(self, disturbance):
        """disturbance: {(rx, tx): value >= 0} -> (ny, nx) image, 0 where nothing moved."""
        links = sorted(l for l in disturbance if l[0] in self.boards and l[1] in self.boards)
        if not links:
            return np.zeros(self.shape)
        y = np.array([disturbance[l] for l in links])
        return np.clip(self.projection(links) @ y, 0, None).reshape(self.shape)

    def peak(self, img):
        """(x, y) of the brightest cell."""
        i = int(np.argmax(img))
        return tuple(self.cells[i])


if __name__ == "__main__":
    # Self-check: disturb only the links passing near one point; the peak must land near it.
    room = (5.0, 4.0)
    boards = {"tx-1": (0, 2), "tx-2": (3.3, 4), "tx-3": (3.3, 0),
              "rx-1": (0, 4), "rx-2": (1.7, 4), "rx-3": (5, 4), "rx-4": (5, 2),
              "rx-5": (5, 0), "rx-6": (1.7, 0), "rx-7": (0, 0)}
    m = RoomMap(room, boards)
    links = [(r, t) for r in boards if r.startswith("rx") for t in boards if t.startswith("tx")]
    for person in [(2.0, 2.0), (3.8, 1.2), (1.2, 3.0)]:
        p = np.array(person)
        dist = {}
        for l in links:
            rx, tx = (np.array(boards[n]) for n in l)
            excess = np.linalg.norm(p - tx) + np.linalg.norm(p - rx) - np.linalg.norm(rx - tx)
            dist[l] = float(np.exp(-excess / 0.3))
        est = m.peak(m.image(dist))
        err = np.linalg.norm(np.array(est) - p)
        print(f"person at {person} -> peak at ({est[0]:.1f}, {est[1]:.1f}), error {err:.2f} m")
        assert err < 0.8, "mapping self-check failed"
    print("ok")
