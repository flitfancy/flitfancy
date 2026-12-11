"""Flitime LAN client, panel clock and local Oracle archive."""

import http.client
import ipaddress
import json
import os
import re
import sqlite3
import threading
import time
from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode


MAX_IMAGE = 0x640000
IMAGE_PREFIX = 288
MIN_EPOCH = 1577836800
MAX_EPOCH = 4102444799
WEATHER_CACHE_SECONDS = 900
WEATHER_HISTORY_DAYS = 30
WEATHER_FORECAST_DAYS = 16
WEATHER_DAYS = WEATHER_HISTORY_DAYS + WEATHER_FORECAST_DAYS
WEATHER_DAYS_CACHE_SECONDS = 21600
WEATHER_LATITUDE_E2, WEATHER_LONGITUDE_E2 = 3090, 12193
EPOCH_DATE = date(1970, 1, 1)
ARCHIVE_PAGE = 16
ARCHIVE_BATCH = 8 * ARCHIVE_PAGE
UNSPECIFIED_TARGET = object()
PRIVATE_NETWORKS = tuple(ipaddress.ip_network(value) for value in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
))

# Same bit order as the device's zhouyi_classics.json. Bit 0 is the bottom line.
HEXAGRAM_NAMES = """
坤为地 地雷复 地水师 地泽临 地山谦 地火明夷 地风升 地天泰
雷地豫 震为雷 雷水解 雷泽归妹 雷山小过 雷火丰 雷风恒 雷天大壮
水地比 水雷屯 坎为水 水泽节 水山蹇 水火既济 水风井 水天需
泽地萃 泽雷随 泽水困 兑为泽 泽山咸 泽火革 泽风大过 泽天夬
山地剥 山雷颐 山水蒙 山泽损 艮为山 山火贲 山风蛊 山天大畜
火地晋 火雷噬嗑 火水未济 火泽睽 火山旅 离为火 火风鼎 火天大有
风地观 风雷益 风水涣 风泽中孚 风山渐 风火家人 巽为风 风天小畜
天地否 天雷无妄 天水讼 天泽履 天山遁 天火同人 天风姤 乾为天
""".split()


class FlitimeError(RuntimeError):
    def __init__(self, message, status=502):
        super().__init__(message)
        self.status = status


def private_address(value):
    try:
        address = ipaddress.IPv4Address(value.strip() if isinstance(value, str) else "")
        if any(address in network for network in PRIVATE_NETWORKS):
            return str(address)
    except ipaddress.AddressValueError:
        pass
    raise FlitimeError("请输入 Flitime 屏幕显示的局域网 IPv4 地址", 400)


def integer(value, minimum, maximum):
    return type(value) is int and minimum <= value <= maximum


def read_json(response):
    raw = response.read(16385)
    if len(raw) > 16384:
        raise FlitimeError("收到的数据超出大小限制")
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeError):
        raise FlitimeError("设备或天气服务的响应格式异常") from None
    if not isinstance(data, dict):
        raise FlitimeError("设备或天气服务的响应格式异常")
    return data


def request_weather(parameters):
    query = urlencode({
        "latitude": WEATHER_LATITUDE_E2 / 100, "longitude": WEATHER_LONGITUDE_E2 / 100,
        "timezone": "Asia/Shanghai", **parameters,
    })
    try:
        with closing(http.client.HTTPSConnection("api.open-meteo.com", timeout=6)) as connection:
            connection.request("GET", "/v1/forecast?" + query)
            response = connection.getresponse()
            if response.status != 200:
                raise FlitimeError("Open-Meteo 天气暂不可用", 503)
            return read_json(response)
    except (OSError, http.client.HTTPException):
        raise FlitimeError("本机暂时连不到 Open-Meteo", 503) from None


