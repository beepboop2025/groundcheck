# A short newsroom demo

This page records one real run of Groundcheck on a short, public sample: four
sentences about United States overnight interest rates, of the kind a business
desk might write. The commands are the ones that were run. Each output is
pasted exactly as it was printed, with nothing removed or reworded. For what
Groundcheck does and where it stops, see
[For newsrooms](../README.md#for-newsrooms) in the README.

- Run: 1 December 2026, between 10:02 and 10:05 UTC, on a local machine.
- Code: commit `d16870b` of this repository, Python 3.12.12.
- Language model: none. No provider key reached the engine, so this run shows
  what Groundcheck does without a model. It checks dated rate claims against
  the New York Fed and leaves everything else `unverified`. Anyone can repeat
  it without an account or a key.

## 1. Start the engine

Install the engine's requirements in a virtual environment (this run used
`uv pip install -r requirements.txt` in `engine/`). Then, from the repository
root:

```bash
cd engine
env -u GROQ_API_KEY -u CEREBRAS_API_KEY -u GOOGLE_AI_STUDIO_API_KEY \
    -u MISTRAL_API_KEY -u OPENROUTER_API_KEY \
    GROUNDCHECK_ROUTER_PATH="$PWD/vendor" python -m groundcheck_engine
```

`env -u` removes the five provider keys that the bundled model router reads, so
no language model can run. The engine listens on `http://127.0.0.1:8723`.

## 2. Check a short draft

In a second terminal, send the four sentences to `check_citations`
(`POST /check`):

```bash
curl -s http://127.0.0.1:8723/check \
  -H 'content-type: application/json' \
  -d '{"text": "SOFR was 3.94% on 2026-11-24. EFFR was 3.83% on 2026-11-24. SOFR was 3.95% on 2026-11-26. The Federal Reserve Bank of New York began publishing SOFR in April 2018."}' \
  | python3 -m json.tool
```

Output:

```json
{
    "checked": 4,
    "backend": "wikipedia+gdelt",
    "classifier": "official-nyfed-numeric",
    "ai_disclosure": "Opt-in AI service: a language model labels each retrieved passage as supporting, refuting or neutral on the claim, and a fixed rule turns those labels into the verdict and its confidence. Retrieval defaults to Wikipedia and GDELT news. Under that default, exact dated SOFR, EFFR and OBFR percentage claims are compared with the New York Fed's published rate instead, with no model. Any guarantee rests on the same models' scores, calibrated on general-knowledge and ticker-identity claims and not on finance figures, so nothing here is a finance guarantee. The classifier field names what ran for this result.",
    "report": [
        {
            "claim": "SOFR was 3.94% on 2026-11-24.",
            "verdict": "supported",
            "confidence": 0.55,
            "rationale": "1 source(s) support the claim, none disagree.",
            "sufficiency": "insufficient",
            "guarantee": null
        },
        {
            "claim": "EFFR was 3.83% on 2026-11-24.",
            "verdict": "refuted",
            "confidence": 0.55,
            "rationale": "1 source(s) refute the claim, none disagree.",
            "sufficiency": "insufficient",
            "guarantee": null
        },
        {
            "claim": "SOFR was 3.95% on 2026-11-26.",
            "verdict": "unverified",
            "confidence": 0.0,
            "rationale": "No live sources.",
            "sufficiency": "no_sources",
            "guarantee": null
        },
        {
            "claim": "The Federal Reserve Bank of New York began publishing SOFR in April 2018.",
            "verdict": "unverified",
            "confidence": 0.15,
            "rationale": "1 source(s) found, none took a clear stance.",
            "sufficiency": "no_stance",
            "guarantee": null
        }
    ],
    "attestation": {
        "attested": true,
        "receipt": {
            "kind": "check",
            "manifest_hash": "64845e4d75fcdcec98aff80e149e225b40ffa922f2a5dd93d570982d524e3f92",
            "sig": "2f03e95574ee28664b9dc891c118c783f41bb222b057da7a13eaa41ce874f43a35ea5a00fcb4a9e9fff168ffdf968da0b6b3b5da0222c5f2a0517666c4077e08",
            "public_key": "ad80123e86db9d13013fd20eee1d5a9e838a99dab4fc404bb45c082f1b71af16",
            "algo": "ed25519",
            "domain": "groundcheck-attest-v1",
            "signed_at": "2026-12-01T10:03:43.934283+00:00"
        },
        "manifest_keys": [
            "backend",
            "checked",
            "claims",
            "input_sha256",
            "model",
            "signed_at"
        ],
        "note": "Ed25519 receipt over a deterministic manifest of this response. Verify offline: GET /attest/pubkey for the message format and a worked example, or docs/attested-receipts.md in the repo.",
        "input_sha256": "e816ec7d802224dbaf513621ef77a64a07cf2f4caf1aa0d1b9237510dccf0f13"
    }
}
```

