#!/usr/bin/env python3
"""Stage 1 exposure service foundation."""

import json
import os
import re
import threading
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit


STATE_FILE = os.environ.get(
    "STATE_FILE", os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json")
)
ID_PATTERN = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
PACKAGE_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
VERSION_PATTERN = re.compile(
    r"^(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})$"
)
STATE_LOCK = threading.RLock()
ROOT = {"reset": None, "events": [], "idem": {}}


class ApiError(Exception):
    def __init__(self, status, code, message=None):
        super().__init__(message or code)
        self.status = status
        self.code = code
        self.message = message or code


class IdempotentReplay(Exception):
    def __init__(self, status, payload):
        self.status = status
        self.payload = payload


def validation_error(message="validation failed"):
    return ApiError(422, "validation_failed", message)


def is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def version_key(version):
    if not isinstance(version, str):
        raise validation_error("bad version")
    match = VERSION_PATTERN.fullmatch(version)
    if not match:
        raise validation_error("bad version")
    return tuple(int(part) for part in match.groups())


def validate_package(package):
    if not isinstance(package, str) or not PACKAGE_PATTERN.fullmatch(package):
        raise validation_error()
    return package


def validate_ranges(ranges):
    if not isinstance(ranges, list) or not 1 <= len(ranges) <= 10:
        raise validation_error()
    validated = []
    for version_range in ranges:
        if (
            not isinstance(version_range, dict)
            or set(version_range) != {"introduced", "fixed"}
        ):
            raise validation_error()
        introduced = version_range["introduced"]
        fixed = version_range["fixed"]
        if introduced is not None:
            version_key(introduced)
        if fixed is not None:
            version_key(fixed)
        if introduced is not None and fixed is not None:
            if version_key(introduced) >= version_key(fixed):
                raise validation_error()
        validated.append({"introduced": introduced, "fixed": fixed})
    return validated


def check_fields(payload, allowed, required):
    if not isinstance(payload, dict):
        raise validation_error()
    if set(payload) - set(allowed):
        raise validation_error("unknown field")
    if set(required) - set(payload):
        raise validation_error("missing field")


def validate_day(payload):
    day = payload.get("day")
    if not is_int(day) or day < 0:
        raise validation_error()
    return day


def validate_reset(payload):
    required = {"teams", "deployments", "feed_token", "scanner_token", "ops_token"}
    if not isinstance(payload, dict) or set(payload) != required:
        raise validation_error()
    if not isinstance(payload["teams"], list) or not isinstance(payload["deployments"], list):
        raise validation_error()

    teams = []
    team_ids = set()
    tokens = set()
    for team in payload["teams"]:
        if not isinstance(team, dict) or set(team) != {"team_id", "token"}:
            raise validation_error()
        team_id = team["team_id"]
        token = team["token"]
        if not isinstance(team_id, str) or not ID_PATTERN.fullmatch(team_id):
            raise validation_error()
        if not isinstance(token, str) or not token:
            raise validation_error()
        if team_id in team_ids or token in tokens:
            raise validation_error("duplicate team ID or token")
        team_ids.add(team_id)
        tokens.add(token)
        teams.append({"team_id": team_id, "token": token})

    deployments = []
    deployment_ids = set()
    for deployment in payload["deployments"]:
        fields = {"deployment_id", "team_id", "criticality", "windows"}
        if not isinstance(deployment, dict) or set(deployment) != fields:
            raise validation_error()
        deployment_id = deployment["deployment_id"]
        team_id = deployment["team_id"]
        criticality = deployment["criticality"]
        windows = deployment["windows"]
        if not isinstance(deployment_id, str) or not ID_PATTERN.fullmatch(deployment_id):
            raise validation_error()
        if (
            deployment_id in deployment_ids
            or not isinstance(team_id, str)
            or team_id not in team_ids
        ):
            raise validation_error("duplicate deployment ID or unknown team")
        if not is_int(criticality) or not 1 <= criticality <= 5:
            raise validation_error()
        if (
            not isinstance(windows, list)
            or not windows
            or any(not is_int(day) or day < 0 or day > 6 for day in windows)
            or len(set(windows)) != len(windows)
        ):
            raise validation_error()
        deployment_ids.add(deployment_id)
        deployments.append(
            {
                "deployment_id": deployment_id,
                "team_id": team_id,
                "criticality": criticality,
                "windows": list(windows),
            }
        )

    result = {"teams": teams, "deployments": deployments}
    for name in ("feed_token", "scanner_token", "ops_token"):
        token = payload[name]
        if not isinstance(token, str) or not token or token in tokens:
            raise validation_error("tokens must be unique non-empty strings")
        tokens.add(token)
        result[name] = token
    return result


