from datetime import timedelta
import threading
from unittest.mock import patch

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
        self.assertTrue(body["result"])
        self.assertEqual(body["status"], "done")
        self.assertEqual(body["data"]["sis"], 120)
        self.assertEqual(body["run_id"], str(measurement.pk))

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
            for payload in (reading, {"channel": "34", "message": reading}):
                with self.subTest(event_name=event_name, payload=payload):
                    socket_client = FakeSocketClient([payload], event_name=event_name)
                    broker = SocketBroker()
                    broker._sio = socket_client
                    with (
                        patch("my_app.views.broker", broker),
                        patch("my_app.views.TEMPERATURE_RESPONSE_TIMEOUT_SECONDS", 0.01),
                    ):
                        response = self.post_temperature({"channel": "34"})

                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.json(), {
                        "result": True, "channel": "34", "data": reading,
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
        self.assertEqual(response.json()["data"], reading)
        self.assertEqual(response.json()["channel"], "34")

    def test_missing_reading_returns_json_timeout(self):
        broker = SocketBroker()
        broker._sio = FakeSocketClient()
        with (
            patch("my_app.views.broker", broker),
            patch("my_app.views.TEMPERATURE_RESPONSE_TIMEOUT_SECONDS", 0.01),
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
