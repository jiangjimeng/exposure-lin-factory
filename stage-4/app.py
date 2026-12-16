#!/usr/bin/env python3
"""Stage 1 exposure service foundation."""

import json
import os
import re
import threading
from copy import deepcopy
from functools import total_ordering
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit


STATE_FILE = os.environ.get(
    "STATE_FILE", os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json")
)
ID_PATTERN = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
PACKAGE_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
ECOSYSTEMS = {"plain", "wren", "heron", "crane"}
NUMBER = r"(?:0|[1-9][0-9]{0,8})"
PLAIN_VERSION_PATTERN = re.compile(rf"^({NUMBER})\.({NUMBER})\.({NUMBER})$")
WREN_VERSION_PATTERN = re.compile(
    rf"^({NUMBER})\.({NUMBER})\.({NUMBER})"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)
HERON_VERSION_PATTERN = re.compile(
    rf"^(?:({NUMBER})!)?({NUMBER}(?:\.{NUMBER}){{0,4}})"
    rf"(?:(a|b|rc)({NUMBER})|\.post({NUMBER})|\.dev({NUMBER}))?$"
)
CRANE_VERSION_PATTERN = re.compile(
    r"^(?:((?:0|[1-9][0-9]{0,8})):)?"
    r"([0-9A-Za-z.+~]+?)(?:-([0-9A-Za-z.+~]+))?$"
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


@total_ordering
class VersionKey:
    def __init__(self, ecosystem, parsed):
        self.ecosystem = ecosystem
        self.parsed = parsed

    def _compare(self, other):
        if not isinstance(other, VersionKey):
            return NotImplemented
        if self.ecosystem != other.ecosystem:
            return (self.ecosystem > other.ecosystem) - (self.ecosystem < other.ecosystem)
        if self.ecosystem == "plain":
            left, right = self.parsed, other.parsed
        elif self.ecosystem == "wren":
            left_core, left_pre = self.parsed
            right_core, right_pre = other.parsed
            if left_core != right_core:
                return (left_core > right_core) - (left_core < right_core)
            if left_pre is None or right_pre is None:
                return (left_pre is None) - (right_pre is None)
            return _compare_wren_prerelease(left_pre, right_pre)
        elif self.ecosystem == "heron":
            left, right = self.parsed, other.parsed
        else:
            left_epoch, left_upstream, left_revision = self.parsed
            right_epoch, right_upstream, right_revision = other.parsed
            if left_epoch != right_epoch:
                return (left_epoch > right_epoch) - (left_epoch < right_epoch)
            result = _compare_crane_part(left_upstream, right_upstream)
            if result:
                return result
            return _compare_crane_part(left_revision, right_revision)
        return (left > right) - (left < right)

    def __eq__(self, other):
        result = self._compare(other)
        if result is NotImplemented:
            return NotImplemented
        return result == 0

    def __lt__(self, other):
        result = self._compare(other)
        if result is NotImplemented:
            return NotImplemented
        return result < 0


def _compare_wren_prerelease(left, right):
    for left_id, right_id in zip(left, right):
        if left_id == right_id:
            continue
        left_numeric = isinstance(left_id, int)
        right_numeric = isinstance(right_id, int)
        if left_numeric != right_numeric:
            return 1 if left_numeric else -1
        return (left_id > right_id) - (left_id < right_id)
    return (len(left) > len(right)) - (len(left) < len(right))


def _crane_character_order(character):
    if character is None:
        return 0
    if character == "~":
        return -1
    if character == ".":
        return 1001
    if character == "+":
        return 1002
    return ord(character) + 1


def _compare_crane_part(left, right):
    left_index = right_index = 0
    while left_index < len(left) or right_index < len(right):
        while (
            (left_index < len(left) and not left[left_index].isdigit())
            or (right_index < len(right) and not right[right_index].isdigit())
        ):
            left_char = (
                left[left_index]
                if left_index < len(left) and not left[left_index].isdigit()
                else None
            )
            right_char = (
                right[right_index]
                if right_index < len(right) and not right[right_index].isdigit()
                else None
            )
            left_order = _crane_character_order(left_char)
            right_order = _crane_character_order(right_char)
            if left_order != right_order:
                return (left_order > right_order) - (left_order < right_order)
            if left_char is not None:
                left_index += 1
            if right_char is not None:
                right_index += 1

        left_start, right_start = left_index, right_index
        while left_index < len(left) and left[left_index].isdigit():
            left_index += 1
        while right_index < len(right) and right[right_index].isdigit():
            right_index += 1
        left_digits = left[left_start:left_index].lstrip("0") or "0"
        right_digits = right[right_start:right_index].lstrip("0") or "0"
        if len(left_digits) != len(right_digits):
            return (len(left_digits) > len(right_digits)) - (
                len(left_digits) < len(right_digits)
            )
        if left_digits != right_digits:
            return (left_digits > right_digits) - (left_digits < right_digits)
    return 0


def validate_ecosystem(ecosystem):
    if not isinstance(ecosystem, str) or ecosystem not in ECOSYSTEMS:
        raise validation_error("bad ecosystem")
    return ecosystem


def version_key(version, ecosystem="plain"):
    ecosystem = validate_ecosystem(ecosystem)
    if not isinstance(version, str) or len(version) > 64:
        raise validation_error("bad version")

    if ecosystem == "plain":
        match = PLAIN_VERSION_PATTERN.fullmatch(version)
        if not match:
            raise validation_error("bad version")
        parsed = tuple(int(part) for part in match.groups())
    elif ecosystem == "wren":
        match = WREN_VERSION_PATTERN.fullmatch(version)
        if not match:
            raise validation_error("bad version")
        major, minor, patch, prerelease, _build = match.groups()
        prerelease_ids = None
        if prerelease is not None:
            prerelease_ids = []
            for identifier in prerelease.split("."):
                if identifier.isdigit():
                    if len(identifier) > 1 and identifier.startswith("0"):
                        raise validation_error("bad version")
                    if len(identifier) > 9:
                        raise validation_error("bad version")
                    prerelease_ids.append(int(identifier))
                else:
                    prerelease_ids.append(identifier)
            prerelease_ids = tuple(prerelease_ids)
        parsed = ((int(major), int(minor), int(patch)), prerelease_ids)
    elif ecosystem == "heron":
        match = HERON_VERSION_PATTERN.fullmatch(version)
        if not match:
            raise validation_error("bad version")
        epoch, release, alpha_kind, alpha_number, post_number, dev_number = match.groups()
        release_parts = tuple(int(part) for part in release.split("."))
        release_parts += (0,) * (5 - len(release_parts))
        if dev_number is not None:
            suffix = (0, int(dev_number))
        elif alpha_kind == "a":
            suffix = (1, int(alpha_number))
        elif alpha_kind == "b":
            suffix = (2, int(alpha_number))
        elif alpha_kind == "rc":
            suffix = (3, int(alpha_number))
        elif post_number is not None:
            suffix = (5, int(post_number))
        else:
            suffix = (4, 0)
        parsed = (int(epoch or 0), release_parts, *suffix)
    else:
        match = CRANE_VERSION_PATTERN.fullmatch(version)
        if not match:
            raise validation_error("bad version")
        epoch, upstream, revision = match.groups()
        if not upstream[0].isdigit():
            raise validation_error("bad version")
        for part in (upstream, revision or "0"):
            if any(
                len(run) > 9
                for run in re.findall(r"[0-9]+", part)
            ):
                raise validation_error("bad version")
        parsed = (int(epoch or 0), upstream, revision or "0")
    return VersionKey(ecosystem, parsed)


def validate_package(package):
    if not isinstance(package, str) or not PACKAGE_PATTERN.fullmatch(package):
        raise validation_error()
    return package


def validate_ranges(ranges, ecosystem="plain"):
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
            version_key(introduced, ecosystem)
        if fixed is not None:
            version_key(fixed, ecosystem)
        if introduced is not None and fixed is not None:
            if version_key(introduced, ecosystem) >= version_key(fixed, ecosystem):
                raise validation_error()
        validated.append({"introduced": introduced, "fixed": fixed})
    return validated


def validate_requires(requires, ecosystem, own_package):
    if requires is None:
        return []
    if not isinstance(requires, list) or len(requires) > 10:
        raise validation_error()
    seen = set()
    validated = []
    for item in requires:
        if not isinstance(item, dict) or not {"package", "range"} <= set(item) or set(item) - {"package", "range", "ecosystem"}:
            raise validation_error()
        if "ecosystem" in item and validate_ecosystem(item["ecosystem"]) != ecosystem:
            raise validation_error()
        package = validate_package(item["package"])
        if package == own_package or package in seen:
            raise validation_error()
        seen.add(package)
        rng = item["range"]
        if not isinstance(rng, dict) or set(rng) != {"introduced", "fixed"}:
            raise validation_error()
        introduced, fixed = rng["introduced"], rng["fixed"]
        if introduced is not None:
            version_key(introduced, ecosystem)
        if fixed is not None:
            version_key(fixed, ecosystem)
        if introduced is not None and fixed is not None and version_key(introduced, ecosystem) >= version_key(fixed, ecosystem):
            raise validation_error()
        validated.append({"package": package, "range": {"introduced": introduced, "fixed": fixed}})
    return validated


def check_fields(payload, allowed, required):
    if not isinstance(payload, dict):
        raise validation_error()
    if set(payload) - set(allowed):
        raise validation_error("unknown field")
    if set(required) - set(payload):
        raise validation_error("missing field")


def parse_as_of(value, highest_day, floor=0):
    if not re.fullmatch(r"-?[0-9]+", value):
        raise validation_error()
    day = int(value)
    if day < floor or day > highest_day:
        raise validation_error()
    return day


def state_as_of(day):
    root = dict(ROOT)
    root["events"] = [event for event in ROOT["events"] if event["day"] <= day]
    return derive_state(root)


def parse_known(value, as_of_day, highest_day):
    if not re.fullmatch(r"-?[0-9]+", value):
        raise validation_error()
    day = int(value)
    if day < as_of_day or day > highest_day:
        raise validation_error()
    return day


def root_known_as_of(known_day):
    # Only requests accepted before the service first accepted a request
    # with day greater than known_day (events are stored in acceptance order).
    events = []
    for event in ROOT["events"]:
        if event["day"] > known_day:
            break
        events.append(event)
    root = dict(ROOT)
    root["events"] = events
    return root


def exposures_root(query, state):
    """(read_day, root) validating as_of first, then known (Stage 4)."""
    highest_day = state["highest_day"]
    if "as_of" in query:
        read_day = parse_as_of(
            query["as_of"], highest_day, ROOT.get("as_of_floor", 0)
        )
    else:
        read_day = highest_day
    if "known" in query:
        if "as_of" not in query:
            raise validation_error()
        known_day = parse_known(query["known"], read_day, highest_day)
        return read_day, root_known_as_of(known_day)
    return read_day, ROOT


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


def has_released_version(releases, ecosystem, package, version):
    requested_key = version_key(version, ecosystem)
    return any(
        release_ecosystem == ecosystem
        and release_package == package
        and version_key(release_version, ecosystem) == requested_key
        for release_ecosystem, release_package, release_version in releases
    )


def find_released_version(releases, ecosystem, package, version):
    requested_key = version_key(version, ecosystem)
    return next(
        (
            release_version
            for release_ecosystem, release_package, release_version in releases
            if release_ecosystem == ecosystem
            and release_package == package
            and version_key(release_version, ecosystem) == requested_key
        ),
        None,
    )


def is_yanked_release(yanked_releases, ecosystem, package, version):
    requested_key = version_key(version, ecosystem)
    return any(
        release_ecosystem == ecosystem
        and release_package == package
        and version_key(release_version, ecosystem) == requested_key
        for release_ecosystem, release_package, release_version in yanked_releases
    )


def plan_slot_count(upgrades):
    slot_count = 0
    shared_slots = []
    for upgrade in upgrades:
        ecosystem = upgrade.get("ecosystem", "plain")
        if ecosystem == "plain":
            slot_count += 1
            continue
        slot = (
            ecosystem,
            upgrade["package"],
            version_key(upgrade["version"], ecosystem),
        )
        if not any(
            old_ecosystem == slot[0]
            and old_package == slot[1]
            and old_version == slot[2]
            for old_ecosystem, old_package, old_version in shared_slots
        ):
            shared_slots.append(slot)
            slot_count += 1
    return slot_count


def is_frozen(freezes, deployment_id, day):
    return any(
        freeze["deployment_id"] == deployment_id
        and freeze["from"] <= day <= freeze["until"]
        for freeze in freezes
    )


def parse_token_target(payload):
    fields = set(payload)
    if fields == {"team_id", "token", "day"}:
        team_id = payload["team_id"]
        if not isinstance(team_id, str) or not ID_PATTERN.fullmatch(team_id):
            raise validation_error()
        return "team", team_id, payload["token"]
    if fields == {"role", "token", "day"}:
        target = payload["role"]
        if not isinstance(target, str) or target not in {"feed", "scanner"}:
            raise validation_error()
        return target, None, payload["token"]
    for role in ("feed", "scanner"):
        if fields == {role, "day"}:
            return role, None, payload[role]
    raise validation_error()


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
    if not isinstance(root, dict) or set(root) not in (
        {"reset", "events", "idem"},
        {"reset", "events", "idem", "as_of_floor"},
    ):
        raise validation_error()
    if "as_of_floor" in root and (not is_int(root["as_of_floor"]) or root["as_of_floor"] < 0):
        raise validation_error()
    if not isinstance(root["events"], list) or not isinstance(root["idem"], dict):
        raise validation_error()
    reset = validate_reset(root["reset"])
    deployments = {
        deployment["deployment_id"]: deployment for deployment in reset["deployments"]
    }
    releases = []
    yanked_releases = []
    freezes = []
    advisory_ids = set()
    advisory_meta = {}
    exploited_ids = set()
    used_tokens = {
        reset["feed_token"],
        reset["scanner_token"],
        reset["ops_token"],
        *(team["token"] for team in reset["teams"]),
    }
    plan_days = set()
    highest_day = 0

    for expected_seq, event in enumerate(root["events"], start=1):
        if not isinstance(event, dict) or set(event) != {"seq", "day", "type", "data"}:
            raise validation_error()
        # Late scans may be dated up to 14 below the highest day so far;
        # every other request keeps the nondecreasing-day rule.
        day_floor = highest_day - 14 if event.get("type") == "scan" else highest_day
        if (
            not is_int(event["seq"])
            or event["seq"] != expected_seq
            or not is_int(event["day"])
            or event["day"] < day_floor
            or not isinstance(event["data"], dict)
        ):
            raise validation_error()
        highest_day = max(highest_day, event["day"])
        event_type = event["type"]
        data = event["data"]

        if event_type == "release":
            check_fields(
                data,
                {"ecosystem", "package", "version", "day", "requires"},
                {"package", "version", "day"},
            )
            ecosystem = validate_ecosystem(data.get("ecosystem", "plain"))
            data["ecosystem"] = ecosystem
            package = validate_package(data["package"])
            data["requires"] = validate_requires(data.get("requires"), ecosystem, package)
            version_key(data["version"], ecosystem)
            if not is_int(data["day"]) or data["day"] != event["day"]:
                raise validation_error()
            if any(
                release_ecosystem == ecosystem
                and release_package == package
                and version_key(release_version, ecosystem)
                == version_key(data["version"], ecosystem)
                for release_ecosystem, release_package, release_version in releases
            ):
                raise validation_error()
            releases.append((ecosystem, package, data["version"]))
        elif event_type == "yank":
            check_fields(data, {"ecosystem", "package", "version"}, {"ecosystem", "package", "version"})
            ecosystem = validate_ecosystem(data["ecosystem"])
            data["ecosystem"] = ecosystem
            package = validate_package(data["package"])
            version_key(data["version"], ecosystem)
            released_version = find_released_version(
                releases, ecosystem, package, data["version"]
            )
            if (
                released_version is None
                or released_version != data["version"]
                or is_yanked_release(
                    yanked_releases, ecosystem, package, data["version"]
                )
            ):
                raise validation_error()
            yanked_releases.append((ecosystem, package, released_version))
        elif event_type == "freeze":
            check_fields(
                data,
                {"deployment_id", "from", "until"},
                {"deployment_id", "from", "until"},
            )
            deployment_id = data["deployment_id"]
            freeze_from = data["from"]
            freeze_until = data["until"]
            if (
                not isinstance(deployment_id, str)
                or not ID_PATTERN.fullmatch(deployment_id)
                or deployment_id not in deployments
                or not is_int(freeze_from)
                or freeze_from < event["day"]
                or not is_int(freeze_until)
                or freeze_until < freeze_from
            ):
                raise validation_error()
            freezes.append(
                {
                    "deployment_id": deployment_id,
                    "from": freeze_from,
                    "until": freeze_until,
                }
            )
        elif event_type == "advisory":
            fields = {
                "advisory_id",
                "ecosystem",
                "package",
                "ranges",
                "severity",
                "likelihood",
            }
            check_fields(
                data,
                fields,
                {"advisory_id", "package", "ranges", "severity", "likelihood"},
            )
            ecosystem = validate_ecosystem(data.get("ecosystem", "plain"))
            data["ecosystem"] = ecosystem
            advisory_id = data["advisory_id"]
            if (
                not isinstance(advisory_id, str)
                or not ID_PATTERN.fullmatch(advisory_id)
                or advisory_id in advisory_ids
            ):
                raise validation_error()
            validate_package(data["package"])
            validate_ranges(data["ranges"], ecosystem)
            if (
                not is_int(data["severity"])
                or not 0 <= data["severity"] <= 100
                or not is_int(data["likelihood"])
                or not 0 <= data["likelihood"] <= 1000
            ):
                raise validation_error()
            advisory_ids.add(advisory_id)
            advisory_meta[advisory_id] = {"ecosystem": ecosystem, "published_day": event["day"], "withdrawn": False}
        elif event_type == "amendment":
            check_fields(data, {"advisory_id", "ranges", "severity"}, {"advisory_id"})
            advisory_id = data["advisory_id"]
            if (not isinstance(advisory_id, str) or advisory_id not in advisory_ids
                or advisory_meta[advisory_id]["withdrawn"]
                or not ({"ranges", "severity"} & set(data))):
                raise validation_error()
            if "ranges" in data:
                validate_ranges(data["ranges"], advisory_meta[advisory_id]["ecosystem"])
            if "severity" in data and (not is_int(data["severity"]) or not 0 <= data["severity"] <= 100):
                raise validation_error()
        elif event_type == "withdrawal":
            check_fields(data, {"advisory_id"}, {"advisory_id"})
            advisory_id = data["advisory_id"]
            if (not isinstance(advisory_id, str) or advisory_id not in advisory_ids
                or advisory_meta[advisory_id]["withdrawn"]):
                raise validation_error()
            advisory_meta[advisory_id]["withdrawn"] = True
        elif event_type == "acceptance":
            check_fields(data, {"deployment_id", "advisory_id", "from", "until"}, {"deployment_id", "advisory_id", "from", "until"})
            if (
                not isinstance(data["deployment_id"], str)
                or data["deployment_id"] not in deployments
                or not isinstance(data["advisory_id"], str)
                or data["advisory_id"] not in advisory_ids
                or not is_int(data["from"])
                or data["from"] != event["day"]
                or not is_int(data["until"])
                or data["until"] < data["from"]
            ):
                raise validation_error()
        elif event_type == "exploited":
            check_fields(data, {"advisory_id", "since"}, {"advisory_id"})
            advisory_id = data["advisory_id"]
            if (
                not isinstance(advisory_id, str)
                or advisory_id not in advisory_ids
                or advisory_id in exploited_ids
                or advisory_meta[advisory_id]["withdrawn"]
            ):
                raise validation_error()
            if "since" in data:
                if not is_int(data["since"]) or not 0 <= data["since"] <= event["day"] or data["since"] < advisory_meta[advisory_id]["published_day"]:
                    raise validation_error()
            exploited_ids.add(advisory_id)
        elif event_type == "change":
            allowed = {"deployment_id", "criticality", "windows"}
            check_fields(data, allowed, {"deployment_id"})
            deployment_id = data["deployment_id"]
            if (
                not isinstance(deployment_id, str)
                or not ID_PATTERN.fullmatch(deployment_id)
                or deployment_id not in deployments
                or not ({"criticality", "windows"} & set(data))
            ):
                raise validation_error()
            if "criticality" in data and (
                not is_int(data["criticality"])
                or not 1 <= data["criticality"] <= 5
            ):
                raise validation_error()
            if "windows" in data:
                windows = data["windows"]
                if (
                    not isinstance(windows, list)
                    or not windows
                    or any(not is_int(day) or day < 0 or day > 6 for day in windows)
                    or len(set(windows)) != len(windows)
                ):
                    raise validation_error()
        elif event_type == "token":
            check_fields(
                data,
                {"target", "team_id", "token"},
                {"target", "token"},
            )
            target = data["target"]
            token = data["token"]
            if not isinstance(target, str) or target not in {"feed", "scanner", "team"}:
                raise validation_error()
            if not isinstance(token, str) or not token or token in used_tokens:
                raise validation_error()
            if target == "team":
                team_id = data.get("team_id")
                if (
                    not isinstance(team_id, str)
                    or not ID_PATTERN.fullmatch(team_id)
                    or team_id not in {team["team_id"] for team in reset["teams"]}
                ):
                    raise validation_error()
            elif "team_id" in data:
                raise validation_error()
            used_tokens.add(token)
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
                    {"ecosystem", "package", "version"},
                    {"package", "version"},
                )
                ecosystem = validate_ecosystem(
                    package_item.get("ecosystem", "plain")
                )
                package_item["ecosystem"] = ecosystem
                package = validate_package(package_item["package"])
                version_key(package_item["version"], ecosystem)
                package_identity = (ecosystem, package)
                if (
                    package_identity in seen
                    or not has_released_version(
                        releases, ecosystem, package, package_item["version"]
                    )
                ):
                    raise validation_error()
                seen.add(package_identity)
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
                    {"deployment_id", "ecosystem", "package", "version"},
                    {"deployment_id", "package", "version"},
                )
                deployment_id = upgrade["deployment_id"]
                ecosystem = validate_ecosystem(upgrade.get("ecosystem", "plain"))
                upgrade["ecosystem"] = ecosystem
                package = validate_package(upgrade["package"])
                version_key(upgrade["version"], ecosystem)
                deployment_package = (deployment_id, ecosystem, package)
                if (
                    not isinstance(deployment_id, str)
                    or not ID_PATTERN.fullmatch(deployment_id)
                    or deployment_id not in deployments
                    or not has_released_version(
                        releases, ecosystem, package, upgrade["version"]
                    )
                    or deployment_package in upgraded
                ):
                    raise validation_error()
                upgraded.add(deployment_package)
                if is_yanked_release(
                    yanked_releases, ecosystem, package, upgrade["version"]
                ) or is_frozen(freezes, deployment_id, plan["day"]):
                    raise validation_error()
            if plan_slot_count(plan["upgrades"]) > plan["slots"]:
                raise validation_error()
            plan_days.add(plan["day"])
        else:
            raise validation_error()

    for scope, record in root["idem"].items():
        if not isinstance(scope, str) or "\n" not in scope:
            raise validation_error()
        caller, key = scope.split("\n", 1)
        if caller.startswith("team:"):
            caller_id = caller[len("team:") :]
            valid_caller = caller_id in {team["team_id"] for team in reset["teams"]}
        else:
            valid_caller = caller in {"ops", "feed", "scanner", "team"}
        if not valid_caller or not 1 <= len(key) <= 200 or "\n" in key:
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
    teams = {team["team_id"]: deepcopy(team) for team in reset["teams"]}
    deployments = {
        deployment["deployment_id"]: deepcopy(deployment)
        for deployment in reset["deployments"]
    }
    releases = set()
    release_requires = {}
    yanked_releases = []
    freezes = []
    advisories = {}
    scans = {deployment_id: [] for deployment_id in deployments}
    plans = {}
    acceptances = []
    tokens = {
        "feed": reset["feed_token"],
        "scanner": reset["scanner_token"],
        "ops": reset["ops_token"],
    }
    used_tokens = {
        reset["feed_token"],
        reset["scanner_token"],
        reset["ops_token"],
        *(team["token"] for team in teams.values()),
    }
    highest_day = 0
    for event in state["events"]:
        day = event["day"]
        event_data = event["data"]
        highest_day = max(highest_day, day)
        if event["type"] == "release":
            releases.add(
                (
                    event_data.get("ecosystem", "plain"),
                    event_data["package"],
                    event_data["version"],
                )
            )
            release_requires[
                (
                    event_data.get("ecosystem", "plain"),
                    event_data["package"],
                    event_data["version"],
                )
            ] = event_data.get("requires", [])
        elif event["type"] == "yank":
            yanked_releases.append(
                (
                    event_data["ecosystem"],
                    event_data["package"],
                    event_data["version"],
                )
            )
        elif event["type"] == "freeze":
            freezes.append(
                {
                    "deployment_id": event_data["deployment_id"],
                    "from": event_data["from"],
                    "until": event_data["until"],
                    "day": day,
                }
            )
        elif event["type"] == "advisory":
            advisories[event_data["advisory_id"]] = {
                **event_data,
                "ecosystem": event_data.get("ecosystem", "plain"),
                "published_day": day,
                "exploited_day": None,
                "amended_day": None,
                "withdrawn_day": None,
                "amendments": [],
            }
        elif event["type"] == "exploited":
            advisory = advisories[event_data["advisory_id"]]
            if advisory["exploited_day"] is None:
                advisory["exploited_day"] = event_data.get("since", day)
        elif event["type"] == "amendment":
            advisory = advisories[event_data["advisory_id"]]
            if "ranges" in event_data:
                advisory["ranges"] = event_data["ranges"]
            if "severity" in event_data:
                advisory["severity"] = event_data["severity"]
            advisory["amended_day"] = day
            advisory.setdefault("amendments", []).append({**event_data, "day": day})
        elif event["type"] == "withdrawal":
            advisory = advisories[event_data["advisory_id"]]
            advisory["withdrawn_day"] = day
        elif event["type"] == "change":
            deployment = deployments[event_data["deployment_id"]]
            for field in ("criticality", "windows"):
                if field in event_data:
                    deployment[field] = (
                        list(event_data[field])
                        if field == "windows"
                        else event_data[field]
                    )
        elif event["type"] == "token":
            target = event_data["target"]
            new_token = event_data["token"]
            used_tokens.add(new_token)
            if target == "team":
                teams[event_data["team_id"]]["token"] = new_token
            else:
                tokens[target] = new_token
        elif event["type"] == "acceptance":
            acceptances.append(
                {
                    "deployment_id": event_data["deployment_id"],
                    "advisory_id": event_data["advisory_id"],
                    "from": event_data["from"],
                    "until": event_data["until"],
                }
            )
        elif event["type"] == "scan":
            scans[event_data["deployment_id"]].append(
                {"day": day, "seq": event["seq"], "packages": event_data["packages"]}
            )
        elif event["type"] == "plan":
            plans[day] = event_data["plan"]
    return {
        "teams": teams,
        "deployments": deployments,
        "feed_token": tokens["feed"],
        "scanner_token": tokens["scanner"],
        "ops_token": tokens["ops"],
        "used_tokens": used_tokens,
        "releases": releases,
        "release_requires": release_requires,
        "yanked_releases": yanked_releases,
        "freezes": freezes,
        "advisories": advisories,
        "scans": scans,
        "plans": plans,
        "acceptances": acceptances,
        "highest_day": highest_day,
    }


