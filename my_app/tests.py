from datetime import timedelta
from concurrent.futures import ThreadPoolExecutor
import threading
from unittest.mock import patch

import requests
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone
from socketio.exceptions import BadNamespaceError

from honeycomb.socket_client import SocketBroker
from my_app.models import PressureMeasurement
from my_app.views import _run_pressure_measure_async


class PressureMeasurementApiTests(TestCase):
    def post_pressure(self, payload):
        return self.client.post(
            reverse("esfigmo"),
            data=payload,
            content_type="application/json",
        )

    @patch("my_app.views.threading.Thread")
    def test_start_persists_pending_measurement_before_starting_thread(self, thread):
        response = self.post_pressure({"channel": "34", "step": "start"})

        self.assertEqual(response.status_code, 202)
        body = response.json()
        measurement = PressureMeasurement.objects.get(pk=body["run_id"])
        self.assertEqual(measurement.cabin, "34")
        self.assertEqual(measurement.status, PressureMeasurement.Status.PENDING)
        thread.return_value.start.assert_called_once_with()

    @patch("my_app.views.threading.Thread")
    def test_start_normalizes_numeric_channel_for_background_broker(self, thread):
        response = self.post_pressure({"channel": 34, "step": "start"})

        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()["channel"], "34")
        self.assertEqual(thread.call_args.kwargs["args"][0], "34")

    def test_result_returns_latest_pending_measurement(self):
        measurement = PressureMeasurement.objects.create(cabin="34")

        response = self.post_pressure({"channel": "34", "step": "result"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "result": True,
                "status": "pending",
                "channel": "34",
                "run_id": str(measurement.pk),
            },
        )

    def test_result_returns_completed_measurement(self):
        measurement = PressureMeasurement.objects.create(
            cabin="34",
            status=PressureMeasurement.Status.DONE,
            data={"sis": 120, "dias": 80, "map": 93, "bpm": 70},
        )

        response = self.post_pressure(
            {"channel": "34", "step": "result", "run_id": str(measurement.pk)}
        )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body, {
            "result": True,
            "status": "done",
            "channel": "34",
            "data": {"sis": 120, "dias": 80, "map": 93, "bpm": 70},
            "run_id": str(measurement.pk),
            "error": None,
        })

    def test_result_does_not_return_measurements_older_than_ttl(self):
        measurement = PressureMeasurement.objects.create(cabin="34")
        PressureMeasurement.objects.filter(pk=measurement.pk).update(
            created_at=timezone.now() - timedelta(minutes=11)
        )

        response = self.post_pressure({"channel": "34", "step": "result"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "no-active-run")

    def test_result_rejects_invalid_run_id(self):
        response = self.post_pressure(
            {"channel": "34", "step": "result", "run_id": "invalid"}
        )

        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.json()["result"])


class PressureMeasurementWorkerTests(TestCase):
    @patch("my_app.views.broker.publish_and_wait")
    def test_worker_persists_completed_readings(self, publish_and_wait):
        measurement = PressureMeasurement.objects.create(cabin="34")

        def receive_readings(**kwargs):
            predicate = kwargs["predicate"]
            for vital_sign, value in (
                ("sis", 120),
                ("dias", 80),
                ("map", 93),
                ("bpm", 70),
            ):
                predicate({"vs": vital_sign, "valor": value})
            return {"channel": "34", "message": {}}

        publish_and_wait.side_effect = receive_readings

        _run_pressure_measure_async("34", str(measurement.pk))

        measurement.refresh_from_db()
        self.assertEqual(measurement.status, PressureMeasurement.Status.DONE)
        self.assertEqual(
            measurement.data,
            {"sis": 120, "dias": 80, "map": 93, "bpm": 70},
        )

    @patch("my_app.views.broker.publish_and_wait", return_value=None)
    def test_worker_persists_timeout(self, publish_and_wait):
        measurement = PressureMeasurement.objects.create(cabin="34")

        _run_pressure_measure_async("34", str(measurement.pk))

        measurement.refresh_from_db()
        self.assertEqual(measurement.status, PressureMeasurement.Status.TIMEOUT)

        response = self.client.post(
            reverse("esfigmo"),
            data={"channel": "34", "step": "result", "run_id": str(measurement.pk)},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            "result": True,
            "status": "timeout",
            "channel": "34",
            "data": None,
            "run_id": str(measurement.pk),
            "error": None,
        })

    @patch("my_app.views.broker.publish_and_wait", side_effect=TimeoutError("offline"))
    def test_worker_persists_connection_error_for_result_polling(self, publish_and_wait):
        measurement = PressureMeasurement.objects.create(cabin="34")

        _run_pressure_measure_async("34", str(measurement.pk))

        response = self.client.post(
            reverse("esfigmo"),
            data={"channel": "34", "step": "result", "run_id": str(measurement.pk)},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "error")
        self.assertEqual(response.json()["error"], "offline")
        self.assertIsNone(response.json()["data"])
        self.assertNotIn("message", response.json())


