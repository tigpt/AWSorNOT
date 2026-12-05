from copy import deepcopy
from unittest.mock import patch

from test_scan_normalization import ROOT, scan
import json
import socket
import unittest


WORKFLOW = json.loads((ROOT / "stepfunction/api_awsornot_com_scan.asl.json").read_text())
NOW = "2026-01-01T12:00:00Z"
MISSING = object()


def lookup(path, data):
    if path == "$$.State.EnteredTime":
        return NOW
    value = data
    for part in path[2:].split("."):
        value = value.get(part, MISSING) if isinstance(value, dict) else MISSING
    return value


def render(template, data):
    result = {}
    for key, value in template.items():
        if key.endswith(".$"):
            resolved = lookup(value, data)
            if resolved is MISSING:
                raise AssertionError(f"unresolved parameter: {value}")
            result[key[:-2]] = resolved
        else:
            result[key] = render(value, data) if isinstance(value, dict) else value
    return result


def matches(rule, data):
    if "And" in rule:
        return all(matches(child, data) for child in rule["And"])
    if "Or" in rule:
        return any(matches(child, data) for child in rule["Or"])
    if "Not" in rule:
        return not matches(rule["Not"], data)
    value = lookup(rule["Variable"], data)
    if "IsPresent" in rule:
        return (value is not MISSING) is rule["IsPresent"]
    if "IsString" in rule:
        return isinstance(value, str) is rule["IsString"]
    if "StringEquals" in rule:
        return value == rule["StringEquals"]
    if "BooleanEquals" in rule:
        return value is rule["BooleanEquals"]
    raise AssertionError(f"unsupported test rule: {rule}")


def run_scan(url, cache):
    # Execute the checked-in graph locally with DynamoDB and the TTL Lambda stubbed.
    data = {"url": url}
    name = WORKFLOW["StartAt"]
    for _ in range(len(WORKFLOW["States"])):
        state = WORKFLOW["States"][name]
        kind = state["Type"]
        if kind == "Choice":
            name = next((choice["Next"] for choice in state["Choices"]
                         if matches(choice, data)), state["Default"])
            continue
        params = render(state["Parameters"], data)
        if kind == "Pass":
            data = params
        elif kind == "Task":
            resource = state["Resource"]
            if resource.endswith(":dynamodb:getItem"):
                key = params["Key"]["url"]["S"]
                value = {"Item": deepcopy(cache[key])} if key in cache else {}
            elif resource.endswith(":dynamodb:putItem"):
                item = params["Item"]
                cache[item["url"]["S"]] = deepcopy(item)
                value = {}
            elif resource.endswith("CheckTTL"):
                value = {"valid": True}
            elif resource.endswith("Clean_Request"):
                value = scan.lambda_handler(params, None)
            else:
                raise AssertionError(f"unexpected test task: {resource}")
            data[state["ResultPath"][2:]] = value
        else:
            raise AssertionError(f"unsupported test state: {kind}")
        if state.get("End"):
            return data
        name = state["Next"]
    raise AssertionError("workflow did not finish")


class ScanDNSCacheTest(unittest.TestCase):
    def test_dns_failure_does_not_prevent_next_path_from_resolving(self):
        cache = {}
        first_url = "https://example.com/first"
        second_url = "https://example.com/second"
        third_url = "https://example.com/third"
        with patch.object(scan.socket, "gethostbyname",
                          side_effect=[socket.gaierror(socket.EAI_AGAIN, "temporary"), "192.0.2.1"]) as resolve, \
             patch.object(scan, "fetch_aws_ip_ranges",
                          return_value=[{"ip_prefix": "192.0.2.0/24", "service": "AMAZON"}]):
            failed = run_scan(first_url, cache)
            self.assertEqual({key: value for key, value in failed.items() if key != "detection"}, {
                "url": first_url, "domain": "example.com", "message": "DNS resolution failed",
                "aws_hosted": False, "timestamp": NOW, "cached": False,
            })
            self.assertEqual(failed["detection"]["status"], "indeterminate")
            self.assertEqual(cache, {})
            fresh = run_scan(second_url, cache)
            self.assertTrue(fresh["aws_hosted"])
            self.assertFalse(fresh["cached"])
            cached = run_scan(third_url, cache)
            self.assertEqual(cached, dict(fresh, url=third_url, cached=True))
            self.assertEqual(resolve.call_count, 2)

    def test_stale_dns_failure_in_cache_is_ignored_but_no_aws_match_is_cached(self):
        url = "https://example.com/path"
        key = "hostname:v1:example.com"
        cache = {key: {
            "url": {"S": key}, "domain": {"S": "example.com"}, "aws_hosted": {"BOOL": False},
            "message": {"S": "DNS resolution failed"}, "timestamp": {"S": NOW},
            "cache_key_version": {"N": "1"},
        }}
        with patch.object(scan.socket, "gethostbyname", return_value="192.0.2.1") as resolve, \
             patch.object(scan, "fetch_aws_ip_ranges", return_value=[]):
            fresh = run_scan(url, cache)
            self.assertEqual(fresh["message"], "Not hosted on AWS")
            self.assertFalse(fresh["cached"])
            self.assertFalse(fresh["aws_hosted"])
            self.assertEqual(run_scan(url, cache), dict(fresh, cached=True))
            resolve.assert_called_once_with("example.com")