def release_record(release):
    return {
        "ecosystem": release.get("ecosystem", "plain"),
        "package": release["package"],
        "version": release["version"],
        "day": release["day"],
        "requires": release.get("requires", []),
    }


def advisory_record(advisory):
    return {
        "advisory_id": advisory["advisory_id"],
        "ecosystem": advisory.get("ecosystem", "plain"),
        "package": advisory["package"],
        "ranges": advisory["ranges"],
        "severity": advisory["severity"],
        "likelihood": advisory["likelihood"],
        "published_day": advisory["published_day"],
        "exploited_day": advisory["exploited_day"],
        "amended_day": advisory.get("amended_day"),
        "withdrawn_day": advisory.get("withdrawn_day"),
    }


def deployment_record(deployment, state):
    scans = state["scans"][deployment["deployment_id"]]
    latest = max(scans, key=lambda scan: (scan["day"], scan["seq"])) if scans else None
    packages = (
        sorted(
            latest["packages"],
            key=lambda item: (
                item.get("ecosystem", "plain"),
                item["package"],
            ),
        )
        if latest
        else []
    )
    return {
        **deployment,
        "windows": list(deployment["windows"]),
        "packages": [
            {
                "ecosystem": item.get("ecosystem", "plain"),
                "package": item["package"],
                "version": item["version"],
            }
            for item in packages
        ],
        "last_scan_day": max(scan["day"] for scan in scans) if scans else None,
    }


