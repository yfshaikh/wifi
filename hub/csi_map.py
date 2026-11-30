#!/usr/bin/env python3
"""
csi_map.py -- live map of where people are in the room, moving or still.

  1. Collects records from every receiver (and saves them, like csi_hub.py).
  2. Calibrates: keep the room EMPTY for the first --calib seconds. For every
     link it learns (a) its normal motion level and (b) its normal signal
     profile: the average amplitude on each subcarrier.
  3. Then, twice a second, it scores every link two ways:
       motion   -- how far the link's fluctuation is above its empty level
                   (catches people walking or gesturing)
       presence -- how far the link's average profile has shifted from the
                   empty-room profile (also catches people sitting still,
                   since a body blocks and reflects some paths)
     and rti.py turns each set of link scores into a room heatmap.

  python3 csi_map.py --layout layouts/lab.json
  python3 csi_map.py --layout layouts/lab.json --log positions.csv

In the map window press  c  to recalibrate (only when the room is empty) if the
empty room starts showing someone: the empty profile drifts over time.
"""

import argparse
import csv
import os
import sys
import threading
import time

import numpy as np

from csi_hub import Hub, MOTION_WINDOW, connect, tx_name
from rti import RoomMap, load_layout

RECENT_S = 1.5          # each update scores the last 1.5 s of every link
MOVING = 1.0            # link disturbed: motion above 2x its empty level
MOTION_FLOOR = 0.01     # smallest motion level a baseline is allowed (avoids dividing by ~0)
PRESENT = 1.0           # link disturbed: profile shift above 2x its empty-room jitter


def link_windows(snapshot, since):
    """{(rx, tx): normalized amplitude rows (frames x active subcarriers)} newer than `since`."""
    out = {}
    for (node, mac), (t, amps) in snapshot.items():
        t = np.array(t)
        keep = t >= since
        if keep.sum() < 12:
            continue
        k = min(len(r) for r in amps)
        a = np.array([x[:k] for x in amps])[keep]
        a = a[:, a.mean(axis=0) > 0]                                   # drop guard/null subcarriers
        out[(node, tx_name(mac))] = (a / np.maximum(a.mean(axis=1, keepdims=True), 1e-9), t[keep])
    return out


def motion(a):
    """How much a window of frames varies over time, with the noise removed.

    Movement changes the signal smoothly over a fraction of a second; noise jumps
    independently from one frame to the next. So the variance of frame-to-frame
    differences (halved) estimates the noise alone, and subtracting it leaves the
    smooth, movement-driven variation. Without this, a still person who weakens a
    link makes its noise look larger and is mistaken for movement.
    """
    if len(a) < 8:
        return None
    total = a.var(axis=0)
    noise = np.diff(a, axis=0).var(axis=0) / 2
    return float(np.sqrt(np.clip(total - noise, 0, None)).mean())


