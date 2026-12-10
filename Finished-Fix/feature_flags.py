"""Thread-safe in-memory feature-flag configuration and evaluation."""

from __future__ import annotations

import copy
import hashlib
import re
import threading
from typing import Any

ALLOWED_OPS = frozenset({"eq", "neq", "in", "not_in", "gt", "lt", "contains"})
KEY_PATTERN = r"[A-Za-z0-9_-]{1,64}"
BUCKET_SPACE = 10_000


class FeatureFlagError(Exception):
    """Base class for feature-flag service errors."""


class ValidationError(FeatureFlagError):
    """Input is malformed or violates the flag schema."""


class NotFoundError(FeatureFlagError):
    """The requested flag does not exist."""


class ConflictError(FeatureFlagError):
    """A flag with the same key already exists."""


def _is_number(value: Any) -> bool:
    """Treat integers and floats as numbers, but never booleans."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _normalize_flag_config(config: Any) -> dict:
    """Validate a config and return its canonical, detached representation.

    Keeping validation and normalization together ensures that the stored shape
    is exactly the shape that was validated.
    """
    if not isinstance(config, dict):
        raise ValidationError("config must be an object")

    key = config.get("key")
    if not isinstance(key, str) or re.fullmatch(KEY_PATTERN, key) is None:
        raise ValidationError("key must match ^[A-Za-z0-9_-]{1,64}$")

    if not isinstance(config.get("enabled"), bool):
        raise ValidationError("enabled must be a boolean")

    variants = config.get("variants")
    if (
        not isinstance(variants, list)
        or not variants
        or any(not isinstance(variant, str) or not variant for variant in variants)
        or len(set(variants)) != len(variants)
    ):
        raise ValidationError("variants must be a non-empty list of unique strings")

    default_variant = config.get("default_variant")
    if not isinstance(default_variant, str) or default_variant not in variants:
        raise ValidationError("default_variant must be one of variants")

    rules = config.get("rules", [])
    if not isinstance(rules, list):
        raise ValidationError("rules must be a list")

    normalized_rules = []
    for rule in rules:
        if not isinstance(rule, dict):
            raise ValidationError("each rule must be an object")

        serve = rule.get("serve")
        if not isinstance(serve, str) or serve not in variants:
            raise ValidationError("rule serve must be one of variants")

        conditions = rule.get("conditions", [])
        if not isinstance(conditions, list):
            raise ValidationError("rule conditions must be a list")

        normalized_conditions = []
        for condition in conditions:
            if not isinstance(condition, dict):
                raise ValidationError("each condition must be an object")

            attribute = condition.get("attribute")
            if not isinstance(attribute, str) or not attribute:
                raise ValidationError("condition attribute must be a non-empty string")

            op = condition.get("op")
            # Check the type before set membership: malformed lists/dicts are
            # unhashable and must produce ValidationError, never TypeError.
            if not isinstance(op, str) or op not in ALLOWED_OPS:
                raise ValidationError("condition op is unknown")

            if "value" not in condition:
                raise ValidationError("condition value is required")
            value = condition["value"]

            if op in {"eq", "neq"}:
                valid_value = isinstance(value, str) or isinstance(value, bool) or _is_number(value)
            elif op in {"in", "not_in"}:
                valid_value = isinstance(value, list)
            elif op in {"gt", "lt"}:
                valid_value = _is_number(value)
            else:  # contains
                valid_value = isinstance(value, str)

            if not valid_value:
                raise ValidationError(f"condition value has an invalid type for {op}")

            normalized_conditions.append(
                {"attribute": attribute, "op": op, "value": copy.deepcopy(value)}
            )

        normalized_rules.append(
            {"conditions": normalized_conditions, "serve": serve}
        )

    fallthrough = config.get("fallthrough")
    if not isinstance(fallthrough, dict):
        raise ValidationError("fallthrough must be an object")

    rollout = fallthrough.get("rollout")
    if not isinstance(rollout, dict) or not rollout:
        raise ValidationError("fallthrough.rollout must be a non-empty object")
    if not set(rollout).issubset(variants):
        raise ValidationError("rollout keys must name declared variants")
    if any(
        not isinstance(weight, int) or isinstance(weight, bool) or weight < 0
        for weight in rollout.values()
    ):
        raise ValidationError("rollout weights must be non-negative integers")
    if sum(rollout.values()) != 100:
        raise ValidationError("rollout weights must sum to 100")

    return {
        "key": key,
        "enabled": config["enabled"],
        "variants": variants.copy(),
        "default_variant": default_variant,
        "rules": normalized_rules,
        "fallthrough": {"rollout": rollout.copy()},
    }


def _matches_scalar_type(actual: Any, expected: Any) -> bool:
    """Require eq/neq operands to belong to the same JSON scalar type."""
    if isinstance(expected, bool):
        return isinstance(actual, bool)
    if _is_number(expected):
        return _is_number(actual)
    return isinstance(actual, str) and isinstance(expected, str)


def _match_eq(actual: Any, value: Any) -> bool:
    return _matches_scalar_type(actual, value) and actual == value


def _match_neq(actual: Any, value: Any) -> bool:
    return _matches_scalar_type(actual, value) and actual != value


def _match_in(actual: Any, value: Any) -> bool:
    return isinstance(value, list) and actual in value


def _match_not_in(actual: Any, value: Any) -> bool:
    return isinstance(value, list) and actual not in value


def _match_gt(actual: Any, value: Any) -> bool:
    return _is_number(actual) and _is_number(value) and actual > value


def _match_lt(actual: Any, value: Any) -> bool:
    return _is_number(actual) and _is_number(value) and actual < value


def _match_contains(actual: Any, value: Any) -> bool:
    return isinstance(actual, str) and isinstance(value, str) and value in actual


_CONDITION_MATCHERS = {
    "eq": _match_eq,
    "neq": _match_neq,
    "in": _match_in,
    "not_in": _match_not_in,
    "gt": _match_gt,
    "lt": _match_lt,
    "contains": _match_contains,
}


def _condition_matches(condition: dict, attributes: dict) -> bool:
    """Return False for absent or incompatible attributes; never coerce types."""
    attribute = condition["attribute"]
    if not attribute or attribute not in attributes:
        return False
    matcher = _CONDITION_MATCHERS[condition["op"]]
    return matcher(attributes[attribute], condition["value"])


def _rollout_variant(flag: dict, user_id: str) -> str:
    """Assign a stable bucket using the README's pinned SHA-256 formula."""
    digest = hashlib.sha256(
        f"{flag['key']}:{user_id}".encode("utf-8")
    ).hexdigest()
    bucket = int(digest, 16) % BUCKET_SPACE

    boundary = 0
    rollout = flag["fallthrough"]["rollout"]
    for variant in flag["variants"]:
        boundary += rollout.get(variant, 0) * 100
        if bucket < boundary:
            return variant

    # Validated weights always cover the complete bucket space.
    raise RuntimeError("validated rollout did not cover the bucket")


