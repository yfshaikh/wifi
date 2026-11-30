#!/usr/bin/env python3
"""
sim_room.py -- simulate a whole room of boards for testing csi_map.py without hardware.

Every receiver in the layout publishes records for every transmitter. The room
is empty first (for calibration), then a person walks a circle around the
middle, then sits still at --still X Y. Links near a walking person wobble;
links near a still person keep a steady, changed signal profile, as real CSI does.

  python3 sim_room.py --layout layouts/example.json --empty 20 --walk 20 --still 1.0 1.0
Ground truth at time t (seconds after start) comes from truth() below.
"""

import argparse
import json
import math
import random
import time

import numpy as np
import paho.mqtt.client as mqtt

PERIOD = 20.0            # seconds per lap of the circle
RADIUS = 1.0


def truth(t, room, empty, walk, still):
    """(position, "empty" | "moving" | "still") at t seconds after start."""
    if t < empty:
        return None, "empty"
    if t < empty + walk:
        a = 2 * math.pi * (t - empty) / PERIOD
        return (room[0] / 2 + RADIUS * math.cos(a), room[1] / 2 + RADIUS * math.sin(a)), "moving"
    return tuple(still), "still"


def csi(base, shadow, strength, state, t):
    """Walking: subcarriers wobble. Still: the profile is reshaped and stays put."""
    vals = []
    for i, b in enumerate(base):
        v = b * (1 - 0.6 * strength * shadow[i]) if state == "still" else b
        if state == "moving":
            v += strength * 8 * math.sin(t * 9 + i * 1.7)
        vals.append(int(v + random.uniform(-1, 1)))
    return "[" + " ".join(map(str, vals)) + "]"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--layout", required=True)
    ap.add_argument("--empty", type=float, default=20, help="seconds of empty room first")
    ap.add_argument("--walk", type=float, default=20, help="then seconds of walking")
    ap.add_argument("--still", type=float, nargs=2, default=[1.0, 1.0], metavar=("X", "Y"),
                    help="then sit still here")
    ap.add_argument("--rate", type=float, default=30, help="frames/s per transmitter")
    ap.add_argument("--host", default="127.0.0.1")
    args = ap.parse_args()

    layout = json.load(open(args.layout))
    room, boards = layout["room"], layout["boards"]
    txs = [n for n in boards if n.startswith("tx")]
    rxs = [n for n in boards if n.startswith("rx")]
    rng = np.random.default_rng(1)
    base = {(r, t): [int(v) for v in 20 + 12 * np.sin(np.arange(128) / 8 + rng.uniform(0, 6))] for r in rxs for t in txs}
    shadow = {k: rng.uniform(0.3, 1.0, 128) for k in base}

    client = mqtt.Client(client_id="sim-room", callback_api_version=mqtt.CallbackAPIVersion.VERSION2)
    client.connect(args.host, 1883)
    client.loop_start()
    start, seq = time.time(), 0
    while True:
        t = time.time() - start
        person, state = truth(t, room, args.empty, args.walk, args.still)
        for tx in txs:
            mac = f"1A:00:00:00:00:{int(tx.split('-')[1]):02X}"
            for rx in rxs:
                strength = 0.0
                if person is not None:
                    p, a, b = np.array(person), np.array(boards[tx]), np.array(boards[rx])
                    excess = np.linalg.norm(p - a) + np.linalg.norm(p - b) - np.linalg.norm(b - a)
                    strength = math.exp(-excess / 0.3)
                rec = (f"{rx},{seq},{seq % 4096},{seq},0,RX,{mac},-50,11,2,0,0,0,0,0,0,0,0,-95,0,6,0,"
                       f"{int(t * 1e6)},0,47,0,0,{t:.6f},128,"
                       f"{csi(base[(rx, tx)], shadow[(rx, tx)], strength, state, t)}")
                client.publish(f"csi/{rx}/data", rec)
        seq += 1
        time.sleep(1 / args.rate)


if __name__ == "__main__":
    main()