def weather_snapshot():
    data = request_weather({
        "timeformat": "unixtime", "forecast_days": 1,
        "current": "temperature_2m,weather_code,precipitation,apparent_temperature,relative_humidity_2m,wind_speed_10m",
    })
    current = data.get("current")
    if not isinstance(current, dict):
        raise FlitimeError("Open-Meteo 缺少当前天气")
    observed, temp, code, offset = (current.get("time"), current.get("temperature_2m"),
                                    current.get("weather_code"), data.get("utc_offset_seconds"))
    if (not integer(observed, MIN_EPOCH, MAX_EPOCH) or not -300 <= time.time() - observed <= 2100
            or type(temp) not in (float, int) or not -100 <= temp <= 70
            or not integer(code, 0, 99) or not integer(offset, -43200, 50400) or offset % 60):
        raise FlitimeError("Open-Meteo 的天气数据无效或已过期")
    value = {
        "ok": True, "city": "Lingang", "latitude": WEATHER_LATITUDE_E2 / 100, "longitude": WEATHER_LONGITUDE_E2 / 100,
        "temp_tenths": round(temp * 10), "weather_code": code,
        "timezone_minutes": offset // 60, "observed_at": observed,
    }
    units = data.get("current_units")
    if not isinstance(units, dict):
        units = {}
    rain, interval = current.get("precipitation"), current.get("interval")
    if (units.get("precipitation") == "mm"
            and type(rain) in (int, float) and 0 <= rain <= 500
            and integer(interval, 60, 86400)):
        value["rain_rate_deci_mmh"] = min(1250, round(rain * 36000 / interval))
    details = {}
    for field, name, unit, low, high, scale in (
        ("apparent_temperature", "feels_tenths", "°C", -120, 100, 10),
        ("relative_humidity_2m", "humidity_percent", "%", 0, 100, 1),
        ("wind_speed_10m", "wind_tenths_kmh", "km/h", 0, 500, 10),
    ):
        reading = current.get(field)
        if units.get(field) == unit and type(reading) in (int, float) and low <= reading <= high:
            details[name] = round(reading * scale)
    value["details"] = details
    return value


def local_day(epoch, timezone_minutes):
    return int((epoch + timezone_minutes * 60) // 86400)


def weather_days_snapshot():
    variables = {
        "weather_code": "wmo code", "temperature_2m_mean": "°C", "rain_sum": "mm", "showers_sum": "mm",
    }
    data = request_weather({
        "past_days": WEATHER_HISTORY_DAYS, "forecast_days": WEATHER_FORECAST_DAYS,
        "daily": ",".join(variables),
    })
    fetched = int(time.time())
    daily, units, offset = data.get("daily"), data.get("daily_units"), data.get("utc_offset_seconds")
    if (not isinstance(daily, dict) or not isinstance(units, dict)
            or not integer(offset, -43200, 50400) or offset % 60
            or any(units.get(name) != unit for name, unit in variables.items())
            or any(not isinstance(daily.get(name), list) or len(daily[name]) != WEATHER_DAYS
                   for name in ("time", *variables))):
        raise FlitimeError("Open-Meteo 逐日数据的天数或单位不符")
    zone = offset // 60
    start = local_day(fetched, zone) - WEATHER_HISTORY_DAYS
    dates = [(EPOCH_DATE + timedelta(days=start + i)).isoformat() for i in range(WEATHER_DAYS)]
    if daily["time"] != dates:
        raise FlitimeError("Open-Meteo 逐日数据日期未对齐，请稍后重试")

    codes, temperatures, rainfall = [], [], []
    for code, degree, rain, showers in zip(*(daily[name] for name in variables)):
        if ((code is not None and not integer(code, 0, 99))
                or (degree is not None and (type(degree) not in (float, int) or not -100 <= degree <= 70))
                or any(value is not None and (type(value) not in (float, int) or not 0 <= value <= 3000)
                       for value in (rain, showers))):
            raise FlitimeError("Open-Meteo 逐日数据存在无效读数")
        total = rain + showers if rain is not None and showers is not None else None
        if total is not None and total > 3000:
            raise FlitimeError("Open-Meteo 逐日降雨量超出范围")
        codes.append(code)
        temperatures.append(round(degree * 10) if degree is not None else None)
        rainfall.append(round(total * 10) if total is not None else None)
    if codes[WEATHER_HISTORY_DAYS] is None or temperatures[WEATHER_HISTORY_DAYS] is None:
        raise FlitimeError("Open-Meteo 尚未提供今天的天气")
    return {"fetched_at": fetched, "start_day": start, "timezone_minutes": zone,
            "latitude_e2": WEATHER_LATITUDE_E2, "longitude_e2": WEATHER_LONGITUDE_E2,
            "codes": codes, "temp_tenths": temperatures, "rain_tenths_mm": rainfall}


def image_version(header):
    if (len(header) != IMAGE_PREFIX or header[0] != 0xe9 or not 1 <= header[1] <= 16
            or header[12:14] != b"\x09\x00" or header[23] != 1
            or int.from_bytes(header[28:32], "little") < 256
            or header[32:36] != b"\x32\x54\xcd\xab" or header[80:88] != b"flitime\x00"):
        raise FlitimeError("请选择 Flitime ESP32-S3 应用固件 .bin", 400)
    try:
        version = header[48:80].split(b"\0", 1)[0].decode("ascii")
    except UnicodeError:
        version = ""
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._+\-]{0,30}", version):
        raise FlitimeError("固件版本字段无效", 400)
    return version


