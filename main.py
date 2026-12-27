#!/usr/bin/env python3
"""tapo-tomqtt: read Tapo plugs and hub sensors on the local network and publish to MQTT.

One-shot: reads every configured device once, publishes one JSON message per
device to `<topic_prefix>/<slug>` (sensors behind a hub go to
`<topic_prefix>/<hub-slug>/<sensor-slug>`), then exits. Schedule it with cron, e.g.:

    * * * * * cd /path/to/tapo-tomqtt && TAPO_EMAIL=... TAPO_PASSWORD=... \
        ./venv/bin/python main.py >> tapo.log 2>&1

Exit code is 0 if at least one device was published, 1 otherwise.
"""

import argparse
import asyncio
import json
import sys

from config import child_topics, get_credentials, load_config
from publisher import publish_all
from reader import read_device, read_raw_children


async def gather_devices(devices, email, password):
    tasks = [read_device(d["name"], d["host"], email, password) for d in devices]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    return list(zip(devices, results))


async def gather_raw(devices, email, password):
    tasks = [read_raw_children(d["host"], email, password) for d in devices]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    return list(zip(devices, results))


def flatten(outcomes):
    """Yield (label, topic, result) for every device and every hub child."""
    for device, result in outcomes:
        label = f"{device['name']} ({device['host']})"
        if isinstance(result, Exception):
            yield label, device["topic"], result
            continue
        payload, children = result
        yield label, device["topic"], payload
        topics = child_topics(device["topic"], [(n, i) for n, i, _ in children])
        for (name, _, child_result), topic in zip(children, topics):
            yield f"{device['name']} > {name}", topic, child_result


def summary(payload):
    """Short human-readable line for the log."""
    if "power_w" in payload:
        volt = payload["voltage_v"]
        v = f"{volt} V" if volt is not None else "no voltage"
        return f"{payload['power_w']} W, {v}"
    if "children_count" in payload:
        return f"hub, {payload['children_count']} child device(s)"
    if not payload["available"]:
        return "OFFLINE"
    shown = ("temperature_c", "humidity_pct", "is_open", "motion_detected",
             "water_leak", "state", "battery_pct", "battery_low")
    return ", ".join(f"{k}={payload[k]}" for k in shown if k in payload)


def print_raw(outcomes):
    failures = 0
    for device, result in outcomes:
        label = f"{device['name']} ({device['host']})"
        if isinstance(result, Exception):
            failures += 1
            print(f"[FAIL] {label}: {type(result).__name__}: {result}", file=sys.stderr)
        elif not result:
            print(f"{label}: not a hub, or no child devices")
        for name, info in result if isinstance(result, list) else []:
            print(f"\n{label} > {name}\n{json.dumps(info, ensure_ascii=False, indent=2)}")
    return 1 if failures else 0


def main():
    parser = argparse.ArgumentParser(
        description="Read Tapo plugs and hub sensors and publish to MQTT.")
    parser.add_argument("-c", "--config", help="path to config.json")
    parser.add_argument("--dry-run", action="store_true",
                        help="read and print payloads without publishing")
    parser.add_argument("--raw", action="store_true",
                        help="print what each hub reports about its child devices "
                             "(ids and keys redacted), without publishing")
    args = parser.parse_args()

    cfg = load_config(args.config)
    email, password = get_credentials(cfg)

    if args.raw:
        return print_raw(asyncio.run(gather_raw(cfg["devices"], email, password)))

    outcomes = asyncio.run(gather_devices(cfg["devices"], email, password))

    messages, failures = [], 0
    for label, topic, result in flatten(outcomes):
        if isinstance(result, Exception):
            failures += 1
            print(f"[FAIL] {label}: {type(result).__name__}: {result}", file=sys.stderr)
            continue
        messages.append((topic, result))
        print(f"[ OK ] {label} -> {topic}  {summary(result)}")

    if not messages:
        print("Nothing to publish - all devices failed.", file=sys.stderr)
        return 1

    if args.dry_run:
        for topic, payload in messages:
            print(f"\n{topic}\n{json.dumps(payload, ensure_ascii=False, indent=2)}")
        return 0 if failures == 0 else 1

    try:
        publish_all(cfg["mqtt"], messages)
    except Exception as e:
        print(f"ERROR publishing to MQTT {cfg['mqtt']['host']}:{cfg['mqtt']['port']}: "
              f"{type(e).__name__}: {e}", file=sys.stderr)
        return 1

    print(f"Published {len(messages)} device(s) to "
          f"{cfg['mqtt']['host']}:{cfg['mqtt']['port']}"
          + (f" ({failures} failed)" if failures else ""))
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