def is_affected(version, version_range, ecosystem="plain"):
    key = version_key(version, ecosystem)
    introduced = version_range["introduced"]
    fixed = version_range["fixed"]
    return (
        (introduced is None or key >= version_key(introduced, ecosystem))
        and (fixed is None or key < version_key(fixed, ecosystem))
    )


def fix_days(severity):
    if severity >= 90:
        return 7
    if severity >= 70:
        return 30
    if severity >= 40:
        return 90
    return 180


def compute_via(state):
    """(deployment_id, eco, package) -> sorted top-level package names reaching it."""
    result = {}
    for deployment_id, scans in state["scans"].items():
        if not scans:
            continue
        latest = max(scans, key=lambda scan: (scan["day"], scan["seq"]))
        installed = {
            (item.get("ecosystem", "plain"), item["package"]): item["version"]
            for item in latest["packages"]
        }
        edges = {node: set() for node in installed}
        required_by_other = set()
        for (eco, pkg), ver in installed.items():
            for req in state.get("release_requires", {}).get((eco, pkg, ver), []):
                target = (eco, req["package"])
                if target in installed and target != (eco, pkg):
                    edges[(eco, pkg)].add(target)
                    required_by_other.add(target)
        top_level = {node for node in installed if node not in required_by_other}
        reverse = {node: set() for node in installed}
        for src, targets in edges.items():
            for tgt in targets:
                reverse[tgt].add(src)
        for node in installed:
            seen, stack = set(), [node]
            while stack:
                cur = stack.pop()
                if cur in seen:
                    continue
                seen.add(cur)
                stack.extend(reverse[cur] - seen)
            result[(deployment_id, node[0], node[1])] = sorted(
                {n[1] for n in seen & top_level}
            )
    return result


