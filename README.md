<!-- textura-banner -->
<div align="center">
  <a href="https://github.com/beepboop2025/groundcheck"><img src="./banner.svg" width="100%" alt="groundcheck" /></a>
</div>

# Groundcheck

Exact dated SOFR, EFFR and OBFR percentage claims use the NY Fed's official
benchmark API before general retrieval. For example, `SOFR was 3.88% on
2026-09-29.` is compared with that effective date's published `percentRate`.
The evidence retains the date, retrieval time and response digest. Missing or
ambiguous prints remain unverified; the route does not infer a date, certify an
original historical vintage, or transfer the language-model calibration.

[![Groundcheck on x402-list](https://x402-list.com/badge/groundcheck.svg?data=uptime)](https://x402-list.com/services/groundcheck?utm_source=badge&utm_medium=referral&utm_campaign=embed)

![Groundcheck — verify a factual claim against live sources, over MCP](assets/og-card.png)

**The grounding check agents run before they commit to an answer.**

Groundcheck verifies a factual claim against live sources and returns a **verdict**, a
**confidence score**, and **citations**. Any agent — Claude Code, Cursor, your own — can call
it mid-task, before it states a fact it isn't sure of.

It is also a **verification layer for agentic commerce**: when an agent pays another
service over x402, `attest_delivery` verifies what was delivered against what was
advertised and issues a signed, offline-verifiable **delivery receipt** binding payment →
delivery → grounded content — the neutral accountability trail the a2a-payments
literature calls the missing layer ([docs/delivery-attestation.md](docs/delivery-attestation.md)).

## AI disclosure

Groundcheck uses a language model in one step only: stance classification on
retrieved evidence. That makes the grounding routes an opt-in AI service: the
model runs only when `/verify`, `/check` or `/attest-delivery` is called (the
last for its claim checks), and on your own engine only when a provider is
configured. `/extract` and `/resolve` never call it.

| Route (MCP tool) | Language model? | How the answer is made |
|---|---|---|
| `POST /verify` (`verify_claim`) and `POST /check` (`check_citations`) | Yes, an opt-in AI service | A language model (free-tier providers through `free-llm-router`) labels each retrieved passage as supporting, refuting or neutral on the claim, and a fixed rule in `verdict.py` turns those labels into the verdict and its confidence. Retrieval defaults to Wikipedia and GDELT news. Under that default, exact dated SOFR, EFFR and OBFR percentage claims are compared with the New York Fed's published rate instead, with no model. |
| `POST /attest-delivery` (`attest_delivery`) | Partly | The schema conformance check, the payment receipt binding, the hashes and the signature are rule-based. The claim checks under `grounding` reuse the `/check` pipeline, so those verdicts, and a `delivery_verdict` that rests on them, come from the same language model step. |
| `POST /extract` (`extract_claims`) | No | Sentence rules and conjunction splitting: the same text always yields the same claims. |
| `POST /resolve` (`resolve_instrument`) | No | Rule-based matching against OpenFIGI open symbology records. |

The calibration set holds general-knowledge and ticker-identity claims, not
finance figures, so no verdict or `guarantee` is a finance guarantee until a
deployment is recalibrated on finance claims. Every result carries an
`ai_disclosure` field with the statement for its route, so the label travels
with the answer, and the `classifier` field names what ran. With no provider
configured, no model runs and every verdict outside the New York Fed route is
`unverified`.

## For newsrooms

Groundcheck can read a draft before it is published and return a verdict for
each checkable claim it finds. It is MIT-licensed and runs on your own
computer. This section describes only what it does today.

**What you can ask it**

- `check_citations` (`POST /check`): give it a draft. It picks out the
  sentences that look like checkable claims, using fixed rules, checks each one
  (8 claims by default, up to 20) and returns a claim-by-claim report: verdict,
  confidence and a one-line reason. The report does not list sources; run
  `verify_claim` on a claim to see them.
- `verify_claim` (`POST /verify`): give it one claim. It returns `supported`,
  `refuted` or `unverified`, a confidence score, and the sources it read, each
  with its link and the passage it used.
- `extract_claims` (`POST /extract`): lists the claims without checking them.
  It uses fixed sentence rules and no language model, so the same text always
  yields the same claims.

**How a verdict is reached**

1. Sources are retrieved first: Wikipedia and GDELT news by default, or a
   search endpoint you configure.
2. A language model does one narrow job. It labels each retrieved passage as
   supporting, refuting or neutral on the claim, and it is instructed to judge
   only from the passage text, not from outside knowledge. This step needs a
   key from a supported model provider (the Quickstart below uses a free Groq
   key).
3. A fixed rule in `engine/groundcheck_engine/verdict.py` turns those labels
   into the verdict. If sources disagree, the verdict is `unverified`, never a
   majority vote. If no source is found, or none takes a clear stance, the
   verdict is `unverified`. A single source is a lean, not a ruling: its
   confidence is capped at 0.6 and it is tagged `insufficient`.
4. When a sentence joins claims with "and" or a semicolon, and the split is
   clean, each part is checked on its own evidence. One refuted part refutes
   the whole sentence, and one unverified part keeps it from being `supported`.
5. Under the default retrieval with no language model configured, nothing
   labels the passages, so every verdict outside the official rate check below
   is `unverified`.

**Official interest rates.** Under the default retrieval, an exact, dated
SOFR, EFFR or OBFR claim such as `SOFR was 3.94% on 2026-11-24.` is compared
with the rate the Federal Reserve Bank of New York published for that date,
with no language model. The source it returns keeps the date, the retrieval
time and a SHA-256 digest of the New York Fed's response. If no rate was
published for that date, the claim stays `unverified`: Groundcheck does not
borrow a neighbouring day's rate or infer a date.

**Limits to know**

- Calibration so far uses 64 general-knowledge and ticker-identity claims, not
  newsroom copy. The error bound in the `guarantee` field holds only for claims
  like those, so Groundcheck's error rate on newsroom copy has not been
  measured.
- Groundcheck can only check a claim against what the retrieval returns.
  Records that Wikipedia and GDELT news do not carry are out of its reach
  unless you configure a search endpoint that holds them.
- A verdict is a signal for an editor to read with its sources, not an
  approval to publish.
- Each of these results carries a signed receipt of what Groundcheck returned
  and when; for `verify_claim` it also binds the sources and the exact passages
  read. On your own computer the signing key changes on every restart unless
  you set `GROUNDCHECK_ATTEST_KEY` ([docs/attested-receipts.md](docs/attested-receipts.md)).

**See it run.** [docs/newsroom-demo.md](docs/newsroom-demo.md) shows the exact
commands and the unedited output of one local run on four short claims, with
no language model configured.

## Architecture

Two parts, each in the language that fits it:

```
server/   TypeScript MCP server   — thin protocol layer (stdio). Holds no logic.
engine/   Python FastAPI service  — retrieval + stance classification + the verdict brain.
```

The MCP server is spawned by your client over stdio and talks to the engine over HTTP
(`GROUNDCHECK_ENGINE_URL`, default `http://127.0.0.1:8723`). The engine is the single source
of truth for how a verdict is reached, and it classifies source stance through the canonical
Python [`free-llm-router`](https://github.com/beepboop2025/free-llm-router) (free-tier providers).

```
verify_claim ─▶ TS MCP server ─HTTP▶ Python engine
                                        ├─ retrieval  (Wikipedia, keyless; or your own search)
                                        ├─ stance     (free-llm-router → supports/refutes/neutral)
                                        └─ verdict    (refuses on conflict, saturating confidence)
```

## Tools

| Tool | Use it when | Returns |
|------|-------------|---------|
| `verify_claim(claim, maxSources?)` | About to assert a fact you're unsure of | `{ verdict, confidence, rationale, sources }` |
| `check_citations(text, maxClaims?)` | Before publishing an AI-generated draft | per-claim verdict report |
| `attribution_badge()` | Want to mark content as checked | a Markdown badge |
| `resolve_instrument(query, idType?, maxResults?)` | Text names a security and you need to know exactly which one | canonical FIGI records + provenance (Bloomberg open symbology) |
| `extract_claims(text, maxClaims?)` | Want to see which claims a document makes before paying to ground them | atomic checkable claims + a signed receipt bound to the input hash |
| `attest_delivery(service, response_text, …)` | You paid another service over x402 and will act on (or account for) its output | a signed **delivery receipt** binding payment → delivery → grounded content ([docs](docs/delivery-attestation.md)) |

`verdict` is one of `supported` · `refuted` · `unverified`. Each verdict also
carries a `sufficiency` tag (`sufficient` · `insufficient` · `no_sources` ·
`no_stance` · `conflict`) so an agent can tell "I found nothing" from "sources
exist but don't establish it" from "sources disagree" — the three ways an
abstention happens carry different meaning and are no longer collapsed
([SURE-RAG](https://arxiv.org/abs/2605.03534)).

**Compound claims are decomposed.** A claim like _"Marie Curie won two Nobel
Prizes and was born in Paris"_ is split into atoms
([Fact in Fragments](https://arxiv.org/abs/2506.07446)), each verified on its
own evidence and recombined weakest-link: one false part refutes the whole, one
unproven part blocks a `supported`. The true half can no longer carry the false
half past the check. The atom breakdown is returned in `atoms`. (Decomposition
is rule-based and high-precision — it splits only on clean conjunction
boundaries and otherwise leaves the claim whole; disable with
`GROUNDCHECK_DECOMPOSE=0`.)

**Remote MCP (no install):** add `https://groundcheck.seiche.info/mcp` as a remote MCP server (Claude/ChatGPT/Cursor connectors, or a gateway like Smithery/Glama). Speaks streamable-HTTP JSON-RPC; `verify_claim` is free, the paid tools answer HTTP 402 with an x402 offer.

## Quickstart

The MCP server **auto-starts the Python engine** if one isn't already running, so a single
registration is enough — no separate process to babysit.

```bash
make install                      # deps for both halves (pip + npm)
npm --prefix server run build     # compile the server
export GROQ_API_KEY="gsk_..."     # one free key for stance classification (Groq: ~2 min, 14,400/day)

# register with your MCP client — the engine spawns on first use and stops with the server
claude mcp add groundcheck -- node "$PWD/server/dist/server.js"
```

Already running the engine yourself (`make engine` or `docker compose up -d`)? The server
detects and **reuses** it — and won't touch an engine it didn't start. Set
`GROUNDCHECK_NO_SPAWN=1` to stop it from ever spawning one.

> Once published to npm, registration becomes `claude mcp add groundcheck -- npx -y groundcheck-mcp`.
> Auto-spawn needs a local `engine/` + Python deps; for an npx-only install, run the engine via
> `docker compose up -d` and the server connects to it over `GROUNDCHECK_ENGINE_URL`.

With **no** provider key the engine still runs — retrieval works, but every verdict is
`unverified`. It degrades honestly: a disabled backend, a missing key, or conflicting sources
all flow toward `unverified`. An unconfigured Groundcheck **cannot** return `supported`.

> Note: OpenRouter's `:free` models are quota-throttled (HTTP 429) and make a poor sole
> provider. Prefer Groq or Cerebras for the fast classification tier.

## Why grounded verdicts, not LLM-judgment

Asking an LLM to *judge* whether a claim is true is unreliable in a way that's easy to miss.
In **TraderBench** (Yuan et al., 2026), the *same* candidate responses re-scored by three
frontier LLM judges swung by ~29 points on the knowledge-retrieval section — while the
performance-grounded section, whose scoring is anchored to verifiable computation, swung 0.3.
The lesson: **the more you constrain a judgment with external evidence, the less it varies.**

Groundcheck is built on that principle. It never asks a model "is this true?" from parametric
memory. Instead it:

- **retrieves** sources first, then asks only the narrow, evidence-anchored question — does
  *this cited passage* support, refute, or stay neutral on the claim (stance classification);
- **refuses on conflict** and saturates confidence, so disagreement flows to `unverified`
  rather than a confident guess;
- **returns citations**, so the verdict is checkable, not taken on the model's word.

That's the difference between an LLM judge and a grounding check: the judge's discretion is the
product; here it's deliberately fenced in by retrieved evidence.

## Calibrated verdicts: the "error ≤ α" guarantee

A confidence number without a promise attached is just vibes with decimals. When a
calibration artifact is deployed, Groundcheck attaches a `guarantee` object to
directional verdicts, built with **split conformal prediction** (adapted from
*Multi-LLM Adaptive Conformal Inference*, arXiv:2602.01285):

- Stance classification runs as a **panel**: up to `GROUNDCHECK_ENSEMBLE_MAX` free
  providers judge the claim independently (different model families disagree on
  *which* claims they get wrong, so the ensemble beats any one of them). Per-source
  stances are majority-voted; each panelist also emits a probability the claim is
  true given only the snippets, combined into a weighted `ensemble_score`.
- `scripts/calibrate.py` runs the real pipeline over a labeled claim set and stores
  finite-sample thresholds per claim group (`instrument` / `general`, `global`
  fallback) in `calibration/calibration.json`.
- A verdict is **certified** (`guarantee.certified: true`) only when its score
  clears the threshold. The math guarantees that, for claims exchangeable with the
  calibration set, a **false claim is certified `supported` with probability ≤ α**
  (default 0.1), and symmetrically for `refuted`. No distributional assumptions,
  exact in finite samples.

Honest degradation, as everywhere else: no artifact → no guarantee is ever claimed;
too little calibration data for a given α → the threshold is refused rather than
extrapolated. The guarantee is only as good as the exchangeability assumption —
recalibrate with domain claims before leaning on it in a new domain.

## Configuration (engine)

| Var | Default | Purpose |
|-----|---------|---------|
| `GROUNDCHECK_SEARCH_BACKEND` | _(unset)_ | `stub` to disable real retrieval |
| `GROUNDCHECK_SEARCH_URL` | Wikipedia | custom JSON search endpoint (`{results:[{title,url,snippet,stance?}]}`) |
| `GROUNDCHECK_SEARCH_KEY` | — | bearer token for the custom endpoint |
| `GROUNDCHECK_ROUTER_PATH` | sibling checkout | path to the `free-llm-router` Python package |
| `GROUNDCHECK_ENGINE_HOST` / `_PORT` | `127.0.0.1` / `8723` | engine bind address |
| `GROQ_API_KEY` _(or any router provider key)_ | — | enables stance classification |
| `GROUNDCHECK_ENSEMBLE` | `1` | multi-provider stance panel (`0` = single-router) |
| `GROUNDCHECK_ENSEMBLE_MAX` | `3` | max concurrent panelists per claim |
| `GROUNDCHECK_CALIBRATION` | `calibration/calibration.json` | conformal artifact path |

### Machine-payable hosting (x402)

A hosted engine can charge AI agents per call in USDC over the
[x402 protocol](https://x402.org): HTTP 402 plus a signed transfer authorization,
no accounts or API keys. Dormant unless `GROUNDCHECK_X402_PAY_TO` is set;
`/verify` stays free forever and is the way to evaluate output before paying.
Priced calls: **`/extract` $0.005, `/resolve` $0.005 and `/attest-delivery`
$0.05**. `/check` is not on the price list, because its verdicts come from a
language model ([AI disclosure](#ai-disclosure)); the hosted engine still
answers an unpaid `/check` call with an x402 offer, whose amount
`GET /.well-known/x402` states. Both protocol generations (v1 and v2) are
accepted, and agents can read every offer at `GET /.well-known/x402`. Full
operator guide: [docs/x402.md](docs/x402.md).

Server side:

| Var | Default | Purpose |
|-----|---------|---------|
| `GROUNDCHECK_ENGINE_URL` | `http://127.0.0.1:8723` | where the server finds the engine |
| `GROUNDCHECK_NO_SPAWN` | _(unset)_ | set to disable auto-spawning the engine |
| `GROUNDCHECK_ENGINE_DIR` | repo `engine/` | engine location for auto-spawn |
| `GROUNDCHECK_PYTHON` | `python3` | interpreter used to spawn the engine |
| `GROUNDCHECK_REPO_URL` | repo URL | URL used in the attribution footer/badge |

## Development

```bash
make test        # engine pytest (verdict rule + x402 gating) + server typecheck
make engine      # run the engine
make server      # run the MCP server in dev (tsx)
make build       # compile the server to server/dist
```

The interesting logic is in `engine/groundcheck_engine/verdict.py`: how much source
agreement counts as "supported," how conflict is handled, and how confidence saturates.

MIT.
