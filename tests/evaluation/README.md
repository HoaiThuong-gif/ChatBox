# ChatBox offline evaluation

Run from the repository root with the ChatBox virtual environment, Python 3.12,
and `jsonschema` 4.x (available in the audit environment). For the live commands,
run Ollama locally with the existing `bge-m3:latest` model. The smoke and scoring
commands call Ollama at `127.0.0.1:11434`. No ChatBox server is required.

```powershell
$py = '.\.venv\Scripts\python.exe'
& $py -B tests/evaluation/run_semantic.py validate
& $py -B -m unittest discover -s tests/evaluation -v
& $py -B tests/evaluation/run_semantic.py smoke
$policy = Join-Path $env:TEMP 'chatbox-offline-policy-new.json'
$calibration = Join-Path $env:TEMP 'chatbox-calibration.json'
$heldOut = Join-Path $env:TEMP 'chatbox-held-out.json'
& $py -B tests/evaluation/run_semantic.py calibrate --policy $policy --output $calibration
& $py -B tests/evaluation/run_semantic.py held-out --policy $policy --output $heldOut
```

Use a fresh path for calibration. Use `tests/evaluation/policy.json` to reproduce
the audited held-out run with the original locked policy. The runner verifies
both dataset file hashes, evaluator source and schema hashes, preprocessing,
and the embedding model digest. Optional `--output` accepts JSON (summary and
details) or JSONL (one record per case). Summaries include environment, time,
coverage, and exceptions. No embeddings are written to disk.

## Dataset and policy

The dataset contains 48 independent reference groups with four authored
candidates each. All labels and case splits were established before scoring.
The synthetic fixtures and labels were authored and checked by AI. Independent
human validation is pending.

With seed `chatbox-10b2-20261212`, one group per domain was selected by lowest
unsigned FNV-1a hash of seed concatenated with the group ID. Four additional
groups (G41, G44, G45 and G47) were assigned to held-out to cover swapped values,
conflict, authorized partial answers, and citation revision and span checks.
The resulting split is 34 calibration groups and 14 held-out groups. The
validator checks IDs, schema, group contracts, canonical fact overlap, exact
duplicates, near-duplicate text, and designated Phase 10B.1 probe content.
The Phase 10B.1 pairs were excluded from both splits. The checks combine
fixture identities and lexical similarity, so human review remains useful
for semantically near-duplicate cases.

Cosine compares verbatim candidate text with each complete reference and
reports the best ID and all scores. Multiple requirements use annotated
candidate spans when available, with separate status for unmapped requirements.
BGE-M3 vectors are validated and normalized. Cache keys contain the model
identity, preprocessing version and SHA-256 of exact UTF-8 text. The cache
lives only in the evaluator instance. Offline, empty, unsupported or failed
semantic inputs are recorded with their reasons.

Calibration searches measured score cutoffs and maximizes positive-class F1,
breaking ties with the higher threshold. Separate diagnostic tasks use
equivalent versus partial/different and correct versus incorrect. Ambiguous
labels and non-applicable scores are excluded from fitting. The held-out CLI
loads those frozen thresholds. The combined correctness verdict uses facts
and behavior, so structured and combined verdicts coincide. The report
shows all outcomes and a common eligible comparison. The precision and
recall figures describe automatic decisions, with coverage and manual
review rates reported alongside them. Ambiguous gold labels are counted
separately from the binary confusion matrix.

## Supported fact contracts

The evaluator supports controlled clauses such as
`M-41 — RAM: 18 GB` and declared natural variants such as
`M-41 có RAM 18 GB` or `Dung lượng RAM của M-41 là 18 GB`. Separate
assertions with sentences, semicolons or newlines. Use
`[scope=...]`, `[condition=...]`, and `[source=...]` for scoped facts.
An explicit source tag identifies an assertion's source. A separate citation
payload is checked against the fixture ID, revision, exact span and the
specific claim. Span offsets count Unicode code points with an exclusive
end. Citation spans must cover complete fixture lines or semicolon-delimited
clauses.

Quantity handling supports Vietnamese decimal commas, thousands grouping
with dots, selected Vietnamese number phrases, and explicit unit families.
It uses the production unit table with an offline extension for tonnes.
Comparators and polarity belong to the fact, and time/day strings are matched
as complete values. Aliases are case-local. The evaluator also checks extra
claims against fixture facts, flags forbidden assertions, and verifies the
declared refusal, partial-answer and source-conflict contracts. Complex
Vietnamese prose, implicit scope, broad arithmetic and arbitrary paraphrased
refusal wording need review. Unparsed material cannot earn a PASS.

Legacy grading calls the original `grade()` against explicit legacy fields
on compatible synthetic items. Its expected literals retain the fixture's
original forms. Cases without an appropriate legacy contract are reported
as not applicable.

## Phase 10B.3 reference preparation

`e2e_reference_manifest.json` identifies 60 V2 and 11 demo cases and lists
the pending review work per case. Add a sidecar keyed by `case_id` with
approved full references, structured facts, requirement-level citation
contracts, fixture revision and review state. Pin versions and provenance
before recording new ChatBox responses. The offline benchmark uses authored
candidates, so its metrics describe the evaluators on these pairs.

## Phase 10B.3 live replay and review

