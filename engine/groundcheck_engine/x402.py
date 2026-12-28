"""x402 — machine-payable claim checking (USDC per call, no account).

The engine's public surface stays free (/verify, /search, the landing demo), and
so do the two document routes that run a language model step (/check and
/attest-delivery, with a daily limit). This module adds a machine-payable lane
for the rule-based routes with a price (config.X402_PRICES_USD: /extract and
/resolve): AI agents with wallets pay per call over the x402 protocol
(HTTP 402 + a signed stablecoin transfer authorization, verified and settled
through a facilitator). No signup, no API key, one call at a time.

Speaks both protocol generations, because the ecosystem is mid-migration:

  v1  402 JSON body {"x402Version": 1, "accepts": [...]}; payment arrives in
      an X-PAYMENT header; receipt leaves in X-PAYMENT-RESPONSE. Human
      network names ("base").
  v2  the same requirements also go out base64-encoded in a PAYMENT-REQUIRED
      header; payment may instead arrive in PAYMENT-SIGNATURE; the receipt
      also leaves in PAYMENT-RESPONSE. CAIP-2 network ids ("eip155:8453").

A 402 from this module always carries BOTH representations, and payment is
accepted from EITHER header, so v1 and v2 clients are equally served.

OFF BY DEFAULT and fail-closed at every step: the feature only exists when
GROUNDCHECK_X402_PAY_TO is set, and any decode/verify/settle failure returns
402 — a result is never served on an unverified or unsettled payment, and a
payment is never settled for a failed result.

Env (operator dials):
  GROUNDCHECK_X402_PAY_TO           receiving address (required; empty = off)
  GROUNDCHECK_X402_NETWORK          "base" (default) | "base-sepolia" |
                                    "polygon" | "arbitrum" | a CAIP-2 id
  GROUNDCHECK_X402_FACILITATOR      default https://x402.org/facilitator
                                    (testnet-only; point at a mainnet
                                    facilitator, e.g. CDP, to charge real USDC)
  GROUNDCHECK_X402_FACILITATOR_AUTH optional Authorization header value for
                                    facilitators that require one
  GROUNDCHECK_X402_ASSET            ERC-20 address; defaults to the canonical
                                    USDC deployment for the chosen network

Prices per endpoint live in config.X402_PRICES_USD; the free daily quota in
config.X402_FREE_PER_DAY. Implements the "exact" scheme; the facilitator API
surface is two POSTs (/verify and /settle).
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import os

import httpx

from . import config

logger = logging.getLogger("groundcheck.x402")

_ASSET_DECIMALS = 6          # USDC
_TIMEOUT_S = 15
_MAX_PAYMENT_HEADER_B = 8192

# v1 network name -> (CAIP-2 id, canonical USDC deployment)
_NETWORKS = {
    "base":         ("eip155:8453",  "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"),
    "base-sepolia": ("eip155:84532", "0x036CbD53842c5426634e7929541eC2318f3dCF7e"),
    "polygon":      ("eip155:137",   "0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359"),
    "arbitrum":     ("eip155:42161", "0xaf88d065e77c8cC2239327C5EDb3A432268e5831"),
    "ethereum":     ("eip155:1",     "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48"),
}
_CAIP2_TO_NAME = {caip2: name for name, (caip2, _) in _NETWORKS.items()}


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def enabled() -> bool:
    return bool(_env("GROUNDCHECK_X402_PAY_TO"))


def pay_to_address() -> str:
    """The receiving address (public information; safe to advertise)."""
    return _env("GROUNDCHECK_X402_PAY_TO") or ""


def price_usd(path: str | None) -> float | None:
    """Price for an endpoint path, or None if it is not payable."""
    if not path:
        return None
    return config.X402_PRICES_USD.get(path)


def _network_pair() -> tuple[str, str]:
    """(v1 name, CAIP-2 id) for the configured network."""
    raw = _env("GROUNDCHECK_X402_NETWORK", "base")
    if ":" in raw:  # operator gave a CAIP-2 id directly
        return _CAIP2_TO_NAME.get(raw, raw), raw
    caip2 = _NETWORKS.get(raw, (raw, ""))[0]
    return raw, caip2


def _asset() -> str:
    override = _env("GROUNDCHECK_X402_ASSET")
    if override:
        return override
    name, _ = _network_pair()
    return _NETWORKS.get(name, _NETWORKS["base"])[1]


def _atomic(usd: float) -> str:
    return str(int(round(usd * 10 ** _ASSET_DECIMALS)))


# What each paid endpoint advertises in its 402 offer / Bazaar listing.
# Vocabulary is deliberate (per the 2026-07 demand audit): enrichment,
# grounding, attested, machine-verified, delivery receipts — never
# "fact-check". Each entry must stay under CDP's 500-char settle limit.
_DESCRIPTIONS = {
    "/check": (
        "Claim grounding and citation attestation for AI agents: verified "
        "enrichment that adds a veracity field to text. Each factual claim is "
        "grounded against live web sources (Wikipedia + world news) and returned "
        "with a machine-verified verdict (supported/refuted/unverified), a "
        "confidence score, and cited sources. Refuses to guess on conflicting "
        "evidence. Built for research agents that must cite, citation-locked "
        "content, and compliance checks."
    ),
    "/resolve": (
        "Attested instrument-identity enrichment for AI agents: map a "
        "ticker, ISIN, CUSIP, SEDOL, FIGI, or instrument name to canonical "
        "FIGI records (name, security type, market sector, exchange) via "
        "Bloomberg open symbology, with provenance (source, retrieval "
        "time) attached to every answer. Built for agents that must know "
        "WHICH security a claim, order, or document is about before acting "
        "on it."
    ),
    "/extract": (
        "Claim extraction for agent verification loops: split text into "
        "independently checkable atomic factual claims via auditable "
        "rule-based decomposition (no LLM guessing), with a signed receipt "
        "bound to the input hash. The cheap first step of the loop — extract "
        "here, then ground what matters via /verify or /check."
    ),
    "/attest-delivery": (
        "Signed delivery receipts for agentic commerce: submit what a paid "
        "service returned (plus its x402 settlement receipt and advertised "
        "schema) and receive an offline-verifiable Ed25519 attestation "
        "binding payment to delivery to grounded content — schema "
        "conformance, machine-verified claim verdicts, and a neutral "
        "accountability trail for disputes between agents and the services "
        "they pay."
    ),
}

# Bazaar cataloging metadata, embedded in the 402 per the CDP discovery layer's
# observed convention ("extensions.bazaar on the 402"): route + example I/O +
# input schema. This is what makes the endpoint indexable/searchable by agents
# once a settle has flowed through a Bazaar-aware facilitator.
_BAZAAR_EXTENSIONS = {
    "/check": {
        "bazaar": {
            "routeTemplate": "/check",
            "info": {
                "input": {
                    "type": "http", "method": "POST", "bodyType": "json",
                    "body": {
                        "text": "The Eiffel Tower was completed in 1889. It is "
                                "330 metres tall.",
                        "max_claims": 8,
                    },
                },
                "output": {
                    "type": "json",
                    "example": {
                        "checked": 2,
                        "backend": "wikipedia+gdelt",
                        "classifier": "free-llm-router",
                        "report": [{
                            "claim": "The Eiffel Tower was completed in 1889.",
                            "verdict": "supported",
                            "confidence": 0.83,
                            "rationale": "sources support and none refute",
                        }],
                    },
                },
            },
            "schema": {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object",
                "properties": {
                    "text": {"type": "string", "minLength": 1,
                             "description": "Document whose factual claims to verify"},
                    "max_claims": {"type": "integer", "minimum": 1, "maximum": 20},
                },
                "required": ["text"],
            },
        }
    },
    "/resolve": {
        "bazaar": {
            "routeTemplate": "/resolve",
            "info": {
                "input": {
                    "type": "http", "method": "POST", "bodyType": "json",
                    "body": {"query": "AAPL", "max_results": 3},
                },
                "output": {
                    "type": "json",
                    "example": {
                        "query": "AAPL",
                        "id_type": "TICKER",
                        "matched": True,
                        "instruments": [{
                            "figi": "BBG000B9XRY4",
                            "name": "APPLE INC",
                            "ticker": "AAPL",
                            "exch_code": "US",
                            "security_type": "Common Stock",
                            "market_sector": "Equity",
                        }],
                        "provenance": {
                            "source": "OpenFIGI (Bloomberg open symbology)",
                            "url": "https://api.openfigi.com/v3",
                            "retrieved_at": "2026-07-13T00:00:00+00:00",
                        },
                    },
                },
            },
            "schema": {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object",
                "properties": {
                    "query": {"type": "string", "minLength": 1,
                              "description": "Ticker, ISIN, CUSIP, SEDOL, FIGI, "
                                             "or instrument name to resolve"},
                    "id_type": {"type": "string",
                                "enum": ["TICKER", "ID_ISIN", "ID_CUSIP",
                                         "ID_SEDOL", "ID_BB_GLOBAL"],
                                "description": "Optional; auto-detected from the "
                                               "value's shape when omitted"},
                    "max_results": {"type": "integer", "minimum": 1, "maximum": 10},
                },
                "required": ["query"],
            },
        }
    },
    "/extract": {
        "bazaar": {
            "routeTemplate": "/extract",
            "info": {
                "input": {
                    "type": "http", "method": "POST", "bodyType": "json",
                    "body": {
                        "text": "The Eiffel Tower was completed in 1889 and "
                                "is 330 metres tall.",
                        "max_claims": 20,
                    },
                },
                "output": {
                    "type": "json",
                    "example": {
                        "count": 2,
                        "claims": [
                            "The Eiffel Tower was completed in 1889",
                            "is 330 metres tall.",
                        ],
                        "method": "sentence-heuristic + rule-based atom "
                                  "decomposition",
                        "input_sha256": "…64 hex…",
                        "attestation": {"attested": True, "receipt": {"…": "…"}},
                    },
                },
            },
            "schema": {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object",
                "properties": {
                    "text": {"type": "string", "minLength": 1,
                             "description": "Text to split into independently "
                                            "checkable atomic factual claims"},
                    "max_claims": {"type": "integer", "minimum": 1, "maximum": 50},
                },
                "required": ["text"],
            },
        }
    },
    "/attest-delivery": {
        "bazaar": {
            "routeTemplate": "/attest-delivery",
            "info": {
                "input": {
                    "type": "http", "method": "POST", "bodyType": "json",
                    "body": {
                        "service": "https://api.example-data-service.xyz/enrich",
                        "response_text": "{\"figi\": \"BBG000B9XRY4\", "
                                         "\"name\": \"APPLE INC\"}",
                        "payment_receipt": "<X-PAYMENT-RESPONSE value>",
                        "advertised_schema": {
                            "type": "object",
                            "required": ["figi", "name"],
                        },
                    },
                },
                "output": {
                    "type": "json",
                    "example": {
                        "service": "https://api.example-data-service.xyz/enrich",
                        "delivery_verdict": "consistent",
                        "rationale": "no refuted claims; 1 claim(s) supported "
                                     "by evidence and the advertised schema "
                                     "validates",
                        "response_sha256": "…64 hex…",
                        "grounding": {"checked": 1, "supported": 1,
                                      "refuted": 0, "unverified": 0},
                        "conformance": {"checked": True, "valid": True,
                                        "problems": []},
                        "payment": {"bound": True, "network": "base",
                                    "transaction": "0x…", "success": True},
                        "attestation": {"attested": True, "receipt": {"…": "…"}},
                    },
                },
            },
            "schema": {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object",
                "properties": {
                    "service": {"type": "string", "minLength": 1,
                                "description": "URL (or name) of the paid "
                                               "service whose delivery is "
                                               "being verified"},
                    "response_text": {"type": "string", "minLength": 1,
                                      "description": "The delivered payload, "
                                                     "verbatim (JSON or prose)"},
                    "request_text": {"type": "string",
                                     "description": "What was asked of the "
                                                    "service (optional; bound "
                                                    "by hash when given)"},
                    "payment_receipt": {"type": "string",
                                        "description": "x402 settlement receipt "
                                                       "from the paid call "
                                                       "(X-PAYMENT-RESPONSE "
                                                       "value, base64 or JSON)"},
                    "advertised_schema": {"type": "object",
                                          "description": "JSON schema the "
                                                         "service advertised "
                                                         "for its output"},
                    "max_claims": {"type": "integer", "minimum": 1, "maximum": 20},
                },
                "required": ["service", "response_text"],
            },
        }
    },
}


def _wrap_bazaar_schemas() -> None:
    """Rewrap each bazaar `schema` into the catalog's declaration-envelope shape.

    The Bazaar indexer validates `schema` as a schema OF the `info` declaration
    (properties.input mirrors info.input with the request-body schema nested
    under properties.body; properties.output mirrors info.output), not as the
    raw request-body schema. Indexed services all carry this wrapper; flat
    body schemas are silently dropped (x402-foundation/x402#2112).
    """
    for ext in _BAZAAR_EXTENSIONS.values():
        bz = ext["bazaar"]
        body_schema = {k: v for k, v in bz["schema"].items() if k != "$schema"}
        bz["schema"] = {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "required": ["input"],
            "properties": {
                "input": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["type", "method", "body"],
                    "properties": {
                        "type": {"type": "string", "const": "http"},
                        "method": {"type": "string", "const": "POST"},
                        "bodyType": {"type": "string", "const": "json"},
                        "body": body_schema,
                    },
                },
                "output": {
                    "type": "object",
                    "required": ["type"],
                    "properties": {
                        "type": {"type": "string", "const": "json"},
                        "example": {"type": "object"},
                    },
                },
            },
        }


_wrap_bazaar_schemas()


def _requirements(path: str, resource: str, network: str) -> dict:
    """PaymentRequirements for one call ("exact" scheme), for one network id."""
    usd = price_usd(path)
    if usd is None:
        raise ValueError(f"endpoint {path!r} has no x402 price")
    # CDP rejects verify/settle when description > 500 chars; keep these tight
    # and hard-guard the length so a future edit can't silently break mainnet.
    description = (_DESCRIPTIONS.get(path) or _DESCRIPTIONS["/check"])[:500]
    reqs = {
        "scheme": "exact",
        "network": network,
        # v1 clients read maxAmountRequired; v2 buyers and discovery validators
        # (x402 SDK, x402scan, Bazaar) require `amount`. Same atomic value —
        # the full v2-native pass is tracked separately, this unblocks parsing.
        "maxAmountRequired": _atomic(usd),
        "amount": _atomic(usd),
        "resource": resource,
        "description": description,
        "mimeType": "application/json",
        "payTo": _env("GROUNDCHECK_X402_PAY_TO"),
        "maxTimeoutSeconds": 60,
        "asset": _asset(),
        "extra": {
            "name": _env("GROUNDCHECK_X402_ASSET_NAME", "USD Coin"),
            "version": _env("GROUNDCHECK_X402_ASSET_VERSION", "2"),
        },
    }
    if path in _BAZAAR_EXTENSIONS:
        reqs["extensions"] = _BAZAAR_EXTENSIONS[path]
    return reqs


def accepts(path: str, resource: str) -> list[dict]:
    """v2 PaymentRequirements entries (CAIP-2 network, atomic `amount`).

    Built THROUGH the official SDK's pydantic models so the wire shape is
    spec-true by construction — the hand-rolled v1/v2 mix could not be parsed
    by standard v2 buyers (the SDK client) or discovery validators (x402scan,
    CDP Bazaar). v1 names never appear in accepts anymore; v1 buyers are
    still served on the payment-header side (see select_requirements).
    """
    from x402.schemas import PaymentRequirements

    _, caip2 = _network_pair()
    legacy = _requirements(path, resource, caip2)  # reuse price/asset/extra logic
    reqs = PaymentRequirements(
        scheme="exact",
        network=caip2,
        asset=legacy["asset"],
        amount=legacy["amount"],
        pay_to=legacy["payTo"],
        max_timeout_seconds=legacy["maxTimeoutSeconds"],
        extra=legacy["extra"],
    )
    return [reqs.model_dump(mode="json", by_alias=True)]


def _resource_info(path: str, resource: str) -> dict:
    """v2 envelope-level resource object (also carries Bazaar service metadata)."""
    from x402.schemas import ResourceInfo

    legacy = _requirements(path, resource, "eip155:0")
    return ResourceInfo(
        url=resource,
        description=legacy["description"],
        mime_type="application/json",
        service_name="Groundcheck",
        # Bazaar spec caps tags at 5; the indexer silently drops
        # non-conforming resource blocks (x402-foundation/x402#2112).
        tags=["grounding", "citations", "verified-data",
              "delivery-receipts", "agentic-commerce"],
        icon_url="https://groundcheck.seiche.info/favicon.ico",
    ).model_dump(mode="json", by_alias=True, exclude_none=True)


def v1_body_enabled() -> bool:
    """Whether the 402 body speaks v1. On by default; see payment_required."""
    return _env("GROUNDCHECK_X402_V1_BODY", "1") not in ("0", "off", "false")


def payment_required(path: str, resource: str, error: str) -> tuple[dict, dict]:
    """(JSON body, extra response headers) for a 402 — v2 in the header, v1 in the body.

    One response, both protocol generations, because the deployed buyer population is
    split and the two read different parts of it.

    A v2 client reads the base64 PAYMENT-REQUIRED header and returns before it ever
    looks at the body (coinbase/x402, x402HTTPClient.ts: the header branch returns,
    and the body is only consulted when the header is absent AND the body says
    x402Version 1). So for v2 the body is dead space — Coinbase's own reference
    resource server ships `{}` there.

    The legacy unscoped client line (x402-fetch / x402-axios 1.x, still the `latest`
    dist-tag on npm and drawing tens of thousands of downloads a week) is the reverse:
    its dist contains no reference to PAYMENT-REQUIRED at all, so it never sees the
    header, and it validates the body against a strict v1 schema. Against a v2 body it
    throws a ZodError on five fields — the CAIP-2 network id, and the four v1 members
    maxAmountRequired / resource / description / mimeType that v2 moved out of each
    offer. It cannot pay us at any price.

    Filling the dead space with a complete v1 envelope serves that population at no
    cost to v2, and it also settles a standing contradiction: the manifest advertises
    x402Versions [1, 2] and payment_header() accepts an inbound X-PAYMENT, while the
    402 only ever offered v2 terms. The service was promising something it could not
    keep.

    Unknown keys are stripped rather than rejected by the v1 schema, so the envelope
    also carries the v2 resource object and Bazaar extensions for anything that reads
    the body instead of the header. Bazaar indexing itself is unaffected either way:
    it is driven by the declaration a v2 buyer echoes back from the header into its
    settle payload, not by this body.

    GROUNDCHECK_X402_V1_BODY=0 reverts to a v2 body.
    """
    from x402.schemas import PaymentRequired

    v2 = PaymentRequired.model_validate({
        "x402Version": 2,
        "error": error,
        "resource": _resource_info(path, resource),
        "accepts": accepts(path, resource),
        "extensions": _BAZAAR_EXTENSIONS.get(path),
    }).model_dump(mode="json", by_alias=True, exclude_none=True)
    headers = {"PAYMENT-REQUIRED": base64.b64encode(json.dumps(v2).encode()).decode()}

    if not v1_body_enabled():
        return v2, headers

    name, _ = _network_pair()
    body = {
        "x402Version": 1,
        "error": error,
        # v1 offers name the network in human form and carry resource, description
        # and mimeType inside each entry — exactly the fields the strict schema
        # rejected us on.
        "accepts": [_requirements(path, resource, name)],
        # Ignored by v1 clients, retained for body-reading graders and indexes.
        "resource": v2["resource"],
    }
    if v2.get("extensions"):
        body["extensions"] = v2["extensions"]
    return body, headers


def payment_header(request_headers) -> str | None:
    """The raw payment header, v1 or v2 transport, if any."""
    return request_headers.get("X-PAYMENT") or request_headers.get("PAYMENT-SIGNATURE")


def decode_payment(header: str | None) -> dict | None:
    """Payment header -> payload dict, or None on any malformation."""
    if not header or len(header) > _MAX_PAYMENT_HEADER_B:
        return None
    try:
        payload = json.loads(base64.b64decode(header, validate=True))
    except (ValueError, binascii.Error):
        return None
    return payload if isinstance(payload, dict) else None


def select_requirements(payment: dict, path: str, resource: str) -> dict:
    """The requirements to send to the facilitator for this payment.

    v2 payloads (x402Version 2) name their chosen offer in `accepted`; we
    echo our own matching v2 offer. v1 payloads carry a bare network name and
    get v1-shaped requirements, which the facilitator's v1 schema expects.
    """
    if payment.get("x402Version") == 2:
        offers = accepts(path, resource)
        want = (payment.get("accepted") or {}).get("network")
        for offer in offers:
            if offer["network"] == want:
                return offer
        return offers[0]
    name, caip2 = _network_pair()
    net = payment.get("network", name)
    return _requirements(path, resource, net if net in (name, caip2) else name)


_CDP_FACILITATOR = "https://api.cdp.coinbase.com/platform/v2/x402"


def cdp_enabled() -> bool:
    """CDP mainnet facilitator: on when both API-key halves are present."""
    return bool(_env("GROUNDCHECK_X402_CDP_KEY_ID")
                and _env("GROUNDCHECK_X402_CDP_KEY_SECRET"))


def _facilitator_url() -> str:
    """Explicit override wins; else CDP when keyed; else the testnet default."""
    explicit = _env("GROUNDCHECK_X402_FACILITATOR")
    if explicit:
        return explicit
    if cdp_enabled():
        return _CDP_FACILITATOR
    return "https://x402.org/facilitator"


def _cdp_jwt(method: str, host: str, req_path: str) -> str:
    """A fresh CDP Bearer JWT bound to this exact request (method+host+path).

    Isolated + lazily imported so cdp-sdk is only needed when CDP auth is on;
    tests patch this wrapper rather than the SDK. Ed25519 and EC keys both work.
    """
    from cdp.auth.utils.jwt import JwtOptions, generate_jwt  # lazy: CDP-only dep

    return generate_jwt(JwtOptions(
        api_key_id=_env("GROUNDCHECK_X402_CDP_KEY_ID"),
        api_key_secret=_env("GROUNDCHECK_X402_CDP_KEY_SECRET"),
        request_method=method,
        request_host=host,
        request_path=req_path,
        expires_in=120,
    ))


def _facilitator_auth(method: str, full_url: str) -> dict:
    """Authorization header for one facilitator call.

    CDP needs a per-request signed JWT (short-lived, path-bound); other
    facilitators take an optional static header, or none (testnet)."""
    if cdp_enabled():
        from urllib.parse import urlparse

        u = urlparse(full_url)
        return {"Authorization": f"Bearer {_cdp_jwt(method, u.hostname or '', u.path)}"}
    static = _env("GROUNDCHECK_X402_FACILITATOR_AUTH")
    return {"Authorization": static} if static else {}


class FacilitatorHTTPError(Exception):
    """A non-2xx from the facilitator, carrying its status + response body —
    the body is where CDP explains WHAT it rejected (schema, auth, funds),
    and losing it makes payment failures undebuggable from the buyer side."""

    def __init__(self, status: int, body: str):
        self.status = status
        self.body = (body or "")[:500]
        super().__init__(f"facilitator HTTP {status}: {self.body}")


def _facilitator_post(path: str, body: dict) -> dict:
    url = _facilitator_url().rstrip("/")
    full = f"{url}{path}"
    headers = _facilitator_auth("POST", full)
    # If a CDP key is IP-allowlisted to this host's IPv4, egress must use it.
    # A dual-stack box otherwise reaches CDP over IPv6 and gets a 401. Binding
    # the local socket to the IPv4 forces an IPv4 connection to the facilitator.
    local_ip = _env("GROUNDCHECK_X402_FACILITATOR_LOCAL_IP")
    if local_ip:
        transport = httpx.HTTPTransport(local_address=local_ip)
        with httpx.Client(timeout=_TIMEOUT_S, transport=transport) as c:
            r = c.post(full, json=body, headers=headers)
    else:
        r = httpx.post(full, json=body, headers=headers, timeout=_TIMEOUT_S)
    if r.status_code >= 400:
        logger.warning("x402 facilitator %s -> HTTP %s: %s",
                       path, r.status_code, r.text[:500])
        raise FacilitatorHTTPError(r.status_code, r.text)
    out = r.json()
    if not isinstance(out, dict):
        raise ValueError("facilitator returned a non-object body")
    return out


def _envelope(payment: dict, reqs: dict) -> dict:
    return {
        "x402Version": payment.get("x402Version", 1),
        "paymentPayload": payment,
        "paymentRequirements": reqs,
    }


def verify(payment: dict, reqs: dict) -> tuple[bool, str]:
    """Ask the facilitator whether the signed payment satisfies `reqs`."""
    try:
        out = _facilitator_post("/verify", _envelope(payment, reqs))
    except FacilitatorHTTPError as e:  # surface WHY (schema/auth/funds)
        return False, f"facilitator verify rejected: {e}"
    except Exception as e:  # network, JSON — all fail closed
        return False, f"facilitator verify unavailable: {type(e).__name__}"
    if out.get("isValid") is True:
        return True, ""
    return False, str(out.get("invalidReason") or "payment invalid")


def settle(payment: dict, reqs: dict) -> tuple[bool, dict]:
    """Settle on-chain via the facilitator. Fail-closed: no settle, no result."""
    try:
        out = _facilitator_post("/settle", _envelope(payment, reqs))
    except FacilitatorHTTPError as e:  # surface WHY (schema/auth/funds)
        return False, {"success": False,
                       "errorReason": f"facilitator settle rejected: {e}"}
    except Exception as e:
        return False, {"success": False,
                       "errorReason": f"facilitator settle unavailable: {type(e).__name__}"}
    if out.get("success") is True:
        return True, out
    return False, out


def receipt_headers(receipt: dict) -> dict:
    """Settlement receipt in both header dialects (base64 JSON, per spec)."""
    encoded = base64.b64encode(json.dumps(receipt).encode()).decode()
    return {"X-PAYMENT-RESPONSE": encoded, "PAYMENT-RESPONSE": encoded}


def manifest(base_url: str) -> dict:
    """Machine-readable service manifest for GET /.well-known/x402.

    Lets agents (and discovery indexes) learn what is payable here, at what
    price, on which networks, without triggering a paid call first.
    """
    name, caip2 = _network_pair()
    return {
        "x402Versions": [1, 2],
        "service": "groundcheck",
        "description": "Verification layer for agentic commerce — claim "
                       "grounding, citation attestation, and signed delivery "
                       "receipts that bind an x402 payment to what the paid "
                       "service actually delivered. Single-claim grounding is "
                       "free, and so are document checks and delivery receipts, "
                       "with a daily limit; claim extraction and instrument "
                       "identity are machine-payable.",
        "tags": ["enrichment", "grounding", "citations", "attested",
                 "machine-verified", "verified-data", "research",
                 "agent-tools", "claim-verification", "delivery-verification",
                 "delivery-receipts", "agentic-commerce",
                 "payment-accountability"],
        "payTo": _env("GROUNDCHECK_X402_PAY_TO"),
        "network": {"name": name, "caip2": caip2},
        "asset": _asset(),
        "freePerDay": config.X402_FREE_PER_DAY,
        "resources": [
            {
                "path": path,
                "method": "POST",
                "priceUSD": usd,
                "accepts": accepts(path, f"{base_url}{path}"),
            }
            for path, usd in sorted(config.X402_PRICES_USD.items())
        ],
        "alwaysFree": ["/verify", "/search", "/health"],
        "freeWithDailyLimit": {
            "paths": [p for p in config.DOCUMENT_PATHS if price_usd(p) is None],
            "documentsPerAddressPerDay": config.FREE_DOCUMENTS_PER_DAY or None,
        },
    }
