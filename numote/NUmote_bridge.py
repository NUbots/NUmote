#!/usr/bin/env python3
"""
Runs ON the robot: streams the left and right head cameras to NUmote over TCP.

The phone-app video stream (port 51111) only carries one camera, and DDS doesn't reach the
laptop, so this subscribes to both ROS 2 camera topics locally and forwards them as JPEGs.

Wire format, repeated per message:  <u8 stream id> <u32 LE length> <payload>
Stream ids: 0 = left camera JPEG, 1 = right camera JPEG, 2 = raw 16-bit depth PNG, 3 = detections JSON.

Run on the robot (the env vars match the robot's own camera process, otherwise no frames arrive):
	source /opt/ros/humble/setup.bash
	source <soccer agent dir>/vision_interface/share/vision_interface/local_setup.bash  # message type for the detections
	source /home/booster/NUbridge/install/nubridge/share/nubridge/local_setup.bash
	export RMW_IMPLEMENTATION=rmw_fastrtps_cpp RMW_FASTRTPS_USE_QOS_FROM_XML=0 \
		FASTRTPS_DEFAULT_PROFILES_FILE=/opt/booster/config/dds_configs/single-board_configs/fastdds_profile.xml
	export NUMOTE_STRONG_KICK_TOKEN='<same-long-random-value-configured-on-the-laptop>'
	python3 k1_camera_relay.py [port] [jpeg_quality]

The camera port is unauthenticated and read-only. An optional robot-action port accepts HMAC-authenticated commands; keep the robot on a trusted network.
"""
import hashlib
import hmac
import json
import os
import random
import socket
import struct
import sys
import threading
import time
from datetime import datetime, timezone

import cv2
import numpy as np
from geometry_msgs.msg import PoseStamped
from nav_msgs.msg import Odometry
import rclpy
from rclpy.qos import qos_profile_sensor_data
from sensor_msgs.msg import Image, Imu

TOPICS = ("/boostercamera/head/rgb", "/boostercamera/head/right/rgb")  # index = camera id
DEPTH_TOPIC = "/boostercamera/head/depth"
ODOMETRY_TOPIC = "/odom"
IMU_TOPIC = "/imu/data"
HEAD_POSE_TOPIC = "/head_pose_stamped"
# Not wired yet, waiting on `ros2 interface show` output:
#   /kick_ball is brain/msg/Kick (on_kick_output / get_kick_output are ready for it)
#   detections topic name and message type (on_detections is ready for it)
TOPIC_HINTS = ("camera", "depth", "odom", "imu", "pose", "kick", "vision", "detect")
DEPTH_STREAM = 2
DETECTIONS_STREAM = 3
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 51120
QUALITY = int(os.environ.get("NUMOTE_CAMERA_JPEG_QUALITY", sys.argv[2] if len(sys.argv) > 2 else "98"))
if not 1 <= QUALITY <= 100:
	raise ValueError("NUMOTE_CAMERA_JPEG_QUALITY must be between 1 and 100")
CAMERA_FPS = float(os.environ.get("NUMOTE_CAMERA_FPS", sys.argv[3] if len(sys.argv) > 3 else "30"))
if not 1.0 <= CAMERA_FPS <= 120.0:
	raise ValueError("NUMOTE_CAMERA_FPS must be between 1 and 120")
