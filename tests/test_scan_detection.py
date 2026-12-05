import copy
import json
from pathlib import Path
import runpy
import socket
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = json.loads((ROOT / "stepfunction/api_awsornot_com_scan.asl.json").read_text())
STATES = WORKFLOW["States"]
LAMBDA = ROOT / "lambda/functions/check_url.py"
FIXED_TIME = "2026-01-01T00:00:00.000Z"
ORIGINAL_URL = "https://example.com/path?key=value"
LEGACY_TYPES = {
    "url": str, "domain": str, "message": str,
    "aws_hosted": bool, "timestamp": str, "cached": bool,
}


def resolve(path, state):
    if path == "$$.State.EnteredTime":
        return FIXED_TIME
    for key in path.removeprefix("$.").split("."):
        state = state[key]
    return state


def parameters(spec, state):
    return {
        key.removesuffix(".$"): resolve(value, state)
        if key.endswith(".$") else parameters(value, state)
        if isinstance(value, dict) else value
        for key, value in spec.items()
    }


def matches(rule, state):
    if "And" in rule:
        return all(matches(part, state) for part in rule["And"])
    if "Or" in rule:
        return any(matches(part, state) for part in rule["Or"])
    if "Not" in rule:
        return not matches(rule["Not"], state)
    try:
        value = resolve(rule["Variable"], state)
    except KeyError:
        return rule.get("IsPresent") is False
    if "IsPresent" in rule:
        return rule["IsPresent"]
    if "IsString" in rule:
        return isinstance(value, str) is rule["IsString"]
    if "StringEquals" in rule:
        return value == rule["StringEquals"]
    return value is rule["BooleanEquals"]


def run_workflow(fresh=None, item=None, cache_valid=True, url=ORIGINAL_URL):
    """Exercise the checked-in scan ASL with mocked AWS service boundaries."""
    name = WORKFLOW["StartAt"]
    state = {"url": url}
    written = None
    for _ in range(len(STATES)):
        node = STATES[name]
        if node["Type"] == "Choice":
            name = next((rule["Next"] for rule in node["Choices"] if matches(rule, state)), node["Default"])
            continue
        inputs = parameters(node["Parameters"], state)
        if node["Type"] == "Pass":
            state = inputs
        elif name == "Prepare Cache Key":
            state["prepared"] = handler_module()["lambda_handler"](inputs, None)
        elif name == "DynamoDB GetScan":
            lookup_key = inputs["Key"]["url"]
            state["ddb"] = {"Item": item} if item is not None and item["url"] == lookup_key else {}
        elif name == "Check Timestamp Validity":
            state["ttl_check"] = {"valid": cache_valid}
        elif name == "Lambda_Clean_Request":
            assert inputs["url"] == url
            state["lambdaResult"] = copy.deepcopy(fresh)
        elif node["Resource"].endswith(":dynamodb:putItem"):
            written = inputs["Item"]
        else:
            raise AssertionError(f"Unexpected test state: {name}")
        if node.get("End"):
            return state, written
        name = node["Next"]
    raise AssertionError("Workflow did not terminate")


def handler_module():
    xray = ModuleType("aws_xray_sdk.core")
    xray.xray_recorder = SimpleNamespace(capture=lambda _name: lambda wrapped: wrapped)
    with patch.dict(sys.modules, {"aws_xray_sdk.core": xray, "requests": ModuleType("requests")}):
        return runpy.run_path(str(LAMBDA))["lambda_handler"].__globals__


