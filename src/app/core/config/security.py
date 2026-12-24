"""R2-03: settings split from core/config.py — security domain."""

import ipaddress

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings


class SecuritySettings(BaseSettings):
    """Security and performance optimization settings."""

    # IP Filtering Configuration
    #
    # R2-12: the whitelist is a TRUST list, not an allow-list. A whitelisted IP
    # short-circuits the remaining IP checks and (optionally) the rate limiter;
    # a non-whitelisted IP falls through and is still admitted unless it is
    # blacklisted. This is the behaviour middleware/ip_filter.py implements, the
    # e2e test test_non_whitelisted_ip_allowed_if_not_blacklisted pins, and the
    # perf stack relies on. The previous description claimed the opposite, which
    # would have turned every deployment into an allow-list outage.
    IP_WHITELIST_ENABLED: bool = Field(
        default=False,
        description=(
            "Enable the IP trust list. Whitelisted IPs skip the remaining IP checks "
            "and may bypass rate limiting. Non-whitelisted IPs are still allowed "
            "unless they are blacklisted — this is not an allow-list."
        ),
    )
    # Enable/disable IP blacklist checking. When enabled, IPs in the blacklist are blocked.
    IP_BLACKLIST_ENABLED: bool = Field(
        default=True,
        description="Enable IP blacklist filtering. Blocks requests from blacklisted IPs.",
    )
    # When enabled, whitelisted IPs bypass rate limiting restrictions.
    IP_WHITELIST_BYPASS_RATE_LIMIT: bool = Field(
        default=False,
        description="Allow whitelisted IPs to bypass rate limiting checks.",
    )

    # Auto-ban configuration
    # Automatically ban repeat offenders after threshold violations
    AUTO_BAN_ENABLED: bool = Field(
        default=True,
        description="Enable auto-ban for repeat rate limit offenders",
    )
    AUTO_BAN_THRESHOLD: int = Field(
        default=10,
        ge=1,
        le=1000,
        description="Number of violations before auto-ban (1-1000)",
    )
    AUTO_BAN_DURATION: int = Field(
        default=3600,
        ge=60,
        le=86400,
        description="Ban duration in seconds (60-86400 = 1 min to 24 hours)",
    )
    AUTO_BAN_ESCALATION: bool = Field(
        default=True,
        description="Double ban duration on repeat offenses",
    )
    AUTO_BAN_VIOLATION_WINDOW: int = Field(
        default=86400,
        ge=3600,
        le=604800,
        description="Time window in seconds for counting violations (3600-604800 = 1 hour to 7 days)",
    )

    # Bad Bot Filtering Configuration
    BAD_BOT_FILTER_ENABLED: bool = Field(
        default=True,
        description="Enable blocking of known malicious scanners and bots",
    )
    BAD_BOT_USER_AGENTS: list[str] | None = Field(
        default=[
            "sqlmap",  # SQL injection tool
            "nikto",  # Web scanner
            "nmap",  # Network scanner
            "masscan",  # Port scanner
            "zgrab",  # Go-based scanner
            "gobuster",  # Directory bruteforcer
            "dirbuster",  # Java directory bruteforcer
            "wpscan",  # WordPress scanner
            "nuclei",  # Vulnerability scanner
        ],
        description="List of user-agent substrings for edge-proxy bad-bot rules (P2.3.1: httpx removed)",
    )

    # S-3 FIX: default trusts ONLY loopback. The previous default trusted all
    # RFC1918 ranges, so any host on the internal network could spoof
    # X-Forwarded-For and corrupt rate-limit/ban/audit IP identity. Operators
    # behind an internal LB must explicitly set their LB's CIDRs here.
    TRUSTED_PROXY_IPS: list[str] | None = Field(
        default=["127.0.0.1", "::1"],
        description="List of trusted proxy IP addresses (loopback by default)",
    )
    TRUSTED_PROXY_NETWORKS: list[str] | None = Field(
        default=None,
        description=(
            "Trusted proxy network CIDRs. Default None = no network-level "
            "trust (loopback IPs above still apply). When running behind Nginx/Docker "
            "or a load balancer, set your proxy subnet explicitly (e.g. ['172.16.0.0/12'] "
            "or ['10.0.0.0/8']) so get_client_ip() reads X-Forwarded-For instead of "
            "attributing all traffic to the proxy's single IP (P0-D 41.2)."
        ),
    )

    @field_validator("TRUSTED_PROXY_NETWORKS")
    @classmethod
    def _validate_trusted_proxy_networks(cls, value: list[str] | None) -> list[str] | None:
        """P0-B (24.1): Fail fast at startup on malformed proxy CIDR configuration."""
        if not value:
            return value
        for cidr in value:
            try:
                # P1 (R0-15): Match ip_utils.py strict=True parsing so host-bits-set
                # CIDRs (e.g. 10.0.0.1/8) fail fast at startup instead of silently
                # collapsing TRUSTED_PROXY_NETWORKS to empty at import time.
                ipaddress.ip_network(cidr, strict=True)
            except ValueError as exc:
                raise ValueError(f"Invalid CIDR in TRUSTED_PROXY_NETWORKS: {cidr!r}") from exc
        return value
