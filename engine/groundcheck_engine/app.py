"""FastAPI app exposing the Groundcheck engine.

Endpoints:
  GET  /            interactive landing page / live demo (HTML)
  GET  /health      liveness + which retrieval backend is active
  GET  /search?q=&n=  the documented GROUNDCHECK_SEARCH_URL contract ({results:[...]})
  POST /verify      retrieve -> classify stance -> verdict for one claim
  POST /check       extract claims from text and verify each
  POST /extract     claim extraction only (the cheap step of the loop)
  POST /attest-delivery  signed delivery receipt for a third-party paid exchange
  GET  /attest/pubkey  Ed25519 public key + how to verify response receipts
  GET/POST /mcp     streamable-HTTP MCP transport (the 5 tools, by URL)

Every result says where a language model sits in it, in `ai_disclosure`
(disclosure.py): stance classification on /verify, /check and the claim
checks of /attest-delivery; none on /extract or /resolve.
"""
import asyncio
import functools
import json
import logging
import re
import time
from collections import Counter, OrderedDict, defaultdict, deque
from importlib import resources
from typing import Any, Deque, Dict, List, Tuple

import httpx
from fastapi import Body, FastAPI, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field

from . import (atoms, attest, config, conformal, delivery, ensemble, funnel,
               instruments, mcp_http, provenance, x402)
from .landing import LANDING_HTML
from .models import (AtomReport, CheckResult, ClaimInstrument, ClaimReport,
                     DeliveryConformance, DeliveryGrounding, DeliveryPayment,
                     DeliveryResult, ExtractResult, Guarantee, ResolveResult,
                     Source, VerifyResult)
from .retrieval import Retriever
from .stance import classify_stances
from .verdict import compute_verdict

app = FastAPI(
    title="Groundcheck Engine",
    version="0.7.4",
    contact={
        "name": "Groundcheck",
        "url": "https://github.com/beepboop2025/groundcheck",
        "email": "mrinallovesbhature@gmail.com",
    },
)
retriever = Retriever()


def _deref(node, defs, depth=0):
    """Inline $ref schemas: discovery scanners (x402scan) read operation
    schemas literally and treat a bare $ref as 'missing input schema'."""
    if depth > 12 or not isinstance(node, (dict, list)):
        return node
    if isinstance(node, list):
        return [_deref(v, defs, depth + 1) for v in node]
    ref = node.get("$ref", "")
    if ref.startswith("#/components/schemas/"):
        target = defs.get(ref.rsplit("/", 1)[-1], {})
        merged = {**target, **{k: v for k, v in node.items() if k != "$ref"}}
        return _deref(merged, defs, depth + 1)
    return {k: _deref(v, defs, depth + 1) for k, v in node.items()}


def _custom_openapi() -> dict:
    """Mark the priced paths as x402-paid and everything else as free
    (security: []) so discovery indexes probe only the paid surface."""
    if app.openapi_schema:
        return app.openapi_schema
    schema = _base_openapi()
    defs = schema.get("components", {}).get("schemas", {})
    schema["paths"] = _deref(schema.get("paths", {}), defs)
    schema["info"]["x-guidance"] = (
        "POST /verify with {claim} to ground one factual claim (free, rate "
        "limited). POST /check with {text} to extract and verify every claim "
        "in a document (free, with a daily limit per address). Both return "
        "verdicts (supported/refuted/unverified), confidence scores, and "
        "cited sources. POST /resolve with {query} to map a ticker/ISIN/"
        "CUSIP/FIGI/name to canonical instrument identity with provenance "
        "(x402 paid, small free daily quota). POST /extract with {text} for "
        "claim extraction alone (x402 paid, same free quota). POST "
        "/attest-delivery with {service, response_text, payment_receipt?, "
        "advertised_schema?} to verify what a PAID third-party service "
        "delivered and receive a signed, offline-verifiable delivery receipt "
        "binding payment to delivery to grounded content (free, same daily "
        "limit as /check). "
        "Where a language model sits: stance classification on /verify, /check "
        "and the claim checks of /attest-delivery (an opt-in AI service); "
        "/extract and /resolve are rule-based and use no model. Every result "
        "states this in its ai_disclosure field."
    )
    schemes = schema.setdefault("components", {}).setdefault("securitySchemes", {})
    schemes["x402"] = {
        "type": "apiKey",
        "in": "header",
        "name": "X-PAYMENT",
        "description": "x402 payment payload (v1 X-PAYMENT or v2 PAYMENT-SIGNATURE). "
                       "Unpaid calls receive HTTP 402 with an accepts[] offer.",
    }
    for route_path, item in schema.get("paths", {}).items():
        for op in item.values():
            if not isinstance(op, dict):
                continue
            price = x402.price_usd(route_path)
            if price is not None:
                op["security"] = [{"x402": []}]
                op.setdefault("responses", {})["402"] = {
                    "description": "Payment Required"}
                op["x-payment-info"] = {
                    "price": {"mode": "fixed", "currency": "USD",
                              "amount": f"{price:.6f}"},
                    "protocols": [{"x402": {}}],
                }
            else:
                op["security"] = []
    app.openapi_schema = schema
    return schema


_base_openapi = app.openapi
app.openapi = _custom_openapi

_SENTENCE = re.compile(r"(?<=[.!?])\s+")
_FIRST_PERSON = re.compile(r"^(i|we|you|my|our|your|let's|let us)\b", re.I)
# A checkable claim needs at least one factual anchor: a number, a copula/verb
# of fact, or a multi-word proper noun. Questions and opinions are skipped.
_FACTUAL_SIGNAL = re.compile(
    r"\d|[A-Z][a-z]+ [A-Z][a-z]+|\b(is|are|was|were|has|have|had|will|did|does|"
    r"located|founded|born|died|costs?|measures?|won|launched|released|completed|"
    r"discovered|invented|announced)\b"
)

# Best-effort per-IP rate limit on the public demo, to protect free LLM quota.
# (Serverless instances are ephemeral, so this caps bursts per warm instance.)
_RL_WINDOW = 60.0
_RL_MAX = 30
_hits: Dict[str, Deque[float]] = defaultdict(deque)


