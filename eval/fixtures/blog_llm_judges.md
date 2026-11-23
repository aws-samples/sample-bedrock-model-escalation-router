# Using LLMs as Judges: What Works and What Doesn't

*Synthetic evaluation document — invented content.*

Teams building generative AI products increasingly use a second model to grade the output of
the first. This pattern, often called "LLM-as-a-judge," promises fast, cheap evaluation at a
scale human reviewers cannot match.

## Why teams use it

Human evaluation is slow and expensive. A judge model can score thousands of responses per
hour for a fraction of the cost. It is especially useful for regression testing: when a prompt
or model changes, the judge flags answers that got worse.

## Where it works well

- **Relative comparisons.** Judges are more reliable when asked "which of these two answers is
  better?" than when asked for an absolute score.
- **Rubric-based checks.** A clear rubric (completeness, accuracy, tone) reduces variance.
- **Format and policy checks.** Detecting missing sections or disallowed content is easy.

## Where it struggles

- **Exact facts and numbers.** Judges often accept confident but wrong figures.
- **Self-preference.** A judge from the same model family tends to favor its own style.
- **Long inputs.** Accuracy drops when the material to verify is long.

## Two practical use cases

1. **Customer support quality.** A retailer grades 50,000 support replies a week against a
   five-point rubric and routes the lowest-scoring 2% to human reviewers.
2. **Model routing.** A router answers with a cheap model first and escalates to a stronger
   model only when a judge scores the answer below a threshold.

## Recommendations

Use a judge from a different model family than the generator, give it a written rubric,
require a short rationale with each score, and periodically calibrate it against human labels.
