# NUmote

A browser remote for Booster K1 robots: live cameras, driving from on-screen sticks or a gamepad, robot actions and video recording.

![NUmote viewer](docs/viewer_screenshot.png)

## Requirements

- Python 3.11 or newer
- `ssh`, `scp` and `ffmpeg`, with key-based SSH access to the robot
- The epsilon-x wifi network, so robots can be discovered

## Install

`scripts/numote.sh` creates `.venv` and installs `requirements.txt` on first run, and again when they change.

## Run

`scripts/numote.sh` (picks a free port if 8080 is taken), then open http://localhost:8080

Set `NUMOTE_WEB_PORT` to change the port.

## Configuration

Stable NUmote settings are kept in `config.yaml`. Video camera FPS and JPEG quality default to
30 FPS and 98, with robot relay and web ports also configurable there. Environment variables
override YAML values: `NUMOTE_CAMERA_FPS`, `NUMOTE_CAMERA_JPEG_QUALITY`,
`NUMOTE_CAMERA_RELAY_PORT`, `NUMOTE_STRONG_KICK_PORT`, `NUMOTE_WEB_PORT`, and
`NUMOTE_RECORDING_DIR`. The YAML file is loaded by the laptop app and camera FPS/quality are passed
to the robot bridge when it starts.

## Diagnostics

Open **HEALTH** and choose **Passive** for a passive report covering SDK/ROS availability,
sensor freshness, head-camera streams, battery, joint telemetry, and relay health. Depth and
detection streams are not included in the general health check. The report can be downloaded as JSON.

An **E-STOP** button stays over the video, including in fullscreen. It stops NUmote joystick and head motion,
requests the Booster locomotion SDK to enter damping mode so joint torque is released, and clears
NUmote's walking/chase/kick/wave state. It is a software stop, not a replacement for physically
disconnecting power or any hardware emergency-stop system.

Passive diagnostics now subscribe to the robot's 22-joint state stream and report each joint's
position, velocity, estimated effort, telemetry age, and finite-value health. It also reads the
low-state motor stream for all 22 parallel motors, reporting motor position, velocity,
acceleration, estimated torque, temperature, lost-communication state, mode, and reserved health
fields. Battery state includes charge, voltage, and current. Motor-temperature warning/failed
thresholds default to 70 C / 80 C and can be changed with `NUMOTE_MOTOR_TEMP_WARNING_C` and
`NUMOTE_MOTOR_TEMP_FAILED_C`. The active test performs a bounded head-yaw sweep only, using the
confirmed `RotateHead` SDK API. Whole-body active per-servo movement remains disabled until joint
limits and a safe per-joint command API are confirmed.
Active test results are saved as timestamped `numote-active-diagnostics-*.json` browser downloads
and are also displayed in a report dialog, including before/after joint data and failures.
The active test temporarily enters `kWalking`, performs the bounded head-yaw sweep, returns the
head to center, and restores the robot's previous locomotion mode.
**HEALTH > Active** is available only as a guarded workflow; it requires an on-screen confirmation
and will not send servo movement until the exact Booster SDK actuator interface is confirmed.

## Robot status

Press ROBOT STATUS in NUmote to query the robot model, SDK version, locomotion mode, and active body-control state through the authenticated relay. This is read-only and confirms that the Booster locomotion service responds; it does not verify that the NUbots kick planner or kick skill is installed, and it does not trigger a kick.

## Sensor topic discovery

Press SENSOR TOPICS to list visible ROS 2 topics whose names or message types suggest ball, localization, pose, field, odometry, IMU, or robot data. The matching names and types are printed in the NUmote log. This reports the ROS 2 topic graph only; it does not verify that a topic is publishing fresh measurements.

Press SENSOR DATA to inspect the latest odometry, IMU, and stamped head-pose messages, including their receive age. Topic names can be changed on the robot with `NUMOTE_ODOM_TOPIC`, `NUMOTE_IMU_TOPIC`, and `NUMOTE_HEAD_POSE_TOPIC`. This is read-only telemetry, not field localization or ball tracking.

Press KICK OUTPUT to inspect the latest `nubridge/msg/Kick` message from `/kick_ball`, including its coordinate fields and receive age. The relay subscribes to this message type only; it does not forward the message to the K1 brain or trigger a kick. The robot relay startup also sources the NUbots bridge message package so this type is available.

Press VISION START to request the Booster Vision service with position and color detection enabled and face detection disabled. Then press VISION DETECTIONS to query its default detection region. Results include each object's tag, confidence, bounding box, and optional position. Press VISION STOP to stop the service. Start/stop buttons report that a request was sent, not that the service acknowledged it; detection queries do not move the robot, and an empty result does not prove that the camera cannot see a ball.

## Random dance


Note: use `lsof -i :<NUMOTE_WEB_PORT>` to return the PIDs running on that port then use `kill -9 <PID>` to terminate zombie processes.

( RECOMMENDED ) `scripts/numote.sh --install-launcher` adds an applications menu entry.

<p align="center">
  <img src="docs/launcher.png" alt="NUmote launcher" width="600">
</p>




## Using the viewer

- **Network icon:** pick a robot.
- **Robot icon:** connection status, and a refresh button to update the bridge on the robot.
- **Controller icon:** shows the controller mapping.
- **Header, left:** robot picker, connection status and battery.
- **Header, centre:** WALK/STAND (primary), speed slider and CHASE.
- **Header, right:** SKILLS (get up, wave, kick, dance), HEALTH (passive and active diagnostics), RECORD, recordings folder, controller mapping and the robot status page.
- **Video toolbar:** view switch, live status chips (connection, walking/standing, chasing, recording, received FPS) and fullscreen.
- **E-STOP:** the red button over the video, which stays visible in fullscreen.
- With a physical controller connected, the on-screen sticks dim and only mirror it on non-touch screens.

## Controller layout

![Controller layout](docs/controller_layout.png)

<div align="center">

|  | Input | Action |
| :--- | :---: | :--- |
| **Movement** | <kbd>Left stick</kbd> | Walk |
|  | <kbd>Right stick</kbd> | Turn |
|  | <kbd>D-pad</kbd> | Head yaw / pitch |
| **Actions** | <kbd>A</kbd> | Random dance |
|  | <kbd>B</kbd> | Kick |
|  | <kbd>X</kbd> | Toggle wave |
|  | <kbd>Y</kbd> | Get up |
| **Modes** | <kbd>RB</kbd> | Toggle chase |
|  | <kbd>Back</kbd> | Stand |
|  | <kbd>Start</kbd> | Walk |
| **Combos** | <kbd>LT</kbd> + <kbd>A</kbd> | Random soccer celebration |
|  | <kbd>RT</kbd> + <kbd>A</kbd> | Danger dance |
|  | <kbd>RT</kbd> + <kbd>B</kbd> | Power kick |
|  | <kbd>LT</kbd>, <kbd>RT</kbd>, then <kbd>L3</kbd> | Start / stop recording |

</div>

Nintendo Switch controllers have the same actions: ZL/ZR/L/R are LT/RT/LB/RB, Minus/Plus are Back/Start, and face buttons follow the printed label, so A/B and X/Y sit in swapped positions.