class Baseline:
    """One link's empty-room statistics."""

    def __init__(self, a, t):
        self.profile = a.mean(axis=0)                                  # average shape across subcarriers
        self.spread = a.std(axis=0) + 1e-3                             # how much each subcarrier jitters
        # Score the EMPTY room in the same 1.5 s chunks used live, so both the
        # motion and the presence scores are relative to this link's own empty level.
        n = max(12, int(len(a) * RECENT_S / max(t[-1] - t[0], 1e-3)))
        chunks = [a[i:i + n] for i in range(0, len(a) - n + 1, max(1, n // 2))]
        self.motion = max(float(np.median([motion(c) for c in chunks])), MOTION_FLOOR)
        self.jitter = float(np.median([self.shift(c) for c in chunks])) + 1e-6

    def shift(self, a):
        """RMS distance of a window's average profile from the empty profile, in units of jitter."""
        return float(np.sqrt(np.mean(((a.mean(axis=0) - self.profile) / self.spread) ** 2)))


class LiveMap:
    def __init__(self, hub, room_map, calib_s):
        self.hub, self.map, self.calib_s = hub, room_map, calib_s
        self.recalibrate()

    def recalibrate(self):
        self.start = time.time()
        self.baseline = None
        self.state = None
        print(f"[map] calibrating for {self.calib_s:.0f} s: keep the room empty", file=sys.stderr)

    def step(self):
        now = time.time()
        if self.baseline is None:
            if now - self.start < self.calib_s:
                return
            wins = link_windows(self.hub.link_snapshot(), self.start + 2)
            self.baseline = {l: Baseline(a, t) for l, (a, t) in wins.items() if len(a) > 2 * MOTION_WINDOW}
            print(f"[map] baseline measured for {len(self.baseline)} links", file=sys.stderr)
            return
        wins = link_windows(self.hub.link_snapshot(), now - RECENT_S)
        moving, present = {}, {}
        for link, (a, t) in wins.items():
            b = self.baseline.get(link)
            if b is None or b.profile.shape != a.shape[1:]:
                continue
            m = motion(a)
            if m is not None:
                moving[link] = max(0.0, m / b.motion - 1)
            present[link] = max(0.0, b.shift(a) / b.jitter - 1)
        is_moving = max(moving.values(), default=0) > MOVING
        is_present = max(present.values(), default=0) > PRESENT
        # Walking people also shift the profile, so motion wins when both fire.
        if is_moving:
            img = self.map.image(moving)
            self.state = (img, moving, self.map.peak(img), "moving")
        elif is_present:
            img = self.map.image(present)
            self.state = (img, present, self.map.peak(img), "still")
        else:
            self.state = (self.map.image(present), present, None, "empty")


def draw(ax, room_map, live):
    from matplotlib.patches import Rectangle
    ax.clear()
    W, D = room_map.room
    ax.set_xlim(-0.3, W + 0.3)
    ax.set_ylim(-0.3, D + 0.3)
    ax.set_aspect("equal")
    ax.add_patch(Rectangle((0, 0), W, D, fill=False, lw=1.5, color="0.4"))
    if live.state is None:
        left = live.calib_s - (time.time() - live.start)
        ax.set_title(f"Calibrating: keep the room empty ({max(left, 0):.0f} s)" if left > 0
                     else "Waiting for data ...", fontsize=12)
    else:
        img, dist, est, kind = live.state
        ax.imshow(img, origin="lower", extent=[0, W, 0, D], cmap="magma", vmin=0,
                  vmax=max(img.max(), 1e-6) if kind != "empty" else 1, alpha=0.85)
        for (rx, tx), d in dist.items():
            if rx in room_map.boards and tx in room_map.boards:
                (x1, y1), (x2, y2) = room_map.boards[tx], room_map.boards[rx]
                s = min(d, 3) / 3
                ax.plot([x1, x2], [y1, y2], color="#E4701D", lw=0.6 + 2.5 * s, alpha=0.15 + 0.6 * s)
        if est is not None:
            ax.plot(*est, marker="X", ms=18, color="#00E5FF" if kind == "moving" else "#7CFC00", mec="black", mew=1.5)
            ax.set_title(f"{'Someone moving' if kind == 'moving' else 'Someone still'} near "
                         f"({est[0]:.1f}, {est[1]:.1f}) m", fontsize=12)
        else:
            ax.set_title("Room looks empty   (press c to recalibrate if it isn't)", fontsize=12)
    for name, (x, y) in room_map.boards.items():
        is_tx = name.startswith("tx")
        ax.plot(x, y, marker="^" if is_tx else "o", ms=11, color="#E4701D" if is_tx else "#6C9D30", mec="black")
        ax.annotate(name, (x, y), textcoords="offset points", xytext=(6, 6), fontsize=9)
    ax.set_xlabel("x (m)")
    ax.set_ylabel("y (m)")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--layout", required=True, help="JSON file with room size and board positions")
    ap.add_argument("--calib", type=float, default=20, help="seconds of empty room to calibrate (default 20)")
    ap.add_argument("--log", help="write estimated positions to this CSV")
    ap.add_argument("--data-dir", default=os.path.join(os.path.dirname(__file__), "data", "map"))
    ap.add_argument("--snapshot", nargs=2, metavar=("SECONDS", "PNG"),
                    help="no window: run SECONDS, save the map to PNG, exit (for testing)")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=1883)
    ap.add_argument("--topic", default="csi")
    args = ap.parse_args()

    room, boards = load_layout(args.layout)
    room_map = RoomMap(room, boards)
    hub = Hub(args.data_dir, live=True)
    client = connect(hub.on_message, args.host, args.port, args.topic)
    print(f"[map] {len(boards)} boards in a {room[0]} x {room[1]} m area.", file=sys.stderr)
    live = LiveMap(hub, room_map, args.calib)

    log = None
    if args.log:
        log = csv.writer(open(args.log, "a", newline="", buffering=1))
        log.writerow(["time", "state", "x", "y"])

    def tick():
        live.step()
        if log and live.state is not None:
            est, kind = live.state[2], live.state[3]
            xy = [f"{v:.2f}" for v in est] if est else ["", ""]
            log.writerow([f"{time.time():.3f}", kind, *xy])

    if args.snapshot:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        end = time.time() + float(args.snapshot[0])
        while time.time() < end:
            tick()
            time.sleep(0.5)
        fig, ax = plt.subplots(figsize=(8, 7))
        draw(ax, room_map, live)
        fig.savefig(args.snapshot[1], dpi=100)
    else:
        import matplotlib.pyplot as plt
        from matplotlib.animation import FuncAnimation
        fig, ax = plt.subplots(figsize=(8, 7))
        fig.canvas.manager.set_window_title("CSI map -- live")
        fig.canvas.mpl_connect("key_press_event", lambda e: e.key == "c" and live.recalibrate())

        def refresh(_):
            tick()
            draw(ax, room_map, live)
            return []

        ani = FuncAnimation(fig, refresh, interval=500, blit=False, cache_frame_data=False)  # noqa: F841
        threading.Thread(target=hub.status_loop, daemon=True).start()
        plt.show()
    client.loop_stop()
    hub.close()


if __name__ == "__main__":
    main()
