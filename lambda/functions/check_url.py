from aws_xray_sdk.core import xray_recorder
import socket
import requests
import ipaddress
import hashlib
import json
import re
import time
from urllib.parse import urlparse

# Global variables for caching
aws_prefixes = None
last_update_time = 0
CACHE_TTL = 3600  # Cache TTL in seconds (1 hour)
DNS_FAILURE_MESSAGE = "DNS resolution failed"

@xray_recorder.capture('extract_domain')
def extract_domain(url):
    # Parse the URL to extract components
    parsed_url = urlparse(url)
    # Return the network location part (domain)
    return parsed_url.netloc

# Separate versioned namespaces for normalized and unrecognizable inputs.
HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def prepare_scan(url):
    """Determine the scan hostname and keep display fields request-specific."""
    legacy_domain = extract_domain(url)
    candidate = url.strip()
    hostname = ""
    try:
        has_authority = candidate.startswith("//") or re.match(r"^[a-z][a-z0-9+.-]*://", candidate, re.I)
        parsed = urlparse(candidate if has_authority else "//" + candidate)
        if parsed.scheme in ("", "http", "https") and parsed.username is None:
            # Accessing .port validates the numeric range as well as its spelling.
            _ = parsed.port
            if not (parsed.netloc.endswith(":") or any(c.isspace() for c in parsed.netloc)):
                host = parsed.hostname or ""
                if host.endswith("."):
                    host = host[:-1]
                host = host.encode("idna").decode("ascii").lower()
                if 0 < len(host) <= 253 and all(HOST_LABEL.fullmatch(label) for label in host.split(".")):
                    hostname = host
    except ValueError:
        # An invalid candidate must not poison the cache for a valid hostname.
        pass

    cache_key = (
        "hostname:v1:" + hostname
        if hostname
        else "legacy:v1:" + hashlib.sha256(url.encode("utf-8")).hexdigest()
    )
    return {
        "cache_key": cache_key,
        "domain": legacy_domain or hostname,
        "scan_hostname": hostname or legacy_domain,
    }


@xray_recorder.capture('fetch_aws_ip_ranges')
def fetch_aws_ip_ranges():
    global aws_prefixes, last_update_time
    current_time = time.time()
    
    # Only fetch if cache is empty or expired
    if aws_prefixes is None or (current_time - last_update_time) > CACHE_TTL:
        # URL for AWS IP ranges JSON
        url = "https://ip-ranges.amazonaws.com/ip-ranges.json"
        response = requests.get(url)
        aws_data = response.json()
        aws_prefixes = aws_data['prefixes']
        last_update_time = current_time
        print(f"AWS IP ranges refreshed at {time.ctime(last_update_time)}")
        
    return aws_prefixes

@xray_recorder.capture('is_aws_hosted')
def is_aws_hosted(url):
    try:
        # Resolve IP address of the URL
        ip_address = socket.gethostbyname(url)
    except socket.gaierror:
        return False, DNS_FAILURE_MESSAGE

    # Get the latest AWS IP ranges
    prefixes = fetch_aws_ip_ranges()
    
    # Check if IP in AWS ranges
    for prefix in prefixes:
        network = ipaddress.ip_network(prefix['ip_prefix'])
        if ipaddress.ip_address(ip_address) in network:
            return True, f"Hosted on AWS ({prefix['service']})"
    return False, "Not hosted on AWS"

def describe_detection(hosted, message):
    # The legacy boolean is also false when DNS cannot be resolved.
    if message == DNS_FAILURE_MESSAGE:
        return {
            'status': 'indeterminate',
            'explanation': 'Could not resolve an IPv4 address for this hostname.',
        }
    if hosted:
        return {
            'status': 'aws_detected',
            'explanation': 'The resolved IPv4 address matched an AWS range. The origin may be hosted elsewhere.',
        }
    return {
        'status': 'no_aws_signal',
        'explanation': 'The resolved IPv4 address did not match an AWS range. This does not rule out an AWS origin.',
    }


@xray_recorder.capture('handler')
def lambda_handler(event, context):
    # event contains the input data from Step Functions
    url = event['url']  # Extracting the URL passed from Step Functions
    if event.get('action') == 'prepare_scan':
        return prepare_scan(url)
    domain = extract_domain(url)
    hosted, message = is_aws_hosted(event.get('scan_hostname', domain))

    return {
        'url': url,
        'domain': domain,
        'aws_hosted': hosted,
        'message': message,
        'detection': describe_detection(hosted, message),
    }
