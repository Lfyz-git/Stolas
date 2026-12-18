import ipaddress
import json
import math
import socket
import subprocess
import time
import urllib.request
import urllib.error

from agent import __version__
from agent.probe_worker import bounded, current_session


class ProbeError(Exception):
    def __init__(self, kind, details=None):
        self.kind = kind
        self.details = details or {}
        super().__init__(kind)


def resolve(host, timeout=5):
    if current_session.get() is not None:
        return current_session.get().resolve(host, timeout)
    # Resolution runs in a child so a broken system resolver cannot hang a cycle.
    import sys
    code = "import socket,sys; print(socket.gethostbyname(sys.argv[1]))"
    try:
        p = subprocess.run([sys.executable, "-c", code, host], capture_output=True, text=True, timeout=timeout, check=True)
        return str(ipaddress.IPv4Address(p.stdout.strip()))
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        raise ProbeError("dns_error") from e


def guard(cfg, address, timeout=12):
    if cfg["route"]["mode"] == "off":
        return {"verified": False, "reason": "explicitly_disabled"}
    if current_session.get() is not None:
        return current_session.get().guard(cfg, address, timeout)
    import sys
    code = "from agent.probes import guard_main; guard_main()"
    try:
        budget = min(timeout, cfg["route"]["verification_timeout"])
        deadline = time.monotonic() + max(0.01, budget - 0.2)
        p = subprocess.run([sys.executable, "-c", code], input=json.dumps([cfg, address, deadline]), capture_output=True, text=True, timeout=budget, check=True)
        data = json.loads(p.stdout)
        if "error" in data:
            raise ProbeError(data["error"], data.get("details"))
        return data
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        raise ProbeError("route_verification_unavailable", {"verified": False, "verification_status": "unavailable",
                         "sources": [{"url": url, "status": "error", "reason": "guard_process_failed_or_timed_out"} for url in cfg["route"]["public_ip_urls"]]}) from e


def guard_main():
    import sys
    cfg, address, deadline = json.load(sys.stdin)
    try:
        # Startup/import time belongs to the same deadline as route lookup and HTTPS.
        print(json.dumps(_guard(cfg, address, max(0, deadline - time.monotonic()))))
    except ProbeError as e:
        print(json.dumps({"error": e.kind, "details": e.details}))


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _public_ipv4(value):
    ip = ipaddress.IPv4Address(value)
    # Some Python versions classify multicast and special-purpose prefixes
    # as global. A public WAN witness must report a usable unicast address.
    if (not ip.is_global or ip.is_multicast or ip.is_reserved
            or (ip.packed[:3] == bytes((192, 0, 0)) and ip.packed[3] not in (9, 10))):
        raise ProbeError("invalid_public_ipv4")
    return str(ip)


def _read_public_ip(url, timeout):
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        request = urllib.request.Request(url, headers={"User-Agent": "Stolas/" + __version__})
        with opener.open(request, timeout=timeout) as response:
            body = response.read(129)
            if len(body) > 128:
                raise ValueError("Oversized IP response")
            value = body.decode("ascii").strip()
            if value.startswith('"'):
                value = json.loads(value)
            if not isinstance(value, str):
                raise ValueError("Expected an IPv4 string")
            return _public_ipv4(value)
    except urllib.error.HTTPError:
        raise ProbeError("http_error") from None
    except urllib.error.URLError as error:
        reason = "dns_error" if isinstance(error.reason, socket.gaierror) else "timeout" if isinstance(error.reason, TimeoutError) else "connection_error"
        raise ProbeError(reason) from None
    except TimeoutError:
        raise ProbeError("timeout") from None
    except (ValueError, UnicodeError):
        raise ProbeError("invalid_ipv4") from None
    except OSError:
        raise ProbeError("connection_error") from None


def probe_public_ip(url, timeout):
    # The guard already runs in an isolated process. A daemon worker bounds each
    # witness, including DNS and slow response bodies, without another interpreter.
    # Timed-out workers cannot publish late results to another witness's queue or
    # delay guard-process exit; the parent still enforces the hard overall deadline.
    try:
        return str(ipaddress.IPv4Address(bounded(lambda: _read_public_ip(url, timeout), timeout)))
    except TimeoutError:
        raise ProbeError("timeout") from None
    except ProbeError:
        raise
    except Exception:
        raise ProbeError("probe_failed") from None