`datasets/e2e_references.jsonl` contains the separate, AI-reviewed reference
sidecar. Case IDs V2-050 and V2-060 retain a pending version or provenance
review. The sidecar locks references, fixture content identities, citation
witnesses, and arithmetic operands independently of the live responses.
The historical fixture and its grader remain the inputs to Legacy.

```powershell
$py = '.\.venv\Scripts\python.exe'
$result = 'tests/evaluation/review/new_e2e_results.json'
$sample = 'tests/evaluation/review/new_e2e_review_sample.json'
& $py -B tests/evaluation/run_e2e.py validate
& $py -B tests/evaluation/run_e2e.py capture --result $result
& $py -B tests/evaluation/run_e2e.py stability --result $result --repetitions 5
& $py -B tests/evaluation/run_e2e.py score --result $result
& $py -B tests/evaluation/run_e2e.py review --result $result --review $sample
```

Use a fresh result path to record new responses. To score saved responses,
start with the `score` command. This calls BGE-M3 and uses the stored ChatBox
answers without asking Qwen to regenerate them. The runner keeps the official
run and stability repetitions in separate arrays, checkpoints every response,
and captures index readiness, document identity, prior turns and Inspector
traces. It uses authentic FastAPI routes with a fresh synthetic account and
temporary database per session. For citation, source ID, revision, hash and
fixture witness spans are checked separately from answer assertions. The
source-witness metric describes what the published source can support. The
claim citation metric additionally requires an automatically verified
candidate assertion for a supported claim. The
review sample omits automated verdicts, with blank human verdict and rationale
fields.

To recheck the metric from the frozen Phase 10B.2 held-out policy:

```powershell
$metric = Join-Path $env:TEMP 'chatbox-held-out-audit.json'
& $py -B tests/evaluation/run_semantic.py held-out --policy tests/evaluation/policy.json --output $metric
& $py -B tests/evaluation/verify_e2e_metric.py $metric
```

## Phase 10B.4 targeted revalidation

The controlled Phase 10B.2 policy continues to run with its original scorer.
The live-response adapter in `natural_checks.py` independently recognizes
fixture assertions that appear in the actual answer, verified arithmetic
output, and known response framing. Claims beyond those formats still go to
review. The validation set has 32 AI-labeled synthetic candidates in eight
new reference groups.

```powershell
& $py -B tests/evaluation/verify_targeted_quality.py --output "$env:TEMP/chatbox-targeted.json"
& $py -B tests/evaluation/revalidate_quality.py controlled
& $py -B tests/evaluation/revalidate_quality.py validation
& $py -B tests/evaluation/revalidate_quality.py compare --before $previous --after $result --output $result
```

Run `score` on the new capture before `compare`. Set `$previous` to a separate
scored capture from a prior run or the local evidence archive. Skip comparison
if you have no previous capture. Comparison preserves the
original Phase 10B.3 artifact and writes the older and newer scorer results
alongside the new raw response. The production benchmark is still the
historical 71-case replay. The 32 authored validation items measure the
adapter's behavior on new fixture-based formats.

## Phase 10B.4.1 closure checks

Use the same capture, score, and comparison commands with a fresh result
path. For comparison, pass the Phase 10B.4 artifact as `--before`.
The closure runner verifies public citation metadata and canonical document
identity separately from the historical grader.

```powershell
& $py -B tests/evaluation/verify_quality_closure.py metadata "$env:TEMP/chatbox-metadata.json"
& $py -B tests/evaluation/verify_quality_closure.py versioning "$env:TEMP/chatbox-versioning.json"
& $py -B tests/baseline/verify_phase10a_final.py stability "$env:TEMP/chatbox-stability.json"
```

The archived `closure-after.json` contains the official capture, stability outputs,
metadata checks, and AI-assisted verdicts. Historical and current-contract
verdicts remain separate.

## Final acceptance runners

See the [project README](../../README.md) for the published results. Raw
captures stay outside Git. The optional report assembler needs the archived
first-run `final-revalidation.json` in `review/` and the original suite outputs.

Run the live suites sequentially with the same local Ollama runtime. Use a
fresh output path for each run. Browser suites use separate Chrome profiles
and a real loopback FastAPI server. The concurrent runner uses ten HTTP
sessions with distinct synthetic accounts, document facts, and scoped rules.

```powershell
& $py -B tests/evaluation/final_functional.py --output "$env:TEMP/chatbox-final-formats.json"
& $py -B tests/evaluation/final_browser_owners.py --output "$env:TEMP/chatbox-final-browser-owners.json"
& $py -B tests/evaluation/final_benchmark.py --output "$env:TEMP/chatbox-final-benchmark.json"
```

The benchmark warms and probes exact and semantic cache entries, checks
foreign IDs, then runs mixed and grounded cohorts at 1, 2, 5 and 10 users.
Each group uses three barrier-synchronized waves by default. Each response
has separate HTTP and functional verdicts, along with citation, revision,
owner, cache and policy checks. Active-wave throughput divides requests by
the sum of measured POST spans. Wall throughput includes inter-wave
preparation, trace reads and checkpoint writes. P95 uses nearest rank.
Resource samples describe the host during each cohort. Ollama queue time
requires separate instrumentation.
