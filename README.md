# PECCAVI-TEXT: Content-adaptive, attack-aware LLM watermarking

## Executive summary

This repository experiments with PECCAVI, a watermarking method for LLM-generated text. It aims to make text detectable as AI-generated even after paraphrasing, while preserving quality.

The LLM itself is not fine-tuned. The backbone stays frozen. The experiment learns a small watermark policy: the watermark strength theta, and optionally a four-feature content-adaptive policy. At generation time, the model's next-token distribution is reweighted using a secret-keyed watermark score. The run then measures detection, quality, and robustness against attacks and compares PECCAVI with KGW, SIR, DiPmark, and SynthID-Text.

The core claim is:

> Choose watermark strength using a reward that balances watermark retention, text quality, and survival after attacks, and optionally adapt strength to the prompt content.

## Repository map

    main.py                         CLI and experiment dispatcher
    configs/experiments.yaml        LLaMA profiles, ablations, baselines
    configs/experiments_mistral.yaml Mistral profiles
    backbone/                       model loading and ordinary generation
    peccavi/                        watermark generators and policy learning
    eval/watermark.py               shared train/evaluate/attack pipeline
    eval/                           metrics, comparison, diagnostics, plots
    datasets/                       CSV prompt sources
    scripts/                        multi-run drivers and parameter sweeps

Important modules:

- **Praeco**: loads and samples prompts from the datasets.
- **Auctor**: PECCAVI generation and secret-keyed watermark scoring.
- **Scriba**: paraphrases and attacks.
- **Custos**: standard PECCAVI/hash-style detection.
- **Magister**: REINFORCE-style learning of watermark strength.
- **eval/watermark.py**: the main experiment loop.

## End-to-end flow

    YAML profile
      -> load LLaMA/TinyLlama/Mistral backbone
      -> Praeco samples a prompt
      -> Auctor generates watermarked text token by token
      -> Scriba creates paraphrases/attacks
      -> compute watermark, quality, and survival reward
      -> Magister updates theta and optionally w
      -> repeat for generations rounds
      -> save checkpoint
      -> generate clean and watermarked evaluation sets
      -> detect, attack, score quality, write JSON

### 1. Configuration and backbone

main.py selects a named profile from configs/experiments.yaml (or the Mistral config). The profile controls the backbone, watermark mode, theta parameters, number of training rounds, sample counts, reward weights, attack settings, and generation length.

The default research backbone is Llama-2-7B-chat in 4-bit mode. test_quick_tiny uses TinyLlama to validate the pipeline on smaller hardware; it is not a paper result.

### 2. Prompt sampling

Praeco reads all CSV files under datasets/. It uses a column named experiment or experiments; non-empty values become prompts.

Training samples a source dataset uniformly, then a prompt within that source. Evaluation builds a balanced batch across sources. This avoids one larger dataset dominating the content-adaptation analysis. The checked-in data includes Gutenberg, C4 multilingual, arXiv, and Arctic sources. If no usable data is found, a small built-in prompt bank is used.

### 3. Watermarked generation

For standard PECCAVI, Auctor performs online autoregressive watermarking:

1. Get the backbone logits for the next token.
2. Take a top-K candidate tournament (normally tournament_k=16).
3. Compute a secret-keyed score g(token, context) for each candidate.
4. Bias candidates according to theta.
5. Sample the next token and continue.

Conceptually:

    p_w(token) proportional to p_LM(token) * exp(2 * theta * g(token, context, secret))

This is not post-processing. The text is generated under the watermarked distribution from the first token onward. The secret key makes the detector's token statistic reproducible.

### 4. Paraphrase-based reward

Scriba uses three attack families:

- WordNet lexical substitution;
- MarianMT English -> French -> English back-translation;
- local-LLM paraphrasing with rewrite prompts.

The effective watermark score S_eff is the average normalized detector score over generated variants. Optimizing this score asks the policy to preserve signal after meaning-preserving changes, not only in the original text.