def load_state():
    global ROOT
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as state_file:
            saved = json.load(state_file)
    except FileNotFoundError:
        ROOT = {"reset": None, "events": [], "idem": {}}
        return
    if not isinstance(saved, dict) or "reset" not in saved:
        raise RuntimeError("invalid state file")
    saved.setdefault("events", [])
    saved.setdefault("idem", {})
    if not isinstance(saved["events"], list) or not isinstance(saved["idem"], dict):
        raise RuntimeError("invalid state file")
    if saved["reset"] is not None:
        saved["reset"] = validate_reset(saved["reset"])
    ROOT = saved


def validate_import_root(root):
    if not isinstance(root, dict) or set(root) != {"reset", "events", "idem"}:
        raise validation_error()
    if not isinstance(root["events"], list) or not isinstance(root["idem"], dict):
        raise validation_error()
    reset = validate_reset(root["reset"])
    deployments = {
        deployment["deployment_id"]: deployment for deployment in reset["deployments"]
    }
    releases = set()
    advisory_ids = set()
    plan_days = set()
    highest_day = 0

    for expected_seq, event in enumerate(root["events"], start=1):
        if not isinstance(event, dict) or set(event) != {"seq", "day", "type", "data"}:
            raise validation_error()
        if (
            not is_int(event["seq"])
            or event["seq"] != expected_seq
            or not is_int(event["day"])
            or event["day"] < highest_day
            or not isinstance(event["data"], dict)
        ):
            raise validation_error()
        highest_day = event["day"]
        event_type = event["type"]
        data = event["data"]

        if event_type == "release":
            check_fields(data, {"package", "version", "day"}, {"package", "version", "day"})
            package = validate_package(data["package"])
            version_key(data["version"])
            if not is_int(data["day"]) or data["day"] != event["day"]:
                raise validation_error()
            release = (package, data["version"])
            if release in releases:
                raise validation_error()
            releases.add(release)
        elif event_type == "advisory":
            fields = {"advisory_id", "package", "ranges", "severity", "likelihood"}
            check_fields(data, fields, fields)
            advisory_id = data["advisory_id"]
            if (
                not isinstance(advisory_id, str)
                or not ID_PATTERN.fullmatch(advisory_id)
                or advisory_id in advisory_ids
            ):
                raise validation_error()
            validate_package(data["package"])
            validate_ranges(data["ranges"])
            if (
                not is_int(data["severity"])
                or not 0 <= data["severity"] <= 100
                or not is_int(data["likelihood"])
                or not 0 <= data["likelihood"] <= 1000
            ):
                raise validation_error()
            advisory_ids.add(advisory_id)
        elif event_type == "scan":
            check_fields(data, {"deployment_id", "packages"}, {"deployment_id", "packages"})
            if (
                not isinstance(data["deployment_id"], str)
                or not ID_PATTERN.fullmatch(data["deployment_id"])
                or data["deployment_id"] not in deployments
                or not isinstance(data["packages"], list)
            ):
                raise validation_error()
            seen = set()
            for package_item in data["packages"]:
                check_fields(
                    package_item,
                    {"package", "version"},
                    {"package", "version"},
                )
                package = validate_package(package_item["package"])
                version_key(package_item["version"])
                if package in seen or (package, package_item["version"]) not in releases:
                    raise validation_error()
                seen.add(package)
        elif event_type == "plan":
            check_fields(data, {"plan"}, {"plan"})
            plan = data["plan"]
            check_fields(plan, {"day", "slots", "upgrades"}, {"day", "slots", "upgrades"})
            if (
                not is_int(plan["day"])
                or plan["day"] != event["day"]
                or plan["day"] in plan_days
                or not is_int(plan["slots"])
                or not 0 <= plan["slots"] <= 1000
                or not isinstance(plan["upgrades"], list)
            ):
                raise validation_error()
            upgraded = set()
            for upgrade in plan["upgrades"]:
                check_fields(
                    upgrade,
                    {"deployment_id", "package", "version"},
                    {"deployment_id", "package", "version"},
                )
                deployment_id = upgrade["deployment_id"]
                package = validate_package(upgrade["package"])
                version_key(upgrade["version"])
                deployment_package = (deployment_id, package)
                if (
                    not isinstance(deployment_id, str)
                    or not ID_PATTERN.fullmatch(deployment_id)
                    or deployment_id not in deployments
                    or upgrade["version"] not in {
                        version for released_package, version in releases
                        if released_package == package
                    }
                    or deployment_package in upgraded
                ):
                    raise validation_error()
                upgraded.add(deployment_package)
            plan_days.add(plan["day"])
        else:
            raise validation_error()

    for scope, record in root["idem"].items():
        if not isinstance(scope, str) or "\n" not in scope:
            raise validation_error()
        role, key = scope.split("\n", 1)
        if role not in {"ops", "feed", "scanner", "team"} or not 1 <= len(key) <= 200 or "\n" in key:
            raise validation_error()
        check_fields(
            record,
            {"path", "body", "status", "payload"},
            {"path", "body", "status", "payload"},
        )
        if (
            not isinstance(record["path"], str)
            or not record["path"].startswith("/")
            or not isinstance(record["body"], dict)
            or not is_int(record["status"])
            or not 200 <= record["status"] <= 599
            or not isinstance(record["payload"], dict)
        ):
            raise validation_error()

    candidate = deepcopy(root)
    candidate["reset"] = reset
    try:
        derive_state(candidate)
    except (KeyError, TypeError, ValueError, IndexError) as exc:
        raise validation_error() from exc
    return candidate