STRONG_KICK_PORT = int(os.environ.get("NUMOTE_STRONG_KICK_PORT", "51121"))
STRONG_KICK_TOKEN = os.environ.get("NUMOTE_STRONG_KICK_TOKEN", "")
SDK_DOMAIN_ID = int(os.environ.get("NUMOTE_BOOSTER_SDK_DOMAIN_ID", "0"))
SDK_NETWORK_INTERFACE = os.environ.get("NUMOTE_BOOSTER_SDK_NETWORK_INTERFACE", "lo")
SDK_ROBOT_NAME = os.environ.get("NUMOTE_BOOSTER_SDK_ROBOT_NAME", "")
K1_DANCE_CHOICES = (
	("Arabic Dance", "kArbicDance"),
	("Michael Dance 1", "kMichaelDance1"),
	("Michael Dance 2", "kMichaelDance2"),
	("Michael Dance 3", "kMichaelDance3"),
	("Shan He Gu Ren Dance", "kShanHeGuRenDance"),
	("Gai Ge Chun Feng Dance", "kGaiGeChunFengDance"),
	("Michael Dance 1 + 2", "kMichaelDance1And2"),
)
K1_DANGEROUS_DANCE_CHOICES = (  # big whole-body moves; only reachable through their own command
	("Boxing Style Kick", "kBoxingStyleKick"),
	("Roundhouse Kick", "kRoundhouseKick"),
)
DANCE_COMMANDS = {"dance": K1_DANCE_CHOICES, "dangerous_dance": K1_DANGEROUS_DANCE_CHOICES}
COMMANDS = (
	"status", "topics", "sensor_data", "kick_output",
	"vision", "vision_start", "vision_stop", "diagnostics", "active_diagnostics", "estop",
	"shoot", *DANCE_COMMANDS,
)
RELAY_MAX_REQUEST_BYTES = 1 << 20
MOTOR_TEMP_WARNING_C = float(os.environ.get("NUMOTE_MOTOR_TEMP_WARNING_C", "70"))
MOTOR_TEMP_FAILED_C = float(os.environ.get("NUMOTE_MOTOR_TEMP_FAILED_C", "80"))
JOINT_NAMES = (
	"AAHead_Yaw",
	"Head_Pitch",
	"ALeft_Shoulder_Pitch",
	"Left_Shoulder_Roll",
	"Left_Elbow_Pitch",
	"Left_Elbow_Yaw",
	"ARight_Shoulder_Pitch",
	"Right_Shoulder_Roll",
	"Right_Elbow_Pitch",
	"Right_Elbow_Yaw",
	"Left_Hip_Pitch",
	"Left_Hip_Roll",
	"Left_Hip_Yaw",
	"Left_Knee_Pitch",
	"Left_Ankle_Pitch",
	"Left_Ankle_Roll",
	"Right_Hip_Pitch",
	"Right_Hip_Roll",
	"Right_Hip_Yaw",
	"Right_Knee_Pitch",
	"Right_Ankle_Pitch",
	"Right_Ankle_Roll",
)

latest = [None] * (DETECTIONS_STREAM + 1)  # (sequence, packet) per stream
seq = 0
cond = threading.Condition()
camera_last_sent_at = [0.0] * len(TOPICS)
camera_throttle_lock = threading.Lock()
clients = 0
sdk_lock = threading.Lock()
sdk_client = None
vision_lock = threading.Lock()
vision_client = None
nonce_lock = threading.Lock()
used_nonces = {}
telemetry_lock = threading.Lock()
latest_telemetry = {}
kick_output_lock = threading.Lock()
latest_kick_output = None
relay_stream_lock = threading.Lock()
latest_relay_streams = {}
joint_state_lock = threading.Lock()
latest_joint_state = None
joint_state_subscriber = None
active_diagnostics_stop = threading.Event()
low_state_lock = threading.Lock()
latest_low_state = None
low_state_subscriber = None
battery_state_lock = threading.Lock()
latest_battery_state = None
battery_state_subscriber = None


