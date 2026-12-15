# Note: decisions, what didn't work, next week

## Main decisions

1. **Rules decide; the LLM only talks.** Classification, scoring, amounts and calendar checks are plain, tested Python, so every score can be explained line by line and the planted prompt injection has no path to a number. The LLM turns the officer's words into tool calls and writes the replies. Part 1 is rules-only and costs nothing.
2. **Approval is enforced in code, not in the prompt.** Tools can only propose. The function that makes a change is not a tool: the terminal calls it after the officer types "y", and it checks for clashes again first.
3. **The same text can mean different things.** "Funds received from <person>" is a customer for a shop but usually family for a farmer paid by a co-op, so the classifier uses each applicant's payment pattern. Regularity is also measured to fit: days paid for a shop, on-time monthly payments for a farmer.
4. **Applicants' personal data stays on the machine.** Tools return ids and placeholders, the officer's messages are redacted, and a final check blocks any request containing an applicant's name, phone or email.
5. **There is no decline path.** The weakest result is "refer to a human", with reasons.

## Results

| Applicant | Score | Band | Amount (KES) | Main limit |
|---|---:|---|---|---|
| A-101 (shop) | 57 | MEDIUM | 23k of 60k | Nets about 11k a month after stock |
| A-102 (dairy farmer) | 63 | MEDIUM | 28k of 90k | Already repays 6.5k a month to a SACCO |
| A-103 (hawker) | 0 | VERY_HIGH | Refer to a human | 38% of money in goes to betting; 10 overdrafts |

**Classifier:** text-only rules got 93.3% on the 60 labels; pattern-based rules get 100%. That 100% is optimistic: I wrote the rules while looking at the labels, and several categories have only 1-2 examples.

## What didn't work, or is weak

- **Text-only rules** got 4 of 60 wrong, all person-to-person receipts. That led to the pattern-based rules.
- **A-103's receipts are probably misclassified.** Their KES 2-7k receipts look like customers, but the rules call them personal. Counting them all as income does not change the result.
- **The scoring thresholds are judgement.** There is no repayment history to calibrate them against.
- **Shops look less profitable than they are,** because cash sales never appear on the statement.
- **The chat uses Gemini's free tier,** which has rate limits and may use prompts for training. That is why personal data is removed first.

## With another week

1. Label 200-300 more transactions and keep a held-out set for an honest accuracy figure.
2. Calibrate the scoring against repayment outcomes, or have loan officers review it, and check fairness across business types.
3. Run the chat on a local model (Ollama), so no statement text leaves the network.
4. Add an LLM fallback for transactions no rule matches, using redacted text only and tagged for audit.
5. Extend the audit log, which records tool calls and proposals, to include approvals and rejections.
6. Let officers override a category, and feed the corrections back into the labels.
