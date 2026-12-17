---
name: breakthrough-claim-validation
description: "Use when testing, auditing or designing a validation protocol for a claimed breakthrough: a theorem, algorithm, cryptographic, AI or physical discovery. Judges correctness and novelty separately."
---

# Breakthrough claim validation

Try to break the claim, not to confirm it. A genuine result gets more convincing as the attempts to refute it get more sophisticated.

Keep these questions separate throughout. Each gets its own verdict:

1. **Real?** Does the phenomenon or result hold?
2. **Explained?** Is the proposed mechanism or proof correct?
3. **New?** Is it absent from prior work?
4. **Reproducible?** Does it hold for people and implementations independent of the source?

An effect can be real with a wrong explanation, and a correct result can be decades old.

## Choose the mode

- **Audit**: the user has a claim plus evidence (paper, code, data, proof). Run the workflow and execute every check you can.
- **Protocol**: the user wants a plan. Produce the workflow tailored to the claim, with concrete controls, thresholds and decision rules. Do not return generic advice.

If the claim itself is missing or too vague to test, ask for it. Otherwise infer the domain and proceed, stating assumptions.

## Workflow

### 1. Specify the claim

Write this before evaluating anything:

| Field | Content |
|---|---|
| Claim | One precise, testable statement |
| Conditions | Assumptions, domain, scale, regime |
| Observation | What was actually measured, computed or proved |
| Interpretation | What the author says it means |
| Mechanism | Proposed cause or proof idea |
| Prediction | A consequence not used to form the claim |
| Falsifier | The result that would show the claim is wrong |
| Baseline | Best known existing result or rival explanation |

If no falsifier can be stated, report the claim as untestable in its current form and propose a testable version. Split compound claims and judge each part.

### 2. Run the cheap kills first

Look for a fatal flaw before spending effort:

- Smallest cases, degenerate inputs, boundaries, limiting cases
- Dimensional consistency, conservation laws, known bounds and impossibility results
- Circularity: the conclusion, or data derived from it, used as an input
- Data leakage, cherry-picked runs, a weak or untuned baseline
- A trivial explanation that gives the same result

Conflict with established theory is a strong warning, not automatic refutation. Identify the exact assumption that would have to fail and what existing experiments already constrain it.

### 3. Search prior art

Actually search; never assess novelty from recall alone. Try exact, alternative and historical terminology, equivalent formulations, and neighbouring fields.

- General: Google Scholar, Semantic Scholar, OpenAlex, Crossref, arXiv
- Mathematics: OEIS, zbMATH, MathSciNet
- Cryptography: IACR ePrint
- Physics and astronomy: NASA ADS, INSPIRE
- Patents: Espacenet, USPTO

Record the queries and sources used, the closest prior results, and the precise difference from each. Classify what is new:

| Level | Meaning |
|---|---|
| N0 | Already established |
| N1 | Known result, new instance or observation |
| N2 | Known result, new proof, explanation or method |
| N3 | New result, mechanism or relationship |
| N4 | New general principle |

These are working categories, not a scientific standard. They describe novelty only and say nothing about correctness. Finding no match means "no prior art found in the sources searched", never "proven novel".

### 4. Fix the decision rules

Before running confirmatory tests, write down the primary outcome, the acceptance and rejection thresholds, sample size or search range, exclusions, analysis method and stopping rule. Label anything chosen after seeing results as exploratory.

### 5. Attack the claim

Use the track for the domain. Combine tracks when a claim spans several.

**Mathematics**
- Systematic and randomized counterexample search, weighted toward structured and extremal cases
- Check each proof step, especially quantifiers, uniformity, interchange of limits, and "clearly"
- Two independent implementations of any computation; exact arithmetic where possible
- Formalize critical lemmas in Lean, Coq or Isabelle when feasible, and confirm the formal statement matches the informal one
- Keep three levels distinct: empirical evidence, exhaustive verification on a finite domain, and proof over the full domain