class ScanDetectionTests(unittest.TestCase):
    def assert_legacy(self, response, legacy, *, cached):
        actual = {key: response[key] for key in LEGACY_TYPES}
        expected = {**legacy, "timestamp": FIXED_TIME, "cached": cached}
        self.assertEqual(actual, expected)
        for key, typ in LEGACY_TYPES.items():
            self.assertIs(type(actual[key]), typ)

    def assert_round_trip(self, ip, legacy_message, expected_status, hosted, *, cacheable=True):
        module = handler_module()
        prefixes = [{"ip_prefix": "192.0.2.0/24", "service": "EXAMPLE"}]
        with patch.dict(module, {"fetch_aws_ip_ranges": lambda: prefixes}), patch.object(
            socket, "gethostbyname", return_value=ip,
            side_effect=socket.gaierror if ip is None else None,
        ) as resolver:
            scanned = module["lambda_handler"]({"url": ORIGINAL_URL}, None)
        resolver.assert_called_once_with("example.com")
        legacy = {"url": ORIGINAL_URL, "domain": "example.com", "message": legacy_message, "aws_hosted": hosted}
        self.assertEqual({key: scanned[key] for key in legacy}, legacy)
        fresh, saved = run_workflow(fresh=scanned)
        self.assert_legacy(fresh, legacy, cached=False)
        self.assertEqual(fresh["detection"]["status"], expected_status)
        self.assertTrue(fresh["detection"]["explanation"])
        if not cacheable:
            self.assertIsNone(saved)
            return
        cached, written = run_workflow(item=saved)
        self.assert_legacy(cached, legacy, cached=True)
        self.assertEqual(cached["detection"], fresh["detection"])
        self.assertIsNone(written)

    def test_aws_match(self):
        self.assert_round_trip("192.0.2.17", "Hosted on AWS (EXAMPLE)", "aws_detected", True)

    def test_no_aws_match(self):
        self.assert_round_trip("203.0.113.17", "Not hosted on AWS", "no_aws_signal", False)

    def test_dns_failure(self):
        self.assert_round_trip(None, "DNS resolution failed", "indeterminate", False, cacheable=False)

    def test_old_lambda_dns_failure_is_not_cached(self):
        legacy = {"url": ORIGINAL_URL, "domain": "example.com", "message": "DNS resolution failed", "aws_hosted": False}
        fresh, written = run_workflow(fresh=legacy)
        self.assert_legacy(fresh, legacy, cached=False)
        self.assertNotIn("detection", fresh)
        self.assertIsNone(written)

    def test_old_lambda_and_old_cache_format(self):
        legacy = {"url": ORIGINAL_URL, "domain": "example.com", "message": "Not hosted on AWS", "aws_hosted": False}
        fresh, saved = run_workflow(fresh=legacy)
        self.assert_legacy(fresh, legacy, cached=False)
        self.assertNotIn("detection", fresh)
        self.assertNotIn("detection", saved)
        for metadata in ({}, {"detection": {"S": "wrong type"}}, {"detection": {"M": {"status": {"S": "indeterminate"}}}}):
            with self.subTest(metadata=metadata):
                cached, written = run_workflow(item={**saved, **metadata})
                self.assert_legacy(cached, legacy, cached=True)
                self.assertNotIn("detection", cached)
                self.assertIsNone(written)
        refreshed, _ = run_workflow(fresh=legacy, item=saved, cache_valid=False)
        self.assert_legacy(refreshed, legacy, cached=False)

    def test_enriched_cache_preserves_normalized_key_and_request_specific_domain(self):
        legacy = {"url": ORIGINAL_URL, "domain": "example.com", "message": "Not hosted on AWS", "aws_hosted": False}
        detection = {"status": "no_aws_signal", "explanation": "No matched range."}
        _, item = run_workflow(fresh={**legacy, "detection": detection})
        self.assertEqual(item["url"], {"S": "hostname:v1:example.com"})
        self.assertEqual(item["cache_key_version"], {"N": "1"})
        other_url = "http://EXAMPLE.com:8080/another-path"
        cached, written = run_workflow(item=item, url=other_url)
        self.assert_legacy(cached, {**legacy, "url": other_url, "domain": "EXAMPLE.com:8080"}, cached=True)
        self.assertEqual(cached["detection"], detection)
        self.assertIsNone(written)

    def test_invalid_detection_is_omitted_from_fresh_results_and_cache_hits(self):
        legacy = {"url": ORIGINAL_URL, "domain": "example.com", "message": "Not hosted on AWS", "aws_hosted": False}
        for detection in ({"status": "future_status", "explanation": "Unknown status."},
                          {"status": "no_aws_signal", "explanation": ""}):
            with self.subTest(detection=detection):
                fresh, item = run_workflow(fresh={**legacy, "detection": detection})
                self.assert_legacy(fresh, legacy, cached=False)
                self.assertNotIn("detection", fresh)
                self.assertNotIn("detection", item)
                item["detection"] = {"M": {key: {"S": value} for key, value in detection.items()}}
                cached, _ = run_workflow(item=item)
                self.assert_legacy(cached, legacy, cached=True)
                self.assertNotIn("detection", cached)

    def test_extra_detection_fields_are_not_passed_through(self):
        legacy = {"url": ORIGINAL_URL, "domain": "example.com", "message": "Not hosted on AWS", "aws_hosted": False}
        expected = {"status": "no_aws_signal", "explanation": "No matched range."}
        fresh, item = run_workflow(fresh={**legacy, "detection": {**expected, "debug": "not public"}})
        self.assertEqual(fresh["detection"], expected)
        cached, _ = run_workflow(item=item)
        self.assertEqual(cached["detection"], expected)

    def test_ip_range_failure_is_not_reclassified(self):
        module = handler_module()
        with patch.dict(module, {"fetch_aws_ip_ranges": lambda: (_ for _ in ()).throw(RuntimeError("upstream failure"))}), patch.object(
            socket, "gethostbyname", return_value="192.0.2.17"
        ):
            with self.assertRaisesRegex(RuntimeError, "upstream failure"):
                module["lambda_handler"]({"url": ORIGINAL_URL}, None)