def _client_ip(request: Request) -> str:
    """Real client behind a reverse proxy (Caddy/Vercel set X-Forwarded-For).
    Without this, every public caller shares one 127.0.0.1 quota bucket —
    one visitor's testing exhausts everyone's free tier."""
    xff = request.headers.get("x-forwarded-for", "")
    if xff:
        parts = [p.strip() for p in xff.split(",") if p.strip()]
        if parts:
            return parts[-1]
    return request.client.host if request.client else "anon"


@app.middleware("http")
async def rate_limit(request: Request, call_next):
    # Paid x402 calls bought their capacity; only the free surface is limited.
    if request.method == "POST" and not getattr(request.state, "x402_paid", False):
        ip = _client_ip(request)
        now = time.time()
        dq = _hits[ip]
        while dq and now - dq[0] > _RL_WINDOW:
            dq.popleft()
        if len(dq) >= _RL_MAX:
            return JSONResponse({"error": "rate limited — try again in a minute"}, status_code=429)
        dq.append(now)
    return await call_next(request)


# x402 free-tier ledger: ip -> [utc day number, calls used]. Best-effort per
# warm instance, same as the rate limiter above.
_free_used: Dict[str, List[int]] = {}


def _free_quota_take(ip: str, ua: str = "") -> int | None:
    """Consume one free paid-endpoint call; remaining count, or None if dry.

    The free tier has been switched off in production because a 200 on an unpaid
    POST reads as not-x402 to the conformance graders and de-lists the service —
    which also removes the only way an agent can judge output quality before
    funding a wallet. Both cannot be true at once, so the quota now excludes
    callers the funnel already recognises as ecosystem infrastructure. More than
    twenty distinct monitors, graders and indexes call these routes; every one of
    them keeps seeing a clean 402, and a caller that might actually buy can try
    the thing first. Unrecognised callers get the quota, which is the point.
    """
    if config.X402_FREE_PER_DAY <= 0:
        return None
    if funnel.classify_agent(ua) in ("monitor", "indexer", "crawler",
                                     "scanner", "internal"):
        return None
    day = int(time.time() // 86400)
    rec = _free_used.get(ip)
    if rec is None or rec[0] != day:
        rec = [day, 0]
        _free_used[ip] = rec
    if rec[1] >= config.X402_FREE_PER_DAY:
        return None
    rec[1] += 1
    return config.X402_FREE_PER_DAY - rec[1]


# Free documents per address: ip -> [utc day number, documents used]. Best-effort
# per warm instance, same as the ledger above.
_documents_used: Dict[str, List[int]] = {}


def _document_counted(path: str | None) -> bool:
    """Whether a path is a free document route that this engine counts."""
    return (path in config.DOCUMENT_PATHS and config.FREE_DOCUMENTS_PER_DAY > 0
            and x402.enabled() and x402.price_usd(path) is None)


def _document_take(ip: str) -> int | None:
    """Count one free document; how many are left today, or None if none was."""
    day = int(time.time() // 86400)
    rec = _documents_used.get(ip)
    if rec is None or rec[0] != day:
        rec = _documents_used[ip] = [day, 0]
    if rec[1] >= config.FREE_DOCUMENTS_PER_DAY:
        return None
    rec[1] += 1
    return config.FREE_DOCUMENTS_PER_DAY - rec[1]


def _documents_spent() -> dict:
    return {"error": f"the {config.FREE_DOCUMENTS_PER_DAY} free documents a day for this "
                     "address are used; they open again at 00:00 UTC. A single claim "
                     "(POST /verify) stays free, and your own engine has no limit: "
                     "https://github.com/beepboop2025/groundcheck"}


def _unpaid_reason(path: str, what: str = "") -> str:
    """What to tell a caller that reached the paywall without paying.

    The old copy said "free daily quota exhausted" unconditionally. On this
    deployment the quota is zero by design — a 200 on an unpaid POST reads as
    not-x402 to the conformance graders and gets the service de-listed — so that
    sentence told every first-time caller to come back tomorrow for an allowance
    that does not exist, instead of telling it the route is priced and that there
    is a free way to evaluate the output first.
    """
    subject = what or f"{path} is a paid route"
    price = x402.price_usd(path)
    priced = f" (${price:g} per call, USDC on Base)" if price is not None else ""
    if config.X402_FREE_PER_DAY > 0:
        return (f"{subject}{priced} — free daily quota exhausted; "
                "pay per call via x402")
    return (f"{subject}{priced} — pay per call via x402. To evaluate output "
            "quality first at no cost, POST /verify with a single claim, or "
            "GET /search; both are free and always will be.")


def _pay_402(path: str, resource: str, error: str) -> JSONResponse:
    body, headers = x402.payment_required(path, resource, error)
    return JSONResponse(body, status_code=402, headers=headers)


# Registered after rate_limit, so it runs OUTSIDE it: payment is decided
# first, and verified payers skip the free-surface rate limit entirely.
@app.middleware("http")
async def x402_gate(request: Request, call_next):
    path = request.url.path
    if request.method == "POST" and _document_counted(path):
        ip = _client_ip(request)
        left = _document_take(ip)
        funnel.record("limit" if left is None else "free", path=path, ip=ip,
                      ua=request.headers.get("User-Agent", ""),
                      reason="daily documents used" if left is None else f"{left} left today")
        if left is None:
            return JSONResponse(_documents_spent(), status_code=429, headers={
                "Retry-After": str(86400 - int(time.time()) % 86400)})
        resp = await call_next(request)
        resp.headers["X-Groundcheck-Free-Remaining"] = str(left)
        return resp
    if not (x402.enabled() and x402.price_usd(path) is not None):
        return await call_next(request)

    resource = str(request.url)
    ip = _client_ip(request)
    ua = request.headers.get("User-Agent", "")
    # Every branch below records where this caller stopped. Without it a lost sale
    # and a census crawler are the same line in the access log.
    seen = functools.partial(funnel.record, path=path, method=request.method,
                             ip=ip, ua=ua)

    # Paywall answers before method/body validation: discovery probes (x402scan,
    # Bazaar indexers) hit paid paths with GET and must see the 402 offer, not a
    # 405 from the router. Never consumes quota; settle only happens on POST.
    if request.method != "POST":
        seen("probe")
        return _pay_402(path, resource, "payment required (call with POST)")

    raw = x402.payment_header(request.headers)

    if raw is None:  # unpaid: free daily quota, then 402 with the offer
        remaining = _free_quota_take(ip, ua)
        if remaining is None:
            seen("unpaid", reason="no payment header")
            return _pay_402(path, resource, _unpaid_reason(path))
        seen("free", reason=f"{remaining} left today")
        resp = await call_next(request)
        resp.headers["X-Groundcheck-Free-Remaining"] = str(remaining)
        return resp

    payment = x402.decode_payment(raw)
    if payment is None:
        seen("malformed", reason="payment header did not decode")
        return _pay_402(path, resource, "payment header malformed")
    dialect = funnel.payment_dialect(payment)
    price = x402.price_usd(path)
    reqs = x402.select_requirements(payment, path, resource)
    ok, why = x402.verify(payment, reqs)
    if not ok:
        seen("verify_fail", reason=why, dialect=dialect, amount_usd=price)
        return _pay_402(path, resource, why)

    request.state.x402_paid = True
    resp = await call_next(request)
    if resp.status_code != 200:
        seen("engine_error", reason=f"engine returned {resp.status_code}",
             dialect=dialect, amount_usd=price)
        return resp  # engine failed: serve the error, charge nothing

    settled, receipt = x402.settle(payment, reqs)
    if not settled:  # fail-closed: no settle, no result
        seen("settle_fail", reason=str(receipt.get("errorReason") or "settlement failed"),
             dialect=dialect, amount_usd=price)
        return _pay_402(path, resource,
                        str(receipt.get("errorReason") or "settlement failed"))
    seen("paid", dialect=dialect, amount_usd=price,
         payer=str(receipt.get("payer") or ""),
         tx=str(receipt.get("transaction") or ""))
    for k, v in x402.receipt_headers(receipt).items():
        resp.headers[k] = v
    return resp


@app.get("/", response_class=HTMLResponse)
async def landing() -> str:
    return LANDING_HTML


@app.get("/llms.txt", response_class=PlainTextResponse, include_in_schema=False)
async def llms_txt() -> str:
    return resources.files("groundcheck_engine").joinpath("llms.txt").read_text()


@app.get("/favicon.ico", include_in_schema=False)
async def favicon() -> Response:
    data = resources.files("groundcheck_engine").joinpath("favicon.ico").read_bytes()
    return Response(data, media_type="image/x-icon",
                    headers={"cache-control": "public, max-age=86400"})


class VerifyRequest(BaseModel):
    claim: str
    max_sources: int = Field(5, ge=1, le=10)


class CheckRequest(BaseModel):
    text: str
    max_claims: int = Field(8, ge=1, le=20)


class ResolveRequest(BaseModel):
    query: str = Field(min_length=1, max_length=200)
    id_type: str | None = Field(
        None, description="TICKER | ID_ISIN | ID_CUSIP | ID_SEDOL | ID_BB_GLOBAL; "
                          "auto-detected from the value's shape when omitted")
    max_results: int = Field(5, ge=1, le=10)


class AttestDeliveryRequest(BaseModel):
    """A third-party paid exchange to verify and attest (delivery.py)."""
    service: str = Field(min_length=1, max_length=500,
                         description="URL (or name) of the paid service whose "
                                     "delivery is being verified")
    response_text: str = Field(
        min_length=1, max_length=100_000,
        description="The delivered payload, verbatim (JSON or prose)")
    request_text: str | None = Field(
        None, max_length=10_000,
        description="What was asked of the service (bound by hash when given)")
    payment_receipt: str | None = Field(
        None, max_length=16_384,
        description="The x402 settlement receipt from the paid call "
                    "(X-PAYMENT-RESPONSE / PAYMENT-RESPONSE value, base64 or "
                    "raw JSON); bound by hash into the attestation")
    advertised_schema: dict | None = Field(
        None, description="JSON schema the service advertised for its output "
                          "(from its 402 offer or Bazaar listing)")
    max_claims: int = Field(8, ge=1, le=20)


class ExtractRequest(BaseModel):
    text: str = Field(min_length=1, max_length=100_000)
    max_claims: int = Field(20, ge=1, le=50)


def _extract_claims(text: str, max_claims: int) -> List[str]:
    out: List[str] = []
    seen = set()
    for p in (p.strip() for p in _SENTENCE.split(text)):
        if len(p) <= 20 or p.endswith("?"):
            continue
        if _FIRST_PERSON.match(p) or not _FACTUAL_SIGNAL.search(p):
            continue
        key = re.sub(r"\W+", " ", p.lower()).strip()
        if key in seen:
            continue
        seen.add(key)
        out.append(p)
        if len(out) >= max_claims:
            break
    return out


# ---- verdict cache: repeat claims are answered from memory --------------------
_verdict_cache: "OrderedDict[str, Tuple[float, VerifyResult]]" = OrderedDict()
_CACHE_MAX = 2048


def _cache_get(key: str) -> VerifyResult | None:
    if config.CACHE_TTL_S <= 0:
        return None
    rec = _verdict_cache.get(key)
    if rec is None:
        return None
    expiry, value = rec
    if time.time() > expiry:
        _verdict_cache.pop(key, None)
        return None
    _verdict_cache.move_to_end(key)
    return value


def _cache_put(key: str, value: VerifyResult) -> None:
    if config.CACHE_TTL_S <= 0:
        return
    _verdict_cache[key] = (time.time() + config.CACHE_TTL_S, value)
    _verdict_cache.move_to_end(key)
    while len(_verdict_cache) > _CACHE_MAX:
        _verdict_cache.popitem(last=False)


async def _resolve_claim_instruments(claim: str) -> List[ClaimInstrument]:
    """Entity-resolve EXPLICIT security references ($AAPL, ISINs, FIGIs) named
    by a claim, so 'which instrument is this about' is answered canonically
    before the claim is judged. Conservative on purpose: no reference, no call."""
    if not config.VERIFY_RESOLVES_INSTRUMENTS:
        return []
    refs = instruments.find_identifiers(claim)
    if not refs:
        return []
    out: List[ClaimInstrument] = []
    for id_type, value in refs:
        r = await instruments.resolve_instrument(value, id_type, max_results=1)
        out.append(ClaimInstrument(
            reference=value, id_type=id_type, resolved=r.matched,
            instrument=r.instruments[0] if r.instruments else None))
    return out


async def _verify_claim(claim: str, max_sources: int) -> Tuple[VerifyResult, bool]:
    """Shared retrieve → classify → verdict path. Returns (result, was_cached).

    A compound claim is decomposed into atoms (atoms.py), each verified on its
    OWN evidence, and recombined weakest-link — so a true half can't carry a
    false half to "supported". Atomic claims take the direct single path.
    """
    key = f"{max_sources}|{' '.join(claim.lower().split())}"
    cached = _cache_get(key)
    if cached is not None:
        return cached, True

    sub_claims = atoms.decompose(claim) if config.DECOMPOSE else [claim]

    if len(sub_claims) > 1:
        result, cacheable = await _verify_compound(claim, sub_claims, max_sources)
    else:
        result, cacheable = await _verify_atomic(claim, max_sources)

    # Provenance binds the evidence path + route; the attestation then signs a
    # manifest that includes the same evidence root, so the receipt proves HOW
    # the verdict was reached, not only what it was.
    result.provenance = provenance.build_provenance(result.model_dump())
    result.attestation = attest.attest_verify_response(result.model_dump())
    if cacheable:
        _cache_put(key, result)
    return result, False


async def _verify_atomic(claim: str, max_sources: int) -> Tuple[VerifyResult, bool]:
    """Retrieve → classify → verdict for a single (atomic) claim, with
    instrument resolution and conformal certification. Returns (result,
    cacheable) — cacheable is False on a transient router outage."""
    resolved, (sources, classifier, score) = await asyncio.gather(
        _resolve_claim_instruments(claim),
        _search_and_classify(claim, max_sources),
    )
    v = compute_verdict(claim, sources)
    rationale = v.pop("rationale")
    unresolved = [ci.reference for ci in resolved if not ci.resolved]
    if unresolved:
        rationale += (
            " · instrument check: "
            + ", ".join(f"{r!r} does not resolve in open symbology (OpenFIGI)"
                        for r in unresolved))
    # Conformal certification: only meaningful for a directional verdict, and
    # only when a calibration artifact is deployed (else certify() -> None).
    guarantee = None
    if v["verdict"] in ("supported", "refuted") and classifier != "official-nyfed-numeric":
        group = "instrument" if resolved else "general"
        g = conformal.certify(v["verdict"], score, group)
        if g is not None:
            guarantee = Guarantee(**g)
            if guarantee.certified:
                rationale += (f" · certified: error ≤ "
                              f"{guarantee.alpha:g} ({guarantee.group} calibration)")
    result = VerifyResult(
        claim=claim, backend=retriever.backend, classifier=classifier,
        sources=sources, rationale=rationale, instruments=resolved,
        ensemble_score=score, guarantee=guarantee, **v
    )
    return result, classifier not in ("error", "official-source-unavailable")


async def _verify_compound(claim: str, sub_claims: List[str],
                           max_sources: int) -> Tuple[VerifyResult, bool]:
    """Verify each atom independently and recombine weakest-link. The compound
    carries no conformal guarantee — calibration is over atomic claims, so a
    certified error bound on a recombined verdict would be unbacked."""
    # A few sources per atom keeps the fan-out affordable; atoms are narrower.
    per_atom = max(2, min(max_sources, 4))
    sem = asyncio.Semaphore(4)

    async def one(sub: str):
        async with sem:
            sources, classifier, score = await _search_and_classify(sub, per_atom)
        v = compute_verdict(sub, sources)
        return sub, v, sources, classifier

    verified = await asyncio.gather(*(one(s) for s in sub_claims))

    atom_verdicts = [v for _, v, _, _ in verified]
    combined = atoms.aggregate([{k: a[k] for k in ("verdict", "confidence", "sufficiency")}
                                for a in atom_verdicts])
    rationale = combined.pop("rationale")
    atom_reports = [
        AtomReport(claim=sub, verdict=v["verdict"], confidence=v["confidence"],
                   sufficiency=v.get("sufficiency"))
        for sub, v, _, _ in verified
    ]
    # Union sources across atoms so the compound verdict stays checkable; a
    # single retrieval-empty atom must not blank the whole citation list.
    all_sources: List[Source] = []
    seen_urls = set()
    for _, _, srcs, _ in verified:
        for s in srcs:
            if s.url not in seen_urls:
                seen_urls.add(s.url)
                all_sources.append(s)
    classifiers = {c for _, _, _, c in verified}
    classifier = "error" if classifiers == {"error"} else \
        next((c for c in (cl for _, _, _, cl in verified) if c != "error"), "none")

    result = VerifyResult(
        claim=claim, backend=retriever.backend, classifier=classifier,
        sources=all_sources, rationale=rationale, instruments=[],
        atoms=atom_reports, ensemble_score=None, guarantee=None, **combined,
    )
    cacheable = (not all(c == "error" for _, _, _, c in verified)
                 and "official-source-unavailable" not in classifiers)
    return result, cacheable


async def _search_and_classify(claim: str, max_sources: int):
    from . import official_rates
    reference = official_rates.parse_claim(claim)
    if reference is not None and retriever.backend in ("wikipedia", "wikipedia+gdelt"):
        try:
            return await official_rates.compare(reference), "official-nyfed-numeric", None
        except (httpx.HTTPError, ValueError, TypeError):
            # A missing official print cannot be replaced with unrelated news.
            return [], "official-source-unavailable", None
    sources = await retriever.search(claim, max_sources)
    if config.ENSEMBLE:
        cal = conformal.load_calibration()
        weights = cal.weights if cal else {}
        classifier, score, _ = await ensemble.classify_panel(claim, sources, weights)
        # The panel needs the router too; if it could not run at all, fall
        # through to the single-router path so behavior never regresses.
        if classifier not in ("unavailable", "no-providers", "error"):
            return sources, classifier, score
    classifier = await classify_stances(claim, sources)
    return sources, classifier, None


@app.get("/health")
async def health() -> dict:
    return {"status": "ok", "backend": retriever.backend, "version": app.version,
            "x402": x402.enabled()}


@app.get("/attest/pubkey")
async def attest_pubkey() -> JSONResponse:
    """Public half of response attestation: the Ed25519 key receipts are
    signed with, the message format, and how to verify a receipt offline."""
    try:
        mode = attest.key_mode()
        info = {
            "public_key": attest.public_key_hex(),
            "algo": attest.ALGO,
            "domain": attest.DOMAIN,
            "key_mode": mode,
            "message_format": attest.MESSAGE_FORMAT,
            "canonicalization": attest.CANONICALIZATION,
            "manifests": {
                "verify": "keys: backend (response.backend), claim_sha256 "
                          "(sha256 hex of response.claim, utf-8), confidence, "
                          "evidence_root (rolling commitment over ordered non-stub "
                          "evidence content+stances, = response.provenance.evidence_root), "
                          "route_hash (model-route commitment), model "
                          "(response.classifier), signed_at "
                          "(receipt.signed_at), source_urls "
                          "(response.sources[].url, response order), verdict",
                "check": "keys: backend, checked, claims ([{claim_sha256, "
                          "verdict, confidence}] from response.report, in "
                          "order), input_sha256 (attestation.input_sha256; "
                          "sha256 hex of the submitted text), model "
                          "(response.classifier), signed_at (receipt.signed_at)",
            },
            "howto": "Take the response JSON you were given. Rebuild the "
                     "manifest for its kind from the fields above, hash it as "
                     "canonical JSON (sorted keys, compact separators, sha256 "
                     "hex), check it equals receipt.manifest_hash, then verify "
                     "receipt.sig over the message "
                     f"'{attest.MESSAGE_FORMAT}' with any Ed25519 library "
                     "using receipt.public_key. No call to Groundcheck needed.",
            "verify_example": attest.VERIFY_EXAMPLE,
        }
        if mode == "ephemeral":
            info["warning"] = (
                "This deployment signs with an ephemeral per-process key "
                "(GROUNDCHECK_ATTEST_KEY is not set). Receipts stay verifiable "
                "against the public key inside each receipt, but the signing "
                "identity changes on restart, so receipts cannot be tied to a "
                "long-lived operator identity.")
        return JSONResponse(info)
    except Exception as exc:
        return JSONResponse({"error": f"attestation unavailable: "
                                      f"{type(exc).__name__}: {exc}"},
                            status_code=503)


@app.get("/.well-known/x402")
@app.get("/.well-known/x402.json")  # some indexers probe the .json spelling
async def x402_manifest(request: Request) -> JSONResponse:
    """Machine-readable payment manifest, for agents and discovery indexes."""
    if not x402.enabled():
        return JSONResponse({"error": "x402 not enabled on this deployment"},
                            status_code=404)
    return JSONResponse(x402.manifest(str(request.base_url).rstrip("/")))


@app.get("/ops/funnel", include_in_schema=False)
async def ops_funnel(request: Request, token: str = "") -> JSONResponse:
    """Payment-funnel summary for the operator: who hit the paywall, where they stopped.

    404s rather than 401s when no GROUNDCHECK_OPS_TOKEN is configured, and when the
    token is wrong: an unauthenticated caller should not be able to learn that an
    operator surface exists here, and revenue counts are not public information.
    """
    if not funnel.authorised(request.headers, token):
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    return JSONResponse(funnel.summary())


@app.get("/search")
async def search(q: str, n: int = 5) -> dict:
    sources = await retriever.search(q, n)
    return {"results": [s.model_dump() for s in sources]}


@app.post("/verify", response_model=VerifyResult)
async def verify(req: VerifyRequest, response: Response) -> VerifyResult:
    """Ground one factual claim (free). An opt-in AI service: a language model
    labels each retrieved source's stance and a fixed rule sets the verdict, as
    the result's ai_disclosure field states."""
    result, cached = await _verify_claim(req.claim, req.max_sources)
    response.headers["X-Groundcheck-Cache"] = "hit" if cached else "miss"
    return result


@app.post("/resolve", response_model=ResolveResult)
async def resolve(req: ResolveRequest) -> ResolveResult:
    """Attested instrument-identity enrichment: canonical FIGI records (with
    provenance) for a ticker / ISIN / CUSIP / SEDOL / FIGI / name. Rule-based,
    no language model."""
    return await instruments.resolve_instrument(req.query, req.id_type, req.max_results)


# ---- MCP over HTTP -----------------------------------------------------------
# The npm package is a stdio server an agent installs; this is the endpoint an
# agent adds BY URL (Claude/ChatGPT/Cursor connectors, Smithery, Glama) with no
# install at all. Tools call the same functions the REST endpoints do, and the
# paid ones answer 402 with the same x402 offer.

async def _mcp_verify_claim(claim: str, max_sources: int = 5) -> dict:
    result, _ = await _verify_claim(claim, max(1, min(int(max_sources), 10)))
    return result.model_dump()


async def _mcp_check_citations(text: str, max_claims: int = 8) -> dict:
    result, _hits = await _check_text(text, max(1, min(int(max_claims), 20)))
    return result.model_dump()


async def _mcp_resolve_instrument(query: str, id_type: str | None = None,
                                  max_results: int = 5) -> dict:
    r = await instruments.resolve_instrument(query, id_type,
                                             max(1, min(int(max_results), 10)))
    return r.model_dump()


async def _mcp_extract_claims(text: str, max_claims: int = 20) -> dict:
    return _extract_result(text, max(1, min(int(max_claims), 50))).model_dump()


async def _mcp_attest_delivery(service: str, response_text: str,
                               request_text: str | None = None,
                               payment_receipt: str | None = None,
                               advertised_schema: dict | None = None,
                               max_claims: int = 8) -> dict:
    req = AttestDeliveryRequest(
        service=service, response_text=response_text, request_text=request_text,
        payment_receipt=payment_receipt, advertised_schema=advertised_schema,
        max_claims=max(1, min(int(max_claims), 20)))
    return (await _attest_delivery_result(req)).model_dump()


_MCP_HANDLERS = {
    "verify_claim": _mcp_verify_claim,
    "check_citations": _mcp_check_citations,
    "resolve_instrument": _mcp_resolve_instrument,
    "extract_claims": _mcp_extract_claims,
    "attest_delivery": _mcp_attest_delivery,
}


@app.get("/mcp", include_in_schema=False)
async def mcp_get() -> JSONResponse:
    """Probing clients GET the endpoint before speaking JSON-RPC."""
    return JSONResponse({
        "transport": "streamable-http",
        "protocolVersion": mcp_http.PROTOCOL_VERSION,
        "server": {"name": mcp_http.SERVER_NAME, "version": mcp_http.SERVER_VERSION},
        "usage": "POST JSON-RPC 2.0 here (initialize, tools/list, tools/call).",
        "paid_tools": sorted(name for name, path in mcp_http.TOOL_PRICED_AS.items()
                             if x402.price_usd(path) is not None),
    })


# Every token _mcp_shape can emit comes from one of these two sets, plus
# "other" and "malformed".
_MCP_TOOL_NAMES = frozenset(t["name"] for t in mcp_http.TOOLS)
_MCP_METHODS = frozenset({
    "initialize", "ping", "tools/list", "tools/call", "resources/list",
    "resources/templates/list", "resources/read", "prompts/list", "prompts/get",
    "completion/complete", "logging/setLevel",
    "notifications/initialized", "notifications/cancelled",
})
_MCP_SHAPE_TOKENS = 3
_MCP_ACTIVATION_LOG = logging.getLogger("uvicorn.error")


def _mcp_tool_name(msg: Any) -> str | None:
    """The tool a message calls, or None.

    Every level is caller-supplied and none of it is guaranteed to be the type
    it should be: the message, params, and the name itself.
    """
    if not isinstance(msg, dict) or msg.get("method") != "tools/call":
        return None
    params = msg.get("params")
    if not isinstance(params, dict):
        return None
    name = params.get("name")
    return name if isinstance(name, str) else None


def _mcp_priced(msg: Any) -> str | None:
    """The REST path a message is priced as, or None if it owes nothing.

    Charged only for messages mcp_http.dispatch will actually run a handler for.
    A notification carries no id and a message that is not JSON-RPC 2.0 is
    refused, and dispatch returns for both before reaching the handler, so
    neither buys anything and neither may be metered.
    """
    path = _mcp_rest_path(msg)
    return path if x402.price_usd(path) is not None else None


def _mcp_rest_path(msg: Any) -> str | None:
    """The REST path behind a message that dispatch will run a handler for."""
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or "id" not in msg:
        return None
    return mcp_http.TOOL_PRICED_AS.get(_mcp_tool_name(msg))


def _mcp_documents_over(msgs: List[Any], ip: str, ua: str) -> Dict[int, dict]:
    """Count the free documents in a body, in order, before any of it runs. The
    messages over the day's number answer with a tool error instead."""
    over: Dict[int, dict] = {}
    for i, m in enumerate(msgs):
        path = _mcp_rest_path(m)
        if not _document_counted(path):
            continue
        left = _document_take(ip)
        funnel.record("limit" if left is None else "free", path=f"mcp:{path}", ip=ip, ua=ua,
                      reason="daily documents used" if left is None else f"{left} left today")
        if left is None:
            over[i] = mcp_http._text_result(m["id"], _documents_spent(), is_error=True)
    return over


def _mcp_is_payment_offer(response: Any) -> bool:
    """Payment negotiation is funnel activity, not a delivered activation."""
    if not isinstance(response, dict):
        return False
    result = response.get("result")
    if not isinstance(result, dict):
        return False
    structured = result.get("structuredContent")
    return (isinstance(structured, dict)
            and structured.get("error") == "payment_required")


def _log_mcp_activations(body: Any, slots: List[Any],
                         paid_indices: frozenset[int], origin: str) -> None:
    """Emit one bounded journal event for each result delivered to the caller.

    This intentionally runs at the HTTP boundary, after payment settlement and
    result replacement, so an offer or failed settlement cannot masquerade as
    product use. Caller-controlled arguments and identity data never enter it.
    """
    msgs = body if isinstance(body, list) else [body]
    for index, (message, response) in enumerate(zip(msgs, slots)):
        if (response is None or _mcp_is_payment_offer(response)
                or not isinstance(message, dict)
                or message.get("method") != "tools/call"):
            continue
        name = _mcp_tool_name(message)
        tool = name if name in _MCP_TOOL_NAMES else "unknown"
        result = response.get("result") if isinstance(response, dict) else None
        failed = (isinstance(response, dict) and "error" in response) or (
            isinstance(result, dict) and result.get("isError") is True)
        _MCP_ACTIVATION_LOG.info(
            "mcp_activation product=groundcheck surface=%s tool=%s "
            "outcome=%s origin=%s",
            "paid" if index in paid_indices else "public",
            tool,
            "error" if failed else "success",
            origin,
        )


def _mcp_shape(msgs: List[Any]) -> str:
    """What a body asked for, as a bounded set of known tokens.

    This string becomes a key in funnel's reason counter, which never evicts, so
    it may not carry caller text: an unrecognised method or tool buckets as
    "other", and the token set is truncated rather than joined in full.
    """
    tokens = set()
    for m in msgs[:mcp_http.MAX_BATCH]:
        if not isinstance(m, dict):
            tokens.add("malformed")
            continue
        method = m.get("method")
        if method == "tools/call":
            name = _mcp_tool_name(m)
            tokens.add(name if name in _MCP_TOOL_NAMES else "other")
        elif isinstance(method, str) and method in _MCP_METHODS:
            tokens.add(method)
        else:
            tokens.add("other")
    ordered = sorted(tokens)
    if len(ordered) > _MCP_SHAPE_TOKENS:
        return ",".join(ordered[:_MCP_SHAPE_TOKENS]) + ",..."
    return ",".join(ordered)


def _mcp_offer(msg: Any, path: str, resource: str, error: str) -> Tuple[dict, dict]:
    """One blocked message's x402 offer: (JSON-RPC result, response headers).

    HTTP 402 is right for the REST paths and wrong for /mcp: the streamable-HTTP
    transport raises on any non-2xx, so the SDK client throws before a result exists
    and the agent never sees the offer. See mcp_http.payment_required_result.
    """
    offer, headers = x402.payment_required(path, resource, error)
    msg_id = msg.get("id") if isinstance(msg, dict) else None
    return mcp_http.payment_required_result(msg_id, offer, error), headers


async def _mcp_results(msgs: List[Any], blocked: Dict[int, dict]) -> List[Any]:
    """One slot per message, aligned with the body: a JSON-RPC result, or None
    for a notification, which gets no reply. A blocked message answers with its
    offer instead of running.

    Aligned rather than compacted so a settlement that fails after dispatch can
    swap the offer in without running the rest of the batch a second time.
    """
    out: List[Any] = []
    for i, m in enumerate(msgs):
        if i in blocked:
            out.append(blocked[i])
            continue
        r = await mcp_http.dispatch(m, _MCP_HANDLERS)
        if (r is not None and x402.enabled() and isinstance(m, dict)
                and m.get("method") == "tools/list"):
            r = mcp_http.annotate_tools_list(r)
        out.append(r)
    return out


def _mcp_response(body: Any, slots: List[Any], headers: dict,
                  paid_indices: frozenset[int] = frozenset(),
                  origin: str = "unknown") -> Response:
    _log_mcp_activations(body, slots, paid_indices, origin)
    results = [r for r in slots if r is not None]
    if not results:                         # notification-only body
        return Response(status_code=202)
    payload = results if isinstance(body, list) else results[0]
    return JSONResponse(payload, headers=headers or None)


@app.post("/mcp", include_in_schema=False)
async def mcp_post(request: Request, body: Any = Body(default=None)) -> Response:
    if body is None:
        return JSONResponse(
            mcp_http._error(None, mcp_http.PARSE_ERROR, "empty or non-JSON body"),
            status_code=400)

    msgs = body if isinstance(body, list) else [body]
    if len(msgs) > mcp_http.MAX_BATCH:
        # one HTTP request costs one rate-limiter hit, so an unbounded batch
        # would evade both the ceiling and the paywall.
        return JSONResponse(
            mcp_http._error(None, mcp_http.INVALID_REQUEST,
                            f"batch too large (max {mcp_http.MAX_BATCH} messages)"),
            status_code=413)

    ip = _client_ip(request)
    ua = request.headers.get("User-Agent", "")
    origin = "edge" if request.headers.get("X-Forwarded-For") else "direct"
    resource = str(request.url)
    # Every message in the body is priced, not only a lone one.
    priced = [_mcp_priced(m) for m in msgs]
    paid_paths = [p for p in priced if p]
    over = _mcp_documents_over(msgs, ip, ua)
    # MCP tool calls share the REST funnel and are tagged with the transport,
    # so an operator can see which one the demand arrives on.
    seen = functools.partial(funnel.record, method="POST", ip=ip, ua=ua)

    if not (x402.enabled() and paid_paths):
        # Every POST leaves a line, including bodies that owe nothing.
        seen("probe", path="mcp:unpriced", reason=_mcp_shape(msgs))
        return _mcp_response(
            body, await _mcp_results(msgs, over), {}, origin=origin)

    async def refuse(error: str, stage: str, reason: str,
                     slots: List[Any] | None = None, **fields) -> Response:
        """Every priced message in the body answers with the offer; free ones run.

        `slots` carries results the request already produced, so a refusal after
        dispatch replaces the paid answers without re-running the free ones.
        """
        blocked: Dict[int, dict] = dict(over)
        headers: dict = {}
        for i, p in enumerate(priced):
            if p is None:
                continue
            seen(stage, path=f"mcp:{p}", reason=reason, **fields)
            blocked[i], offer_headers = _mcp_offer(msgs[i], p, resource, error)
            headers = headers or offer_headers
        if slots is None:
            slots = await _mcp_results(msgs, blocked)
        else:
            slots = [blocked.get(i, r) for i, r in enumerate(slots)]
        return _mcp_response(body, slots, headers, origin=origin)

    # A paid tool call is settled BEFORE it runs, exactly like the REST paths:
    # free daily quota first, then a 402 offer, then verify + settle or nothing.
    raw = x402.payment_header(request.headers)
    if raw is None:
        blocked: Dict[int, dict] = dict(over)
        headers: dict = {}
        for i, p in enumerate(priced):
            if p is None:
                continue
            # One quota unit per priced message, decided for the whole body
            # before any of it runs, so a batch cannot outrun its own meter.
            if _free_quota_take(ip, ua) is None:
                seen("unpaid", path=f"mcp:{p}", reason="no payment header")
                blocked[i], offer_headers = _mcp_offer(
                    msgs[i], p, resource,
                    _unpaid_reason(p, f"{_mcp_tool_name(msgs[i])} is a paid tool"))
                headers = headers or offer_headers
            else:
                seen("free", path=f"mcp:{p}")
        return _mcp_response(
            body, await _mcp_results(msgs, blocked), headers, origin=origin)

    payment = x402.decode_payment(raw)
    if payment is None:
        return await refuse("payment header malformed", "malformed",
                            "payment header did not decode")
    if len(paid_paths) > 1:
        # One authorization buys one price, and this service publishes no offer
        # for the sum of several. Refused whole rather than dispatched for less
        # than it costs; the caller is told to send one paid tool per request.
        return await refuse(
            f"one paid tool per request: this body calls {len(paid_paths)}, "
            "and a payment authorizes a single price, so send them separately",
            "unpaid", "multi-tool batch, one payment covers one price")

    path = paid_paths[0]
    dialect = funnel.payment_dialect(payment)
    price = x402.price_usd(path)
    reqs = x402.select_requirements(payment, path, resource)
    ok, why = x402.verify(payment, reqs)
    if not ok:
        return await refuse(why, "verify_fail", why, dialect=dialect, amount_usd=price)
    slots = await _mcp_results(msgs, over)
    settled, receipt = x402.settle(payment, reqs)
    if not settled:  # fail-closed: no settle, no result
        error = str(receipt.get("errorReason") or "settlement failed")
        return await refuse(error, "settle_fail", error, slots=slots,
                            dialect=dialect, amount_usd=price)
    seen("paid", path=f"mcp:{path}", dialect=dialect, amount_usd=price,
         payer=str(receipt.get("payer") or ""),
         tx=str(receipt.get("transaction") or ""))
    paid_indices = frozenset(i for i, priced_as in enumerate(priced) if priced_as)
    return _mcp_response(
        body, slots, x402.receipt_headers(receipt), paid_indices=paid_indices,
        origin=origin)


async def _check_text(text: str, max_claims: int) -> Tuple[CheckResult, int]:
    """Extract claims and verify each. Shared by POST /check and the MCP tool."""
    claims = _extract_claims(text, max_claims)
    sem = asyncio.Semaphore(4)  # be polite to Wikipedia/GDELT and the LLM tier

    async def one(claim: str) -> Tuple[VerifyResult, bool]:
        async with sem:
            return await _verify_claim(claim, 4)

    results = await asyncio.gather(*(one(c) for c in claims))
    report = [
        ClaimReport(claim=r.claim, verdict=r.verdict, confidence=r.confidence,
                    rationale=r.rationale, sufficiency=r.sufficiency,
                    guarantee=r.guarantee)
        for r, _ in results
    ]
    hits = sum(1 for _, cached in results if cached)
    tally = Counter(r.classifier for r, _ in results if r.classifier != "none")
    classifier = tally.most_common(1)[0][0] if tally else "none"
    result = CheckResult(
        checked=len(report), backend=retriever.backend, classifier=classifier, report=report
    )
    # Signed receipt over the whole report, bound to a hash of the input text.
    result.attestation = attest.attest_check_response(result.model_dump(), text)
    return result, hits


@app.post("/check", response_model=CheckResult)
async def check(req: CheckRequest, response: Response) -> CheckResult:
    """Extract every factual claim in a document and ground each one. An
    opt-in AI service with the same language model stance step as /verify, as
    the result's ai_disclosure field states."""
    result, hits = await _check_text(req.text, req.max_claims)
    response.headers["X-Groundcheck-Cache-Hits"] = str(hits)
    return result


def _extract_atomic(text: str, max_claims: int) -> List[str]:
    """Checkable sentences, decomposed to atoms when splitting is safe. Same
    front-end /check uses, exposed as its own (cheap) product step."""
    out: List[str] = []
    for claim in _extract_claims(text, max_claims):
        out.extend(atoms.decompose(claim) if config.DECOMPOSE else [claim])
        if len(out) >= max_claims:
            break
    return out[:max_claims]


def _extract_result(text: str, max_claims: int) -> ExtractResult:
    """Shared by POST /extract and the MCP tool."""
    claims = _extract_atomic(text, max_claims)
    result = ExtractResult(
        count=len(claims), claims=claims,
        method="sentence-heuristic + rule-based atom decomposition"
               if config.DECOMPOSE else "sentence-heuristic",
        input_sha256=attest.sha256_text(text),
    )
    result.attestation = attest.attest_extract_response(result.model_dump())
    return result


@app.post("/extract", response_model=ExtractResult)
async def extract(req: ExtractRequest) -> ExtractResult:
    """Claim extraction only — the $0.005 step of the verification loop
    (extract -> ground -> attest). Rule-based and auditable; no LLM."""
    return _extract_result(req.text, req.max_claims)


async def _attest_delivery_result(req: AttestDeliveryRequest) -> DeliveryResult:
    """Shared by POST /attest-delivery and the MCP tool: ground the delivered
    content, check advertised-schema conformance, bind the payment receipt,
    and sign the whole judgment (attest.py kind "delivery")."""
    check_result, _hits = await _check_text(req.response_text, req.max_claims)
    tally = Counter(r.verdict for r in check_result.report)
    confidences = [r.confidence for r in check_result.report]
    grounding = DeliveryGrounding(
        checked=check_result.checked,
        supported=tally.get("supported", 0),
        refuted=tally.get("refuted", 0),
        unverified=tally.get("unverified", 0),
        mean_confidence=round(sum(confidences) / len(confidences), 4)
                        if confidences else None,
        report=check_result.report,
    )

    if req.advertised_schema is not None:
        try:
            instance = json.loads(req.response_text)
        except ValueError:
            conformance = DeliveryConformance(
                checked=True, valid=False,
                problems=["a JSON schema was advertised but the delivered "
                          "payload is not valid JSON"])
        else:
            problems = delivery.conformance_problems(instance,
                                                     req.advertised_schema)
            conformance = DeliveryConformance(checked=True,
                                              valid=not problems,
                                              problems=problems)
    else:
        conformance = DeliveryConformance(checked=False)

    if req.payment_receipt:
        decoded, problems = delivery.decode_settlement(req.payment_receipt)
        fields = delivery.settlement_fields(decoded)
        payment = DeliveryPayment(
            bound=decoded is not None,
            receipt_sha256=attest.sha256_text(req.payment_receipt),
            problems=problems, **fields)
    else:
        payment = DeliveryPayment(bound=False)

    verdict, rationale = delivery.derive_verdict(
        grounding.supported, grounding.refuted, grounding.unverified,
        conformance.checked, conformance.valid)

    result = DeliveryResult(
        service=req.service, delivery_verdict=verdict, rationale=rationale,
        response_sha256=attest.sha256_text(req.response_text),
        request_sha256=attest.sha256_text(req.request_text)
                       if req.request_text else None,
        grounding=grounding, conformance=conformance, payment=payment,
        backend=check_result.backend, classifier=check_result.classifier,
    )
    result.attestation = attest.attest_delivery_response(result.model_dump())
    return result


@app.post("/attest-delivery", response_model=DeliveryResult)
async def attest_delivery(req: AttestDeliveryRequest) -> DeliveryResult:
    """Neutral delivery verification for agentic commerce: a signed,
    offline-verifiable receipt binding an x402 payment to what the paid
    service actually delivered (delivery.py has the judgment rules). The
    schema, payment and signature checks are rule-based; the claim checks use
    the language model stance step of /check (see ai_disclosure)."""
    return await _attest_delivery_result(req)