class FakeSocketClient:
    connected = True

    def __init__(self, incoming=(), event_name="message"):
        self.handlers = {"/": {}}
        self.incoming = incoming
        self.event_name = event_name
        self.emitted = []

    def on(self, event_name, handler):
        self.handlers["/"][event_name] = handler

    def emit(self, event_name, payload):
        self.emitted.append((event_name, payload))
        if event_name == "publish":
            for message in self.incoming:
                self.handlers["/"][self.event_name](message)


class TemperatureApiTests(SimpleTestCase):
    def post_temperature(self, payload):
        return self.client.post(
            reverse("temperature"), data=payload, content_type="application/json",
        )

    def test_returns_temperature_received_through_real_broker(self):
        reading = {"vs": "tmp", "valor": 36.5}
        for event_name in ("message", "34"):
            for payload in (
                reading,
                {"channel": "34", "message": reading},
                {"message": reading},
                {"channel": "34", "message": {"message": reading}},
            ):
                with self.subTest(event_name=event_name, payload=payload):
                    socket_client = FakeSocketClient([payload], event_name=event_name)
                    broker = SocketBroker()
                    broker._sio = socket_client
                    with (
                        patch("my_app.views.broker", broker),
                        patch("my_app.views.SOCKET_RESPONSE_TIMEOUT_SECONDS", 0.01),
                    ):
                        response = self.post_temperature({"channel": "34"})

                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.json(), {
                        "result": True, "channel": "34", "data": {"message": reading},
                    })
                    self.assertEqual(socket_client.emitted[-1], (
                        "publish",
                        {"channel": "34-cmd", "message": {
                            "type": "command", "vital-sign": "temperature",
                        }},
                    ))
                    self.assertEqual(socket_client.handlers["/"], {})

    def test_ignores_other_channels_and_other_vital_signs(self):
        reading = {"vs": "tmp", "valor": 36.5}
        broker = SocketBroker()
        broker._sio = FakeSocketClient([
            {"channel": "35", "message": {"vs": "tmp", "valor": 35.0}},
            {"vs": "bpm", "valor": 70},
            reading,
        ])
        with patch("my_app.views.broker", broker):
            response = self.post_temperature({"channel": 34})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["data"], {"message": reading})
        self.assertEqual(response.json()["channel"], "34")

    def test_missing_reading_returns_json_timeout(self):
        broker = SocketBroker()
        broker._sio = FakeSocketClient()
        with (
            patch("my_app.views.broker", broker),
            patch("my_app.views.SOCKET_RESPONSE_TIMEOUT_SECONDS", 0.01),
        ):
            response = self.post_temperature({"channel": "34"})

        self.assertEqual(response.status_code, 504)
        self.assertEqual(response.json(), {
            "result": False,
            "error": "Timeout esperando respuesta de la cabina",
            "channel": "34",
        })
        self.assertEqual(broker._sio.handlers["/"], {})

    def test_socket_failures_return_json_service_unavailable(self):
        for error in (
            RuntimeError("connect failed"), TimeoutError("connect timeout"),
            BadNamespaceError("disconnected"),
        ):
            with self.subTest(error=error), patch(
                "my_app.views.broker.publish_and_wait", side_effect=error,
            ), self.assertLogs("my_app.views", level="ERROR"):
                response = self.post_temperature({"channel": "34"})

            self.assertEqual(response.status_code, 503)
            self.assertFalse(response.json()["result"])
            self.assertEqual(response.json()["channel"], "34")

    @patch("my_app.views.broker.publish_and_wait")
    def test_invalid_requests_do_not_send_commands(self, publish_and_wait):
        for payload in ({}, [], None, {"channel": []}, {"channel": True}, {"channel": " "}):
            with self.subTest(payload=payload):
                response = self.post_temperature(payload)
                self.assertEqual(response.status_code, 400)
        response = self.client.post(
            reverse("temperature"), data="{", content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        publish_and_wait.assert_not_called()


class SocketBrokerConnectionTests(SimpleTestCase):
    def test_slow_connection_is_bounded_and_shared_without_publishing(self):
        broker = SocketBroker()
        release_connection = threading.Event()
        client = FakeSocketClient()

        def slow_connect():
            release_connection.wait(1)
            broker._sio = client
            return client

        with patch.object(broker, "_connect_client", side_effect=slow_connect) as connect:
            try:
                for _ in range(2):
                    with self.assertRaises(TimeoutError):
                        broker.publish_and_wait(
                            "34", "34-cmd", {"vital-sign": "temperature"},
                            connect_timeout=0.01,
                        )
                connect.assert_called_once_with()
                self.assertEqual(client.emitted, [])
            finally:
                release_connection.set()
                self.assertTrue(broker._connection_attempt[0].wait(1))

            self.assertIs(broker._ensure_client(timeout=0.01), client)
            connect.assert_called_once_with()

    def test_failed_connection_is_reported_to_caller(self):
        broker = SocketBroker()
        with patch.object(broker, "_connect_client", side_effect=RuntimeError("offline")):
            with self.assertRaisesRegex(RuntimeError, "offline"):
                broker._ensure_client(timeout=1)

    def test_publish_failure_removes_response_handlers(self):
        broker = SocketBroker()
        broker._sio = FakeSocketClient()
        with patch.object(broker._sio, "emit", side_effect=BadNamespaceError("offline")):
            with self.assertRaises(BadNamespaceError):
                broker.publish_and_wait("34", "34-cmd", {})

        self.assertEqual(broker._sio.handlers["/"], {})


CABIN_ENDPOINTS = (
    "height", "weight", "esfigmo", "oxygen", "temperature", "stethoscope",
    "activate-emergency", "deactivate-emergency", "take-call",
    "end-call", "get-devices", "switch-derm-camera", "open-door", "close-door",
    "turn-on-light", "turn-off-light", "turn-on-ventilation", "turn-off-ventilation",
)


class CabinApiTests(SimpleTestCase):
    def post_cabin(self, endpoint, payload=None):
        return self.client.post(
            reverse(endpoint), data=payload or {"channel": "34"},
            content_type="application/json",
        )

    def test_single_readings_accept_flat_and_enveloped_messages(self):
        for endpoint, vital_sign, value in (
            ("height", "height", 170), ("weight", "Weight", 70),
            ("weight", "weight", 70),
        ):
            reading = {"vs": vital_sign, "valor": value}
            for payload in (
                reading,
                {"channel": "34", "message": reading},
                {"message": reading},
                {"channel": "34", "message": {"message": reading}},
            ):
                with self.subTest(endpoint=endpoint, payload=payload):
                    broker = SocketBroker()
                    broker._sio = FakeSocketClient([payload])
                    with (
                        patch("my_app.views.broker", broker),
                        patch("my_app.views.SOCKET_RESPONSE_TIMEOUT_SECONDS", 0.01),
                    ):
                        response = self.post_cabin(endpoint)
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.json(), {
                        "result": True, "channel": "34", "data": {"message": reading},
                    })

    def test_single_readings_preserve_historical_message_and_metadata(self):
        # b2b4b32 returned the complete inner object as data when already wrapped.
        for endpoint, sign, value in (
            ("height", "height", 170), ("weight", "Weight", 70),
            ("temperature", "tmp", 36.5),
        ):
            with self.subTest(endpoint=endpoint):
                data = {"message": {"vs": sign, "valor": value}, "device_id": "sensor-1"}
                broker = SocketBroker()
                broker._sio = FakeSocketClient([{"channel": "34", "message": data}])
                with (
                    patch("my_app.views.broker", broker),
                    patch("my_app.views.SOCKET_RESPONSE_TIMEOUT_SECONDS", 0.01),
                ):
                    response = self.post_cabin(endpoint)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), {
                    "result": True, "channel": "34", "data": data,
                })

    def test_oxygen_aggregates_both_readings(self):
        broker = SocketBroker()
        broker._sio = FakeSocketClient([
            {"channel": "99", "message": {"vs": "SpO2", "valor": 10}},
            {"channel": "34", "message": {"vs": "SpO2", "valor": 98}},
            {"vs": "tmp", "valor": 36.5},
            {"vs": "bpm", "valor": 70},
        ])
        with patch("my_app.views.broker", broker):
            response = self.post_cabin("oxygen")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            "result": True, "channel": "34", "data": {"SpO2": 98, "bpm": 70},
        })

    def test_all_synchronous_measurements_return_json_on_timeout(self):
        for endpoint in ("height", "weight", "oxygen", "temperature", "get-devices"):
            with self.subTest(endpoint=endpoint):
                broker = SocketBroker()
                broker._sio = FakeSocketClient()
                with (
                    patch("my_app.views.broker", broker),
                    patch("my_app.views.SOCKET_RESPONSE_TIMEOUT_SECONDS", 0.01),
                    patch("my_app.views.DEVICE_RESPONSE_TIMEOUT_SECONDS", 0.01),
                ):
                    response = self.post_cabin(endpoint)
                self.assertEqual(response.status_code, 408 if endpoint == "get-devices" else 504)
                self.assertFalse(response.json()["result"])
                if endpoint == "get-devices":
                    self.assertEqual(response.json(), {
                        "result": False, "status": "timeout", "channel": "34",
                        "data": None,
                    })
                self.assertEqual(broker._sio.handlers["/"], {})

    def test_devices_accept_dict_and_serialized_readings(self):
        readings = {name: True for name in ("esfigmo", "oximetro", "peso", "temperatura", "altura")}
        for serialized in (False, True):
            with self.subTest(serialized=serialized):
                messages = [{"dv": name, "valor": value} for name, value in readings.items()]
                if serialized:
                    messages = [str(message) for message in messages]
                broker = SocketBroker()
                broker._sio = FakeSocketClient(messages)
                with (
                    patch("my_app.views.broker", broker),
                    patch("my_app.views.DEVICE_RESPONSE_TIMEOUT_SECONDS", 0.01),
                ):
                    response = self.post_cabin("get-devices")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), {
                    "result": True, "status": "done", "channel": "34",
                    "data": readings,
                })

    def test_devices_preserve_partial_readings_on_timeout(self):
        broker = SocketBroker()
        broker._sio = FakeSocketClient([{"dv": "altura", "valor": True}])
        with (
            patch("my_app.views.broker", broker),
            patch("my_app.views.DEVICE_RESPONSE_TIMEOUT_SECONDS", 0.01),
        ):
            response = self.post_cabin("get-devices")
        self.assertEqual(response.status_code, 408)
        self.assertEqual(response.json(), {
            "result": False, "status": "timeout", "channel": "34",
            "data": {"altura": True},
        })

    def test_connection_failure_returns_json_for_every_synchronous_cabin_endpoint(self):
        for endpoint in CABIN_ENDPOINTS:
            if endpoint == "esfigmo":
                continue  # Pressure connects in its background worker.
            with self.subTest(endpoint=endpoint):
                broker = SocketBroker()
                with (
                    patch("my_app.views.broker", broker),
                    patch("honeycomb.socket.broker", broker),
                    patch.object(broker, "_connect_client", side_effect=RuntimeError("offline")),
                    patch("my_app.views._get_latest_call_id", return_value=123),
                    self.assertLogs("my_app.views", level="ERROR"),
                ):
                    response = self.post_cabin(endpoint)
                self.assertEqual(response.status_code, 503)
                self.assertFalse(response.json()["result"])
                self.assertEqual(response.json()["channel"], "34")

    def test_command_endpoints_preserve_published_messages(self):
        commands = {
            "stethoscope": [("34-cmd", {"type": "command", "vital-sign": "mic"})],
            "patient-exit": [],
            "activate-emergency": [("34-cmd", {"type": "command", "vital-sign": "e-stop"})],
            "deactivate-emergency": [("34-cmd", {"type": "command", "vital-sign": "N-e-stop"})],
            "take-call": [("34-cmd", {
                "type": "doctor-take-call", "status": "answered", "id": 123,
                "assistant-id": "None", "cabin-id": "34",
            })],
            "end-call": [
                ("34-cmd", {"type": "navigation", "screen": "end-screen"}),
                ("34-cmd", {"type": "command", "vital-sign": "close"}),
            ],
            "switch-derm-camera": [("34", {"type": "command", "vital-sign": "derm-camera"})],
        }
        for endpoint, sign in (
            ("open-door", "chapaOff"), ("close-door", "chapaOn"),
            ("turn-on-light", "LightsOn"), ("turn-off-light", "LightsOff"),
            ("turn-on-ventilation", "VentOn"), ("turn-off-ventilation", "VentOff"),
        ):
            commands[endpoint] = [("34-cmd", {"type": "command", "vital-sign": sign})]

        for endpoint, expected in commands.items():
            with self.subTest(endpoint=endpoint):
                broker = SocketBroker()
                broker._sio = FakeSocketClient()
                with (
                    patch("honeycomb.socket.broker", broker),
                    patch("my_app.views._get_latest_call_id", return_value=123),
                ):
                    response = self.post_cabin(endpoint, {"channel": 34})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), {"result": True})
                self.assertEqual(broker._sio.emitted, [
                    ("publish", {"channel": channel, "message": message})
                    for channel, message in expected
                ])

    def test_invalid_channel_and_malformed_json_are_rejected_on_all_cabin_endpoints(self):
        for endpoint in CABIN_ENDPOINTS:
            for payload in ("{", "[]", '{"channel": true}', '{"channel": " "}'):
                with self.subTest(endpoint=endpoint, payload=payload):
                    response = self.client.post(
                        reverse(endpoint), data=payload, content_type="application/json",
                    )
                    self.assertEqual(response.status_code, 400)
                    self.assertFalse(response.json()["result"])

    def test_options_preflight_does_not_require_channel(self):
        for endpoint in CABIN_ENDPOINTS:
            with self.subTest(endpoint=endpoint):
                self.assertEqual(self.client.options(reverse(endpoint)).status_code, 200)

    @patch("my_app.views.requests.get", side_effect=requests.Timeout("slow upstream"))
    @patch("my_app.views.send_socket_message")
    def test_take_call_reports_upstream_timeout_without_sending_command(self, send, get):
        response = self.post_cabin("take-call", {"channel": "cabin-34"})
        self.assertEqual(response.status_code, 502)
        self.assertFalse(response.json()["result"])
        send.assert_not_called()

    @patch("my_app.views.libhoney.new_event")
    def test_send_data_enqueues_telemetry_and_returns_payload(self, new_event):
        payload = {"source": "test"}
        response = self.post_cabin("send-data", payload)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"result": True, "message": payload})
        new_event.return_value.add.assert_called_once_with(payload)
        new_event.return_value.send.assert_called_once_with()


