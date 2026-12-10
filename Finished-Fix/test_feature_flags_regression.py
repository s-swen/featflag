"""Regression tests for the feature-flag service's validation and safety contracts."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import unittest

from feature_flags import (
    ConflictError,
    FeatureFlagService,
    NotFoundError,
    ValidationError,
)


def make_flag(**overrides):
    config = {
        "key": "checkout",
        "enabled": True,
        "variants": ["control", "treatment"],
        "default_variant": "control",
        "rules": [],
        "fallthrough": {"rollout": {"control": 80, "treatment": 20}},
    }
    config.update(overrides)
    return config


class FeatureFlagValidationTests(unittest.TestCase):
    def setUp(self):
        self.service = FeatureFlagService()

    def assert_invalid(self, config):
        with self.assertRaises(ValidationError):
            self.service.create_flag(config)

    def test_rule_serve_must_be_a_declared_variant(self):
        self.assert_invalid(
            make_flag(rules=[{"conditions": [], "serve": "unknown"}])
        )
        self.assert_invalid(make_flag(rules=[{"conditions": []}]))

    def test_operator_must_be_a_string_before_dispatch_validation(self):
        for op in ([], {}, None, 7, "unknown"):
            with self.subTest(op=op):
                self.assert_invalid(
                    make_flag(
                        rules=[
                            {
                                "conditions": [
                                    {"attribute": "age", "op": op, "value": 18}
                                ],
                                "serve": "treatment",
                            }
                        ]
                    )
                )

    def test_condition_attribute_must_be_non_empty_string(self):
        for attribute in ("", None, 1, [], {}):
            with self.subTest(attribute=attribute):
                self.assert_invalid(
                    make_flag(
                        rules=[
                            {
                                "conditions": [
                                    {"attribute": attribute, "op": "eq", "value": "x"}
                                ],
                                "serve": "treatment",
                            }
                        ]
                    )
                )

    def test_each_operator_rejects_invalid_value_types(self):
        invalid_values = {
            "eq": (None, [], {}),
            "neq": (None, [], {}),
            "in": ("US", 1, {}),
            "not_in": ("US", 1, {}),
            "gt": (True, "18", [], None),
            "lt": (False, "18", [], None),
            "contains": (None, 1, [], {}),
        }
        for op, values in invalid_values.items():
            for value in values:
                with self.subTest(op=op, value=value):
                    self.assert_invalid(
                        make_flag(
                            rules=[
                                {
                                    "conditions": [
                                        {
                                            "attribute": "field",
                                            "op": op,
                                            "value": value,
                                        }
                                    ],
                                    "serve": "treatment",
                                }
                            ]
                        )
                    )

    def test_valid_condition_value_types_are_accepted(self):
        valid_values = {
            "eq": ("text", 1, 1.5, True),
            "neq": ("text", 1, 1.5, False),
            "in": (["US", "CA"], []),
            "not_in": (["US", "CA"], []),
            "gt": (0, 1.5),
            "lt": (0, 1.5),
            "contains": ("sub", ""),
        }
        for op, values in valid_values.items():
            for value in values:
                with self.subTest(op=op, value=value):
                    self.service.create_flag(
                        make_flag(
                            key=f"flag_{op}_{len(str(value))}",
                            rules=[
                                {
                                    "conditions": [
                                        {
                                            "attribute": "field",
                                            "op": op,
                                            "value": value,
                                        }
                                    ],
                                    "serve": "treatment",
                                }
                            ],
                        )
                    )
                    # Use a fresh service per case so repeated keys cannot collide.
                    self.service = FeatureFlagService()

    def test_update_rejects_invalid_config_without_changing_existing_flag(self):
        original = self.service.create_flag(make_flag())
        invalid = make_flag(rules=[{"conditions": [], "serve": "missing"}])

        with self.assertRaises(ValidationError):
            self.service.update_flag("checkout", invalid)

        self.assertEqual(self.service.get_flag("checkout"), original)

    def test_missing_or_wrongly_typed_attributes_are_non_matches(self):
        self.service.create_flag(
            make_flag(
                rules=[
                    {
                        "conditions": [
                            {"attribute": "age", "op": "gt", "value": 18}
                        ],
                        "serve": "treatment",
                    },
                    {
                        "conditions": [
                            {"attribute": "country", "op": "eq", "value": "US"}
                        ],
                        "serve": "treatment",
                    },
                ],
                fallthrough={"rollout": {"control": 100}},
            )
        )
        for attributes in ({}, {"age": True}, {"country": 1}):
            with self.subTest(attributes=attributes):
                self.assertEqual(
                    self.service.evaluate("checkout", "user-1", attributes),
                    {"value": "control", "reason": "FALLTHROUGH"},
                )


class FeatureFlagSafetyTests(unittest.TestCase):
    def test_inputs_and_return_values_are_detached(self):
        service = FeatureFlagService()
        config = make_flag(
            rules=[
                {
                    "conditions": [
                        {"attribute": "country", "op": "in", "value": ["US"]}
                    ],
                    "serve": "treatment",
                    "ignored": "drop me",
                }
            ],
            ignored="drop me",
        )
        created = service.create_flag(config)
        config["variants"].append("corrupt")
        config["rules"][0]["conditions"][0]["value"].append("CA")
        created["fallthrough"]["rollout"]["control"] = 0

        fetched = service.get_flag("checkout")
        self.assertEqual(fetched["variants"], ["control", "treatment"])
        self.assertEqual(
            fetched["rules"][0]["conditions"][0]["value"], ["US"]
        )
        self.assertNotIn("ignored", fetched)
        self.assertNotIn("ignored", fetched["rules"][0])

        listed = service.list_flags()
        listed[0]["variants"].clear()
        self.assertEqual(service.get_flag("checkout")["variants"], ["control", "treatment"])

    def test_concurrent_duplicate_creates_have_exactly_one_winner(self):
        service = FeatureFlagService()
        barrier = Barrier(12)

        def create():
            barrier.wait()
            try:
                service.create_flag(make_flag())
                return "created"
            except ConflictError:
                return "conflict"

        with ThreadPoolExecutor(max_workers=12) as pool:
            outcomes = list(pool.map(lambda _: create(), range(12)))

        self.assertEqual(outcomes.count("created"), 1)
        self.assertEqual(outcomes.count("conflict"), 11)
        self.assertEqual(len(service.list_flags()), 1)

    def test_evaluation_remains_valid_during_atomic_updates(self):
        service = FeatureFlagService()

        def config(served):
            return make_flag(
                rules=[
                    {
                        "conditions": [
                            {"attribute": "match", "op": "eq", "value": True}
                        ],
                        "serve": served,
                    }
                ]
            )

        service.create_flag(config("control"))

        def evaluate_many():
            for _ in range(300):
                result = service.evaluate("checkout", "user-1", {"match": True})
                self.assertEqual(result["reason"], "RULE_MATCH")
                self.assertIn(result["value"], {"control", "treatment"})

        def update_many():
            for index in range(150):
                service.update_flag(
                    "checkout", config("treatment" if index % 2 else "control")
                )

        with ThreadPoolExecutor(max_workers=2) as pool:
            evaluations = pool.submit(evaluate_many)
            updates = pool.submit(update_many)
            evaluations.result()
            updates.result()

    def test_pinned_sha256_examples_remain_stable(self):
        service = FeatureFlagService()
        service.create_flag(
            make_flag(
                key="checkout_flow",
                fallthrough={"rollout": {"control": 80, "treatment": 20}},
            )
        )
        self.assertEqual(
            service.evaluate("checkout_flow", "user-1"),
            {"value": "control", "reason": "FALLTHROUGH"},
        )
        self.assertEqual(
            service.evaluate("checkout_flow", "user-42"),
            {"value": "treatment", "reason": "FALLTHROUGH"},
        )

    def test_delete_missing_flag_returns_false_for_fixed_http_boundary(self):
        service = FeatureFlagService()
        self.assertFalse(service.delete_flag("missing"))

    def test_evaluate_validates_inputs_before_flag_lookup(self):
        service = FeatureFlagService()
        with self.assertRaises(ValidationError):
            service.evaluate("missing", "", {})
        with self.assertRaises(ValidationError):
            service.evaluate("missing", "user-1", [])
        with self.assertRaises(NotFoundError):
            service.evaluate("missing", "user-1")


if __name__ == "__main__":
    unittest.main()
