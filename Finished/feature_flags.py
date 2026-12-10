"""
Candidate implementation file.

Complete the FeatureFlagService used by server.py. You may add helper methods,
classes, and constants, but preserve the public method names and the exception
classes used by server.py and the tests:

    create_flag(config)            -> dict        (ConflictError if key exists)
    get_flag(key)                  -> dict | None
    update_flag(key, config)       -> dict        (NotFoundError if absent)
    delete_flag(key)               -> bool
    list_flags()                   -> list[dict]
    evaluate(key, user_id, attributes) -> dict

Storage is in memory. Do not modify server.py.

See README.md for the full flag schema, the evaluation algorithm, and the pinned
deterministic bucketing formula.
"""

import copy
import hashlib
import re
import threading
from typing import Any, Dict, List, Optional

# The allowed condition operators and the flag-key format. These are part of the
# contract described in README.md.
ALLOWED_OPS = {"eq", "neq", "in", "not_in", "gt", "lt", "contains"}
KEY_PATTERN = r"^[A-Za-z0-9_-]{1,64}$"

# Bucketing contract: a user maps to an integer in [0, BUCKET_SPACE). Each
# percentage point of rollout claims 100 consecutive bucket units, so rollout
# weights that sum to 100 tile [0, BUCKET_SPACE) exactly. See README.md.
BUCKET_SPACE = 10000


class FeatureFlagError(Exception):
    """Base class for all service errors."""


class ValidationError(FeatureFlagError):
    """Input is malformed or violates the flag schema (HTTP 400)."""


class NotFoundError(FeatureFlagError):
    """Referenced flag does not exist (HTTP 404)."""


class ConflictError(FeatureFlagError):
    """A flag with the same key already exists (HTTP 409)."""


def _validate_flag_config(config: Any) -> None:
    """Raise ValidationError for the create-time sad-path checks."""
    if not isinstance(config, dict):
        raise ValidationError("config must be an object")
    key = config.get("key")
    if not isinstance(key, str) or not re.fullmatch(KEY_PATTERN, key):
        raise ValidationError("key must match ^[A-Za-z0-9_-]{1,64}$")
    if not isinstance(config.get("enabled"), bool):
        raise ValidationError("enabled must be a boolean")
    variants = config.get("variants")
    if not isinstance(variants, list) or config.get("default_variant") not in variants:
        raise ValidationError("default_variant must be one of variants")
    fallthrough = config.get("fallthrough")
    rollout = fallthrough.get("rollout") if isinstance(fallthrough, dict) else None
    if not isinstance(rollout, dict) or not rollout:
        raise ValidationError("fallthrough.rollout must be a non-empty object")
    if any(
        not isinstance(w, int) or isinstance(w, bool) or w < 0
        for w in rollout.values()
    ) or sum(rollout.values()) != 100:
        raise ValidationError("rollout weights must be non-negative integers summing to 100")
    rules = config.get("rules", [])
    if not isinstance(rules, list):
        raise ValidationError("rules must be a list")
    for rule in rules:
        if not isinstance(rule, dict) or not isinstance(rule.get("conditions", []), list):
            raise ValidationError("each rule must be an object with a list of conditions")
        for condition in rule.get("conditions", []):
            if not isinstance(condition, dict) or condition.get("op") not in ALLOWED_OPS:
                raise ValidationError("condition op is unknown")


def _normalize_flag_config(config: dict) -> dict:
    """Return a fresh copy of a validated config with extra properties dropped."""
    rollout = dict(config["fallthrough"]["rollout"])
    if not set(rollout) <= set(config["variants"]):
        raise ValidationError("rollout keys must name declared variants")
    rules = [
        {
            "conditions": [
                {
                    "attribute": condition.get("attribute"),
                    "op": condition["op"],
                    "value": copy.deepcopy(condition.get("value")),
                }
                for condition in rule.get("conditions", [])
            ],
            "serve": rule.get("serve"),
        }
        for rule in config.get("rules", [])
    ]
    return {
        "key": config["key"],
        "enabled": config["enabled"],
        "variants": list(config["variants"]),
        "default_variant": config["default_variant"],
        "rules": rules,
        "fallthrough": {"rollout": rollout},
    }


def _is_number(x: Any) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def _match_gt(actual: Any, value: Any) -> bool:
    if not _is_number(actual) or not _is_number(value):
        return False
    return actual > value


def _match_lt(actual: Any, value: Any) -> bool:
    if not _is_number(actual) or not _is_number(value):
        return False
    return actual < value


def _match_in(actual: Any, value: Any) -> bool:
    return isinstance(value, list) and actual in value


def _match_not_in(actual: Any, value: Any) -> bool:
    return isinstance(value, list) and actual not in value


