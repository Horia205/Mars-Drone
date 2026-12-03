#!/usr/bin/env python3
"""Flight 1: arm, take off to 5 m, hover 10 s, take a picture, land, disarm.

Uses the same commands as the console (drone_console.py). Run it ON THE PI,
because the camera is there. It finds the Pixhawk by itself (through the
bridge if it is running, otherwise straight over the USB cable):

    cd ~/mars-drone && /opt/mars-drone/venv/bin/python Flight1.py

The RC pilot can take over at any time with the mode switch; the script then
stops sending commands. Ctrl+C lands the drone.
"""

import sys
import subprocess
import time

from drone_console import Drone, cmd_arm, cmd_disarm, cmd_land, cmd_mode, cmd_takeoff, normalise_address, pixhawk_address_on_pi

ADDRESS = sys.argv[1] if len(sys.argv) > 1 else None  # None: find the Pixhawk automatically
ALTITUDE = 5  # metres
HOVER_SECONDS = 10


def pilot_has_control(drone):
    """Anything other than GUIDED means the pilot (or a failsafe) took over."""
    if drone.mode != "GUIDED":
        print(f"Mode is {drone.mode} - the pilot has control. Flight1 stops here.")
        return True
    return False


def altitude(drone):
    pos = drone.position()
    return pos[2] if pos else 0.0


def take_picture():
    name = time.strftime("flight1_%Y-%m-%d_%H-%M-%S.jpg")
    try:
        subprocess.run(["rpicam-still", "-n", "-t", "1000", "-o", name], check=True, timeout=30)
        print(f"Picture saved: {name}")
    except Exception as exc:  # a camera problem must never stop the landing
        print(f"Could not take the picture: {exc}")


def land_and_disarm(drone):
    cmd_land(drone, [])
    print("Waiting for the drone to land ...")
    deadline = time.time() + 90
    while drone.armed and time.time() < deadline:
        if drone.mode != "LAND":
            print(f"Mode changed to {drone.mode} - the pilot has control.")
            return
        print(f"  altitude {altitude(drone):5.1f} m")
        time.sleep(1)
    if drone.armed:  # ArduPilot normally disarms by itself after landing
        cmd_disarm(drone, [])
    print("Disarmed." if not drone.armed else "Still armed - disarm with the RC transmitter!")


def main():
    address = ADDRESS or pixhawk_address_on_pi()
    if address is None:
        print("Can't find the Pixhawk: no Pixhawk on a USB port, and the bridge isn't running.")
        print("Check the Pixhawk is powered and its USB cable is plugged into the Pi.")
        return
    print(f"Connecting to {address} ...")
    try:
        drone = Drone(normalise_address(address), source_component=192)
        drone.connect()
    except Exception as exc:
        print(f"Could not connect: {exc}")
        return
    drone.wait_until(lambda: drone.position() is not None and "GPS_RAW_INT" in drone.state, 10)
    print(f"Connected. Plan: up {ALTITUDE} m, hover {HOVER_SECONDS} s, picture, land, disarm.")

    cmd_mode(drone, ["GUIDED"])
    cmd_arm(drone, [])
    if not drone.armed:
        print("Not armed - nothing else to do.")
        return

    try:
        cmd_takeoff(drone, [str(ALTITUDE)])
        if pilot_has_control(drone):
            return
        if altitude(drone) < ALTITUDE * 0.9:
            print("Did not reach the altitude - landing.")
            land_and_disarm(drone)
            return

        print(f"Hovering for {HOVER_SECONDS} s ...")
        for _ in range(HOVER_SECONDS):
            time.sleep(1)
            if pilot_has_control(drone):
                return

        take_picture()
        land_and_disarm(drone)
    except KeyboardInterrupt:
        print("\nCtrl+C - landing.")
        if not pilot_has_control(drone):
            land_and_disarm(drone)
    finally:
        drone.close()


if __name__ == "__main__":
    main()