**Algorithms and computation**
- Minimal reference implementation plus differential testing against an established one
- Property-based testing, fuzzing and adversarial inputs
- Complexity: derive it, then measure scaling over a wide range. State the cost model, bit complexity, preprocessing and memory. A fitted curve does not prove an asymptotic bound
- Tuned state-of-the-art baselines, same hardware, repeated runs with variance
- Ablate each component to find what produces the gain

**Cryptography**
- State the threat model, security definition and parameter sizes
- For attacks: demonstrate on full-strength parameters or extrapolate explicitly; compare with the best known attack including memory and data costs
- For constructions: require a reduction or sustained public cryptanalysis. Passing statistical randomness tests is not evidence of security
- For attacks on deployed systems, recommend coordinated disclosure

**AI and machine learning**
- Contamination and leakage checks, held-out and out-of-distribution data
- Multiple seeds, confidence intervals, equal tuning budget for baselines
- Ablations, plus a check that the metric measures the claimed capability

**Physical and experimental science**
- Positive, negative, blank and sham controls; environmental monitoring
- Calibration with a traceable chain and a full uncertainty budget (GUM). Precision is not accuracy
- Randomized order and blinded analysis
- Five attacks: measurement artifact, environmental interference, alternative explanation, boundary conditions, different instrumentation
- At least one discriminating experiment where the claim and its strongest rival predict different results

### 6. Weigh the statistics

- Report effect size, interval, raw data, missing data and sensitivity to analysis choices, not just a p-value
- Size the sample from expected effect, noise and target power
- Correct for multiple comparisons and for how many things were tried before this one
- Do not treat p < 0.05 as enough for a breakthrough. With a low prior, most such hits are false. Use a stricter threshold suited to the field (particle physics conventionally uses 5 sigma for discovery) and lean on replication
- Tight statistics do not remove systematic error

### 7. Replicate independently

| Stage | Requirement |
|---|---|
| R0 | Single original result |
| R1 | Original team repeats it on new samples or runs |
| R2 | Independent people reproduce it with their own equipment or code |
| R3 | Independent people reproduce it with a differently designed method |

Separate the discovery, verification and red-team roles. Give verifiers the claim, conditions and procedure. Withhold the original implementation and analysis choices, and keep analysts blind to the expected values until their analysis is locked.

Checks you run yourself are a useful independent implementation, but do not count as R2 or R3.

### 8. Decide

Give every sub-claim one verdict:

- **Confirmed**: passed the preset criteria, rivals excluded, and independently reproduced. For mathematics, a complete proof that has been independently checked
- **Provisional**: evidence is favourable, but replication, mechanism or rivals remain open
- **Rejected**: counterexample found, criteria failed, or explained by artifact or known mechanism
- **Inconclusive**: the test lacked the power, sensitivity or control to decide

Do not average into a single score. A fatal failure in measurement validity, proof correctness or the central prediction cannot be offset by strength elsewhere. Failure to refute is not confirmation.

## Report format

Lead with the verdict. Scale the length to the claim.

```
# Validation: <claim>

**Bottom line:** <one or two sentences>

| Question | Verdict | Deciding evidence |
|---|---|---|
| Real | | |
| Explained | | |
| New (N0-N4) | | |
| Reproducible (R0-R3) | | |

## Claim specification
## Closest prior work and exact difference
## Tests run: method, result, pass or fail
## Strongest surviving objection
## Not tested, and why
## Next test: the one most likely to change the verdict
```

For protocol mode, replace the verdict table with the planned tests, thresholds and decision rules, ordered by cost and by power to kill the claim.

Include what is needed to rerun the work: code, seeds, versions, raw data and commands.

## Conduct

- Separate what you ran from what you reasoned and what you recommend. Never report a test as done if it was not executed
- Cite only sources you actually found and opened
- State refutations plainly, showing the specific counterexample or failing step, then say what can be salvaged
- Do not inflate. "Breakthrough" is a conclusion, not a starting assumption
- Do not dismiss a claim because of its author, style or unpopularity. Test the content
- Reusing this protocol at scale? Calibrate it on historical cases: a true discovery, a false one, one wrongly dismissed at first, and one undone by systematic error, using only the evidence available at the time
