import importlib.util
import json
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("check_url", ROOT / "lambda/functions/check_url.py")
scan = importlib.util.module_from_spec(spec)
fake_xray_core = ModuleType("aws_xray_sdk.core")
fake_xray_core.xray_recorder = SimpleNamespace(capture=lambda _name: lambda fn: fn)
with patch.dict(sys.modules, {"aws_xray_sdk.core": fake_xray_core, "requests": ModuleType("requests")}):
    spec.loader.exec_module(scan)


class NormalizationTest(unittest.TestCase):
    def test_one_host_shares_cache_across_paths_schemes_case_ports_and_dns_root_dot(self):
        urls = [
            "http://EXAMPLE.com:8080/a?x=1#frag",
            "https://example.com/b",
            "example.com/c?next=https://other.example",
            "https://example.com./",
        ]
        results = [scan.prepare_scan(url) for url in urls]
        self.assertEqual({result["cache_key"] for result in results}, {"hostname:v1:example.com"})
        self.assertEqual({result["scan_hostname"] for result in results}, {"example.com"})
        self.assertEqual(results[0]["domain"], "EXAMPLE.com:8080")
        self.assertEqual(results[3]["domain"], "example.com.")

    def test_distinct_subdomains_keep_distinct_keys(self):
        self.assertNotEqual(scan.prepare_scan("https://www.example.com")["cache_key"],
                            scan.prepare_scan("https://example.com")["cache_key"])

    def test_invalid_authority_and_unsupported_scheme_do_not_reuse_hostname_key(self):
        canonical = scan.prepare_scan("https://example.com")["cache_key"]
        for url in ("https://example.com:invalid", "https://user@example.com", "ftp://example.com", "/file"):
            self.assertNotEqual(scan.prepare_scan(url)["cache_key"], canonical)

    def test_dns_resolution_uses_canonical_host_without_changing_legacy_direct_call(self):
        url = "https://EXAMPLE.com:8080/a?x=1"
        with patch.object(scan, "is_aws_hosted", return_value=(True, "Hosted on AWS (AMAZON)")) as detect:
            prepared = scan.lambda_handler({"action": "prepare_scan", "url": url}, None)
            detect.assert_not_called()
            result = scan.lambda_handler({"url": url, "scan_hostname": prepared["scan_hostname"]}, None)
            detect.assert_called_once_with("example.com")
            self.assertEqual({key: result[key] for key in ("url", "domain", "aws_hosted", "message")},
                             {"url": url, "domain": "EXAMPLE.com:8080",
                                      "aws_hosted": True, "message": "Hosted on AWS (AMAZON)"})
            detect.reset_mock()
            scan.lambda_handler({"url": url}, None)
            detect.assert_called_once_with("EXAMPLE.com:8080")

    def test_workflow_keeps_legacy_contract_on_cache_hits_and_misses(self):
        states = json.loads((ROOT / "stepfunction/api_awsornot_com_scan.asl.json").read_text())["States"]
        self.assertEqual(states["Generate Timestamps"]["Next"], "Prepare Cache Key")
        self.assertEqual(states["Prepare Cache Key"]["Next"], "DynamoDB GetScan")
        self.assertEqual(states["DynamoDB GetScan"]["Parameters"]["Key"]["url"]["S.$"],
                         states["Put in DynamoDB"]["Parameters"]["Item"]["url"]["S.$"])
        self.assertEqual(states["DynamoDB GetScan"]["Parameters"]["Key"]["url"]["S.$"], "$.prepared.cache_key")
        for state, cached in (("Return Cached", True), ("Return Lambda Result", False)):
            params = states[state]["Parameters"]
            self.assertEqual(set(params), {"url.$", "domain.$", "message.$", "aws_hosted.$", "timestamp.$", "cached"})
            self.assertEqual(params["url.$"], "$.url")
            self.assertEqual(params["domain.$"], "$.prepared.domain")
            self.assertIs(params["cached"], cached)


if __name__ == "__main__":
    unittest.main()