The reward implemented in peccavi/magister.py is:

    r = lambda_wm * S_eff
      + nu_quality * Q
      - mu_ppl * max(0, PPL_ratio - 1)
      + rho_survival * Survival_after_attack

- S_eff: paraphrase-averaged watermark signal.
- Q: quality score; it uses perplexity-style quality and, when available, BERTScore against an unwatermarked reference generation.
- PPL_ratio: watermarked perplexity divided by baseline perplexity for the same prompt.
- Survival_after_attack: a sigmoid-transformed detector score after back-translation or another configured training attack.

The main peccavi profile uses lambda_wm=0.6, nu_quality=0.4, and no PPL/survival term. Attack-aware profiles set rho_survival=0.2; profiles with mu_ppl=0.1 explicitly penalize quality cost.

### 5. What is trained

Magister scores each training generation but performs one averaged REINFORCE-style policy update per complete 10,000-sample minibatch. Production runs do not apply an incomplete batch, so a run must produce 10,000 training examples before its first policy update. It does not update LLM weights and does not backpropagate through discrete generation.

For each generated sample it:

1. Computes the composite reward.
2. Estimates a centered policy-gradient proxy, approximately sum(g - 0.5).
3. Computes an advantage by subtracting a recent reward baseline.
4. Updates the strength:

    theta <- clip(theta + alpha * gradient * advantage, theta_min, theta_max)

Default values are theta_init=2.0, alpha=0.05, theta_min=0.5, and theta_max=5.0.

If adaptive_theta: true, the policy extracts:

    token_entropy, length_norm, vocabulary_diversity, average_token_length_norm

Then:

    theta(context) = clip(theta_base + w dot features, theta_min, theta_max)

The four-element w vector is learned with the same REINFORCE advantage and clipped to [-3, 3]. This tests whether creative/high-entropy prompts can receive stronger watermarking while factual/code-like prompts receive gentler watermarking.

### 6. Training and evaluation phases

Inside run_peccavi() there are two phases.

**Training:** repeat generations times. Sample prompt, generate watermarked text, make paraphrases/attacks, and compute a reward. Samples accumulate in a minibatch of 10,000; then theta and possibly w are updated once using the averaged policy signal. The production config sets `allow_partial_batch: false`, so fewer than 10,000 examples produce no policy update.

**Evaluation:** sample n_eval_samples balanced prompts. For every prompt generate:

- an ordinary unwatermarked baseline;
- a watermarked output using the learned or fixed policy.

The detector scores both groups. The watermarked outputs are then attacked with lexical substitution, syntactic/back-translation, and LM paraphrasing. The code records thresholded survival and continuous attack AUC.

Checkpoints are saved before evaluation:

- standard PECCAVI: results/theta_checkpoint.json;
- PECCAVI-DF: results/alpha_checkpoint.json;
- SIR transform model: results/sir_transform_model.pt when first trained.

## Metrics and how to interpret them

| Metric | Meaning | Desired direction / target |
|---|---|---|
| auc_roc | Separation between clean and watermarked evaluation scores over all thresholds | Higher; profile target >= 0.90 |
| tpr_at_1fpr | True positive rate at a strict 1% false-positive point | Higher; table target >= 0.80 |
| false_positive_rate | Clean baseline texts incorrectly detected at the operating z threshold, normally z >= 4 | Lower; table target <= 0.05 |
| effective_score_final / S_eff | Final paraphrase-averaged normalized watermark signal | Higher |
| avg_retention_rate | Fraction of generated variants still detected | Higher; pass flag >= 0.85 |
| attack_survival | Fraction of attacked outputs detected at the default z threshold | Higher; reported for lexical, syntactic, and LM attacks |
| attack_survival_by_threshold | Survival at z = 1.5, 2.0, 2.5, 3.0, 3.5, 4.0 | Shows exactly where robustness breaks down |
| attack_auc | Continuous separation of clean baselines from attacked watermarked text | Higher |
| attack_tpr_at_1fpr | TPR at 1% FPR after each attack | Higher |
| ppl_ratio | Oracle PPL(watermarked) / PPL(baseline) | Near 1.0; some profiles target <= 1.10 |
| avg_readability | Flesch Reading Ease mapped to 1-5 | Higher; profile pass flag normally >= 3.0 |
| theta_final | Final learned base strength; stores alpha for PECCAVI-DF | Diagnostic, not automatically better when higher |
| effective_score_improvement_pct | Change in S_eff from first to last training round | Higher, but noisy |
| theta_by_quartile | Mean context-specific theta in entropy quartiles Q1-Q4 and their spread | Evidence for content adaptation |

