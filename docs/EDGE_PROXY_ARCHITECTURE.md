# Edge Proxy & Middleware Architecture (Phase 2)

## Responsibility Split

Application-layer Python middleware is intentionally limited to **6 core ASGI layers** in production (outermost → innermost):

1. `CORSMiddleware` — cross-origin headers on all responses and early guard rejections.
2. `RequestIDMiddleware` — single `X-Request-ID` generation/propagation across all downstream guards and logs.
3. `RequestBodyLimitMiddleware` — zero-I/O defense-in-depth `MAX_BODY_SIZE` cap (`413`).
4. `SecurityHeadersMiddleware` — zero-I/O defense-in-depth security response headers (`CSP`, `HSTS`, `X-Frame-Options`, `Permissions-Policy`).
5. `RateLimitMiddleware` — tenant/user/IP GCRA rate limiting and auto-ban (`429` / `403`).
6. `TenantMiddleware` — `X-Tenant-ID` resolution, active/reserved guard, and PostgreSQL RLS context.

`QueryProfilerMiddleware` is mounted **only** when `ENVIRONMENT=local` and `QUERY_PROFILER_ENABLED=true`.

Network-edge controls belong in the **Edge Proxy** (Nginx, Envoy, or Cloudflare) so they run in C/Rust without Python GIL contention, request-body double-buffering, or per-request Redis hops:

- **TLS termination & HTTP/2 / HTTP/3**
- **WAF (OWASP CRS / Cloudflare Managed Rules)** — with explicit allowlisting for `/api/v1/ai/` JSON prompt bodies so code/SQL/HTML prompts are never false-positived.
- **IP allow/deny lists & CIDR blocking** (replacing in-process `IPFilterMiddleware`).
- **Bad-bot user-agent filtering** (excluding legitimate HTTP clients such as `httpx`).
- **GZip / Brotli compression** (explicitly excluding `text/event-stream` and disabling response buffering on SSE routes).

---

## Reference Nginx Configuration

```nginx
upstream fastapi_saas {
    server 127.0.0.1:8000;
    keepalive 64;
}

# Bad-bot scanner map (do NOT block legitimate libraries like httpx/curl)
map $http_user_agent $is_bad_bot {
    default 0;
    ~*(sqlmap|nikto|nmap|masscan|zgrab|gobuster|dirbuster|wpscan|nuclei) 1;
}

server {
    listen 443 ssl http2;
    server_name api.example.com;

    # Body size limit aligned with MAX_BODY_SIZE
    client_max_body_size 10m;

    # Compression for JSON/text responses (never text/event-stream)
    gzip on;
    gzip_comp_level 4;
    gzip_min_length 500;
    gzip_types application/json text/plain text/css application/javascript;

    # Edge IP deny/allow example (CIDR-capable)
    # include /etc/nginx/conf.d/ip_blocklist.conf;

    # Keep health probes and signed Stripe webhooks reachable
    location ~ ^/(health|api/v1/health|api/v1/billing/webhook|api/v1/webhooks/stripe) {
        proxy_pass http://fastapi_saas;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }

    # AI SSE streaming endpoints: disable compression and proxy buffering
    location ~ ^/api/v1/ai/sessions/[0-9]+/chat/stream$ {
        if ($is_bad_bot) { return 403; }
        gzip off;
        proxy_buffering off;
        proxy_cache off;
        proxy_read_timeout 300s;
        proxy_http_version 1.1;
        proxy_set_header Connection "";
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_pass http://fastapi_saas;
    }

    location / {
        if ($is_bad_bot) { return 403; }
        proxy_http_version 1.1;
        proxy_set_header Connection "";
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_pass http://fastapi_saas;
    }
}
```

## FastAPI Trusted Proxy Settings

When running behind Nginx/Cloudflare/Envoy, configure `TRUSTED_PROXY_IPS` or `TRUSTED_PROXY_NETWORKS` to match your proxy's source IP/CIDR so `get_client_ip()` resolves the true client IP from `X-Forwarded-For` safely.
