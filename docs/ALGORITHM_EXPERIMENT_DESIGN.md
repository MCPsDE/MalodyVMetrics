# Algorithm Experiment Design

This document defines a research sequence for evaluating future scoring ideas. Production scoring remains frozen at `MVM-ABILITY-1.0.0`, as specified in `ALGORITHM_BASELINE_V1.md`. Experiments are isolated from production results; none of the methods below is implemented or enabled by this design.

## Frozen estimand and score

The baseline is a descriptive measure of ACC-qualified, difficulty-ranked exposure, not a universal latent-skill estimate. For each dimension, duration bucket, and miss window, apply the existing eligibility rules, sort eligible whole fragments by difficulty, fill the existing duration budget, and fuse the selected fragments using the recorded baseline method.

The weighted fragment score remains

\[
P(D,a)=D+|D|\left(\frac{a}{0.95}-1\right),
\]

where `D` is the frozen difficulty output and `a` is ACC as a proportion. The 95% point is an algebraic anchor: substituting `a=0.95` gives `P(D,0.95)=D` for positive, zero, and negative `D`. It is not empirically calibrated, a probability, or evidence that equal scores imply equal player ability. Freeze the Baka curves and LN tail handling, ACC eligibility threshold, segmentation rules, budgets, difficulty ordering, and fusion definition alongside this formula. A score-changing alternative receives a new protocol/module version; it never silently changes the baseline.

## Experiment order

### 1. Grouped chart/replay resampling

First quantify sensitivity to which observed material contributes. Define the baseline functional `S(D)` as the complete frozen pipeline on candidate data `D`. Resample chart clusters as the primary design, carrying every associated replay, fragment, and overlapping dimension together. Run replay-cluster resampling separately as a complementary sensitivity analysis; if trustworthy play-session IDs exist, a crossed chart-by-session design may additionally expose both sources of dependence. Do not resample fragments as independent observations.

For every replicate, restart from the full candidate pool and rerun the existing ACC eligibility gate, difficulty ordering, whole-fragment budget truncation, and fusion. Never bootstrap only the final Best List or score. Reuse invariant parsed/aligned/scored inputs where valid, but apply replicate weights before selection so the selected frontier and budget contents can change.

Report the baseline beside the resampling score distribution, coverage, difficulty cutoff, selected-chart/replay composition, and selection frequency. Call this a **conditional stability analysis**, not a confidence interval for true ability or future performance. State which grouping unit was resampled and what dependence it leaves unmodeled. Choose replication effort by reporting Monte Carlo stability of the displayed summaries; do not impose a universal replicate or cluster-count threshold.

### 2. Threshold sensitivity

Vary one declared eligibility or budget parameter at a time over a substantively justified, predeclared range, holding all other rules and inputs fixed. Rerun every downstream eligibility, ranking, truncation, and fusion step affected by that parameter. Compare score changes with changes in coverage, selected composition, cutoff difficulty, and dimension/window ordering. This diagnoses dependence on a chosen threshold; it does not identify a better threshold or permit retuning the production baseline from the same observations.

### 3. Split-half and time holdout

Assess repeatability using grouped splits, keeping all fragments from a replay together and controlling repeated charts when the question concerns generalization to unseen charts. Compare halves on matched dimensions and report score differences, rank/order agreement, selected-set overlap, and coverage. For temporal validation, use actual play-session time, train or calibrate only on earlier data, and evaluate on later held-out sessions; file timestamps are not a substitute for play time.

Split-half agreement supports repeatability only. A claim of predictive improvement requires a predeclared held-out outcome, such as later-session performance on comparable difficulty or performance on held-out charts. Avoid leakage from shared replays or charts across partitions when those are the intended unit of generalization.

### 4. Fusion calibration

Only after the preceding diagnostics, compare the frozen weighted fusion and joined recomputation with explicitly versioned candidate fusion functions. Calibrate candidate parameters on training groups only, then score the untouched grouped or temporal holdout. Use a predeclared primary predictive loss appropriate to the held-out outcome, and report paired loss differences plus dimension, duration-bucket, and miss-window regressions. Do not choose a fusion because it produces a larger score or a more appealing radar chart. If no independent predictive target is available, report descriptive stability only and do not claim improved accuracy.

### 5. Identifiable multi-player models

Consider IRT/Rasch or hierarchical models only when data contain multiple players and sufficiently shared, difficulty-anchored charts to identify player and item effects. For example, a Rasch response model

\[
\operatorname{logit}\Pr(Y_{pi}=1)=\theta_p-b_i
\]

is invariant to adding the same constant to every `\theta_p` and `b_i`; identification therefore requires a location constraint and a connected player–chart observation graph. Shared charts must link the players being compared. Repeated plays, ACC-based selection, overlapping tags, and within-replay observations require an explicit dependence and selection model; treating fragments as independent binary responses is not justified. The current selected ACC data alone do not identify a universal ability scale. Validate any model with held-out players/charts or future observations and parameter-recovery checks before considering a separately versioned research score.

No universal minimum number of players, charts, or observations is specified here: identifiability depends on graph connectivity, response variation, model structure, and the intended estimand. Report these diagnostics and uncertainty rather than declaring adequacy from an arbitrary count.

## Decision and rollback

Before each score-changing experiment, register its hypothesis, one primary held-out outcome and loss, a minimum practically meaningful improvement `δ`, and maximum acceptable regressions for important dimensions/windows. Promote only if the paired held-out improvement exceeds `δ` under the predeclared decision rule, regressions stay within their limits, and baseline invariants and reproducibility checks pass. If the data provide stability diagnostics but no independent outcome, do not promote a claim of greater accuracy. Otherwise retain `MVM-ABILITY-1.0.0` as the default.

Give every experiment a unique experiment ID and immutable protocol/module version linked to its parent version. Record the exact code revision or immutable source bundle, module IDs/versions/source identities, input scan and analysis IDs, data-format version, eligibility and parameter snapshot, fusion, grouping design, random seed, runtime environment, and output ID. Keep baseline and experiment results and caches separate; never overwrite the baseline. Rollback means selecting the preserved parent protocol, modules, and configuration and reopening its preserved result, not reconstructing an old algorithm from a checksum or rerunning it under changed inputs.
