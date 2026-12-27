"""Read one Tapo device over the local network and return flat dicts of values.

A plug yields one payload. A hub (H100, H200...) yields one payload for itself
plus one for each child device paired with it - see "Hub children" below.

For plugs, two sources are combined:

* python-kasa's high-level *feature* API (device.features[<id>].value) for the
  documented values - the same ids you see in `kasa --host <ip> feature`:
  state, signal_level, cloud_connection, consumption_today,
  consumption_this_month, update_available, led, device_id, rssi, ssid,
  on_since, current_consumption.

* the undocumented `get_emeter_data` protocol call for mains voltage/current,
  which the P110/P115 firmware answers even though no official API exposes it:
      {"current_ma": 744, "voltage_mv": 234120, "power_mw": 141916}
  If the plug does not answer it, voltage/current come back as None and power
  falls back to the documented current_consumption feature.

Hub children (T310/T315, T110, T100, T300...) have no IP of their own: the hub
answers for them, and python-kasa exposes each one in device.children. Which
values exist depends on the sensor, so a child payload only carries the keys
that sensor really reports (see CHILD_FEATURES).
"""

from contextlib import asynccontextmanager
from datetime import datetime
from enum import Enum

from kasa import DeviceType, Discover

# python-kasa feature id -> payload key, for values measured by the sensor.
# Temperature is handled apart because of its unit.
CHILD_FEATURES = {
    "humidity": "humidity_pct",                # T310 / T315
    "temperature_warning": "temperature_warning",
    "humidity_warning": "humidity_warning",
    "is_open": "is_open",                      # T110 (door/window)
    "motion_detected": "motion_detected",      # T100
    "water_leak": "water_leak",                # T300: normal/water_leak/water_dry
    "water_alert": "water_alert",
    "state": "state",                          # S210 / S220 switches
    "battery_level": "battery_pct",            # not every model reports it
    "battery_low": "battery_low",
    "rssi": "rssi",
    "signal_level": "signal_level",
    "report_interval": "report_interval_s",
}

# Identifiers hidden from the --raw output so it can be shared safely.
RAW_REDACTED = {
    "device_id", "parent_device_id", "original_device_id", "mac", "hw_id",
    "hwId", "oem_id", "latitude", "longitude", "nickname", "alias", "region",
    "ssid", "ip", "dev_id",
}
# Secrets are matched by name fragment, so new firmware fields are caught too
# (e.g. "master_key", sent by the H110).
RAW_SECRET_PARTS = ("key", "token", "secret", "password", "passwd", "credential")


def _feat(device, feature_id):
    """Feature value if the device exposes it, else None."""
    feature = device.features.get(feature_id)
    return feature.value if feature is not None else None


def _iso(value):
    return value.isoformat() if isinstance(value, datetime) else value


async def _read_emeter(device):
    """Return (voltage_V, current_A, power_W) or (None, None, None)."""
    try:
        res = await device.protocol.query({"get_emeter_data": None})
        d = res["get_emeter_data"]
        if "voltage_mv" in d:
            return (
                d["voltage_mv"] / 1000.0,
                d.get("current_ma", 0) / 1000.0,
                d.get("power_mw", 0) / 1000.0,
            )
    except Exception:
        pass
    return None, None, None


def _now():
    return datetime.now().astimezone().isoformat(timespec="seconds")


@asynccontextmanager
async def _connected(host, email, password):
    device = await Discover.discover_single(host, username=email, password=password)
    try:
        await device.update()
        yield device
    finally:
        try:
            await device.protocol.close()
        except Exception:
            pass


async def read_device(name, host, email, password):
    """Connect, update and read a single device.

    Returns (payload, children). `children` is a list of (child_name, device_id, result)
    where result is a payload dict, or the exception if that child failed; it
    is empty for anything that is not a hub.
    """
    async with _connected(host, email, password) as device:
        if device.device_type is DeviceType.Hub:
            return _hub_payload(device, name, host), _read_children(device, name, host)
        return await _plug_payload(device, name, host), []


def _redact(value, key=""):
    """Copy of the raw data with identifiers and secrets hidden, at any depth."""
    if key in RAW_REDACTED or any(p in key.lower() for p in RAW_SECRET_PARTS):
        return "**REDACTED**"
    if isinstance(value, dict):
        return {k: _redact(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact(v) for v in value]
    return value


async def read_raw_children(host, email, password):
    """Return [(child_name, raw_info)] as the hub reports each child, redacted."""
    async with _connected(host, email, password) as device:
        if device.device_type is not DeviceType.Hub:
            return []
        return [
            (_child_name(child), _redact(child.sys_info))
            for child in device.children
        ]


async def _plug_payload(device, name, host):
    voltage, current, power = await _read_emeter(device)
    if power is None:
        power = _feat(device, "current_consumption")

    return {
        "timestamp": _now(),
        "name": name,
        "host": host,
        "state": _feat(device, "state"),
        "power_w": round(power, 3) if power is not None else None,
        "voltage_v": round(voltage, 1) if voltage is not None else None,
        "current_a": round(current, 3) if current is not None else None,
        "signal_level": _feat(device, "signal_level"),
        "rssi": _feat(device, "rssi"),
        "ssid": _feat(device, "ssid"),
        "cloud_connection": _feat(device, "cloud_connection"),
        "consumption_today_kwh": _feat(device, "consumption_today"),
        "consumption_this_month_kwh": _feat(device, "consumption_this_month"),
        "update_available": _feat(device, "update_available"),
        "led": _feat(device, "led"),
        "device_id": _feat(device, "device_id"),
        "on_since": _iso(_feat(device, "on_since")),
    }


def _hub_payload(device, name, host):
    payload = {
        "timestamp": _now(),
        "name": name,
        "host": host,
        "model": device.model,
        "device_id": device.device_id,
        "children_count": len(device.children),
    }
    for key in ("signal_level", "rssi", "ssid", "cloud_connection", "led"):
        value = _feat(device, key)
        if value is not None:
            payload[key] = value
    return payload


def _child_name(child):
    """Name given in the Tapo app, or the model if it was never named."""
    return child.alias or child.model


def _read_children(hub, hub_name, host):
    results = []
    for child in hub.children:
        name = _child_name(child)
        try:
            results.append((name, child.device_id, _child_payload(child, name, hub_name, host)))
        except Exception as e:  # one bad sensor must not hide the others
            results.append((name, child.device_id, e))
    return results


def _child_feat(child, feature_id):
    """Like _feat, but None if the sensor announces a value it does not send."""
    try:
        return _feat(child, feature_id)
    except KeyError:
        return None


def _child_payload(child, name, hub_name, host):
    info = child.sys_info
    # Most children report "status"; cameras report "online" instead.
    available = info.get("status") != "offline" and info.get("online") is not False
    payload = {
        "timestamp": _now(),
        "name": name,
        "hub": hub_name,
        "host": host,
        "model": child.model,
        "device_id": child.device_id,
        "available": available,
    }
    # The hub keeps answering with the last known values of an offline sensor.
    # Leave them out: they would look like fresh readings.
    if not available:
        return payload

    temperature = _child_feat(child, "temperature")
    if temperature is not None:
        # The value comes in whatever unit is selected in the Tapo app.
        if _child_feat(child, "temperature_unit") == "fahrenheit":
            temperature = (temperature - 32) * 5 / 9
        payload["temperature_c"] = round(temperature, 1)

    for feature_id, key in CHILD_FEATURES.items():
        value = _child_feat(child, feature_id)
        if value is not None:
            payload[key] = value.value if isinstance(value, Enum) else value
    return payload
