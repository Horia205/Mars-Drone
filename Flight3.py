#!/usr/bin/env python3
"""Flight 3: Flight 2 with a position lock, so the drone stays put while hovering.

Arm, take off to 5 m, hover 10 s locked over the take-off point, take a USB-camera
picture once it is steady, land, disarm. Run it ON THE PI:

    cd ~/mars-drone && /opt/mars-drone/venv/bin/python Flight3.py

What the lock adds to Flight 2:
- it refuses to fly unless the GPS is good (poor GPS is the main cause of drifting)
- it remembers the spot and heading on the ground, and every second tells the
  Pixhawk to hold exactly that point at 5 m, facing the same way
- it prints how far the drone is from that point, and lands if it drifts too far
- it waits until the drone is steady before taking the picture

The picture is flattened (fisheye lens corrected) automatically, as long as the
camera has been calibrated once with fisheye.py - Flight3 checks this before
take-off. Photos are saved in photos/ next to this file.

The RC pilot can take over at any time with the mode switch; the script then
stops sending commands. Ctrl+C lands the drone.
"""

import math
import sys
import time

from drone_console import (
    EARTH_RADIUS, Drone, ask_yes, cmd_arm, cmd_disarm, cmd_land, cmd_mode, cmd_photo, cmd_takeoff, mavlink,
    normalise_address, pixhawk_address_on_pi,
)

ADDRESS = sys.argv[1] if len(sys.argv) > 1 else None  # None: find the Pixhawk automatically
ALTITUDE = 5  # metres
HOVER_SECONDS = 10
PHOTO_AFTER_SECONDS = 5  # into the hover

MIN_SATELLITES = 10
MAX_HDOP = 1.5  # GPS accuracy figure: lower is better, under 1.5 is good
MAX_DRIFT = 10  # metres from the lock point before we give up and land
STEADY_DRIFT = 1.0  # metres: close enough to the lock point for the picture
STEADY_SPEED = 0.3  # m/s: still enough for the picture
STEADY_WAIT = 5  # seconds to wait for steady before taking the picture anyway

# SET_POSITION_TARGET fields to ignore: velocity, acceleration and yaw rate.
# Position and yaw are used, so the drone holds both its spot and its heading.
POSITION_AND_YAW = 0b0000100111111000


def pilot_has_control(drone):
    """Anything other than GUIDED means the pilot (or a failsafe) took over."""
    if drone.mode != "GUIDED":
        print(f"Mode is {drone.mode} - the pilot has control. Flight3 stops here.")
        return True
    return False


def altitude(drone):
    pos = drone.position()
    return pos[2] if pos else 0.0


def gps_good_enough(drone):
    gps = drone.state.get("GPS_RAW_INT")
    if gps is None:
        print("No GPS data from the Pixhawk.")
        return False
    hdop = gps.eph / 100 if gps.eph != 65535 else None
    print(f"GPS: fix type {gps.fix_type}, {gps.satellites_visible} satellites, "
          f"HDOP {hdop if hdop is not None else 'unknown'}")
    problems = []
    if gps.fix_type < 3:
        problems.append("no 3D fix")
    if gps.satellites_visible < MIN_SATELLITES:
        problems.append(f"fewer than {MIN_SATELLITES} satellites")
    if hdop is None or hdop > MAX_HDOP:
        problems.append(f"HDOP above {MAX_HDOP}")
    if problems:
        print(f"GPS not good enough to hold position ({', '.join(problems)}).")
        print("Go outside with a clear sky view and wait a few minutes, then try again.")
        return False
    return True


def hold_here(drone, lock):
    """Tell the Pixhawk to hold the locked point, altitude and heading."""
    lat, lon, alt, heading = lock
    with drone.send_lock:
        drone.master.mav.set_position_target_global_int_send(
            0, drone.master.target_system, drone.master.target_component,
            mavlink.MAV_FRAME_GLOBAL_RELATIVE_ALT_INT, POSITION_AND_YAW,
            int(lat * 1e7), int(lon * 1e7), alt, 0, 0, 0, 0, 0, 0, math.radians(heading), 0,
        )


def drift(drone, lock):
    """Horizontal distance in metres between the drone and the locked point."""
    lat, lon, _, _ = drone.position()
    north = math.radians(lat - lock[0]) * EARTH_RADIUS
    east = math.radians(lon - lock[1]) * EARTH_RADIUS * math.cos(math.radians(lock[0]))
    return math.hypot(north, east)


def wait_until_steady(drone, lock):
    """Hold position until close to the lock point and nearly still. False if the pilot took over."""
    deadline = time.time() + STEADY_WAIT
    while time.time() < deadline:
        if pilot_has_control(drone):
            return False
        speed = drone.state["VFR_HUD"].groundspeed
        if drift(drone, lock) < STEADY_DRIFT and speed < STEADY_SPEED:
            print("Steady.")
            return True
        hold_here(drone, lock)
        time.sleep(0.5)
    print(f"Not fully steady after {STEADY_WAIT} s - taking the picture anyway.")
    return True


def camera_calibrated():
    """True if photos will be flattened: OpenCV installed and the camera calibrated."""
    try:
        import fisheye  # needs OpenCV
    except ImportError:
        print("OpenCV is not installed, so the photo won't be flattened (re-run pi/setup_pi.sh).")
        return False
    if fisheye.load_calibration() is None:
        print("The camera isn't calibrated yet, so the photo won't be flattened.")
        print("Calibrate it first: python fisheye.py calibrate (docs/FLYING.md, 'Fisheye camera').")
        return False
    print("Camera calibrated: the photo will be flattened.")
    return True


def take_picture(drone):
    try:
        cmd_photo(drone, [])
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
    drone.wait_until(
        lambda: drone.position() is not None and "GPS_RAW_INT" in drone.state and "VFR_HUD" in drone.state, 10
    )
    print(f"Connected. Plan: up {ALTITUDE} m, hover {HOVER_SECONDS} s locked in place, picture, land, disarm.")

    if drone.position() is None or not gps_good_enough(drone):
        return
    if not camera_calibrated() and not ask_yes("Fly anyway, with a round (fisheye) photo?"):
        print("Not flying.")
        return

    # The lock: the take-off spot and heading, at the hover altitude.
    lat, lon, _, _ = drone.position()
    lock = (lat, lon, ALTITUDE, drone.state["VFR_HUD"].heading)
    print(f"Position lock: {lat:.7f}, {lon:.7f}, {ALTITUDE} m, heading {lock[3]} deg")

    cmd_mode(drone, ["GUIDED"])
    if drone.mode != "GUIDED":
        print("Not in GUIDED mode - not arming.")
        return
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

        print(f"Hovering for {HOVER_SECONDS} s, locked over the take-off point ...")
        for second in range(1, HOVER_SECONDS + 1):
            hold_here(drone, lock)
            time.sleep(1)
            if pilot_has_control(drone):
                return
            off = drift(drone, lock)
            print(f"  {off:4.1f} m from the lock point, altitude {altitude(drone):4.1f} m")
            if off > MAX_DRIFT:
                print(f"Drifted more than {MAX_DRIFT} m - landing.")
                land_and_disarm(drone)
                return
            if second == PHOTO_AFTER_SECONDS:
                if not wait_until_steady(drone, lock):
                    return
                take_picture(drone)

        land_and_disarm(drone)
    except KeyboardInterrupt:
        print("\nCtrl+C - landing.")
        if not pilot_has_control(drone):
            land_and_disarm(drone)
    finally:
        drone.close()


if __name__ == "__main__":
    main()