def save_state(state):
    parent = os.path.dirname(os.path.abspath(STATE_FILE))
    os.makedirs(parent, exist_ok=True)
    temporary = STATE_FILE + ".tmp"
    with open(temporary, "w", encoding="utf-8") as state_file:
        json.dump(state, state_file, separators=(",", ":"))
        state_file.flush()
        os.fsync(state_file.fileno())
    os.replace(temporary, STATE_FILE)


def derive_state(root=None):
    state = ROOT if root is None else root
    reset = state["reset"]
    teams = {team["team_id"]: team for team in reset["teams"]}
    deployments = {
        deployment["deployment_id"]: deployment for deployment in reset["deployments"]
    }
    releases = set()
    advisories = {}
    scans = {deployment_id: [] for deployment_id in deployments}
    plans = {}
    highest_day = 0
    for event in state["events"]:
        day = event["day"]
        event_data = event["data"]
        highest_day = max(highest_day, day)
        if event["type"] == "release":
            releases.add((event_data["package"], event_data["version"]))
        elif event["type"] == "advisory":
            advisories[event_data["advisory_id"]] = {
                **event_data,
                "published_day": day,
                "exploited_day": None,
            }
        elif event["type"] == "scan":
            scans[event_data["deployment_id"]].append(
                {"day": day, "seq": event["seq"], "packages": event_data["packages"]}
            )
        elif event["type"] == "plan":
            plans[day] = event_data["plan"]
    return {
        "teams": teams,
        "deployments": deployments,
        "releases": releases,
        "advisories": advisories,
        "scans": scans,
        "plans": plans,
        "highest_day": highest_day,
    }


