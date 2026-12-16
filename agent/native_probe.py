"""Bounded adapter for the native probe. Plans and raw diagnostics stay in memory."""
import ipaddress
import json
import math
import os
import signal
import subprocess

from .probes import ProbeError

BINARY = "stolas-probe"


def _invoke(args, timeout, plan=None):
    process = None
    try:
        process = subprocess.Popen(
            [BINARY, *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, start_new_session=True,
        )
        raw, _ = process.communicate(
            json.dumps(plan).encode() if plan is not None else None, timeout=timeout
        )
        if len(raw) > 1024 * 1024:
            raise ProbeError("invalid_probe_json")
        try:
            data = json.loads(raw)
        except (ValueError, UnicodeError):
            raise ProbeError("native_probe_failed" if process.returncode else "invalid_probe_json") from None
        if not isinstance(data, dict):
            raise ProbeError("invalid_probe_json")
        return process.returncode, data
    except subprocess.TimeoutExpired:
        raise ProbeError("test_timeout") from None
    except FileNotFoundError:
        raise ProbeError("native_probe_not_installed") from None
    except OSError:
        raise ProbeError("native_probe_failed") from None
    finally:
        # Kill the entire group, including an iperf3 child, on timeout or interruption.
        if process is not None and process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.communicate()


def _arguments(cfg, provider, direction, server=None, port=None):
    args = ["-provider", provider, "-direction", direction,
            "-streams", str(cfg["parallel"]), "-duration", str(cfg["seconds"]) + "s",
            "-connect-timeout", str(cfg["connect_timeout"]) + "s"]
    if cfg["bind_address"]:
        args += ["-bind", cfg["bind_address"]]
    if server is not None:
        args += ["-host", server["host"], "-port", str(port)]
    return args


def prepare(cfg, provider, direction, timeout, server=None, port=None):
    args = _arguments(cfg, provider, direction, server, port)
    code, plan = _invoke([*args, "-prepare"], timeout)
    try:
        addresses = plan["addresses"]
        if (code != 0 or plan["provider"] != provider or plan["direction"] != direction
                or not isinstance(addresses, dict) or not 1 <= len(addresses) <= cfg["parallel"]):
            raise ValueError()
        for host, address in addresses.items():
            if not isinstance(host, str) or not host:
                raise ValueError()
            if str(ipaddress.IPv4Address(address)) != address:
                raise ValueError()
    except (ValueError, TypeError, KeyError):
        raise ProbeError("invalid_probe_plan") from None
    return plan


def _positive(value):
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def execute(cfg, provider, direction, plan, timeout, server=None, port=None):
    args = _arguments(cfg, provider, direction, server, port)
    code, data = _invoke([*args, "-execute-plan"], timeout, plan)
    if code or data.get("status") != "ok":
        # Never copy raw errors (potential URLs and session identifiers) into
        # the result, events or external notifications.
        error = data.get("error")
        if provider == "iperf3" and isinstance(error, str) and "busy" in error.lower():
            raise ProbeError("server_busy")
        raise ProbeError("measurement_failed")
    try:
        if data["provider"] != provider or data["direction"] != direction:
            raise ValueError()
        if not _positive(data["mbps"]) or not _positive(data["duration_seconds"]):
            raise ValueError()
        if type(data["bytes"]) is not int or data["bytes"] <= 0:
            raise ValueError()
        accounting = data.get("accounting")
        if provider == "yandex" and direction == "upload" and accounting != "server_received_bytes":
            raise ValueError()
        raw_streams = data.get("streams", [])
        if not isinstance(raw_streams, list):
            raise ValueError()
        if provider != "iperf3" and not raw_streams:
            raise ValueError()
        streams = []
        actual = set()
        allowed = set(plan["addresses"].values())
        for s in raw_streams:
            if not isinstance(s, dict) or s.get("error"):
                raise ValueError()
            if type(s["bytes"]) is not int or s["bytes"] <= 0:
                raise ValueError()
            ips = s.get("remote_ips")
            if not isinstance(ips, list) or not ips or not set(ips) <= allowed:
                raise ValueError()
            # A very slow server-confirmed upload may reach the cutoff
            # before the first POST response; SSE still proves the bytes.
            if type(s["http_status"]) is not int or not (200 <= s["http_status"] < 300 or
                    s["http_status"] == 0 and accounting == "server_received_bytes"):
                raise ValueError()
            actual.update(ips)
            item = {"bytes": s["bytes"], "http_status": s["http_status"],
                    "remote_ips": sorted(set(ips))}
            for key in ("completed_requests", "stats_events"):
                if key in s:
                    if type(s[key]) is not int or s[key] < 0:
                        raise ValueError()
                    item[key] = s[key]
            if provider == "yandex" and direction == "upload" and item.get("stats_events", 0) < 2:
                raise ValueError()
            streams.append(item)
        if streams and sum(s["bytes"] for s in streams) != data["bytes"]:
            raise ValueError()
        retransmits = data.get("tcp_retransmits")
        if retransmits is not None and (type(retransmits) is not int or retransmits < 0):
            raise ValueError()
        return {"mbps": round(data["mbps"], 3), "bytes": data["bytes"],
                "measured_seconds": data["duration_seconds"],
                "duration_seconds": data["duration_seconds"],
                "tcp_retransmits": retransmits, "latency_ms": None, "latency_method": None,
                "accounting": accounting if accounting == "server_received_bytes" else "receiver_bytes",
                "remote_ips": sorted(actual or allowed), "streams": streams}
    except (ValueError, KeyError, TypeError, OverflowError):
        raise ProbeError("invalid_probe_json") from None