def _guard(cfg, address, timeout=None):
    r = cfg["route"]
    if r["mode"] == "off":
        return {"verified": False, "reason": "explicitly_disabled"}
    if not r["expected_public_cidrs"]:
        raise ProbeError("route_unconfigured")
    deadline = time.monotonic() + (timeout if timeout is not None else r["verification_timeout"])
    details = {"verified": False, "egress_verified": False, "allow_measurement": False,
               "verification_status": "unavailable", "sources": [],
               "timings": {"local_route_seconds": 0.0, "https_witness_seconds": 0.0}}
    try:
        cmd = ["ip", "-j", "-4", "route", "get", address]
        if cfg["bind_address"]:
            cmd += ["from", cfg["bind_address"]]
        route_started = time.monotonic()
        try:
            route = json.loads(subprocess.run(cmd, capture_output=True, text=True, timeout=min(3, max(0.01, deadline - time.monotonic())), check=True).stdout)[0]
        finally:
            details["timings"]["local_route_seconds"] = round(time.monotonic() - route_started, 6)
        if r["interface"] and route.get("dev") != r["interface"]:
            raise ProbeError("route_interface_mismatch")
        if r["gateway"] and route.get("gateway") != r["gateway"]:
            raise ProbeError("route_gateway_mismatch")
        observations = []
        allowed = []
        for index, url in enumerate(r["public_ip_urls"]):
            remaining = deadline - time.monotonic()
            witness = {"url": url}
            details["sources"].append(witness)
            if remaining <= 0.05:
                witness.update(status="error", reason="budget_exhausted")
                continue
            witness_started = time.monotonic()
            try:
                value = _public_ipv4(probe_public_ip(url, min(r["source_timeout"], remaining / (len(r["public_ip_urls"]) - index))))
                observations.append(value)
                matches = any(ipaddress.IPv4Address(value) in ipaddress.IPv4Network(n) for n in r["expected_public_cidrs"])
                witness.update(status="ok", ip=value, allowed=matches)
                if matches:
                    allowed.append(value)
                if len(allowed) >= r["min_confirmations"]:
                    details["sources"].extend({"url": skipped, "status": "skipped", "reason": "confirmations_satisfied"}
                                             for skipped in r["public_ip_urls"][index + 1:])
                    break
            except ProbeError as error:
                witness.update(status="error", reason=error.kind)
            finally:
                witness["elapsed_seconds"] = round(time.monotonic() - witness_started, 6)
                details["timings"]["https_witness_seconds"] += witness["elapsed_seconds"]
        details.update(interface=route.get("dev"), gateway=route.get("gateway"), method="local_route_and_https_sources")
        if observations and not allowed:
            details["verification_status"] = "mismatch"
            raise ProbeError("route_public_ip_mismatch", details)
        if len(allowed) < r["min_confirmations"]:
            raise ProbeError("route_verification_unavailable", details)
        if len(set(observations)) > 1 and allowed:
            # HTTPS destinations may use different WANs. A LAN gateway is not
            # evidence of the external egress chosen for the iperf destination.
            return {**details, "verification_status": "mixed", "allow_measurement": True,
                    "warning": "mixed_routing", "public_ip": allowed[0]}
        return {**details, "verified": True, "allow_measurement": True,
                "verification_status": "verified", "public_ip": observations[0]}
    except ProbeError as error:
        if not error.details:
            error.details = {**details, "verification_status": "mismatch" if error.kind.endswith("_mismatch") else "unavailable"}
        raise
    except (OSError, ValueError, KeyError, IndexError, subprocess.SubprocessError) as e:
        raise ProbeError("route_verification_unavailable", details) from e


def parse_iperf(data):
    if data.get("error"):
        message = str(data["error"]).lower()
        raise ProbeError("server_busy" if "busy" in message else "iperf_error")
    try:
        end = data["end"]
        receiver = end["sum_received"]
        sender = end["sum_sent"]
        bps, seconds = receiver["bits_per_second"], receiver["seconds"]
        if any(type(v) not in (int, float) or not math.isfinite(v) for v in (bps, seconds)) or bps < 0 or seconds <= 0:
            raise ValueError()
        retransmits = sender.get("retransmits")
        if retransmits is not None and (type(retransmits) is not int or retransmits < 0):
            raise ValueError()
        return {"mbps": round(bps / 1000000, 3), "tcp_retransmits": retransmits,
                "measured_seconds": seconds, "latency_ms": None, "latency_method": None}
    except (KeyError, TypeError, ValueError) as e:
        raise ProbeError("invalid_iperf_json") from e


def measure(cfg, address, port, reverse, timeout):
    cmd = ["iperf3", "-4", "-c", address, "-p", str(port), "-J", "-P", str(cfg["parallel"]),
           "-t", str(cfg["seconds"]), "--connect-timeout", str(cfg["connect_timeout"] * 1000)]
    if reverse:
        cmd.append("-R")
    if cfg["bind_address"]:
        cmd += ["-B", cfg["bind_address"]]
    start = time.monotonic()
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        data = json.loads(p.stdout)
        if not isinstance(data, dict):
            raise ValueError()
        result = parse_iperf(data)
        if p.returncode:
            raise ProbeError("iperf_exit_error")
        result["duration_seconds"] = round(time.monotonic() - start, 3)
        return result
    except subprocess.TimeoutExpired as e:
        raise ProbeError("test_timeout") from e
    except FileNotFoundError as e:
        raise ProbeError("iperf_not_installed") from e
    except (OSError, ValueError) as e:
        raise ProbeError("invalid_iperf_json") from e