def release_record(release):
    return {
        "package": release["package"],
        "version": release["version"],
        "day": release["day"],
    }


def advisory_record(advisory):
    return {
        "advisory_id": advisory["advisory_id"],
        "package": advisory["package"],
        "ranges": advisory["ranges"],
        "severity": advisory["severity"],
        "likelihood": advisory["likelihood"],
        "published_day": advisory["published_day"],
        "exploited_day": advisory["exploited_day"],
    }


def deployment_record(deployment, state):
    scans = state["scans"][deployment["deployment_id"]]
    latest = max(scans, key=lambda scan: (scan["day"], scan["seq"])) if scans else None
    packages = (
        sorted(latest["packages"], key=lambda item: item["package"]) if latest else []
    )
    return {
        **deployment,
        "windows": list(deployment["windows"]),
        "packages": [{"package": item["package"], "version": item["version"]} for item in packages],
        "last_scan_day": max(scan["day"] for scan in scans) if scans else None,
    }


def is_affected(version, version_range):
    key = version_key(version)
    introduced = version_range["introduced"]
    fixed = version_range["fixed"]
    return (
        (introduced is None or key >= version_key(introduced))
        and (fixed is None or key < version_key(fixed))
    )


def fix_days(severity):
    if severity >= 90:
        return 7
    if severity >= 70:
        return 30
    if severity >= 40:
        return 90
    return 180


def compute_exposures(root, read_day):
    events = root["events"]
    moments = sorted({event["day"] for event in events if event["day"] <= read_day} | {read_day})
    opened_at = {}
    current = {}
    for day in moments:
        snapshot_root = dict(root)
        snapshot_root["events"] = [event for event in events if event["day"] <= day]
        state = derive_state(snapshot_root)
        active = {}
        for deployment_id, deployment in state["deployments"].items():
            scans = state["scans"][deployment_id]
            if not scans:
                continue
            latest = max(scans, key=lambda scan: (scan["day"], scan["seq"]))
            installed = {
                item["package"]: item["version"] for item in latest["packages"]
            }
            for advisory_id, advisory in state["advisories"].items():
                version = installed.get(advisory["package"])
                if version is None:
                    continue
                if any(is_affected(version, item) for item in advisory["ranges"]):
                    active[(deployment_id, advisory_id)] = (
                        deployment,
                        advisory,
                        version,
                    )
        for key in list(opened_at):
            if key not in active:
                del opened_at[key]
        for key in active:
            if key not in opened_at:
                opened_at[key] = day
        current = active

    exposures = []
    for (deployment_id, advisory_id), (deployment, advisory, version) in sorted(current.items()):
        opened_day = opened_at[(deployment_id, advisory_id)]
        severity = advisory["severity"]
        fix_by = opened_day + fix_days(severity)
        exploited_day = advisory["exploited_day"]
        exposures.append(
            {
                "deployment_id": deployment_id,
                "advisory_id": advisory_id,
                "package": advisory["package"],
                "version": version,
                "opened_day": opened_day,
                "fix_by": fix_by,
                "exploited": exploited_day is not None and exploited_day <= read_day,
                "overdue": read_day > fix_by,
                "_severity": severity,
                "_criticality": deployment["criticality"],
                "_exploited_day": exploited_day,
            }
        )
    return exposures


def exposure_weight(exposure, day):
    value = exposure["_criticality"] * exposure["_severity"]
    if exposure["_exploited_day"] is not None and exposure["_exploited_day"] <= day:
        value *= 10
    if day > exposure["fix_by"]:
        value *= 5
    return value