Key caveats:

- AUC is clean detection, not attack robustness.
- Attack survival is threshold-dependent; always state the z threshold.
- PPL uses at most 50 examples and the fixed Llama-2-13B oracle in eval/quality.py, not the generating model.
- Readability is secondary; perplexity is the literature-comparable quality metric.
- Actual attack count is min(n_attack_samples, n_eval_samples).

## Experiment families

### Main PECCAVI

- peccavi: 150 training generations, 500 eval samples; main full run.
- peccavi_attack_aware: adds survival to the training reward.
- peccavi_high_nu: increases quality weight to show the quality/detection tradeoff.
- peccavi_distortion_free: learns DiPmark alpha instead of PECCAVI theta.
- eval_only_peccavi: generations=0; evaluates a supplied learned theta.

### Ablations

- ablation_fixed_theta: no policy learning; tests whether learning helps.
- ablation_no_quality: sets quality weight to zero; tests quality-aware learning.
- ablation_no_watermark: no watermark; detector should be near chance AUC about 0.50.

### Baselines

- KGW: fixed green-list watermark with delta and gamma.
- SIR: semantic watermark using an embedding/transform network.
- DiPmark: distribution-preserving alpha-reweighting.
- SynthID-Text: tournament-based watermarking.

The baseline modes use the same evaluation structure where possible: same prompt sources, clean-vs-watermarked comparison, quality evaluation, attacks, and JSON summary fields. Each generator supplies its own compatible z-score detector.

### Sweeps

- scripts/peccavi_theta_sweep.py: fixed theta values, no learning.
- scripts/kgw_gamma_delta_sweep.py: 3x3 KGW gamma/delta grid.
- scripts/pareto_sweep.py: KGW/SIR strength sweep plus learned PECCAVI point.
- eval/survival_analysis.py: survival-versus-threshold table from saved z-scores.
- eval/confidence_intervals.py: multi-seed aggregation.
- eval/plot_theta_entropy.py: entropy versus learned theta plot.

## Actual outputs

For:

    python main.py --mode train --config-file configs/experiments.yaml --profile peccavi --output results/peccavi.json --seed 42

the key artifacts are:

    results/peccavi.json             summary, history, metrics, attack curves
    results/theta_checkpoint.json    learned theta and adaptive w, when enabled
    aiisc.log                        detailed runtime log

The result JSON includes training history, final scores, attack z-scores, attack survival, PPL/readability, adaptive-policy fields, and pass/fail flags. Normal runs omit raw text to keep files manageable. Use --save-details for diagnostic baseline runs; then eval_samples_diag and attack_samples_diag include texts and z-scores.

Benchmark mode also writes:

    results/benchmark_results.json   benchmark summary
    results/detailed_results.json    detailed prompt/output records

Comparison/sweep commands can create:

    results/comparison_table.json
    results/pareto_data.json
    results/pareto_curve.png
    results/pareto_curve.pdf
    results/peccavi_theta_sweep_summary.json
    results/kgw_sweep_summary.json
    figures/theta_entropy.pdf and .png