def record_values(row, slot):
    if not isinstance(row, dict) or not integer(row.get("slot"), slot, slot):
        raise FlitimeError("Flitime 的卦象记录顺序异常")
    if row.get("state") == "damaged":
        return slot, None, None, None, None
    bits, moving, epoch, offset, valid = (row.get(key) for key in
        ("bits", "moving", "epoch", "timezone_minutes", "time_valid"))
    if (row.get("state") != "valid" or not integer(bits, 0, 63) or not integer(moving, 0, 63)
            or type(valid) is not bool or not integer(offset, -840, 840)
            or not integer(epoch, MIN_EPOCH if valid else 0, MAX_EPOCH if valid else 0)
            or (not valid and offset != 0)):
        raise FlitimeError("Flitime 的卦象记录格式异常")
    return slot, bits, moving, epoch if valid else None, offset if valid else None


def archive_entry(row):
    slot, bits, moving, epoch, offset = row
    return {
        "slot": slot, "bits": bits, "moving": moving, "name": HEXAGRAM_NAMES[bits],
        "changed_name": HEXAGRAM_NAMES[bits ^ moving] if moving else None,
        "cast_at": datetime.fromtimestamp(epoch, timezone(timedelta(minutes=offset))).isoformat()
        if epoch is not None else None,
    }