def _match_contains(actual: Any, value: Any) -> bool:
    if not isinstance(actual, str) or not isinstance(value, str):
        return False
    return value in actual


_CONDITION_MATCHERS = {
    "eq": lambda actual, value: actual == value,
    "neq": lambda actual, value: actual != value,
    "in": _match_in,
    "not_in": _match_not_in,
    "gt": _match_gt,
    "lt": _match_lt,
    "contains": _match_contains,
}


def _condition_matches(condition: dict, attributes: dict) -> bool:
    """Return True if one condition matches the evaluation attributes. Never raises."""
    attribute = condition.get("attribute")
    if not attribute or attribute not in attributes:
        return False
    matcher = _CONDITION_MATCHERS.get(condition.get("op"))
    if matcher is None:
        return False
    return matcher(attributes[attribute], condition.get("value"))


def _rollout_variant(flag: dict, user_id: str) -> str:
    """Return the variant whose cumulative bucket range contains the user's bucket."""
    digest = hashlib.sha256(f"{flag['key']}:{user_id}".encode("utf-8")).hexdigest()
    bucket = int(digest, 16) % BUCKET_SPACE
    rollout = flag["fallthrough"]["rollout"]
    upper = 0
    for variant in flag["variants"]:
        upper += rollout.get(variant, 0) * 100
        if bucket < upper:
            return variant
    return flag["variants"][-1]


class FeatureFlagService:
    """In-memory feature-flag and experiment-assignment service.

    The server calls this class concurrently, so guard shared state. You are free
    to choose the internal representation of stored flags.
    """

    def __init__(self) -> None:
        self._flags: Dict[str, dict] = {}
        self._lock = threading.RLock()

    def create_flag(self, config: dict) -> dict:
        """Validate and store a new flag.

        Raise ValidationError for an invalid config.
        Raise ConflictError if a flag with the same key already exists.
        Return the stored config.
        """
        _validate_flag_config(config)
        stored = _normalize_flag_config(config)
        with self._lock:
            if config["key"] in self._flags:
                raise ConflictError(f"flag {config['key']!r} already exists")
            self._flags[stored["key"]] = stored
            return copy.deepcopy(stored)

    def get_flag(self, key: str) -> Optional[dict]:
        """Return the stored config for key, or None if it does not exist."""
        with self._lock:
            flag = self._flags.get(key)
            if flag is None:
                return None
            return copy.deepcopy(flag)

    def update_flag(self, key: str, config: dict) -> dict:
        """Replace an existing flag's config.

        Raise ValidationError for an invalid config (including a body key that
        does not match the path key).
        Raise NotFoundError if the flag does not exist.
        Return the updated config.
        """
        _validate_flag_config(config)
        if config["key"] != key:
            raise ValidationError("body key must match path key")
        stored = _normalize_flag_config(config)
        with self._lock:
            if key not in self._flags:
                raise NotFoundError(f"flag {key!r} does not exist")
            self._flags[key] = stored
            return copy.deepcopy(stored)

    def delete_flag(self, key: str) -> bool:
        """Delete a flag. Return True if it existed, False otherwise."""
        with self._lock:
            if key not in self._flags:
                return False
            del self._flags[key]
            return True

    def list_flags(self) -> List[dict]:
        """Return the stored configs for all flags."""
        with self._lock:
            flags = [copy.deepcopy(flag) for flag in self._flags.values()]
        return sorted(flags, key=lambda flag: flag["key"])

    def evaluate(
        self, key: str, user_id: str, attributes: Optional[dict] = None
    ) -> dict:
        """Evaluate a flag for a user and return the served variant.

        Raise ValidationError if user_id is not a non-empty string, or attributes
        is provided but is not an object.
        Raise NotFoundError if the flag does not exist.

        Return a dict shaped like:
            {"value": <variant>, "reason": "DISABLED"}
            {"value": <variant>, "reason": "RULE_MATCH", "rule_index": <int>}
            {"value": <variant>, "reason": "FALLTHROUGH"}
        """
        if not isinstance(user_id, str) or not user_id:
            raise ValidationError("user_id must be a non-empty string")
        if attributes is None:
            attributes = {}
        elif not isinstance(attributes, dict):
            raise ValidationError("attributes must be an object")
        with self._lock:
            flag = self._flags.get(key)
            if flag is None:
                raise NotFoundError(f"flag {key!r} not found")
            if not flag["enabled"]:
                return {"value": flag["default_variant"], "reason": "DISABLED"}
            for index, rule in enumerate(flag["rules"]):
                if all(_condition_matches(c, attributes) for c in rule["conditions"]):
                    return {"value": rule["serve"], "reason": "RULE_MATCH", "rule_index": index}
            return {"value": _rollout_variant(flag, user_id), "reason": "FALLTHROUGH"}