The JSON files are the source of truth for tables. Figures are derived from them.

## How to run

Smoke test on a small model:

    python main.py --mode train --config-file configs/experiments.yaml --profile test_quick_tiny --output results/test_quick_tiny.json --seed 42

Main PECCAVI run:

    python main.py --mode train --config-file configs/experiments.yaml --profile peccavi --output results/peccavi.json --seed 42

Standard comparison set:

    python scripts/run_ablations.py

Three seeds:

    MULTI_SEED=1 python scripts/run_ablations.py
    python eval/compare.py results/*_seed42.json results/*_seed123.json results/*_seed7.json

Direct baselines:

    python main.py --mode kgw --profile kgw_baseline --output results/kgw_baseline.json
    python main.py --mode sir --profile sir_baseline --output results/sir_baseline.json
    python main.py --mode dipmark --profile dipmark_baseline --output results/dipmark_baseline.json
    python main.py --mode synthid --profile synthid_baseline --output results/synthid_baseline.json

Single-prompt demo:

    python main.py --mode infer --prompt "Explain the importance of AI safety."

This prints ordinary text, PECCAVI-watermarked text, and its detector z-score.

## Suggested presentation narrative

1. **Problem:** a watermark must be detectable, preserve quality, and survive paraphrasing.
2. **Method:** frozen LLM plus secret-keyed token sampling and learned strength.
3. **Training:** each round generates text, paraphrases it, computes the composite reward, and updates only theta/w.
4. **Evaluation:** compare clean baseline with watermarked text, then attack the watermarked text.
5. **Metrics:** AUC, TPR@1% FPR, FPR at the operating threshold, PPL ratio, readability, and attack survival.
6. **Ablations:** fixed theta tests learning; no-quality tests the quality term; no-watermark tests detector chance behavior.
7. **Tradeoff:** stronger watermarking often improves detection but can cost quality; the policy searches for a better point and can adapt by content.

Do not call this LLM fine-tuning. The backbone is frozen; only a low-dimensional sampling policy is learned. Do not compare attack-survival values without matching generation length, attack count, threshold, and seed. Profiles intentionally differ between smoke tests, ablations, and matched long runs.

## Limitations

- The default 7B/13B and MarianMT models are resource-heavy.
- Tiny/quick profiles validate the pipeline, not final scientific claims.
- The REINFORCE gradient is a documented centered proxy, not exact backpropagation through discrete generation.
- SIR may train and cache a transform model on its first run.
- Results are stochastic; use multi-seed aggregation before strong claims.
- Always report profile name, generation length, sample counts, reward weights, and seed with a result.

## Takeaway

PECCAVI is a frozen-LLM watermarking system that learns when and how strongly to bias token sampling by rewarding watermark retention and text quality, then tests whether that signal remains detectable after realistic paraphrasing attacks.


## Production runner

The production path uses one YAML file: configs/production.yaml. It defines model aliases, experiments, seeds, batch size, output location, retries, and resume behavior. To switch models, change an experiment's model value from llama to mistral or tinyllama.

List the expanded jobs without loading a model:

    python scripts/run_pipeline.py --config configs/production.yaml --list

Validate expansion and output paths:

    python scripts/run_pipeline.py --config configs/production.yaml --dry-run --run-id demo

Run or resume the configured jobs:

    python scripts/run_pipeline.py --config configs/production.yaml --run-id peccavi_main --resume

Each job gets an isolated directory under runs/<run_id>/experiments/, including its resolved config, status, log, summary, and checkpoints. The runner writes atomic checkpoint files after completed policy minibatches and resumes from the latest compatible checkpoint after interruption. A lock prevents two runners from operating on the same run simultaneously.

The configured PECCAVI training runs use generations: 10000 and batch_size: 10000, so they perform exactly one complete policy minibatch. Shorter runs do not update the policy unless `allow_partial_batch: true` is explicitly selected for an exploratory run.