class FlitimeService:
    def __init__(self, read_config, save_config, archive_path):
        self.read_config = read_config
        self.save_config = save_config
        self.archive_path = Path(archive_path)
        self.lock = threading.Lock()
        self.clock_anchor = None
        self.weather_lock = threading.Lock()
        self.weather_cache = None
        self.weather_cached_at = 0
        self.days_lock = threading.Lock()
        self.days_cache = None
        self.last_weather = None
        self.last_weather_push = 0

    def _host(self):
        raw = self.read_config().get("flitime_device_ip")
        return private_address(raw) if raw else ""

    @contextmanager
    def _exclusive(self, target=UNSPECIFIED_TARGET):
        if not self.lock.acquire(blocking=False):
            raise FlitimeError("Flitime 正在处理另一项操作，请稍后重试", 409)
        try:
            host = self._host()
            if target is not UNSPECIFIED_TARGET and (not host or target != host):
                raise FlitimeError("设备地址已变更，请刷新连接后再操作", 409)
            yield host
        finally:
            self.lock.release()

    def configure(self, value):
        host = private_address(value)
        with self._exclusive() as previous:
            if host != previous:
                self.save_config({"flitime_device_ip": host})
                self.clock_anchor = self.last_weather = None
                self.last_weather_push = 0
        return {"ok": True, "host": host}

    def _connection(self, host, timeout=2):
        return http.client.HTTPConnection(host, port=80, timeout=timeout)

    def _lan(self, host, path, payload=None, headers=None):
        try:
            with closing(self._connection(host)) as connection:
                request_headers = dict(headers or {})
                if payload is not None:
                    request_headers["Content-Type"] = "application/json"
                connection.request("POST" if payload is not None else "GET", path,
                                   json.dumps(payload).encode() if payload is not None else None, request_headers)
                response = connection.getresponse()
                if response.status in (401, 403):
                    raise FlitimeError("Flitime 拒绝了请求，请检查连接或卦象口令", 409)
                if response.status != 200:
                    raise FlitimeError("Flitime 未接受本次请求（HTTP %d）" % response.status)
                data = read_json(response)
                if data.get("ok") is False:
                    raise FlitimeError("Flitime 未接受本次请求")
                return data
        except (OSError, http.client.HTTPException):
            raise FlitimeError("连不到 Flitime，请检查供电、Wi-Fi 和设备 IP", 503) from None

    def _device(self, host):
        value = self._lan(host, "/device")
        if (value.get("model") != "Flitime ESP32-S3" or value.get("project") != "flitime"
                or not re.fullmatch(r"[a-f0-9]{32}", str(value.get("ota_nonce", "")))):
            raise FlitimeError("该 IP 上未识别到 Flitime 设备", 409)
        return value

    @staticmethod
    def _headers(device):
        return {"X-Flitime-OTA-Token": device["ota_nonce"]}

    @staticmethod
    def _clock_sample(state):
        seconds, milliseconds = state.get("clock_epoch"), state.get("clock_ms")
        if (state.get("clock_valid") is True and integer(seconds, MIN_EPOCH, MAX_EPOCH)
                and integer(milliseconds, 0, 999)):
            return seconds * 1000 + milliseconds
        return None

    def _panel_time(self):
        now_ms = time.time_ns() // 1_000_000
        anchor = self.clock_anchor
        if anchor is None:
            return {"host_epoch_ms": now_ms, "panel_epoch_ms": now_ms, "panel_source": "host"}
        device_ms, anchored_ns = anchor
        return {"host_epoch_ms": now_ms, "panel_epoch_ms": device_ms + (time.monotonic_ns() - anchored_ns) // 1_000_000,
                "panel_source": "device"}

    def status(self):
        host = self._host()
        info = {"ok": True, "host": host, "board_connected": False, "busy": False, "weather": self.last_weather,
                **self._panel_time()}
        if not host:
            return info
        if not self.lock.acquire(blocking=False):
            return {**info, "busy": True}
        try:
            host = self._host()
            info["host"] = host
            device = self._device(host)
            info.update({key: device.get(key) for key in (
                "firmware_version", "boot_partition", "next_partition", "ota_confirmed",
                "ota_supported", "max_firmware_bytes", "wifi_rssi", "weather_push_supported",
                "weather_days_push_supported", "host_weather_days_at",
            )})
            info["board_connected"] = True
            try:
                started = time.monotonic_ns()
                state = self._lan(host, "/state")
                sample = self._clock_sample(state)
                info["device_epoch_ms"] = sample
                info["device_history_count"] = state.get("history_count") if state.get("archive_ready") is True else None
                if self.clock_anchor is not None and sample is not None:
                    self.clock_anchor = sample, (started + time.monotonic_ns()) // 2
            except FlitimeError:
                info["device_epoch_ms"] = None
            info.update(self._panel_time())
        except FlitimeError as error:
            info["error"] = str(error)
        finally:
            self.lock.release()
        return info

    def sync_time(self, target, direction):
        if direction not in ("to_device", "from_device"):
            raise FlitimeError("请选择校时方向", 400)
        with self._exclusive(target) as host:
            device = self._device(host)
            if direction == "from_device":
                started = time.monotonic_ns()
                sample = self._clock_sample(self._lan(host, "/state"))
                if sample is None:
                    raise FlitimeError("Flitime 当前没有有效时间", 409)
                self.clock_anchor = sample, (started + time.monotonic_ns()) // 2
                return {"ok": True, **self._panel_time()}
            zone = self._lan(host, "/weather").get("timezone_minutes")
            if not integer(zone, -720, 840):
                raise FlitimeError("无法读取 Flitime 当前时区")
            stamp = time.time_ns() // 1_000_000
            result = self._lan(host, "/sync", {"epoch_ms": stamp, "timezone_minutes": zone},
                               self._headers(device))
            if result.get("queued") is not True:
                raise FlitimeError("Flitime 尚未确认收到校时请求")
            return {"ok": True, "queued": True}

    def current_weather(self):
        with self.weather_lock:
            cached = self.weather_cache
            if (cached is None or time.monotonic() - self.weather_cached_at >= WEATHER_CACHE_SECONDS
                    or not -300 <= time.time() - cached["observed_at"] <= 2100):
                self.weather_cache = weather_snapshot()
                self.weather_cached_at = time.monotonic()
            return {"ok": True, "weather": self.weather_cache}

    @staticmethod
    def _days_fresh(bundle):
        return (bundle is not None and 0 <= time.time() - bundle["fetched_at"] < WEATHER_DAYS_CACHE_SECONDS
                and local_day(time.time(), bundle["timezone_minutes"]) == bundle["start_day"] + WEATHER_HISTORY_DAYS)

    def _weather_days(self):
        with self.days_lock:
            if not self._days_fresh(self.days_cache):
                self.days_cache = weather_days_snapshot()
            return self.days_cache

    def _weather_delivery(self, host):
        if not host:
            return None
        with self._database() as connection:
            row = connection.execute(
                "SELECT synced_epoch_ms, bundle FROM weather_deliveries WHERE host = ?", (host,)
            ).fetchone()
        return (row[0], json.loads(row[1])) if row else None

    def _send_weather_days(self, host, device, automatic):
        delivered = self._weather_delivery(host)
        same_on_device = (delivered and delivered[1]["fetched_at"] == device.get("host_weather_days_at"))
        if automatic and same_on_device and self._days_fresh(delivered[1]):
            return True
        bundle = self._weather_days()
        if same_on_device and delivered[1] == bundle:
            return True
        headers = self._headers(device)
        if device.get("host_weather_days_at") != bundle["fetched_at"]:
            receipt = self._lan(host, "/weather/days", bundle, headers)
            if receipt.get("ok") is not True:
                raise FlitimeError("Flitime 尚未确认收到逐日天气")
        confirmed = self._lan(host, "/weather/days", headers=headers)
        if confirmed != bundle:
            with self.days_lock:
                if self.days_cache is bundle:
                    self.days_cache = None
            raise FlitimeError("逐日天气与设备读回的数据不一致")
        with self._database() as connection:
            connection.execute("""
                INSERT INTO weather_deliveries (host, synced_epoch_ms, bundle) VALUES (?, ?, ?)
                ON CONFLICT(host) DO UPDATE SET synced_epoch_ms = excluded.synced_epoch_ms, bundle = excluded.bundle
                """, (host, time.time_ns() // 1_000_000, json.dumps(confirmed)))
        return True

    def weather_days_view(self):
        delivered = self._weather_delivery(self._host())
        synced_at, bundle = delivered or (None, self._weather_days())
        records = [
            {"day": (EPOCH_DATE + timedelta(days=bundle["start_day"] + index)).isoformat(),
             "code": code, "temp_tenths": temp, "rain_tenths_mm": rain}
            for index, (code, temp, rain) in enumerate(zip(bundle["codes"], bundle["temp_tenths"], bundle["rain_tenths_mm"]))
        ]
        return {"ok": True, "synced_epoch_ms": synced_at, "fetched_at": bundle["fetched_at"],
                "past": records[:WEATHER_HISTORY_DAYS], "forecast": records[WEATHER_HISTORY_DAYS:]}

    def push_weather(self, target, automatic=False):
        with self._exclusive(target) as host:
            device = self._device(host)
            if device.get("weather_push_supported") is not True:
                raise FlitimeError("当前 Flitime 固件不支持接收本机天气，请升级后再试", 409)
            if (not automatic or not self.last_weather or device.get("host_weather_active") is False
                    or time.monotonic() - self.last_weather_push >= WEATHER_CACHE_SECONDS):
                weather = self.current_weather()["weather"]
                payload = {key: value for key, value in weather.items() if key != "details"}
                result = self._lan(host, "/weather", payload, self._headers(device))
                if result.get("ok") is not True:
                    raise FlitimeError("Flitime 尚未确认收到天气")
                received = self._lan(host, "/weather")
                if (received.get("from_host") is not True or received.get("observed_at") != weather["observed_at"]
                        or any(received.get(key) != weather[key] for key in ("temp_tenths", "weather_code"))):
                    raise FlitimeError("Flitime 尚未读回本机发出的天气")
                self.last_weather = {**weather, "sent_epoch_ms": time.time_ns() // 1_000_000}
                self.last_weather_push = time.monotonic()
            days_synced = device.get("weather_days_push_supported") is True and self._send_weather_days(host, device, automatic)
            return {"ok": True, "weather": self.last_weather, "days_synced": days_synced}

    def run_weather_sync(self, stop):
        while not stop.is_set():
            try:
                host = self._host()
                if host:
                    self.push_weather(host, automatic=True)
            except (FlitimeError, OSError, sqlite3.Error, ValueError):
                # A device or provider outage does not stop subsequent attempts.
                pass
            stop.wait(30)

    @contextmanager
    def _database(self):
        self.archive_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.archive_path, timeout=3)) as connection, connection:
            connection.executescript("""CREATE TABLE IF NOT EXISTS oracle_records (
                host TEXT NOT NULL, slot INTEGER NOT NULL, bits INTEGER, moving INTEGER,
                epoch INTEGER, timezone_minutes INTEGER, PRIMARY KEY (host, slot));
                CREATE TABLE IF NOT EXISTS weather_deliveries (
                host TEXT PRIMARY KEY, synced_epoch_ms INTEGER NOT NULL, bundle TEXT NOT NULL);""")
            yield connection

    def oracle_archive(self, before=None):
        host = self._host()
        if not host:
            return {"ok": True, "host": "", "count": 0, "damaged": 0, "records": [], "before": None}
        with self._database() as connection:
            count, used = connection.execute(
                "SELECT COUNT(bits), COUNT(*) FROM oracle_records WHERE host = ?", (host,)
            ).fetchone()
            rows = connection.execute("""
                SELECT slot, bits, moving, epoch, timezone_minutes FROM oracle_records
                WHERE host = ? AND slot < ? AND bits IS NOT NULL ORDER BY slot DESC LIMIT 21
                """, (host, before if before is not None else 2**32)).fetchall()
        return {"ok": True, "host": host, "count": count, "damaged": used - count,
                "records": [archive_entry(row) for row in rows[:20]], "before": rows[19][0] if len(rows) > 20 else None}

    def _history_key(self):
        path = self.read_config().get("flitime_history_key_file")
        if not path:
            path = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "Flitime" / "oracle-history.key"
        try:
            with open(path, "r", encoding="ascii") as key_file:
                key = key_file.read(128).strip()
            if re.fullmatch(r"[a-f0-9]{64}", key):
                return key
        except (OSError, ValueError):
            pass
        raise FlitimeError("本机缺少有效的 Flitime 卦象同步口令文件", 409)

    def sync_oracle(self, target):
        with self._exclusive(target) as host:
            device = self._device(host)
            headers = {**self._headers(device), "X-Flitime-History-Key": self._history_key()}
            state = self._lan(host, "/state")
            count, used, capacity, damaged = (state.get(field) for field in
                ("history_count", "history_used_slots", "history_capacity", "history_damaged"))
            if (state.get("archive_ready") is not True or state.get("archive_error") is True
                    or not integer(capacity, 1, 110464) or not integer(used, 0, capacity)
                    or not integer(count, 0, used) or not integer(damaged, 0, used) or count + damaged != used):
                raise FlitimeError("Flitime 的卦象档案还未就绪", 409)
            with self._database() as connection:
                tail = connection.execute("""
                    SELECT slot, bits, moving, epoch, timezone_minutes FROM oracle_records
                    WHERE host = ? ORDER BY slot DESC LIMIT 1
                    """, (host,)).fetchone()
                cursor = tail[0] + 1 if tail else 0
                if cursor > used:
                    raise FlitimeError("Flitime 的历史记录少于本机存档，请核对当前设备", 409)
                end = min(cursor + ARCHIVE_BATCH, used)
                start_slot = cursor - 1 if tail else 0
                pending = []
                for start in range(start_slot, end, ARCHIVE_PAGE):
                    page = self._lan(host, "/oracle/history?start=" + str(start), headers=headers)
                    rows = page.get("records")
                    need = min(end - start, ARCHIVE_PAGE)
                    if (page.get("version"), page.get("start"), page.get("capacity")) != (1, start, capacity) or (
                            not isinstance(rows, list) or len(rows) < need):
                        raise FlitimeError("Flitime 返回的卦象记录不完整，请重试")
                    for index, row in enumerate(rows[:need], start):
                        record = record_values(row, index)
                        if index < cursor:
                            if record != tail:
                                raise FlitimeError("Flitime 的卦象历史与本机存档不一致，请核对当前设备", 409)
                        else:
                            pending.append(record)
                added = sum(row[1] is not None for row in pending)
                if end == used:
                    known = connection.execute("SELECT COUNT(bits) FROM oracle_records WHERE host = ?", (host,)).fetchone()[0]
                    if known + added != count:
                        raise FlitimeError("Flitime 的历史记录数量有变化，请重试", 409)
                connection.executemany("INSERT INTO oracle_records VALUES (?, ?, ?, ?, ?, ?)",
                                       ((host, *row) for row in pending))
            return {"ok": True, "host": host, "added": added, "more": end < used}

    def upload_firmware(self, target, stream, length):
        if not integer(length, IMAGE_PREFIX, MAX_IMAGE):
            raise FlitimeError("请选择不超过 6.25 MiB 的 Flitime 应用固件", 413)
        header = stream.read(IMAGE_PREFIX)
        version = image_version(header)
        with self._exclusive(target) as host:
            device = self._device(host)
            previous, next_slot = device.get("boot_partition"), device.get("next_partition")
            if (device.get("ota_supported") is not True or previous not in ("app0", "app1")
                    or next_slot not in ("app0", "app1") or next_slot == previous
                    or not integer(device.get("max_firmware_bytes"), length, MAX_IMAGE)):
                raise FlitimeError("Flitime 没有足够的升级空间", 409)
            try:
                with closing(self._connection(host, timeout=35)) as connection:
                    connection.putrequest("POST", "/device/firmware")
                    connection.putheader("Content-Type", "application/octet-stream")
                    connection.putheader("Content-Length", str(length))
                    for key, value in self._headers(device).items():
                        connection.putheader(key, value)
                    connection.endheaders(header)
                    remaining = length - len(header)
                    read_chunk = getattr(stream, "read1", stream.read)
                    while remaining:
                        chunk = read_chunk(min(65536, remaining))
                        if not chunk:
                            raise FlitimeError("固件上传不完整，升级未提交", 400)
                        connection.send(chunk)
                        remaining -= len(chunk)
                    response = connection.getresponse()
                    if response.status != 200 or read_json(response).get("rebooting") is not True:
                        raise FlitimeError("Flitime 未通过固件校验，请检查 .bin 后重试")
            except (OSError, http.client.HTTPException):
                raise FlitimeError("固件传输中断，请先刷新 Flitime 状态确认当前版本", 503) from None
            self.last_weather = None
            self.last_weather_push = 0
            return {"ok": True, "host": host, "rebooting": True, "previous_partition": previous,
                    "expected_partition": next_slot, "expected_version": version}