Claim by claim:

| Claim | Verdict | Why |
|---|---|---|
| SOFR was 3.94% on 2026-11-24. | `supported` | It matches the rate the New York Fed published for that date. |
| EFFR was 3.83% on 2026-11-24. | `refuted` | The New York Fed published 3.88% for that date. Step 3 shows the source. |
| SOFR was 3.95% on 2026-11-26. | `unverified` | 26 November 2026 was Thanksgiving, a US holiday, and no SOFR was published for it. 3.95% is the SOFR published for 25 November; Groundcheck does not carry a rate over to another date. |
| The Federal Reserve Bank of New York began publishing SOFR in April 2018. | `unverified` | No language model is configured, so the one passage retrieved was never labelled and the fixed rule had no stance to count. Step 4 shows it. |

Two things in this output are worth reading closely:

- The first two claims are each settled by one source, the New York Fed's own
  record. The fixed rule treats any single source as a lean, not a ruling, so
  both carry confidence 0.55 and the tag `insufficient`. The rule gives an
  official source no extra weight.
- `classifier` at the top names the most common route across the four claims.
  Claims 1 and 2 were compared with the New York Fed's record, which uses no
  model. Claim 3 took the same route and found no record for its date.

## 3. See the source behind a verdict

The report gives verdicts, not sources. `verify_claim` (`POST /verify`) on the
refuted claim shows its source:

```bash
curl -s http://127.0.0.1:8723/verify \
  -H 'content-type: application/json' \
  -d '{"claim": "EFFR was 3.83% on 2026-11-24."}' \
  | python3 -m json.tool
```

Output:

```json
{
    "claim": "EFFR was 3.83% on 2026-11-24.",
    "verdict": "refuted",
    "confidence": 0.55,
    "rationale": "1 source(s) refute the claim, none disagree.",
    "backend": "wikipedia+gdelt",
    "classifier": "official-nyfed-numeric",
    "ai_disclosure": "Opt-in AI service: a language model labels each retrieved passage as supporting, refuting or neutral on the claim, and a fixed rule turns those labels into the verdict and its confidence. Retrieval defaults to Wikipedia and GDELT news. Under that default, exact dated SOFR, EFFR and OBFR percentage claims are compared with the New York Fed's published rate instead, with no model. Any guarantee rests on the same models' scores, calibrated on general-knowledge and ticker-identity claims and not on finance figures, so nothing here is a finance guarantee. The classifier field names what ran for this result.",
    "sources": [
        {
            "title": "Federal Reserve Bank of New York: EFFR, 2026-11-24",
            "url": "https://markets.newyorkfed.org/api/rates/unsecured/effr/search.json?startDate=2026-11-24&endDate=2026-11-24",
            "snippet": "NY Fed official EFFR print for effective date 2026-11-24: percentRate = 3.88%. Retrieved 2026-12-01T10:04:16.153046+00:00; response SHA-256 c557ac3a64114151a7f49ad03869778e7e3938eb3b2f1cea6f02e713e2e71c2b. This is the currently published record, not an original-publication vintage or an executable quote.",
            "stance": "refutes",
            "stub": false
        }
    ],
    "instruments": [],
    "sufficiency": "insufficient",
    "atoms": null,
    "ensemble_score": null,
    "guarantee": null,
    "provenance": {
        "evidence_root": "ac9efad64893fa8d50476691d00b17a4c352487e7bb151ac2cf78601ea10ba61",
        "evidence_chain": {
            "root": "ac9efad64893fa8d50476691d00b17a4c352487e7bb151ac2cf78601ea10ba61",
            "n_items": 1,
            "items": [
                {
                    "index": 0,
                    "url": "https://markets.newyorkfed.org/api/rates/unsecured/effr/search.json?startDate=2026-11-24&endDate=2026-11-24",
                    "stance": "refutes",
                    "commitment": "05bf86f4bbbfbeed0e802e8598768438de1edecc3ac4a83f42b895eb532dfeef"
                }
            ]
        },
        "route": {
            "model": "official-nyfed-numeric",
            "backend": "wikipedia+gdelt",
            "ensembled": false,
            "decomposed": false,
            "n_atoms": 0,
            "certified": false
        },
        "route_hash": "51d5ed8d7a9859f70f827e2f509cbd93ed8b6fbfaced71ffd5b5e9715fa89fe8",
        "attestation_mode": "software",
        "binds": "evidence content + stances + order + model route",
        "domain": "groundcheck-provenance-v1"
    },
    "attestation": {
        "attested": true,
        "receipt": {
            "kind": "verify",
            "manifest_hash": "626e7597f2cf6dcdb772435a08ff5c1fb3c857689ba24852e0a949b7cc579bae",
            "sig": "e1d40137212d666c7b7360c2fa558978ae63848a9f6ddbc68f5e4cffcc8c09509aa0be94bd9bda1fdd514dc03d8aeec7997fe03cedb8175051192713c296d004",
            "public_key": "ad80123e86db9d13013fd20eee1d5a9e838a99dab4fc404bb45c082f1b71af16",
            "algo": "ed25519",
            "domain": "groundcheck-attest-v1",
            "signed_at": "2026-12-01T10:04:16.153165+00:00"
        },
        "manifest_keys": [
            "backend",
            "claim_sha256",
            "confidence",
            "evidence_root",
            "model",
            "route_hash",
            "signed_at",
            "source_urls",
            "verdict"
        ],
        "note": "Ed25519 receipt over a deterministic manifest of this response. Verify offline: GET /attest/pubkey for the message format and a worked example, or docs/attested-receipts.md in the repo."
    }
}
```

The single source is the New York Fed's own API query for 24 November 2026.
Its `snippet` gives the published rate (3.88%), the time Groundcheck retrieved
it and a SHA-256 digest of the response, so anyone can repeat the query and
compare. The `attestation` block is a signed receipt of this answer, and
`provenance` shows what that signature binds: the source, its exact text, its
stance and the route taken ([attested-receipts.md](attested-receipts.md)). This
engine had no `GROUNDCHECK_ATTEST_KEY` set, so the key that signed these
receipts existed only while that engine was running.

## 4. The general claim, in full

Here `classifier` is `no-providers`: the engine found no model to run. The one
passage retrieval returned is Wikipedia's article on SONIA, the sterling
overnight rate, not SOFR. Its `stance` is `null` because nothing labelled it,
so the verdict is `unverified` with confidence 0.15 and the tag `no_stance`.
With a model configured, the stance step described in the README would read
that passage; this run did not test that step.

