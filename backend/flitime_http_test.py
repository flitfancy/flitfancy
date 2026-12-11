"""Exercise the authenticated FlitFancy routes and Flitime wire protocol."""

import http.client
import json
import tempfile
import threading
import time
from contextlib import closing, contextmanager
from dataclasses import fields
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from flitfancy_flitime import FlitimeService, local_day, WEATHER_HISTORY_DAYS, WEATHER_DAYS
from flitfancy_http import HttpDependencies, create_handler


HOST = "192.168.10.55"
NONCE = "a" * 32
HISTORY_KEY = "e" * 64
TOKEN = "fixture-flitime-admin"

def days_fixture(now=None):
    fetched = int(time.time()) if now is None else now
    codes, temperatures, rainfall = [61] * WEATHER_DAYS, [178] * WEATHER_DAYS, [25] * WEATHER_DAYS
    codes[-1] = temperatures[-1] = rainfall[-1] = None
    return {"fetched_at": fetched, "start_day": local_day(fetched, 480) - WEATHER_HISTORY_DAYS,
            "latitude_e2": 3090, "longitude_e2": 12193, "timezone_minutes": 480,
            "codes": codes, "temp_tenths": temperatures, "rain_tenths_mm": rainfall}


@contextmanager
def listen(handler):
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join()


