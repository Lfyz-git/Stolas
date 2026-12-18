"""Native multi-provider measurement cycle; direction-specific evidence."""
import time
import uuid

from . import native_probe, probes
from .baseline import Baselines, BaselinePolicy, evaluate_direction
from .config import GROUPS
from .events import emit
from .runner import utcnow

DIRECTIONS = ("download", "upload")


def _sample(runner, result, deadline, provider, direction, operator,
            server=None, port=None, reason="primary", group="primary"):
    cfg = runner.cfg
    name = server["id"] if server else provider
    sample = {"server": name, "provider": provider, "operator": operator,
              "direction": direction, "group": group, "reason": reason,
              "time": utcnow(), "route_checks": [], "valid": False,
              "errors": [], "download": None, "upload": None}
    result["attempts"].append(sample)
    started = time.monotonic()
    try:
        plan = native_probe.prepare(cfg, provider, direction,
                                    min(15, runner._remaining(deadline)), server, port)
        addresses = sorted(set(plan["addresses"].values()))
        sample["endpoint"] = {"hosts": sorted(plan["addresses"]), "addresses": addresses}
        if port is not None:
            sample["endpoint"]["port"] = port
        # Discovery and DNS carry no throughput payload. Route checks cover the
        # exact resolved IPs that the native transport will use, not the API host.
        for address in addresses:
            runner._route_check(sample, cfg, address, deadline, result)
        phase = time.monotonic()
        try:
            sample[direction] = native_probe.execute(
                cfg, provider, direction, plan,
                min(cfg["process_timeout"], runner._remaining(deadline)), server, port
            )
        finally:
            result["timings"]["probe_seconds"] += time.monotonic() - phase
            for address in addresses:
                runner._route_check(sample, cfg, address, deadline, result)
        sample["valid"] = True
        return sample
    except probes.ProbeError as error:
        sample["errors"].append(error.kind)
        if error.kind.startswith("route_"):
            emit("wan_check_failed", "ERROR", test_id=result["id"], server=name, reason=error.kind)
            result["status"] = "route_blocked"
            raise
        if error.kind == "cycle_timeout":
            raise
        emit("server_busy" if error.kind == "server_busy" else "server_error",
             "WARNING", test_id=result["id"], server=name, reason=error.kind)
        return sample
    finally:
        sample["duration_seconds"] = round(time.monotonic() - started, 3)


def _reserve(runner, result, deadline, direction, reason):
    cfg = runner.cfg
    operators = cfg["measurement"]["reserve_operators"]
    for group in GROUPS:
        for server in runner._ordered_servers(group, deadline):
            busy = set()
            failures = 0
            attempts = 0
            limit = cfg["attempts_per_server"] + min(len(server["ports"]), cfg["busy_attempts_per_server"])
            while attempts < limit:
                ports = [p for p in server["ports"] if p not in busy]
                if not ports:
                    break
                port = ports[attempts % len(ports)]
                attempts += 1
                sample = _sample(runner, result, deadline, "iperf3", direction, operators[server["id"]],
                                 server=server, port=port, reason=reason, group=group)
                if sample["valid"]:
                    return
                if "server_busy" in sample["errors"]:
                    busy.add(port)
                    if len(busy) >= min(len(server["ports"]), cfg["busy_attempts_per_server"]):
                        break
                else:
                    failures += 1
                    if failures >= cfg["attempts_per_server"]:
                        break
                before = time.monotonic()
                time.sleep(min(cfg["retry_delay"], runner._remaining(deadline)))
                result["timings"]["retry_delay_seconds"] += time.monotonic() - before


def _eligible(sample, cfg):
    return sample["valid"] and (
        cfg["route"]["mode"] == "off" or
        bool(sample["route_checks"]) and all(check.get("verified") for check in sample["route_checks"])
    )


def _series(cfg, sample):
    # Server IDs and operators are explicit stable configuration identities.
    # CDN sessions and ephemeral IP addresses are never baseline identities.
    return f"{cfg['node']}/{sample['provider']}/{sample['operator']}/{sample['server']}/{sample['direction']}"