class SocketBrokerConcurrencyTests(SimpleTestCase):
    def test_parallel_waits_keep_each_others_listeners_until_finished(self):
        for second_channel in ("34", "35"):
            with self.subTest(second_channel=second_channel):
                broker = SocketBroker()
                client = FakeSocketClient()
                broker._sio = client
                published = {sign: threading.Event() for sign in ("height", "weight")}

                def emit(event_name, payload):
                    if event_name == "publish":
                        published[payload["message"]["vital-sign"]].set()

                def measure(channel, sign):
                    return broker.publish_and_wait(
                        channel, f"{channel}-cmd", {"vital-sign": sign},
                        predicate=lambda reading: reading.get("vs") == sign,
                        timeout=2,
                    )

                with patch.object(client, "emit", side_effect=emit), ThreadPoolExecutor(2) as executor:
                    first = executor.submit(measure, "34", "height")
                    second = executor.submit(measure, second_channel, "weight")
                    self.assertTrue(published["height"].wait(1))
                    self.assertTrue(published["weight"].wait(1))
                    client.handlers["/"]["message"]({
                        "channel": "34", "message": {"vs": "height", "valor": 170},
                    })
                    self.assertEqual(first.result(timeout=1)["message"]["valor"], 170)
                    self.assertIn("message", client.handlers["/"])
                    client.handlers["/"]["message"]({
                        "channel": "99", "message": {"vs": "weight", "valor": 10},
                    })
                    self.assertFalse(second.done())
                    client.handlers["/"][second_channel]({"vs": "weight", "valor": 70})
                    self.assertEqual(second.result(timeout=1)["message"]["valor"], 70)
                self.assertEqual(client.handlers["/"], {})
                self.assertEqual(broker._listeners, {})