def compute_exposures(root, read_day):
    # Moments: requests ordered by day, ties by acceptance order (seq).
    # Including every request with day <= read_day makes as_of read the
    # day as known now, including late scans/amendments affecting it.
    ordered = sorted(
        (event for event in root["events"] if event["day"] <= read_day),
        key=lambda event: (event["day"], event["seq"]),
    )
    opened_at = {}
    current = {}
    for index, moment_event in enumerate(ordered):
        day = moment_event["day"]
        snapshot_root = dict(root)
        snapshot_root["events"] = ordered[: index + 1]
        state = derive_state(snapshot_root)
        active = {}
        for deployment_id, deployment in state["deployments"].items():
            scans = state["scans"][deployment_id]
            if not scans:
                continue
            latest = max(scans, key=lambda scan: (scan["day"], scan["seq"]))
            installed = {
                (item.get("ecosystem", "plain"), item["package"]): item["version"]
                for item in latest["packages"]
            }
            for advisory_id, advisory in state["advisories"].items():
                if advisory.get("withdrawn_day") is not None:
                    continue
                ecosystem = advisory.get("ecosystem", "plain")
                version = installed.get((ecosystem, advisory["package"]))
                if version is None:
                    continue
                if any(
                    is_affected(version, item, ecosystem)
                    for item in advisory["ranges"]
                ):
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

    final_root = dict(root)
    final_root["events"] = ordered
    final_state = derive_state(final_root)
    via_map = compute_via(final_state)
    final_acceptances = final_state.get("acceptances", [])

    exposures = []
    for (deployment_id, advisory_id), (deployment, advisory, version) in sorted(current.items()):
        opened_day = opened_at[(deployment_id, advisory_id)]
        severity = advisory["severity"]
        fix_by = opened_day + fix_days(severity)
        exploited_day = advisory["exploited_day"]
        covering = [
            item["until"]
            for item in final_acceptances
            if item["deployment_id"] == deployment_id
            and item["advisory_id"] == advisory_id
            and item["from"] <= read_day <= item["until"]
        ]
        accepted_until = max(covering) if covering else None
        is_accepted = accepted_until is not None
        exposures.append(
            {
                "deployment_id": deployment_id,
                "advisory_id": advisory_id,
                "ecosystem": advisory.get("ecosystem", "plain"),
                "package": advisory["package"],
                "version": version,
                "via": via_map.get(
                    (deployment_id, advisory.get("ecosystem", "plain"), advisory["package"]), []
                ),
                "opened_day": opened_day,
                "fix_by": fix_by,
                "accepted_until": accepted_until,
                "exploited": exploited_day is not None and exploited_day <= read_day,
                "overdue": read_day > fix_by and not is_accepted,
                "_accepted": is_accepted,
                "_severity": severity,
                "_criticality": deployment["criticality"],
                "_exploited_day": exploited_day,
            }
        )
    return exposures