def to_bgr(msg):
	data = np.frombuffer(msg.data, dtype=np.uint8)
	if msg.encoding == "nv12":
		yuv = data.reshape(msg.height * 3 // 2, msg.step)[:, :msg.width]
		return cv2.cvtColor(yuv, cv2.COLOR_YUV2BGR_NV12)
	channels = 3 if msg.encoding in ("rgb8", "bgr8") else 1
	img = data.reshape(msg.height, msg.step)[:, :msg.width * channels].reshape(msg.height, msg.width, channels)
	return cv2.cvtColor(img, cv2.COLOR_RGB2BGR) if msg.encoding == "rgb8" else img


def on_depth(msg):
	if not clients:
		return
	try:
		if msg.encoding != "mono16":
			raise ValueError(f"unsupported depth encoding {msg.encoding}")
		depth = np.frombuffer(msg.data, dtype=np.uint16).reshape(msg.height, msg.step // 2)[:, :msg.width]
		ok, png = cv2.imencode(".png", np.ascontiguousarray(depth), [cv2.IMWRITE_PNG_COMPRESSION, 1])  # lossless; low level to spare the robot's CPU
	except Exception as e:
		print(f"depth: can't encode {msg.encoding} {msg.width}x{msg.height}: {e}", flush=True)
		return
	if ok:
		store_relay_stream("depth")
		publish(DEPTH_STREAM, png.tobytes())


def store_relay_stream(name):
	with relay_stream_lock:
		latest_relay_streams[name] = time.monotonic()


def publish(stream, payload):
	global seq
	packet = struct.pack("<BI", stream, len(payload)) + payload
	with cond:
		seq += 1
		latest[stream] = (seq, packet)
		cond.notify_all()


def on_image(stream, to_bgr_image):
	def callback(msg):
		if not clients:  # don't spend CPU encoding when nobody is watching
			return
		now = time.monotonic()
		with camera_throttle_lock:
			if now - camera_last_sent_at[stream] < 1.0 / CAMERA_FPS:
				return
			camera_last_sent_at[stream] = now
		try:
			ok, jpeg = cv2.imencode(".jpg", to_bgr_image(msg), [cv2.IMWRITE_JPEG_QUALITY, QUALITY])
		except Exception as e:
			print(f"stream {stream}: can't encode {msg.encoding} {msg.width}x{msg.height}: {e}", flush=True)
			return
		if ok:
			store_relay_stream(("left", "right")[stream])
			publish(stream, jpeg.tobytes())
	return callback


def on_detections(msg):
	if not clients:
		return
	objects = [
		{"label": o.label, "confidence": o.confidence, "box": [o.xmin, o.ymin, o.xmax, o.ymax]}
		for o in msg.detected_objects
	]
	store_relay_stream("detections")
	publish(DETECTIONS_STREAM, json.dumps(objects, separators=(",", ":")).encode())


def serve_client(conn, addr):
	global clients
	sent = [0] * len(latest)
	with cond:
		clients += 1
	print(f"client {addr[0]} connected", flush=True)
	try:
		while True:
			with cond:
				cond.wait_for(lambda: any(f and f[0] > s for f, s in zip(latest, sent)), timeout=5)
				pending = [(cam, f) for cam, (f, s) in enumerate(zip(latest, sent)) if f and f[0] > s]
			for cam, (frame_seq, _) in pending:
				sent[cam] = frame_seq
			# a slow client only ever gets the newest frame per camera, never a backlog
			conn.sendall(b"".join(packet for _, (_, packet) in pending))
	except OSError:
		pass
	finally:
		with cond:
			clients -= 1
		conn.close()
		print(f"client {addr[0]} disconnected", flush=True)


def accept_loop(server):
	while True:
		conn, addr = server.accept()
		conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
		threading.Thread(target=serve_client, args=(conn, addr), daemon=True).start()


def authorize_strong_kick(request):
	if not STRONG_KICK_TOKEN:
		return False, "robot-action relay is not configured"
	command = request.get("command")
	if command not in COMMANDS:
		return False, "unsupported command"

	timestamp = request.get("timestamp")
	nonce = request.get("nonce")
	signature = request.get("signature")
	if type(timestamp) is not int or not isinstance(nonce, str) or not isinstance(signature, str):
		return False, "invalid request"
	if abs(time.time() - timestamp) > 30:
		return False, "request expired"

	signed_data = f"{command}\n{timestamp}\n{nonce}".encode()
	expected = hmac.new(STRONG_KICK_TOKEN.encode(), signed_data, hashlib.sha256).hexdigest()
	if not hmac.compare_digest(signature, expected):
		return False, "invalid signature"

	now = time.time()
	with nonce_lock:
		for used_nonce, used_at in tuple(used_nonces.items()):
			if now - used_at > 60:
				del used_nonces[used_nonce]
		if nonce in used_nonces:
			return False, "request already used"
		used_nonces[nonce] = now
	return True, ""


def get_sdk_client():
	global sdk_client
	if sdk_client is None:
		import booster_robotics_sdk_python as sdk

		sdk.ChannelFactory.Instance().Init(SDK_DOMAIN_ID, SDK_NETWORK_INTERFACE)
		client = sdk.B1LocoClient()
		if SDK_ROBOT_NAME:
			client.InitWithName(SDK_ROBOT_NAME)
		else:
			client.Init()
		if not client.WaitForService(5000):
			raise RuntimeError("Booster SDK locomotion service was not found")
		sdk_client = (sdk, client)
	return sdk_client


def execute_strong_kick():
	with sdk_lock:
		sdk, client = get_sdk_client()
		status = client.SendApiRequest(sdk.LocoApiId.kShoot, "")
		if status != 0:
			raise RuntimeError(f"Booster SDK rejected kShoot (status {status})")


def execute_estop():
	with sdk_lock:
		sdk, client = get_sdk_client()
		client.ChangeMode(sdk.RobotMode.kDamping)
	active_diagnostics_stop.set()


def get_robot_status():
	with sdk_lock:
		_, client = get_sdk_client()
		info = client.GetRobotInfo()
		status = client.GetStatus()
	return {
		"robot": {
			"name": info.name,
			"nickname": info.nickname,
			"version": info.version,
			"model": info.model,
		},
		"locomotion": {
			"mode": str(status.current_mode),
			"body_control": str(status.current_body_control),
			"active_action_count": len(status.current_actions),
		},
	}


def get_topic_inventory(node):
	topics = node.get_topic_names_and_types()
	candidates = [
		{"name": name, "types": types}
		for name, types in sorted(topics)
		if any(hint in f"{name} {' '.join(types)}".lower() for hint in TOPIC_HINTS)
	]
	return {"visible_topic_count": len(topics), "candidate_topics": candidates}


def vector3_json(vector):
	return {"x": vector.x, "y": vector.y, "z": vector.z}


def quaternion_json(quaternion):
	return {"x": quaternion.x, "y": quaternion.y, "z": quaternion.z, "w": quaternion.w}


def store_telemetry(name, values):
	with telemetry_lock:
		latest_telemetry[name] = {"received_at": time.monotonic(), **values}


def on_joint_state(message):
	with joint_state_lock:
		global latest_joint_state
		latest_joint_state = {
			"received_at": time.monotonic(),
			"stamp": {
				"sec": message.header.stamp.sec,
				"nanosec": message.header.stamp.nanosec,
			},
			"frame_id": message.header.frame_id,
			"joints": [
				{
					"name": str(name),
					"position_rad": float(position),
					"velocity_rps": float(velocity),
					"effort_nm": float(effort),
				}
				for name, position, velocity, effort in zip(
					message.name,
					message.position,
					message.velocity,
					message.effort,
				)
			],
		}


def start_joint_state_subscriber():
	global joint_state_subscriber
	try:
		sdk, _ = get_sdk_client()
		joint_state_subscriber = sdk.B1RosJointStateSubscriber(on_joint_state)
		joint_state_subscriber.InitChannel()
		print("joint-state subscriber ready", flush=True)
	except Exception as e:
		joint_state_subscriber = None
		print(f"joint-state subscriber unavailable: {e}", flush=True)


def on_low_state(message):
	with low_state_lock:
		global latest_low_state
		latest_low_state = {
			"received_at": time.monotonic(),
			"motors": [
				{
					"name": JOINT_NAMES[index] if index < len(JOINT_NAMES) else f"motor_{index}",
					"q_rad": float(motor.q),
					"dq_rps": float(motor.dq),
					"ddq_rps2": float(motor.ddq),
					"tau_est_nm": float(motor.tau_est),
					"temperature_c": float(motor.temperature),
					"lost": bool(motor.lost),
					"mode": int(motor.mode),
					"reserve": list(motor.reserve),
				}
				for index, motor in enumerate(message.motor_state_parallel)
			],
		}


def start_low_state_subscriber():
	global low_state_subscriber
	try:
		sdk, _ = get_sdk_client()
		low_state_subscriber = sdk.B1LowStateSubscriber(on_low_state)
		low_state_subscriber.InitChannel()
		print("low-state motor subscriber ready", flush=True)
	except Exception as e:
		low_state_subscriber = None
		print(f"low-state motor subscriber unavailable: {e}", flush=True)


def on_battery_state(message):
	with battery_state_lock:
		global latest_battery_state
		latest_battery_state = {
			"received_at": time.monotonic(),
			"soc_percent": float(message.soc),
			"average_voltage": float(message.average_voltage),
			"voltage": float(message.voltage),
			"current": float(message.current),
		}


def start_battery_state_subscriber():
	global battery_state_subscriber
	try:
		sdk, _ = get_sdk_client()
		battery_state_subscriber = sdk.B1BatteryStateSubscriber(on_battery_state)
		battery_state_subscriber.InitChannel()
		print("battery-state subscriber ready", flush=True)
	except Exception as e:
		battery_state_subscriber = None
		print(f"battery-state subscriber unavailable: {e}", flush=True)


def on_odometry(message):
	pose = message.pose.pose
	store_telemetry("odometry", {
		"frame_id": message.header.frame_id,
		"child_frame_id": message.child_frame_id,
		"position_m": vector3_json(pose.position),
		"orientation_xyzw": quaternion_json(pose.orientation),
	})


def on_imu(message):
	store_telemetry("imu", {
		"frame_id": message.header.frame_id,
		"orientation_xyzw": quaternion_json(message.orientation),
		"angular_velocity_rps": vector3_json(message.angular_velocity),
		"linear_acceleration_mps2": vector3_json(message.linear_acceleration),
	})


def on_head_pose(message):
	pose = message.pose
	store_telemetry("head_pose", {
		"frame_id": message.header.frame_id,
		"position_m": vector3_json(pose.position),
		"orientation_xyzw": quaternion_json(pose.orientation),
	})


def get_sensor_data():
	now = time.monotonic()
	with telemetry_lock:
		return {
			name: (
				{**values, "age_seconds": round(now - values["received_at"], 3)}
				if (values := latest_telemetry.get(name))
				else None
			)
			for name in ("odometry", "imu", "head_pose")
		}


def on_kick_output(message):
	global latest_kick_output
	with kick_output_lock:
		latest_kick_output = {
			"received_at": time.monotonic(),
			"stamp": {"sec": message.header.stamp.sec, "nanosec": message.header.stamp.nanosec},
			"frame_id": message.header.frame_id,
			"ball_relative_m": {"x": message.x, "y": message.y},
			"kick_direction_relative_rad": message.dir,
			"goal_relative_m": {"x": message.goal_x, "y": message.goal_y},
			"robot_theta_to_field_rad": message.robot_theta_to_field,
			"power_range_m": message.power,
		}


def get_kick_output():
	with kick_output_lock:
		if latest_kick_output is None:
			return None
		return {
			**latest_kick_output,
			"age_seconds": round(time.monotonic() - latest_kick_output["received_at"], 3),
		}


def get_joint_state():
	now = time.monotonic()
	with joint_state_lock:
		if latest_joint_state is None:
			return None
		return {
			**latest_joint_state,
			"age_seconds": round(now - latest_joint_state["received_at"], 3),
		}


def get_low_state():
	now = time.monotonic()
	with low_state_lock:
		if latest_low_state is None:
			return None
		return {
			**latest_low_state,
			"age_seconds": round(now - latest_low_state["received_at"], 3),
		}


def get_battery_state():
	now = time.monotonic()
	with battery_state_lock:
		if latest_battery_state is None:
			return None
		return {
			**latest_battery_state,
			"age_seconds": round(now - latest_battery_state["received_at"], 3),
		}


def get_actuator_diagnostics():
	state = get_joint_state()
	low_state = get_low_state()
	if state is None or low_state is None:
		return {
			"status": "failed",
			"message": "No joint-state or low-state motor telemetry received",
			"joint_count": 0,
			"joints": [],
		}
	if state["age_seconds"] > 5.0 or low_state["age_seconds"] > 5.0:
		status = "warning"
		message = "Joint-state or low-state motor telemetry is stale"
	else:
		status = "ok"
		message = f"Receiving telemetry for {len(state['joints'])} joints"

	motors = {motor["name"]: motor for motor in low_state["motors"]}
	joints = []
	for joint in state["joints"]:
		values = (
			joint["position_rad"],
			joint["velocity_rps"],
			joint["effort_nm"],
		)
		joint_status = "ok" if all(np.isfinite(value) for value in values) else "failed"
		motor = motors.get(joint["name"])
		motor_fields = {}
		if motor:
			motor_values = (
				motor["q_rad"],
				motor["dq_rps"],
				motor["ddq_rps2"],
				motor["tau_est_nm"],
				motor["temperature_c"],
			)
			motor_status = "failed" if motor["lost"] or not all(np.isfinite(value) for value in motor_values) else "ok"
			if motor_status == "ok" and motor["temperature_c"] >= MOTOR_TEMP_FAILED_C:
				motor_status = "failed"
			elif motor_status == "ok" and motor["temperature_c"] >= MOTOR_TEMP_WARNING_C:
				motor_status = "warning"
			motor_fields = {**motor, "status": motor_status}
			if motor_status == "failed":
				joint_status = "failed"
			elif motor_status == "warning" and joint_status == "ok":
				joint_status = "warning"
		joints.append({
			**joint,
			"status": joint_status,
			"motor": motor_fields or None,
		})
	if any(joint["status"] == "failed" for joint in joints):
		status = "failed"
		message = "One or more joints reported lost communication or invalid telemetry"
	elif any(joint["status"] == "warning" for joint in joints):
		status = "warning"
		message = "One or more joints reported warnings"

	return {
		"status": status,
		"message": message,
		"age_seconds": state["age_seconds"],
		"frame_id": state["frame_id"],
		"stamp": state["stamp"],
		"low_state_age_seconds": low_state["age_seconds"],
		"joint_count": len(joints),
		"joints": joints,
	}


def check_status(ok, ok_message, failed_message):
	return {
		"status": "ok" if ok else "failed",
		"message": ok_message if ok else failed_message,
	}


def get_diagnostics(node):
	now = time.monotonic()
	issues = []

	try:
		robot_status = get_robot_status()
		robot_check = {"status": "ok", "message": "Booster locomotion SDK responded", "details": robot_status}
	except Exception as e:
		robot_status = None
		robot_check = {"status": "failed", "message": f"Booster locomotion SDK unavailable: {e}"}
		issues.append("Booster locomotion SDK unavailable")

	try:
		topic_inventory = get_topic_inventory(node)
		topic_check = {
			"status": "ok",
			"message": f"{len(topic_inventory['candidate_topics'])} candidate sensor topics visible",
			"details": topic_inventory,
		}
	except Exception as e:
		topic_check = {"status": "failed", "message": f"ROS topic inventory failed: {e}"}
		issues.append("ROS topic inventory failed")

	sensor_data = get_sensor_data()
	sensor_checks = {}
	for name, values in sensor_data.items():
		if values is None:
			sensor_checks[name] = {"status": "failed", "message": "No telemetry received"}
			issues.append(f"{name} telemetry has not been received")
		elif values["age_seconds"] > 5.0:
			sensor_checks[name] = {
				"status": "warning",
				"message": f"Telemetry is stale ({values['age_seconds']} s old)",
				"details": values,
			}
			issues.append(f"{name} telemetry is stale")
		else:
			sensor_checks[name] = {
				"status": "ok",
				"message": f"Telemetry received {values['age_seconds']} s ago",
				"details": values,
			}

	with relay_stream_lock:
		stream_values = {
			name: round(now - received_at, 3)
			for name, received_at in latest_relay_streams.items()
		}
	stream_checks = {}
	for name in ("left", "right"):
		age = stream_values.get(name)
		if age is None:
			stream_checks[name] = {"status": "failed", "message": "No frames received"}
			issues.append(f"{name} stream has not produced data")
		elif age > 5.0:
			stream_checks[name] = {"status": "warning", "message": f"Stream is stale ({age} s old)", "age_seconds": age}
			issues.append(f"{name} stream is stale")
		else:
			clamped_age = max(0.0, age)
			stream_checks[name] = {"status": "ok", "message": f"Receiving frames ({clamped_age} s since last frame)", "age_seconds": clamped_age}

	relay_check = (
		check_status(
			any(name in latest_relay_streams for name in ("left", "right")),
			"Authenticated relay is producing streamed data",
			"No relay stream data has been received",
		)
	)
	actuator_check = get_actuator_diagnostics()
	if actuator_check["status"] == "failed":
		issues.append("Actuator joint telemetry is unavailable or invalid")
	elif actuator_check["status"] == "warning":
		issues.append("Actuator joint telemetry is stale")

	battery_state = get_battery_state()
	if battery_state is None:
		battery_check = {"status": "warning", "message": "No battery-state telemetry received"}
	elif battery_state["age_seconds"] > 5.0:
		battery_check = {"status": "warning", "message": "Battery-state telemetry is stale", "details": battery_state}
	elif battery_state["soc_percent"] < 15:
		battery_check = {"status": "failed", "message": f"Battery critically low ({battery_state['soc_percent']:.0f}%)", "details": battery_state}
	elif battery_state["soc_percent"] < 30:
		battery_check = {"status": "warning", "message": f"Battery low ({battery_state['soc_percent']:.0f}%)", "details": battery_state}
	else:
		battery_check = {"status": "ok", "message": f"Battery at {battery_state['soc_percent']:.0f}%", "details": battery_state}
	if battery_check["status"] == "failed":
		issues.append("Battery critically low")
	elif battery_check["status"] == "warning":
		issues.append("Battery telemetry is unavailable, stale, or low")

	check_sections = (
		robot_check,
		topic_check,
		relay_check,
		*sensor_checks.values(),
		*stream_checks.values(),
		actuator_check,
		battery_check,
	)
	statuses = [check["status"] for check in check_sections]
	overall = "failed" if "failed" in statuses else "warning" if "warning" in statuses or "unavailable" in statuses else "ok"

	return {
		"timestamp": datetime.now(timezone.utc).isoformat(),
		"overall_status": overall,
		"robot": robot_check,
		"topics": topic_check,
		"relay": relay_check,
		"sensors": sensor_checks,
		"streams": stream_checks,
		"actuators": actuator_check,
		"battery": battery_check,
		"issues": list(dict.fromkeys(issues)),
	}


def get_vision_client():
	global vision_client
	sdk, _ = get_sdk_client()
	with vision_lock:
		if vision_client is None:
			vision_client = sdk.VisionClient()
			if SDK_ROBOT_NAME:
				vision_client.InitWithName(SDK_ROBOT_NAME)
			else:
				vision_client.Init()
		return vision_client


def set_vision_service(active):
	client = get_vision_client()
	with vision_lock:
		if active:
			client.StartVisionService(True, True, False)
		else:
			client.StopVisionService()


def get_vision_detections():
	client = get_vision_client()
	with vision_lock:
		detections = client.GetDetectionObject()
		return [
			{
				"tag": str(detection.tag),
				"confidence": float(detection.conf),
				"bbox": [
					float(detection.xmin),
					float(detection.ymin),
					float(detection.xmax),
					float(detection.ymax),
				],
				"position": str(detection.position) if detection.position else None,
				"rgb_mean": str(detection.rgb_mean) if detection.rgb_mean else None,
			}
			for detection in detections
		]


def execute_random_dance(choices):
	dance_name, dance_enum_name = random.choice(choices)
	print(f"dance selected: {dance_name} ({dance_enum_name})", flush=True)
	with sdk_lock:
		sdk, client = get_sdk_client()
		dance_id = int(getattr(sdk.WholeBodyDanceId, dance_enum_name))
		params = json.dumps({"dance_id": dance_id}, separators=(",", ":"))
		status = client.SendApiRequest(sdk.LocoApiId.kWholeBodyDance, params)
		if status != 0:
			raise RuntimeError(f"Booster SDK rejected {dance_name} (status {status})")
	return dance_name


def execute_active_diagnostics():
	active_diagnostics_stop.clear()
	before = get_joint_state()
	original_mode = None
	try:
		with sdk_lock:
			sdk, client = get_sdk_client()
			original_status = client.GetStatus()
			original_mode = original_status.current_mode
			if original_mode != sdk.RobotMode.kWalking:
				client.ChangeMode(sdk.RobotMode.kWalking)
				time.sleep(1.0)
			client.RotateHead(0.0, 0.0)
		for _ in range(4):
			if active_diagnostics_stop.is_set():
				break
			time.sleep(0.25)
		if not active_diagnostics_stop.is_set():
			with sdk_lock:
				_, client = get_sdk_client()
				client.RotateHead(0.0, 0.35)
		for _ in range(8):
			if active_diagnostics_stop.is_set():
				break
			time.sleep(0.25)
		if not active_diagnostics_stop.is_set():
			with sdk_lock:
				_, client = get_sdk_client()
				client.RotateHead(0.0, -0.35)
		for _ in range(8):
			if active_diagnostics_stop.is_set():
				break
			time.sleep(0.25)
		with sdk_lock:
			_, client = get_sdk_client()
			client.RotateHead(0.0, 0.0)
	except Exception as e:
		try:
			with sdk_lock:
				sdk, client = get_sdk_client()
				client.RotateHead(0.0, 0.0)
				if original_mode is not None and not active_diagnostics_stop.is_set():
					client.ChangeMode(original_mode)
		except Exception:
			pass
		return {
			"success": False,
			"error": f"Head actuator test failed: {e}",
			"before": before,
		}

	if active_diagnostics_stop.is_set():
		return {
			"success": False,
			"error": "Active diagnostics stopped by E-STOP",
			"before": before,
		}
	time.sleep(0.5)
	if original_mode is not None:
		try:
			with sdk_lock:
				sdk, client = get_sdk_client()
				client.ChangeMode(original_mode)
		except Exception as e:
			return {
				"success": False,
				"error": f"Active head test completed but restoring mode failed: {e}",
				"before": before,
				"after": get_joint_state(),
			}
	return {
		"success": True,
		"message": "Head yaw actuator completed a bounded low-speed sweep",
		"before": before,
		"after": get_joint_state(),
	}


def serve_command_client(conn, addr, node):
	with conn:
		conn.settimeout(30)
		try:
			with conn.makefile("rb") as stream:
				line = stream.readline(RELAY_MAX_REQUEST_BYTES)
			if not line or len(line) > RELAY_MAX_REQUEST_BYTES:
				raise ValueError("invalid request size")
			request = json.loads(line)
			if not isinstance(request, dict):
				raise ValueError("invalid request")
			authorized, error = authorize_strong_kick(request)
			if not authorized:
				raise PermissionError(error)
			command = request["command"]
			if command == "status":
				response = {"success": True, **get_robot_status()}
			elif command == "topics":
				response = {"success": True, **get_topic_inventory(node)}
			elif command == "sensor_data":
				response = {"success": True, "sensor_data": get_sensor_data()}
			elif command == "kick_output":
				response = {"success": True, "kick_output": get_kick_output()}
			elif command == "diagnostics":
				response = {"success": True, "diagnostics": get_diagnostics(node)}
			elif command == "active_diagnostics":
				response = execute_active_diagnostics()
			elif command == "estop":
				execute_estop()
				response = {"success": True, "message": "Robot changed to damping mode"}
			elif command == "vision":
				response = {"success": True, "detections": get_vision_detections()}
			elif command == "vision_start":
				set_vision_service(True)
				response = {"success": True, "message": "vision start request sent"}
			elif command == "vision_stop":
				set_vision_service(False)
				response = {"success": True, "message": "vision stop request sent"}
			elif command == "shoot":
				execute_strong_kick()
				response = {"success": True}
			elif command in DANCE_COMMANDS:
				dance_name = execute_random_dance(DANCE_COMMANDS[command])
				response = {"success": True, "dance": dance_name}
			else:
				raise ValueError("unsupported command")
			print(f"{command} accepted from {addr[0]}", flush=True)
		except Exception as e:
			response = {"success": False, "error": str(e)}
			print(f"robot-action request from {addr[0]} failed: {e}", flush=True)
		conn.sendall(json.dumps(response, separators=(",", ":")).encode() + b"\n")


def accept_command_loop(server, node):
	while True:
		conn, addr = server.accept()
		threading.Thread(target=serve_command_client, args=(conn, addr, node), daemon=True).start()


def report_started():
	"""Tell the NUmote host that launched this bridge that its ports are open. No-op when started by hand."""
	address = os.environ.get("NUMOTE_BRIDGE_REPORT_ADDR")
	if not address:
		return
	host, _, port = address.rpartition(":")
	try:
		with socket.create_connection((host, int(port)), timeout=5) as conn:
			conn.sendall(os.environ.get("NUMOTE_BRIDGE_REPORT_NONCE", "").encode() + b"\n")
		print(f"reported start to host {host}", flush=True)
	except (OSError, ValueError) as e:
		print(f"could not report start to host {address}: {e}", flush=True)


def main():
	rclpy.init()
	node = rclpy.create_node("numote_camera_relay")
	for cam, topic in enumerate(TOPICS):
		node.create_subscription(Image, topic, on_image(cam, to_bgr), qos_profile_sensor_data)
	node.create_subscription(Image, DEPTH_TOPIC, on_depth, qos_profile_sensor_data)
	node.create_subscription(Odometry, ODOMETRY_TOPIC, on_odometry, qos_profile_sensor_data)
	node.create_subscription(Imu, IMU_TOPIC, on_imu, qos_profile_sensor_data)
	node.create_subscription(PoseStamped, HEAD_POSE_TOPIC, on_head_pose, qos_profile_sensor_data)
	threading.Thread(target=start_joint_state_subscriber, daemon=True).start()
	threading.Thread(target=start_low_state_subscriber, daemon=True).start()
	threading.Thread(target=start_battery_state_subscriber, daemon=True).start()

	server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
	server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
	server.bind(("0.0.0.0", PORT))
	server.listen()
	threading.Thread(target=accept_loop, args=(server,), daemon=True).start()
	print(
		f"camera relay on port {PORT} at {CAMERA_FPS:g} FPS, JPEG quality {QUALITY}: "
		f"{', '.join((*TOPICS, DEPTH_TOPIC))}",
		flush=True,
	)
	if STRONG_KICK_TOKEN:
		kick_server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
		kick_server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
		try:
			kick_server.bind(("0.0.0.0", STRONG_KICK_PORT))
			kick_server.listen()
			threading.Thread(target=accept_command_loop, args=(kick_server, node), daemon=True).start()
			print(f"authenticated robot-action relay on port {STRONG_KICK_PORT}", flush=True)
		except OSError as e:
			kick_server.close()
			print(f"strong-kick relay unavailable: {e}", flush=True)
	else:
		print("robot-action relay disabled: set NUMOTE_STRONG_KICK_TOKEN", flush=True)
	threading.Thread(target=report_started, daemon=True).start()  # in a thread so an unreachable host can't delay frames
	try:
		rclpy.spin(node)
	except KeyboardInterrupt:
		pass


if __name__ == "__main__":
	main()