The `snippet` in this output is an excerpt from the Wikipedia article
[SONIA (interest rate)](https://en.wikipedia.org/?curid=1859819), by Wikipedia
contributors, available under
[CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/). It appears here
as the engine returned it.

<details>
<summary>Full output of <code>verify_claim</code> on the fourth claim</summary>

```bash
curl -s http://127.0.0.1:8723/verify \
  -H 'content-type: application/json' \
  -d '{"claim": "The Federal Reserve Bank of New York began publishing SOFR in April 2018."}' \
  | python3 -m json.tool
```

```json
{
    "claim": "The Federal Reserve Bank of New York began publishing SOFR in April 2018.",
    "verdict": "unverified",
    "confidence": 0.15,
    "rationale": "1 source(s) found, none took a clear stance.",
    "backend": "wikipedia+gdelt",
    "classifier": "no-providers",
    "ai_disclosure": "Opt-in AI service: a language model labels each retrieved passage as supporting, refuting or neutral on the claim, and a fixed rule turns those labels into the verdict and its confidence. Retrieval defaults to Wikipedia and GDELT news. Under that default, exact dated SOFR, EFFR and OBFR percentage claims are compared with the New York Fed's published rate instead, with no model. Any guarantee rests on the same models' scores, calibrated on general-knowledge and ticker-identity claims and not on finance figures, so nothing here is a finance guarantee. The classifier field names what ran for this result.",
    "sources": [
        {
            "title": "SONIA (interest rate)",
            "url": "https://en.wikipedia.org/?curid=1859819",
            "snippet": "The Sterling Overnight Index Average (SONIA) is the principal risk-free interest rate benchmark for sterling markets, administered by the Bank of England and published each London business day at 09:00 UK time for the previous day\u2019s transactions. Introduced in March 1997 (1997-03) and transferred to Bank of England administration in April 2016 (2016-04), SONIA was reformed with a transactions-based methodology effective 23 April 2018. It is calculated as the trimmed mean of eligible unsecured overnight sterling deposit rates, based on the central 50% of the volume-weighted distribution, and",
            "stance": null,
            "stub": false
        }
    ],
    "instruments": [],
    "sufficiency": "no_stance",
    "atoms": null,
    "ensemble_score": null,
    "guarantee": null,
    "provenance": {
        "evidence_root": "955de112a8e771760cbc18be878877c7f77536de6e4fa9df01ae429a90920200",
        "evidence_chain": {
            "root": "955de112a8e771760cbc18be878877c7f77536de6e4fa9df01ae429a90920200",
            "n_items": 1,
            "items": [
                {
                    "index": 0,
                    "url": "https://en.wikipedia.org/?curid=1859819",
                    "stance": null,
                    "commitment": "9f6b8c80174c543b07237311fd839d309714782b4a5737cba397272739bb1f81"
                }
            ]
        },
        "route": {
            "model": "no-providers",
            "backend": "wikipedia+gdelt",
            "ensembled": false,
            "decomposed": false,
            "n_atoms": 0,
            "certified": false
        },
        "route_hash": "8a006e3529d300ad0159f215090e05a0a9e1bca560eccd1df09b9c3b2db256ff",
        "attestation_mode": "software",
        "binds": "evidence content + stances + order + model route",
        "domain": "groundcheck-provenance-v1"
    },
    "attestation": {
        "attested": true,
        "receipt": {
            "kind": "verify",
            "manifest_hash": "cae1e6151b7bbcd05ff7b2d3189680e8710200ab88a03dc9469c8fbd8b610bed",
            "sig": "b543975555a3f2725774c73c49fe1f8ddba785a55904d51a05470b83c96e0f8e3f4a308edb0c5d787f00596d1a7badf5834b1c60136410abcb2339c2be960d0f",
            "public_key": "ad80123e86db9d13013fd20eee1d5a9e838a99dab4fc404bb45c082f1b71af16",
            "algo": "ed25519",
            "domain": "groundcheck-attest-v1",
            "signed_at": "2026-12-01T10:04:38.312342+00:00"
        },
        "manifest_keys": [
            "backend",
            "claim_sha256",
            "confidence",
            "evidence_root",
            "model",
            "route_hash",
            "signed_at",
            "source_urls",
            "verdict"
        ],
        "note": "Ed25519 receipt over a deterministic manifest of this response. Verify offline: GET /attest/pubkey for the message format and a worked example, or docs/attested-receipts.md in the repo."
    }
}
```

</details>

## What this run does not show

- The language model step. No provider key was set, so no passage was labelled
  by a model and no `guarantee` was computed.
- Accuracy on newsroom copy. Groundcheck's calibration set is 64
  general-knowledge and ticker-identity claims; its error rate on newsroom
  claims has not been measured.
- Any source beyond the New York Fed, Wikipedia and GDELT news.

Repeating the commands should give the same four verdicts while the New York
Fed's published record for these dates stays as it is and its API is
reachable. The retrieval times, signatures and keys will differ.