class FeatureFlagService:
    """Thread-safe in-memory feature-flag and experiment-assignment service."""

    def __init__(self) -> None:
        self._flags: dict[str, dict] = {}
        self._lock = threading.Lock()

    def create_flag(self, config: dict) -> dict:
        stored = _normalize_flag_config(config)
        key = stored["key"]

        with self._lock:
            if key in self._flags:
                raise ConflictError(f"flag {key!r} already exists")
            self._flags[key] = stored
            return copy.deepcopy(stored)

    def get_flag(self, key: str) -> dict | None:
        with self._lock:
            flag = self._flags.get(key)
            return copy.deepcopy(flag) if flag is not None else None

    def update_flag(self, key: str, config: dict) -> dict:
        stored = _normalize_flag_config(config)
        if stored["key"] != key:
            raise ValidationError("body key must match path key")

        with self._lock:
            if key not in self._flags:
                raise NotFoundError(f"flag {key!r} does not exist")
            # One reference replacement is the atomic publication point.
            self._flags[key] = stored
            return copy.deepcopy(stored)

    def delete_flag(self, key: str) -> bool:
        with self._lock:
            if key not in self._flags:
                return False
            del self._flags[key]
            return True

    def list_flags(self) -> list[dict]:
        with self._lock:
            flags = [copy.deepcopy(flag) for flag in self._flags.values()]
        return sorted(flags, key=lambda flag: flag["key"])

    def evaluate(
        self, key: str, user_id: str, attributes: dict | None = None
    ) -> dict:
        if not isinstance(user_id, str) or not user_id:
            raise ValidationError("user_id must be a non-empty string")
        if attributes is None:
            attributes = {}
        elif not isinstance(attributes, dict):
            raise ValidationError("attributes must be an object")

        with self._lock:
            flag = self._flags.get(key)
            if flag is None:
                raise NotFoundError(f"flag {key!r} does not exist")

            if not flag["enabled"]:
                return {"value": flag["default_variant"], "reason": "DISABLED"}

            for rule_index, rule in enumerate(flag["rules"]):
                if all(
                    _condition_matches(condition, attributes)
                    for condition in rule["conditions"]
                ):
                    return {
                        "value": rule["serve"],
                        "reason": "RULE_MATCH",
                        "rule_index": rule_index,
                    }

            return {
                "value": _rollout_variant(flag, user_id),
                "reason": "FALLTHROUGH",
            }
