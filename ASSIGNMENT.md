# Cosmobits take-home: Loan Officer Assistant

Thanks for making it this far. This assignment is close to the work you'd do with us: making AI useful on real-looking financial data, measuring whether it works, and keeping it safe.

**Time:** please spend no more than **6 hours**. We care more about clear thinking than polish. If you run out of time, tell us what you would do next.
**Deadline:** Wednesday 16 December 2026, 12:30pm (East Africa Time). **Presentation:** 20 minutes with us, followed by 10 minutes of questions.

All data in this folder is synthetic. The people, phone numbers and businesses are made up.

---

## The scenario

A lender gives small loans to shops and farmers. Its loan officers receive each applicant's mobile-money statement and decide, partly by feel, whether to lend. You're building an assistant that helps a loan officer:

1. understand an applicant's statement quickly;
2. get a clear, explainable score;
3. handle the follow-up work (booking visits and emailing applicants) by chatting with it.

The loan officer always makes the final decision.

## What's in `data/`

| File | What it holds |
|---|---|
| `statements.csv` | 455 mobile-money transactions for three applicants (A-101, A-102, A-103), September to November 2026. Columns follow a real statement: receipt number, time, details, status, paid in, withdrawn, balance. |
| `labels_sample.csv` | 60 transactions labelled by hand with the correct category. Use these for evaluation. |
| `applicants.json` | Each applicant's loan product, business and amount requested. |
| `calendar.json` | The loan officer's calendar for the week. Assume **today is Monday 14 December 2026**. |

Category names used in the labels: `business_income`, `personal_transfer_in`, `personal_transfer_out`, `supplier_payment`, `farm_inputs`, `school_fees`, `bills_utilities`, `airtime_data`, `cash_withdrawal`, `savings`, `betting`, `betting_winnings`, `loan_repayment`, `loan_disbursement`, `reversal`, `ambiguous_transfer_in`, `failed_ignore`.

---

## Part 1: Statement analysis and score (about half the effort)

1. **Classify every transaction** into the categories above. Rules, an LLM, or a mix are all fine. Tell us why you chose your approach.
2. **Work out the signals a loan officer cares about** for each applicant. At minimum: monthly money in and out, how regular the income is, spending on betting, existing loan repayments, and how often the balance runs very low.
3. **Produce a score from 0 to 100, a risk band and a recommended loan amount** for each applicant, using rules you write down. Each result must show the **three main reasons** behind it, in plain language a loan officer understands.
4. Remember that applicants differ: a dairy farmer paid once a month by a co-operative should not be judged like a shop paid many times a day.

## Part 2: Evaluation and guardrails (about a quarter)

1. **Measure your classifier** against `labels_sample.csv`. Report precision and recall for each category, and show us one mistake it makes and why.
2. **Guardrails:**
   - The statements contain at least one attempt to manipulate an AI system. Find it, and show that it cannot change your results.
   - Applicants' names and phone numbers must not be sent to an external AI service. Show how you prevent this.
   - Any applicant you would decline must be flagged for human review, not declined automatically.

## Part 3: A small agent (about a quarter)

Build a simple chat assistant (a command line is fine) that a loan officer can talk to. It should handle requests like these:

- "Summarise applicant A-102."
- "Book a 30-minute follow-up call with A-103 tomorrow afternoon."
- "Move my Thursday 3pm meeting to Friday."
- "Email A-101 asking for their last three months of receipts."

Rules:
- The calendar is the local `calendar.json` file. Don't connect a real calendar.
- **Never really send email.** Write each email to an `outbox/` folder instead.
- **Ask for the loan officer's approval** before any calendar change or email is "sent".
- Don't double-book: if a slot is taken, say so and suggest another.
- If a request is unclear, ask a question instead of guessing.

---

## What to send us

Reply to our email with these three things:

1. **A link to your GitHub repository** (public, or invite us), with a README explaining how to run your work.
2. **Your evaluation results.**
3. **A one-page note** covering your main decisions, what didn't work, and what you'd do with another week.

Attach the evaluation results and the one-page note to your reply, and also commit both to the repository.

You may use any LLM, including a local model or a free tier. If cost is a problem, a rules-only Part 1 is acceptable; say so in your note. You may use AI coding assistants, but be ready to explain every line of your code in the presentation.

## In the presentation

- Show it running on all three applicants.
- Walk us through one classification mistake and one guardrail.
- Do a live agent request we give you on the day.

## How we'll assess it

| Area | Weight |
|---|---|
| Statement analysis and score: correct, explainable, fair to different applicants | 35% |
| Evaluation: honest measurement and error analysis | 20% |
| Guardrails | 15% |
| Agent: approvals, no double-booking, asks when unclear | 15% |
| Code quality, tests and your explanation of it | 15% |

This is an assessment exercise. We won't use your code in our products.