def make_plan(state, day, slots, root):
    open_exposures = compute_exposures(root, state["highest_day"])
    candidates = set()
    for exposure in open_exposures:
        deployment = state["deployments"][exposure["deployment_id"]]
        if day % 7 not in deployment["windows"]:
            continue
        advisory = state["advisories"][exposure["advisory_id"]]
        current_version = version_key(exposure["version"])
        for package, version in state["releases"]:
            if package != exposure["package"] or version_key(version) <= current_version:
                continue
            if not any(is_affected(version, item) for item in advisory["ranges"]):
                candidates.add((exposure["deployment_id"], package, version))

    upgrades = []
    used = set()
    while len(upgrades) < slots:
        best = None
        best_gain = 0
        for deployment_id, package, version in sorted(
            candidates, key=lambda item: (item[0], item[1], version_key(item[2]))
        ):
            if (deployment_id, package) in used:
                continue
            deployment = state["deployments"][deployment_id]
            gain = 0
            for exposure in open_exposures:
                if exposure["deployment_id"] != deployment_id or exposure["package"] != package:
                    continue
                advisory = state["advisories"][exposure["advisory_id"]]
                if not any(is_affected(version, item) for item in advisory["ranges"]):
                    gain += exposure_weight(exposure, day) + exposure["_severity"]
            active_advisories = {
                exposure["advisory_id"]
                for exposure in open_exposures
                if exposure["deployment_id"] == deployment_id
            }
            for advisory_id, advisory in state["advisories"].items():
                if advisory["package"] != package or advisory_id in active_advisories:
                    continue
                if any(is_affected(version, item) for item in advisory["ranges"]):
                    multiplier = (
                        10
                        if advisory["exploited_day"] is not None
                        and advisory["exploited_day"] <= day
                        else 1
                    )
                    gain -= deployment["criticality"] * advisory["severity"] * multiplier
            if gain > best_gain:
                best = (deployment_id, package, version)
                best_gain = gain
        if best is None:
            break
        deployment_id, package, version = best
        upgrades.append(
            {
                "deployment_id": deployment_id,
                "package": package,
                "version": version,
            }
        )
        used.add((deployment_id, package))
        open_exposures = [
            exposure
            for exposure in open_exposures
            if not (
                exposure["deployment_id"] == deployment_id
                and exposure["package"] == package
                and not any(
                    is_affected(version, item)
                    for item in state["advisories"][exposure["advisory_id"]]["ranges"]
                )
            )
        ]
    upgrades.sort(key=lambda item: (item["deployment_id"], item["package"]))
    return {"day": day, "slots": slots, "upgrades": upgrades}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, _format, *_args):
        return

    def do_GET(self):
        self.handle_request("GET")

    def do_POST(self):
        self.handle_request("POST")

    def send_json(self, status, payload=None):
        body = b"" if payload is None else json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def read_json_body(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as exc:
            raise validation_error() from exc
        if length <= 0 or length > 1_048_576:
            raise validation_error()
        try:
            return json.loads(self.rfile.read(length))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise validation_error("malformed JSON") from exc

    def handle_request(self, method):
        with STATE_LOCK:
            try:
                status, payload = self.route(method)
            except IdempotentReplay as replay:
                status, payload = replay.status, replay.payload
            except ApiError as error:
                status = error.status
                payload = {"error": {"code": error.code, "message": error.message}}
            except (OSError, ValueError):
                status = 500
                payload = {"error": {"code": "internal", "message": "internal server error"}}
            self.send_json(status, payload)

    def route(self, method):
        global ROOT
        parsed = urlsplit(self.path)
        path = parsed.path.rstrip("/") or "/"
        parsed_query = parse_qs(parsed.query, keep_blank_values=True)
        if any(len(values) != 1 for values in parsed_query.values()):
            raise validation_error()
        query = {key: values[0] for key, values in parsed_query.items()}
        if method == "GET" and path == "/health":
            return 200, {"status": "ok"}

        if method == "POST" and path == "/_test/reset":
            updated = {
                "reset": validate_reset(self.read_json_body()),
                "events": [],
                "idem": {},
            }
            save_state(updated)
            ROOT = updated
            return 204, None

        if method == "GET" and path == "/_test/export":
            if query:
                raise validation_error("unknown query field")
            if ROOT["reset"] is None:
                raise ApiError(404, "not_found")
            return 200, {"format": "exposure-export-v1", "stage": 1, "root": ROOT}

        if method == "POST" and path == "/_test/import":
            if query:
                raise validation_error("unknown query field")
            return self.import_state(self.read_json_body())

        if ROOT["reset"] is None:
            raise ApiError(404, "not_found", "not reset")

        path_parts = [unquote(part) for part in path.split("/") if part]
        reset = ROOT["reset"]
        token = None
        authorization = self.headers.get("Authorization", "")
        if authorization.startswith("Bearer "):
            token = authorization[len("Bearer ") :]

        caller_role = None
        team_id = None
        if token == reset["ops_token"]:
            caller_role = "ops"
        elif token == reset["feed_token"]:
            caller_role = "feed"
        elif token == reset["scanner_token"]:
            caller_role = "scanner"
        else:
            for team in reset["teams"]:
                if token == team["token"]:
                    caller_role = "team"
                    team_id = team["team_id"]
                    break
        if caller_role is None:
            raise ApiError(401, "unauthenticated")
        caller = {"role": caller_role}
        if team_id is not None:
            caller["team_id"] = team_id

        if method == "GET" and len(path_parts) == 2 and path_parts[0] == "deployments":
            if query:
                raise validation_error("unknown query field")
            if caller_role not in ("ops", "team"):
                raise ApiError(403, "forbidden")
            state = derive_state()
            deployment = state["deployments"].get(path_parts[1])
            if deployment is None or (
                caller_role == "team" and deployment["team_id"] != team_id
            ):
                raise ApiError(404, "not_found")
            return 200, {"deployment": deployment_record(deployment, state)}

        if method == "GET" and path_parts == ["exposures"]:
            if caller_role not in ("ops", "team"):
                raise ApiError(403, "forbidden")
            return self.list_exposures(query, caller)

        if method == "GET" and path_parts == ["summary"]:
            if caller_role != "ops":
                raise ApiError(403, "forbidden")
            if query:
                raise validation_error("unknown query field")
            state = derive_state()
            exposures = compute_exposures(ROOT, state["highest_day"])
            return 200, {
                "day": state["highest_day"],
                "open_exposures": len(exposures),
                "overdue": sum(1 for item in exposures if item["overdue"]),
                "exploited_open": sum(1 for item in exposures if item["exploited"]),
                "risk": sum(
                    exposure_weight(item, state["highest_day"]) for item in exposures
                ),
            }

        is_write_route = path_parts in (["releases"], ["advisories"], ["plans"]) or (
            len(path_parts) == 3
            and path_parts[0] == "deployments"
            and path_parts[2] == "scans"
        )
        if method == "POST" and is_write_route:
            return self.write_route(path_parts, path, self.read_json_body(), caller)
        raise ApiError(404, "not_found")

    def list_exposures(self, query, caller):
        allowed = {"deployment_id", "limit", "after"}
        if set(query) - allowed:
            raise validation_error("unknown query field")
        state = derive_state()
        deployment_filter = query.get("deployment_id")
        if deployment_filter is not None:
            deployment = state["deployments"].get(deployment_filter)
            if deployment is None or (
                caller["role"] == "team"
                and deployment["team_id"] != caller["team_id"]
            ):
                raise ApiError(404, "not_found")

        limit = 100
        if "limit" in query:
            if not query["limit"].isdigit():
                raise validation_error()
            limit = int(query["limit"])
            if not 1 <= limit <= 500:
                raise validation_error()

        after = None
        if "after" in query:
            parts = query["after"].split("/")
            if (
                len(parts) != 2
                or not ID_PATTERN.fullmatch(parts[0])
                or not ID_PATTERN.fullmatch(parts[1])
            ):
                raise validation_error()
            after = tuple(parts)

        exposures = compute_exposures(ROOT, state["highest_day"])
        if caller["role"] == "team":
            exposures = [
                item
                for item in exposures
                if state["deployments"][item["deployment_id"]]["team_id"]
                == caller["team_id"]
            ]
        if deployment_filter is not None:
            exposures = [
                item for item in exposures if item["deployment_id"] == deployment_filter
            ]
        exposures.sort(key=lambda item: (item["deployment_id"], item["advisory_id"]))
        if after is not None:
            exposures = [
                item
                for item in exposures
                if (item["deployment_id"], item["advisory_id"]) > after
            ]
        page = exposures[:limit]
        public = [
            {key: value for key, value in item.items() if not key.startswith("_")}
            for item in page
        ]
        return 200, {"exposures": public, "has_more": len(exposures) > limit}

    def import_state(self, payload):
        global ROOT
        if (
            not isinstance(payload, dict)
            or set(payload) != {"format", "stage", "root"}
            or payload["format"] != "exposure-export-v1"
            or not is_int(payload["stage"])
            or payload["stage"] != 1
        ):
            raise validation_error()
        candidate = validate_import_root(payload["root"])
        save_state(candidate)
        ROOT = candidate
        return 204, None

    def require_role(self, caller, role):
        if caller["role"] != role:
            raise ApiError(403, "forbidden")

    def begin_idempotent(self, caller, path, payload):
        key = self.headers.get("Idempotency-Key")
        if key is None or not 1 <= len(key) <= 200:
            raise validation_error("missing idempotency key")
        scope = caller["role"] + "\n" + key
        existing = ROOT["idem"].get(scope)
        if existing is not None:
            if existing["path"] == path and existing["body"] == payload:
                raise IdempotentReplay(existing["status"], existing["payload"])
            raise ApiError(409, "idempotency_key_reuse")
        return scope

    def cache_idempotent_error(self, scope, path, payload, error):
        global ROOT
        candidate = deepcopy(ROOT)
        candidate["idem"][scope] = {
            "path": path,
            "body": payload,
            "status": error.status,
            "payload": {"error": {"code": error.code, "message": error.message}},
        }
        save_state(candidate)
        ROOT = candidate
        raise error

    def commit_idempotent(self, scope, path, payload, status, event, make_response):
        global ROOT
        candidate = deepcopy(ROOT)
        candidate["events"].append(event)
        state_after = derive_state(candidate)
        response = make_response(state_after)
        candidate["idem"][scope] = {
            "path": path,
            "body": payload,
            "status": status,
            "payload": response,
        }
        save_state(candidate)
        ROOT = candidate
        return status, response

    def write_route(self, parts, path, payload, caller):
        if parts == ["releases"]:
            self.require_role(caller, "feed")
            check_fields(payload, {"package", "version", "day"}, {"package", "version", "day"})
            package = validate_package(payload["package"])
            version = payload["version"]
            version_key(version)
            day = validate_day(payload)
            scope = self.begin_idempotent(caller, path, payload)
            state = derive_state()
            try:
                if day < state["highest_day"]:
                    raise ApiError(409, "stale_time")
                if (package, version) in state["releases"]:
                    raise ApiError(409, "already_released")
            except ApiError as error:
                self.cache_idempotent_error(scope, path, payload, error)
            data = {"package": package, "version": version, "day": day}
            event = {
                "seq": len(ROOT["events"]) + 1,
                "day": day,
                "type": "release",
                "data": data,
            }
            return self.commit_idempotent(
                scope,
                path,
                payload,
                201,
                event,
                lambda _state: {"release": release_record(data)},
            )

        if parts == ["advisories"]:
            self.require_role(caller, "feed")
            fields = {
                "advisory_id",
                "package",
                "ranges",
                "severity",
                "likelihood",
                "day",
            }
            check_fields(payload, fields, fields)
            advisory_id = payload["advisory_id"]
            if not isinstance(advisory_id, str) or not ID_PATTERN.fullmatch(advisory_id):
                raise validation_error()
            package = validate_package(payload["package"])
            ranges = validate_ranges(payload["ranges"])
            severity = payload["severity"]
            likelihood = payload["likelihood"]
            day = validate_day(payload)
            if not is_int(severity) or not 0 <= severity <= 100:
                raise validation_error()
            if not is_int(likelihood) or not 0 <= likelihood <= 1000:
                raise validation_error()
            scope = self.begin_idempotent(caller, path, payload)
            state = derive_state()
            try:
                if day < state["highest_day"]:
                    raise ApiError(409, "stale_time")
                if advisory_id in state["advisories"]:
                    raise ApiError(409, "already_exists")
            except ApiError as error:
                self.cache_idempotent_error(scope, path, payload, error)
            data = {
                "advisory_id": advisory_id,
                "package": package,
                "ranges": ranges,
                "severity": severity,
                "likelihood": likelihood,
            }
            event = {
                "seq": len(ROOT["events"]) + 1,
                "day": day,
                "type": "advisory",
                "data": data,
            }
            return self.commit_idempotent(
                scope,
                path,
                payload,
                201,
                event,
                lambda state_after: {
                    "advisory": advisory_record(state_after["advisories"][advisory_id])
                },
            )

        if len(parts) == 3 and parts[0] == "deployments" and parts[2] == "scans":
            self.require_role(caller, "scanner")
            state = derive_state()
            deployment_id = parts[1]
            if deployment_id not in state["deployments"]:
                raise ApiError(404, "not_found")
            check_fields(payload, {"day", "packages"}, {"day", "packages"})
            day = validate_day(payload)
            if not isinstance(payload["packages"], list):
                raise validation_error()
            packages = []
            seen = set()
            for item in payload["packages"]:
                check_fields(item, {"package", "version"}, {"package", "version"})
                package = validate_package(item["package"])
                version = item["version"]
                version_key(version)
                if package in seen:
                    raise validation_error("duplicate package")
                seen.add(package)
                packages.append({"package": package, "version": version})
            scope = self.begin_idempotent(caller, path, payload)
            try:
                if day < state["highest_day"]:
                    raise ApiError(409, "stale_time")
                for item in packages:
                    if (item["package"], item["version"]) not in state["releases"]:
                        raise ApiError(409, "unknown_release")
            except ApiError as error:
                self.cache_idempotent_error(scope, path, payload, error)
            event_data = {"deployment_id": deployment_id, "packages": packages}
            event = {
                "seq": len(ROOT["events"]) + 1,
                "day": day,
                "type": "scan",
                "data": event_data,
            }
            return self.commit_idempotent(
                scope,
                path,
                payload,
                200,
                event,
                lambda state_after: {
                    "deployment": deployment_record(
                        state_after["deployments"][deployment_id], state_after
                    )
                },
            )

        if parts == ["plans"]:
            self.require_role(caller, "ops")
            check_fields(payload, {"day", "slots"}, {"day", "slots"})
            day = validate_day(payload)
            slots = payload["slots"]
            if not is_int(slots) or not 0 <= slots <= 1000:
                raise validation_error()
            scope = self.begin_idempotent(caller, path, payload)
            state = derive_state()
            try:
                if day < state["highest_day"]:
                    raise ApiError(409, "stale_time")
                if day in state["plans"]:
                    raise ApiError(409, "already_planned")
            except ApiError as error:
                self.cache_idempotent_error(scope, path, payload, error)
            plan = make_plan(state, day, slots, ROOT)
            event = {
                "seq": len(ROOT["events"]) + 1,
                "day": day,
                "type": "plan",
                "data": {"plan": plan},
            }
            return self.commit_idempotent(
                scope,
                path,
                payload,
                201,
                event,
                lambda _state: {"plan": plan},
            )

        raise ApiError(404, "not_found")


def main():
    load_state()
    port = int(os.environ.get("PORT", "8080"))
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    server.serve_forever()


if __name__ == "__main__":
    main()