def _evaluate(runner, result, baselines, policy):
    cfg = runner.cfg
    blocked = result["status"] == "route_blocked"
    directions = {}
    for direction in DIRECTIONS:
        nominal = cfg["measurement"]["nominal_mbps"][direction]
        rows = []
        by_id = {}
        for index, sample in enumerate(result["attempts"]):
            if sample["direction"] != direction:
                continue
            valid = sample["valid"]
            eligible = not blocked and _eligible(sample, cfg)
            key = _series(cfg, sample)
            speed = sample[direction]["mbps"] if valid else None
            historical = baselines.get(key)
            if eligible:
                historical = baselines.observe(key, f"{result['id']}/{index}", speed, True,
                                               now=result["started_epoch"])
            sample["baseline_series"] = key
            sample["baseline_eligible"] = eligible
            rows.append({"attempt": index, "server": sample["server"], "provider": sample["provider"],
                         "operator": sample["operator"], "mbps": speed,
                         "eligible": eligible, "historical_mbps": historical,
                         "addresses": sample[direction]["remote_ips"] if valid else []})
            if valid:
                by_id[index] = sample
        evaluated = evaluate_direction(rows, nominal, policy)
        # A valid but unverified measurement is evidence of speed, not WAN health.
        if by_id and evaluated["channel_status"] == "measurement_failed":
            evaluated["channel_status"] = "capacity_unverified"
        candidates = [row for row in evaluated["measurements"] if row["attempt"] in by_id]
        trusted = [row for row in candidates if row["eligible"]]
        chosen = max(trusted or candidates, key=lambda row: row["mbps"], default=None)
        evaluated["selected"] = None if blocked or chosen is None else {
            "server": chosen["server"], "provider": chosen["provider"], "attempt": chosen["attempt"],
            **by_id[chosen["attempt"]][direction],
        }
        directions[direction] = evaluated
    result["directions"] = directions
    if blocked:
        return
    statuses = [d["channel_status"] for d in directions.values()]
    if "channel_degraded" in statuses:
        result["status"] = "low_confirmed"
        result["wan_alert"] = cfg["route"]["mode"] == "required"
    elif "measurement_failed" in statuses:
        result["status"] = "unavailable"
    elif all(s == "normal" for s in statuses):
        result["status"] = "ok"
    elif "capacity_unverified" in statuses:
        result["status"] = "capacity_unverified"
    else:
        result["status"] = "calibrating"
    # The simple top-level summary uses the best valid evidence per direction;
    # it explicitly identifies the source and never invents a common endpoint.
    down, up = (directions[d]["selected"] for d in DIRECTIONS)
    if down and up:
        result["primary"] = {"server": " / ".join(dict.fromkeys((down["server"], up["server"]))),
                             "group": "aggregate", "reason": "native_cycle", "valid": True,
                             "download": down, "upload": up}


def run_cycle(runner, timings):
    cfg = runner.cfg
    options = cfg["measurement"]
    policy = BaselinePolicy(**options["baseline"])
    baselines = Baselines(runner.store, policy)
    start = time.monotonic()
    deadline = start + cfg["cycle_timeout"]
    timings["probe_seconds"] = 0.0
    result = {"schema_version": 2, "id": str(uuid.uuid4()), "node": cfg["node"],
              "timings": timings, "time": utcnow(), "started_epoch": time.time(),
              "status": "unavailable", "wan_alert": False, "primary": None,
              "confirmation": None, "attempts": [], "errors": [],
              "parameters": {"ipv": 4, "protocol": "tcp", "parallel": cfg["parallel"],
                             "seconds": cfg["seconds"], "nominal_mbps": options["nominal_mbps"]}}
    emit("measurement_started", "DEBUG", test_id=result["id"])
    periodic = (runner.store.sequence() + 1) % cfg["reserve_every"] == 0
    try:
        for direction in DIRECTIONS:
            if options["yandex"]:
                _sample(runner, result, deadline, "yandex", direction, "yandex")
        # Collect both primary directions before any slow reserve. Regular
        # Selectel samples calibrate its independent historical baseline.
        if options["selectel"]:
            _sample(runner, result, deadline, "selectel", "download", "selectel",
                    reason="independent", group="additional")
        for direction in DIRECTIONS:
            nominal = options["nominal_mbps"][direction]
            healthy = any(s["direction"] == direction and _eligible(s, cfg) and
                          s[direction]["mbps"] >= nominal * policy.normal_ratio for s in result["attempts"])
            if periodic or not healthy:
                _reserve(runner, result, deadline, direction, "reserve" if healthy else "confirmation")
    except probes.ProbeError as error:
        result["errors"].append({"reason": error.kind})
    _evaluate(runner, result, baselines, policy)
    result["duration_seconds"] = round(time.monotonic() - start, 3)
    timings["orchestration_seconds"] = max(0, result["duration_seconds"] - timings["probe_seconds"])
    for key in timings:
        if key != "probe_process_starts":
            timings[key] = round(timings[key], 6)
    try:
        runner.store.save(result, cfg["history_limit"])
    except Exception:
        emit("history_error", "ERROR", test_id=result["id"], operation="save")
        raise
    emit("measurement_completed", test_id=result["id"], status=result["status"],
         duration_ms=round(result["duration_seconds"] * 1000),
         download_mbps=(result["directions"]["download"]["selected"] or {}).get("mbps"),
         upload_mbps=(result["directions"]["upload"]["selected"] or {}).get("mbps"))
    if result["wan_alert"]:
        emit("speed_degradation_confirmed", "WARNING", test_id=result["id"], status=result["status"])
    return result