def exposure_weight(exposure, day):
    if exposure.get("_accepted"):
        return 0
    value = exposure["_criticality"] * exposure["_severity"]
    if exposure["_exploited_day"] is not None and exposure["_exploited_day"] <= day:
        value *= 10
    if day > exposure["fix_by"]:
        value *= 5
    return value


def make_plan(state, day, slots, root):
    from itertools import combinations

    # Accepted on the plan's day: rule 4 does not count it and the starting
    # policy leaves it off the plan list (no slots spent on it).
    def _accepted_on(exposure):
        return any(
            item["deployment_id"] == exposure["deployment_id"]
            and item["advisory_id"] == exposure["advisory_id"]
            and item["from"] <= day <= item["until"]
            for item in state.get("acceptances", [])
        )

    open_exposures = [
        item
        for item in compute_exposures(root, state["highest_day"])
        if not _accepted_on(item)
    ]
    installed_by_dep = {}
    for dep_id in state["deployments"]:
        scans = state["scans"][dep_id]
        installed = {}
        if scans:
            latest = max(scans, key=lambda s: (s["day"], s["seq"]))
            installed = {
                (i.get("ecosystem", "plain"), i["package"]): i["version"]
                for i in latest["packages"]
            }
        installed_by_dep[dep_id] = installed

    def eligible(dep_id):
        dep = state["deployments"][dep_id]
        return day % 7 in dep["windows"] and not is_frozen(state["freezes"], dep_id, day)

    # released versions per (eco,pkg), ascending in ecosystem order, yanked excluded
    versions_by_pkg = {}
    for eco, pkg, ver in state["releases"]:
        if is_yanked_release(state["yanked_releases"], eco, pkg, ver):
            continue
        versions_by_pkg.setdefault((eco, pkg), []).append(ver)
    for key in versions_by_pkg:
        versions_by_pkg[key].sort(key=lambda v: version_key(v, key[0]))

    def newer_versions(eco, pkg, current):
        return [v for v in versions_by_pkg.get((eco, pkg), []) if version_key(v, eco) > version_key(current, eco)]

    def closes(eco, pkg, version, advisory_id):
        adv = state["advisories"][advisory_id]
        return not any(is_affected(version, item, eco) for item in adv["ranges"])

    # ranked exposure list (§14): weight desc, deployment_id, advisory_id
    ranked = sorted(
        [e for e in open_exposures if eligible(e["deployment_id"])
         and newer_versions(e.get("ecosystem", "plain"), e["package"], e["version"])
         and any(closes(e.get("ecosystem", "plain"), e["package"], v, e["advisory_id"])
                 for v in newer_versions(e.get("ecosystem", "plain"), e["package"], e["version"]))],
        key=lambda e: (-exposure_weight(e, day), e["deployment_id"], e["advisory_id"]),
    )

    # plan upgrades: dict (dep,eco,pkg)->version
    plan = {}

    def dep_upgrades(dep_id, extra=None):
        d = {k[1:]: v for k, v in plan.items() if k[0] == dep_id}
        if extra:
            d.update(extra)
        return d

    def resulting(dep_id, ups):
        inst = dict(installed_by_dep[dep_id])
        inst.update(ups)
        return inst

    def in_range(version, rng, eco):
        if rng["introduced"] is not None and version_key(version, eco) < version_key(rng["introduced"], eco):
            return False
        if rng["fixed"] is not None and version_key(version, eco) >= version_key(rng["fixed"], eco):
            return False
        return True

    def rule3_ok(dep_id, ups):
        if not ups:
            return True
        inst = resulting(dep_id, ups)
        for (eco, pkg), ver in inst.items():
            upgraded_keys = set(ups)
            for req in state.get("release_requires", {}).get((eco, pkg, ver), []):
                target = (eco, req["package"])
                if (eco, pkg) in upgraded_keys or target in upgraded_keys:
                    if target not in inst or not in_range(inst[target], req["range"], eco):
                        return False
        return True

    def slot_total(extra_items=None):
        items = list(plan.items())
        if extra_items:
            items = [( (d, e, pk), v) for (d, e, pk), v in items] + list(extra_items)
        ups = [{"deployment_id": d, "ecosystem": e, "package": pk, "version": v} for (d, e, pk), v in items]
        return plan_slot_count(ups)

    def exposure_open(e):
        eco = e.get("ecosystem", "plain")
        ver = plan.get((e["deployment_id"], eco, e["package"]), installed_by_dep[e["deployment_id"]].get((eco, e["package"])))
        if ver is None:
            return False
        return not closes(eco, e["package"], ver, e["advisory_id"])

    def add(dep_id, eco, pkg, version):
        plan[(dep_id, eco, pkg)] = version

    while True:
        added = False
        # walk (§14 amended)
        for e in ranked:
            if not exposure_open(e):
                continue
            dep_id = e["deployment_id"]; eco = e.get("ecosystem", "plain"); pkg = e["package"]
            if (dep_id, eco, pkg) in plan:
                continue
            current = installed_by_dep[dep_id][(eco, pkg)]
            for ver in newer_versions(eco, pkg, current):
                if not closes(eco, pkg, ver, e["advisory_id"]):
                    continue
                extra = {(eco, pkg): ver}
                if not rule3_ok(dep_id, dep_upgrades(dep_id, extra)):
                    continue
                if slot_total([((dep_id, eco, pkg), ver)]) > slots:
                    continue
                add(dep_id, eco, pkg, ver)
                added = True
                break
            if added:
                break
        if added:
            continue
        # fallback: first exposure closable by a rule3-addable set of its deployment
        found = None
        for e in ranked:
            if not exposure_open(e):
                continue
            dep_id = e["deployment_id"]
            cands = []  # (eco,pkg,version) for not-yet-upgraded run packages
            for (eco, pkg), cur in sorted(installed_by_dep[dep_id].items()):
                if (dep_id, eco, pkg) in plan:
                    continue
                for ver in newer_versions(eco, pkg, cur):
                    cands.append((eco, pkg, ver))
            cands.sort(key=lambda c: (c[0], c[1], version_key(c[2], c[0])))
            eco_e = e.get("ecosystem", "plain")
            for size in range(1, len(cands) + 1):
                hit = None
                for combo in combinations(cands, size):
                    if len({(c[0], c[1]) for c in combo}) != size:
                        continue
                    ups = dep_upgrades(dep_id, {(c[0], c[1]): c[2] for c in combo})
                    if not rule3_ok(dep_id, ups):
                        continue
                    res = resulting(dep_id, ups)
                    ver = res.get((eco_e, e["package"]))
                    if ver is None or not closes(eco_e, e["package"], ver, e["advisory_id"]):
                        continue
                    if slot_total([((dep_id, c[0], c[1]), c[2]) for c in combo]) > slots:
                        continue
                    hit = combo
                    break
                if hit:
                    found = (dep_id, hit)
                    break
            if found:
                break
        if not found:
            break
        dep_id, combo = found
        for eco, pkg, ver in combo:
            add(dep_id, eco, pkg, ver)

    upgrades = [
        {"deployment_id": d, "ecosystem": e, "package": pk, "version": v}
        for (d, e, pk), v in sorted(plan.items())
    ]
    return {"day": day, "slots": slots, "upgrades": upgrades}

DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>Exposure dashboard</title></head>
<body><h1>Exposure dashboard</h1>
<label>Ops token <input data-testid="dashboard-token" type="text"></label>
<button data-testid="dashboard-open" type="button">Open</button>
<button data-testid="dashboard-refresh" type="button">Refresh</button>
<div data-testid="dashboard-error" hidden>Invalid ops token</div>
<div id="fleet" hidden>
<div>Day: <span data-testid="summary-day"></span></div>
<div>Open exposures: <span data-testid="summary-open-exposures"></span></div>
<div>Overdue: <span data-testid="summary-overdue"></span></div>
<div>Exploited open: <span data-testid="summary-exploited-open"></span></div>
<div>Risk: <span data-testid="summary-risk"></span></div>
<label>Ecosystem <select data-testid="exposures-ecosystem">
<option value="">all</option><option value="plain">plain</option><option value="wren">wren</option><option value="heron">heron</option><option value="crane">crane</option>
</select></label>
<div data-testid="exposures"></div>
</div>
<script>
var loaded=false;
function el(tid){return document.querySelector('[data-testid="'+tid+'"]');}
function headers(){return {'Authorization':'Bearer '+el('dashboard-token').value};}
function showError(v){var e=el('dashboard-error');e.hidden=!v;if(v){e.textContent='Invalid ops token';}}
function hideFleet(){loaded=false;document.getElementById('fleet').hidden=true;el('exposures').textContent='';}
function renderExposures(list){
  var c=el('exposures');c.textContent='';
  list.forEach(function(x){
    var base='exposure-'+x.deployment_id+'/'+x.advisory_id;
    var row=document.createElement('div');row.setAttribute('data-testid',base);
    var pkg=document.createElement('span');pkg.setAttribute('data-testid',base+'-package');pkg.textContent=(x.ecosystem||'plain')+' '+x.package;
    var ver=document.createElement('span');ver.setAttribute('data-testid',base+'-version');ver.textContent=x.version;
    var due=document.createElement('span');due.setAttribute('data-testid',base+'-due');due.textContent=String(x.fix_by);
    var st=document.createElement('span');st.setAttribute('data-testid',base+'-state');st.textContent=x.exploited?'exploited':(x.overdue?'overdue':'open');
    row.appendChild(pkg);row.appendChild(document.createTextNode(' '));row.appendChild(ver);row.appendChild(document.createTextNode(' '));row.appendChild(due);row.appendChild(document.createTextNode(' '));row.appendChild(st);
    c.appendChild(row);
  });
}
function loadExposures(){
  var eco=el('exposures-ecosystem').value;
  var url='/exposures?limit=50'+(eco?'&ecosystem='+encodeURIComponent(eco):'');
  return fetch(url,{headers:headers()}).then(function(r){
    if(!r.ok) throw new Error('bad');
    return r.json();
  }).then(function(d){renderExposures(d.exposures||[]);});
}
function load(){
  return fetch('/summary',{headers:headers()}).then(function(r){
    if(!r.ok) throw new Error('bad');
    return r.json();
  }).then(function(s){
    el('summary-day').textContent=String(s.day);
    el('summary-open-exposures').textContent=String(s.open_exposures);
    el('summary-overdue').textContent=String(s.overdue);
    el('summary-exploited-open').textContent=String(s.exploited_open);
    el('summary-risk').textContent=String(s.risk);
    showError(false);loaded=true;document.getElementById('fleet').hidden=false;
    return loadExposures();
  }).catch(function(){hideFleet();showError(true);});
}
el('dashboard-open').addEventListener('click',load);
el('dashboard-refresh').addEventListener('click',load);
el('exposures-ecosystem').addEventListener('change',function(){if(loaded){loadExposures().catch(function(){hideFleet();showError(true);});}});
</script></body></html>
"""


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

    def send_html(self, html):
        body = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def handle_request(self, method):
        if method == "GET" and urlsplit(self.path).path.rstrip("/") == "/dashboard":
            self.send_html(DASHBOARD_HTML)
            return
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
            return 200, {
                "format": "exposure-export-v1",
                "stage": 1,
                "root": {**ROOT, "as_of_floor": ROOT.get("as_of_floor", 0)},
            }

        if method == "POST" and path == "/_test/import":
            if query:
                raise validation_error("unknown query field")
            return self.import_state(self.read_json_body())

        if ROOT["reset"] is None:
            raise ApiError(404, "not_found", "not reset")

        path_parts = [unquote(part) for part in path.split("/") if part]
        state = derive_state()
        token = None
        authorization = self.headers.get("Authorization", "")
        if authorization.startswith("Bearer "):
            token = authorization[len("Bearer ") :]

        caller_role = None
        team_id = None
        if token == state["ops_token"]:
            caller_role = "ops"
        elif token == state["feed_token"]:
            caller_role = "feed"
        elif token == state["scanner_token"]:
            caller_role = "scanner"
        else:
            for team in state["teams"].values():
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
            if set(query) - {"as_of"}:
                raise validation_error("unknown query field")
            if caller_role not in ("ops", "team"):
                raise ApiError(403, "forbidden")
            state = derive_state()
            deployment = state["deployments"].get(path_parts[1])
            if deployment is None or (
                caller_role == "team" and deployment["team_id"] != team_id
            ):
                raise ApiError(404, "not_found")
            if "as_of" in query:
                read_day = parse_as_of(query["as_of"], state["highest_day"], ROOT.get("as_of_floor", 0))
                state = state_as_of(read_day)
                deployment = state["deployments"][path_parts[1]]
            return 200, {"deployment": deployment_record(deployment, state)}

        if method == "GET" and len(path_parts) == 2 and path_parts[0] == "advisories":
                if caller_role != "ops":
                    raise ApiError(403, "forbidden")
                advisory = state["advisories"].get(path_parts[1])
                if advisory is None:
                    raise ApiError(404, "not_found")
                if query:
                    raise validation_error("unknown query field")
                return 200, {"advisory": advisory_record(advisory)}

        if method == "GET" and path_parts == ["exposures"]:
            if caller_role not in ("ops", "team"):
                raise ApiError(403, "forbidden")
            return self.list_exposures(query, caller)

        if method == "GET" and path_parts == ["summary"]:
            if caller_role != "ops":
                raise ApiError(403, "forbidden")
            if set(query) - {"as_of", "known"}:
                raise validation_error("unknown query field")
            state = derive_state()
            read_day, exp_root = exposures_root(query, state)
            exposures = compute_exposures(exp_root, read_day)
            return 200, {
                "day": read_day,
                "open_exposures": len(exposures),
                "overdue": sum(1 for item in exposures if item["overdue"]),
                "exploited_open": sum(1 for item in exposures if item["exploited"]),
                "risk": sum(
                    exposure_weight(item, read_day) for item in exposures
                ),
            }

        is_write_route = path_parts in (
            ["releases"],
            ["advisories"],
            ["plans"],
            ["tokens"],
            ["yanks"],
            ["freezes"],
            ["acceptances"],
        ) or (
            len(path_parts) == 3
            and path_parts[0] == "advisories"
            and path_parts[2] in {"exploited", "amendments", "withdrawal"}
        ) or (
            len(path_parts) == 3
            and path_parts[0] == "deployments"
            and path_parts[2] in {"scans", "changes"}
        )
        if method == "POST" and is_write_route:
            if path_parts in (["releases"], ["advisories"]):
                self.require_role(caller, "feed")
            elif path_parts == ["plans"] or path_parts == ["tokens"]:
                self.require_role(caller, "ops")
            elif path_parts == ["acceptances"]:
                if caller["role"] not in ("ops", "team"):
                    raise ApiError(403, "forbidden")
            elif path_parts == ["yanks"]:
                self.require_role(caller, "feed")
            elif path_parts == ["freezes"]:
                if caller_role not in ("ops", "team"):
                    raise ApiError(403, "forbidden")
            elif len(path_parts) == 3 and path_parts[0] == "advisories":
                self.require_role(caller, "feed")
                if path_parts[1] not in state["advisories"]:
                    raise ApiError(404, "not_found")
            elif len(path_parts) == 3 and path_parts[0] == "deployments":
                required_role = "scanner" if path_parts[2] == "scans" else "ops"
                self.require_role(caller, required_role)
                if path_parts[1] not in state["deployments"]:
                    raise ApiError(404, "not_found")
            return self.write_route(
                path_parts, path, self.read_json_body(), caller
            )
        raise ApiError(404, "not_found")

    def list_exposures(self, query, caller):
        allowed = {"deployment_id", "limit", "after", "ecosystem", "as_of", "known"}
        if set(query) - allowed:
            raise validation_error("unknown query field")
        ecosystem_filter = query.get("ecosystem")
        if ecosystem_filter is not None:
            ecosystem_filter = validate_ecosystem(ecosystem_filter)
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

        read_day, exp_root = exposures_root(query, state)
        exposures = compute_exposures(exp_root, read_day)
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
        if ecosystem_filter is not None:
            exposures = [
                item
                for item in exposures
                if item.get("ecosystem", "plain") == ecosystem_filter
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
        raw_root = payload["root"]
        has_floor_key = isinstance(raw_root, dict) and "as_of_floor" in raw_root
        # Stage-2 documents carry ecosystem fields / yank / freeze events (Stage-1 do not).
        stage2_like = False
        if isinstance(raw_root, dict) and isinstance(raw_root.get("events"), list):
            for event in raw_root["events"]:
                if not isinstance(event, dict):
                    continue
                if event.get("type") in ("yank", "freeze"):
                    stage2_like = True
                data = event.get("data")
                if isinstance(data, dict):
                    if "ecosystem" in data:
                        stage2_like = True
                    for item in data.get("packages", []) if isinstance(data.get("packages"), list) else []:
                        if isinstance(item, dict) and "ecosystem" in item:
                            stage2_like = True
                    plan = data.get("plan")
                    if isinstance(plan, dict):
                        for up in plan.get("upgrades", []) if isinstance(plan.get("upgrades"), list) else []:
                            if isinstance(up, dict) and "ecosystem" in up:
                                stage2_like = True
        candidate = validate_import_root(payload["root"])
        # Stage 4 floor: at least the highest day the document records
        # (every event day, including amendment/withdrawal days), and at
        # least any floor the document itself carries, so the floor
        # persists across Stage 3 -> Stage 4 -> Stage 4 transfers. It
        # backs the as_of/known floor and the post-import scan floor.
        recorded_floor = payload["root"]["as_of_floor"] if has_floor_key else 0
        candidate["as_of_floor"] = max(
            recorded_floor,
            max((event["day"] for event in candidate["events"]), default=0),
        )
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
        caller_scope = caller["role"]
        if caller_scope == "team":
            caller_scope += ":" + caller["team_id"]
        scope = caller_scope + "\n" + key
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
        if parts == ["yanks"]:
            self.require_role(caller, "feed")
            check_fields(
                payload,
                {"ecosystem", "package", "version", "day"},
                {"package", "version", "day"},
            )
            ecosystem = validate_ecosystem(payload.get("ecosystem", "plain"))
            package = validate_package(payload["package"])
            version = payload["version"]
            version_key(version, ecosystem)
            day = validate_day(payload)
            scope = self.begin_idempotent(caller, path, payload)
            state = derive_state()
            try:
                if day < state["highest_day"]:
                    raise ApiError(409, "stale_time")
                released_version = find_released_version(
                    state["releases"], ecosystem, package, version
                )
                if released_version is None:
                    raise ApiError(409, "unknown_release")
                if is_yanked_release(
                    state["yanked_releases"],
                    ecosystem,
                    package,
                    released_version,
                ):
                    raise ApiError(409, "already_yanked")
            except ApiError as error:
                self.cache_idempotent_error(scope, path, payload, error)
            event = {
                "seq": len(ROOT["events"]) + 1,
                "day": day,
                "type": "yank",
                "data": {
                    "ecosystem": ecosystem,
                    "package": package,
                    "version": released_version,
                },
            }
            yank = {
                "ecosystem": ecosystem,
                "package": package,
                "version": released_version,
                "day": day,
            }
            return self.commit_idempotent(
                scope,
                path,
                payload,
                200,
                event,
                lambda _state: {"yank": yank},
            )

        if parts == ["freezes"]:
            if caller["role"] not in ("ops", "team"):
                raise ApiError(403, "forbidden")
            check_fields(
                payload,
                {"deployment_id", "from", "until", "day"},
                {"deployment_id", "from", "until", "day"},
            )
            deployment_id = payload["deployment_id"]
            if (
                not isinstance(deployment_id, str)
                or not ID_PATTERN.fullmatch(deployment_id)
            ):
                raise validation_error()
            state = derive_state()
            deployment = state["deployments"].get(deployment_id)
            if deployment is None or (
                caller["role"] == "team"
                and deployment["team_id"] != caller["team_id"]
            ):
                raise ApiError(404, "not_found")
            day = validate_day(payload)
            freeze_from = payload["from"]
            freeze_until = payload["until"]
            if (
                not is_int(freeze_from)
                or freeze_from < day
                or not is_int(freeze_until)
                or freeze_until < freeze_from
            ):
                raise validation_error()
            scope = self.begin_idempotent(caller, path, payload)
            try:
                if day < state["highest_day"]:
                    raise ApiError(409, "stale_time")
            except ApiError as error:
                self.cache_idempotent_error(scope, path, payload, error)
            event = {
                "seq": len(ROOT["events"]) + 1,
                "day": day,
                "type": "freeze",
                "data": {
                    "deployment_id": deployment_id,
                    "from": freeze_from,
                    "until": freeze_until,
                },
            }
            freeze = {
                "deployment_id": deployment_id,
                "from": freeze_from,
                "until": freeze_until,
                "day": day,
            }
            return self.commit_idempotent(
                scope,
                path,
                payload,
                201,
                event,
                lambda _state: {"freeze": freeze},
            )

        if (
            len(parts) == 3
            and parts[0] == "advisories"
            and parts[2] == "exploited"
        ):
            self.require_role(caller, "feed")
            advisory_id = parts[1]
            state = derive_state()
            if advisory_id not in state["advisories"]:
                raise ApiError(404, "not_found")
            check_fields(payload, {"day", "since"}, {"day"})
            day = validate_day(payload)
            since = payload.get("since")
            if "since" in payload and (not is_int(since) or not 0 <= since <= day):
                raise validation_error()
            scope = self.begin_idempotent(caller, path, payload)
            try:
                if day < state["highest_day"]:
                    raise ApiError(409, "stale_time")
                adv = state["advisories"][advisory_id]
                if adv.get("withdrawn_day") is not None:
                    raise ApiError(409, "withdrawn")
                if adv["exploited_day"] is not None:
                    raise ApiError(409, "already_exploited")
                if "since" in payload and since < adv["published_day"]:
                    raise ApiError(409, "before_publication")
            except ApiError as error:
                self.cache_idempotent_error(scope, path, payload, error)
            exploited_data = {"advisory_id": advisory_id}
            if "since" in payload:
                exploited_data["since"] = since
            event = {
                "seq": len(ROOT["events"]) + 1,
                "day": day,
                "type": "exploited",
                "data": exploited_data,
            }
            return self.commit_idempotent(
                scope,
                path,
                payload,
                200,
                event,
                lambda state_after: {
                    "advisory": advisory_record(
                        state_after["advisories"][advisory_id]
                    )
                },
            )

        if (
            len(parts) == 3
            and parts[0] == "advisories"
            and parts[2] in ("amendments", "withdrawal")
        ):
            self.require_role(caller, "feed")
            advisory_id = parts[1]
            state = derive_state()
            if advisory_id not in state["advisories"]:
                raise ApiError(404, "not_found")
            adv = state["advisories"][advisory_id]
            if parts[2] == "amendments":
                check_fields(payload, {"day", "ranges", "severity"}, {"day"})
                if not ({"ranges", "severity"} & set(payload)):
                    raise validation_error()
                day = validate_day(payload)
                amend_data = {"advisory_id": advisory_id}
                if "ranges" in payload:
                    amend_data["ranges"] = validate_ranges(payload["ranges"], adv.get("ecosystem", "plain"))
                if "severity" in payload:
                    if not is_int(payload["severity"]) or not 0 <= payload["severity"] <= 100:
                        raise validation_error()
                    amend_data["severity"] = payload["severity"]
                event_type = "amendment"
            else:
                check_fields(payload, {"day"}, {"day"})
                day = validate_day(payload)
                amend_data = {"advisory_id": advisory_id}
                event_type = "withdrawal"
            scope = self.begin_idempotent(caller, path, payload)
            try:
                if day < state["highest_day"]:
                    raise ApiError(409, "stale_time")
                if adv.get("withdrawn_day") is not None:
                    raise ApiError(409, "withdrawn")
            except ApiError as error:
                self.cache_idempotent_error(scope, path, payload, error)
            event = {
                "seq": len(ROOT["events"]) + 1,
                "day": day,
                "type": event_type,
                "data": amend_data,
            }
            return self.commit_idempotent(
                scope,
                path,
                payload,
                200,
                event,
                lambda state_after: {
                    "advisory": advisory_record(
                        state_after["advisories"][advisory_id]
                    )
                },
            )

        if (
            len(parts) == 3
            and parts[0] == "deployments"
            and parts[2] == "changes"
        ):
            self.require_role(caller, "ops")
            deployment_id = parts[1]
            state = derive_state()
            if deployment_id not in state["deployments"]:
                raise ApiError(404, "not_found")
            fields = {"day", "criticality", "windows"}
            check_fields(payload, fields, {"day"})
            if not ({"criticality", "windows"} & set(payload)):
                raise validation_error()
            day = validate_day(payload)
            changes = {"deployment_id": deployment_id}
            if "criticality" in payload:
                criticality = payload["criticality"]
                if not is_int(criticality) or not 1 <= criticality <= 5:
                    raise validation_error()
                changes["criticality"] = criticality
            if "windows" in payload:
                windows = payload["windows"]
                if (
                    not isinstance(windows, list)
                    or not windows
                    or any(not is_int(item) or item < 0 or item > 6 for item in windows)
                    or len(set(windows)) != len(windows)
                ):
                    raise validation_error()
                changes["windows"] = list(windows)
            scope = self.begin_idempotent(caller, path, payload)
            try:
                if day < state["highest_day"]:
                    raise ApiError(409, "stale_time")
            except ApiError as error:
                self.cache_idempotent_error(scope, path, payload, error)
            event = {
                "seq": len(ROOT["events"]) + 1,
                "day": day,
                "type": "change",
                "data": changes,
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

        if parts == ["tokens"]:
            self.require_role(caller, "ops")
            check_fields(
                payload,
                {"role", "feed", "scanner", "team_id", "token", "day"},
                set(),
            )
            target, team_id, new_token = parse_token_target(payload)
            if not isinstance(new_token, str) or not new_token:
                raise validation_error()
            day = validate_day(payload)
            scope = self.begin_idempotent(caller, path, payload)
            state = derive_state()
            try:
                if day < state["highest_day"]:
                    raise ApiError(409, "stale_time")
                if target == "team" and team_id not in state["teams"]:
                    raise ApiError(404, "not_found")
                if new_token in state["used_tokens"]:
                    raise ApiError(409, "token_taken")
            except ApiError as error:
                self.cache_idempotent_error(scope, path, payload, error)
            token_data = {"target": target, "token": new_token}
            if team_id is not None:
                token_data["team_id"] = team_id
            event = {
                "seq": len(ROOT["events"]) + 1,
                "day": day,
                "type": "token",
                "data": token_data,
            }

            def token_response(_state):
                result = {"day": day}
                if target == "team":
                    result["team_id"] = team_id
                return {"token": result}

            return self.commit_idempotent(
                scope, path, payload, 200, event, token_response
            )

        if parts == ["releases"]:
            self.require_role(caller, "feed")
            check_fields(
                payload,
                {"ecosystem", "package", "version", "day", "requires"},
                {"package", "version", "day"},
            )
            ecosystem = validate_ecosystem(payload.get("ecosystem", "plain"))
            package = validate_package(payload["package"])
            version = payload["version"]
            version_key(version, ecosystem)
            requires = validate_requires(payload.get("requires"), ecosystem, package)
            day = validate_day(payload)
            scope = self.begin_idempotent(caller, path, payload)
            state = derive_state()
            try:
                if day < state["highest_day"]:
                    raise ApiError(409, "stale_time")
                if has_released_version(
                    state["releases"], ecosystem, package, version
                ):
                    raise ApiError(409, "already_released")
            except ApiError as error:
                self.cache_idempotent_error(scope, path, payload, error)
            data = {
                "ecosystem": ecosystem,
                "package": package,
                "version": version,
                "day": day,
                "requires": requires,
            }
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
                "ecosystem",
                "package",
                "ranges",
                "severity",
                "likelihood",
                "day",
            }
            check_fields(
                payload,
                fields,
                {"advisory_id", "package", "ranges", "severity", "likelihood", "day"},
            )
            ecosystem = validate_ecosystem(payload.get("ecosystem", "plain"))
            advisory_id = payload["advisory_id"]
            if not isinstance(advisory_id, str) or not ID_PATTERN.fullmatch(advisory_id):
                raise validation_error()
            package = validate_package(payload["package"])
            ranges = validate_ranges(payload["ranges"], ecosystem)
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
                "ecosystem": ecosystem,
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
                check_fields(
                    item,
                    {"ecosystem", "package", "version"},
                    {"package", "version"},
                )
                ecosystem = validate_ecosystem(item.get("ecosystem", "plain"))
                package = validate_package(item["package"])
                version = item["version"]
                version_key(version, ecosystem)
                package_identity = (ecosystem, package)
                if package_identity in seen:
                    raise validation_error("duplicate package")
                seen.add(package_identity)
                packages.append(
                    {
                        "ecosystem": ecosystem,
                        "package": package,
                        "version": version,
                    }
                )
            scope = self.begin_idempotent(caller, path, payload)
            try:
                floor = max(
                    state["highest_day"] - 14, ROOT.get("as_of_floor", 0)
                )
                if day < floor:
                    raise ApiError(409, "stale_time")
                for item in packages:
                    if not has_released_version(
                        state["releases"],
                        item["ecosystem"],
                        item["package"],
                        item["version"],
                    ):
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

        if parts == ["acceptances"]:
            if caller["role"] not in ("ops", "team"):
                raise ApiError(403, "forbidden")
            check_fields(payload, {"deployment_id", "advisory_id", "until", "day"}, {"deployment_id", "advisory_id", "until", "day"})
            day = validate_day(payload)
            until = payload["until"]
            if not is_int(until) or until < 0 or until < day:
                raise validation_error()
            deployment_id = payload["deployment_id"]
            advisory_id = payload["advisory_id"]
            if not isinstance(deployment_id, str) or not isinstance(advisory_id, str):
                raise validation_error()
            scope = self.begin_idempotent(caller, path, payload)
            state = derive_state()
            try:
                deployment = state["deployments"].get(deployment_id)
                if deployment is None or (
                    caller["role"] == "team"
                    and deployment["team_id"] != caller["team_id"]
                ):
                    raise ApiError(404, "not_found")
                if day < state["highest_day"]:
                    raise ApiError(409, "stale_time")
                open_now = compute_exposures(ROOT, state["highest_day"])
                if not any(
                    item["deployment_id"] == deployment_id
                    and item["advisory_id"] == advisory_id
                    for item in open_now
                ):
                    raise ApiError(409, "not_exposed")
            except ApiError as error:
                self.cache_idempotent_error(scope, path, payload, error)
            acceptance = {
                "deployment_id": deployment_id,
                "advisory_id": advisory_id,
                "from": day,
                "until": until,
            }
            event = {
                "seq": len(ROOT["events"]) + 1,
                "day": day,
                "type": "acceptance",
                "data": acceptance,
            }
            return self.commit_idempotent(
                scope,
                path,
                payload,
                201,
                event,
                lambda _state: {"acceptance": acceptance},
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