def device_fixture():
    now = int(time.time())
    records = [
        {"slot": slot, "state": "valid", "time_valid": True, "epoch": now - 100 + slot,
         "timezone_minutes": 480, "bits": 63, "moving": 1}
        for slot in range(21)
    ]
    records[4] = {"slot": 4, "state": "damaged"}
    device = {
        "model": "Flitime ESP32-S3", "project": "flitime", "firmware_version": "0.1.111",
        "ota_nonce": NONCE, "ota_supported": True, "max_firmware_bytes": 0x640000,
        "boot_partition": "app0", "next_partition": "app1", "ota_confirmed": True,
        "wifi_rssi": -56, "weather_push_supported": True,
    }
    clock = {"clock_valid": True, "clock_epoch": now - 45, "clock_ms": 123}
    weather = {"timezone_minutes": 480}
    weather_days = {}
    changes = []

    class Board(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def reply(self, body, code=200):
            raw = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            if self.path == "/device":
                self.reply(device)
            elif self.path == "/state":
                self.reply({**clock, "archive_ready": True, "history_used_slots": len(records),
                            "history_count": len(records) - 1, "history_damaged": 1, "history_capacity": 64})
            elif self.path == "/weather":
                self.reply(weather)
            elif self.path == "/weather/days":
                if self.headers.get("X-Flitime-OTA-Token") != NONCE:
                    self.reply({}, 403)
                elif weather_days:
                    self.reply(weather_days)
                else:
                    self.reply({}, 404)
            elif self.path.startswith("/oracle/history?start="):
                if self.headers.get("X-Flitime-History-Key") != HISTORY_KEY or self.headers.get("X-Flitime-OTA-Token") != NONCE:
                    self.reply({"ok": False}, 403)
                    return
                slot = int(self.path.split("=")[1])
                page = records[slot:slot + 16]
                self.reply({"version": 1, "start": slot, "capacity": 64, "records": page})
            else:
                self.reply({}, 404)

        def do_POST(self):
            if self.headers.get("X-Flitime-OTA-Token") != NONCE:
                self.reply({"ok": False}, 403)
                return
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            if self.path == "/sync":
                stamp = json.loads(raw)["epoch_ms"]
                clock.update(clock_epoch=stamp // 1000, clock_ms=stamp % 1000)
                changes.append((self.path, raw))
                self.reply({"ok": True, "queued": True})
            elif self.path == "/weather":
                weather.update(json.loads(raw), from_host=True)
                device["host_weather_active"] = True
                changes.append((self.path, raw))
                self.reply({"ok": True})
            elif self.path == "/weather/days":
                weather_days.update(json.loads(raw))
                device["host_weather_days_at"] = weather_days["fetched_at"]
                changes.append((self.path, raw))
                self.reply({"ok": True})
            elif self.path == "/device/firmware":
                changes.append((self.path, raw))
                self.reply({"ok": True, "rebooting": True})
            else:
                self.reply({}, 404)

    return Board, device, records, changes


def fixture_application(service, root):
    deps = {item.name: None for item in fields(HttpDependencies)}
    deps.update(flitime_service=service, site_root=str(root), mime={},
                admin_token_valid=lambda token, ip: token == TOKEN, now_iso=lambda: "fixture")
    handler = create_handler(HttpDependencies(**deps))
    handler.log_message = lambda *_args: None
    return handler


def image_fixture():
    image = bytearray(131073)
    image[0:2] = b"\xe9\x02"
    image[12], image[23], image[29] = 9, 1, 1
    image[32:36] = b"\x32\x54\xcd\xab"
    image[48:55] = b"0.1.112"
    image[80:88] = b"flitime\x00"
    return bytes(image)


def run():
    board, device, records, changes = device_fixture()
    with tempfile.TemporaryDirectory(prefix="flitime-http-") as temp, listen(board) as board_port:
        root = Path(temp)
        key_file = root / "history.key"
        key_file.write_text(HISTORY_KEY, encoding="ascii")
        config = {"flitime_history_key_file": str(key_file)}
        archive = root / "private" / "oracle.sqlite3"
        service = FlitimeService(lambda: config, config.update, archive)
        service._connection = lambda host, timeout=2: http.client.HTTPConnection("127.0.0.1", board_port, timeout=timeout)
        with listen(fixture_application(service, root)) as port:
            def request(path, payload=None, *, admin=True, origin=None, method=None):
                headers = {"Authorization": "Bearer " + TOKEN} if admin else {}
                if origin:
                    headers["Sec-Fetch-Site"] = origin
                raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode() if payload is not None else None
                if raw is not None:
                    headers["Content-Type"] = "application/octet-stream" if isinstance(payload, bytes) else "application/json"
                with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=10)) as connection:
                    connection.request(method or ("POST" if raw is not None else "GET"), "/api/flitime/" + path, raw, headers)
                    response = connection.getresponse()
                    text = response.read()
                    assert NONCE.encode() not in text and HISTORY_KEY.encode() not in text
                    assert response.getheader("Cache-Control") == "no-store"
                    return response.status, json.loads(text)

            for path in ("device", "oracle", "weather", "weather/days"):
                assert request(path, admin=False)[0] == 401
            for path in ("device", "time", "weather", "oracle", "firmware"):
                assert request(path, admin=False, method="POST")[0] == 401
            assert request("device", origin="cross-site", method="POST")[0] == 403
            assert request("device", {"host": "127.0.0.1"})[0] == 400
            assert request("device", {"host": HOST}) == (200, {"ok": True, "host": HOST})
            status = request("device")[1]
            assert status["board_connected"] and status["wifi_rssi"] == -56
            assert status["panel_source"] == "host"

            assert request("time", {"direction": "to_device"})[0] == 409
            status_code, result = request("time", {"host": HOST, "direction": "from_device"})
            assert status_code == 200 and result["panel_source"] == "device"
            assert result["host_epoch_ms"] - result["panel_epoch_ms"] > 40_000 and not changes
            assert request("time", {"host": HOST, "direction": "to_device"}) == (200, {"ok": True, "queued": True})
            assert changes[-1][0] == "/sync"
            assert set(json.loads(changes[-1][1])) == {"epoch_ms", "timezone_minutes"}
            corrected = request("device")[1]
            assert abs(corrected["device_epoch_ms"] - int(time.time() * 1000)) < 2000
            assert abs(corrected["panel_epoch_ms"] - corrected["device_epoch_ms"]) < 2000

            weather = {"ok": True, "temp_tenths": 182, "weather_code": 61, "observed_at": int(time.time()),
                       "details": {"humidity_percent": 73}}
            with patch("flitfancy_flitime.weather_snapshot", return_value=weather) as fetch:
                device["weather_push_supported"] = False
                assert request("weather")[1]["weather"]["details"]["humidity_percent"] == 73
                assert request("weather", {"host": HOST})[0] == 409
                device["weather_push_supported"] = True
                assert request("weather", {"host": HOST})[0] == 200
                assert changes[-1][0] == "/weather"
                assert not {"epoch_ms", "details"}.intersection(json.loads(changes[-1][1]))
                assert request("weather", {"host": HOST, "automatic": True})[0] == 200
                assert fetch.call_count == 1
                daily = days_fixture()
                with patch("flitfancy_flitime.weather_days_snapshot", return_value=daily):
                    preview = request("weather/days")[1]
                    assert preview["synced_epoch_ms"] is None
                    assert len(preview["past"]) == 30 and len(preview["forecast"]) == 16
                    assert preview["forecast"][-1]["temp_tenths"] is None
                    device["weather_days_push_supported"] = True
                    stop = threading.Event()
                    job = threading.Thread(target=service.run_weather_sync, args=(stop,), daemon=True)
                    job.start()
                    try:
                        limit = time.monotonic() + 3
                        while not service.weather_days_view()["synced_epoch_ms"] and time.monotonic() < limit:
                            time.sleep(0.02)
                    finally:
                        stop.set()
                        job.join(timeout=3)
                    synced = request("weather/days")[1]
                    assert synced["synced_epoch_ms"] and synced["past"] == preview["past"]
                    assert json.loads(changes[-1][1]) == daily and changes[-1][0] == "/weather/days"
                    assert service.push_weather(HOST, automatic=True)["days_synced"]
                    assert sum(path == "/weather/days" for path, _ in changes) == 1
                    reopened = FlitimeService(lambda: config, config.update, archive)
                    assert reopened.weather_days_view() == synced

            assert request("oracle", {"host": HOST})[1]["added"] == 20
            assert request("oracle", {"host": HOST})[1]["added"] == 0
            records.append({**records[-1], "slot": 21, "bits": 0})
            assert request("oracle", {"host": HOST})[1]["added"] == 1
            assert FlitimeService(lambda: config, config.update, archive).oracle_archive()["count"] == 21
            cache = request("oracle")[1]
            assert cache["count"] == 21 and cache["damaged"] == 1
            assert cache["records"][0]["name"] == "坤为地" and cache["records"][0]["changed_name"] == "地雷复"
            assert request("oracle?before=" + str(cache["before"]))[1]["records"][0]["slot"] == 0
            records[-1]["bits"] = 3
            assert request("oracle", {"host": HOST})[0] == 409
            assert request("oracle")[1]["records"][0]["name"] == "坤为地"

            image = image_fixture()
            assert request("firmware?host=192.168.10.56", image[:288])[0] == 409
            assert request("firmware?host=" + HOST, bytes(288))[0] == 400
            code, upgrade = request("firmware?host=" + HOST, image)
            assert code == 200 and upgrade["expected_partition"] == "app1" and upgrade["expected_version"] == "0.1.112"
            assert changes[-1] == ("/device/firmware", image)
    print("Flitime HTTP: private routes, background 30+16 weather and readback, clocks, Oracle and OTA passed")


if __name__ == "__main__":
    run()
