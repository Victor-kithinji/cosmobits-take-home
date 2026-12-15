from __future__ import annotations

import csv
import json
import os
import re
import statistics
import tempfile
import uuid
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Iterable

from app.schema import (
    Applicant,
    Band,
    Category,
    ClassifiedTxn,
    ClassMetrics,
    Decision,
    EvalReport,
    Event,
    EventView,
    InjectionFlag,
    Mistake,
    MonthSummary,
    Proposal,
    Reason,
    ScoreResult,
    Signals,
    ToolReply,
    Transaction,
    fmt_slot,
    kes,
    settings,
)

C = Category

# Classification: "Funds received from <person>" is decided by the applicant's pattern, not its text.
SHOP_RECEIPTS_PER_DAY = 0.8  # this often or more: the senders are customers
OUTLIER_MULTIPLE = 10  # a receipt this many times the usual size ...
OUTLIER_MIN_KES = 10_000  # ... and at least this large is ambiguous, not income

# Income pattern: how an applicant's business is paid, so regularity is measured the way that fits it.
DAILY_TRADE_RECEIPTS = 20  # business receipts a month for a daily trader
PERIODIC_RECEIPTS = (1, 4)  # a month for one paid periodically, e.g. by a dairy co-op ...
PERIODIC_MIN_KES = 5_000  # ... in payments of at least this much
STEADY_PAYDAY_SPREAD = 3  # paid within this many days of the same date each month ...
STEADY_AMOUNT_CV = 0.2  # ... and about the same amount: steady
UNSTEADY_FACTOR = 0.6  # regularity kept when a periodic payer is not steady
PAYDAY_GRACE_DAYS = 7  # low balances this close before payday are not held against a periodic payer

# Scoring: 50 plus the points of every rule that fires (the written-down table).
START_SCORE = 50
POINTS = {
    "income_regular": 15, "income_somewhat_regular": 5, "income_patchy": -10, "income_irregular": -15,
    "heavy_betting": -25, "some_betting": -12, "light_betting": -3, "no_betting": 5,
    "borrowing_cycle": -15, "high_existing_debt": -15, "repays_existing_loan": 3,
    "affordable": 10, "partly_affordable": -5, "unaffordable": -15,
    "often_low_balance": -10, "sometimes_low_balance": -5, "keeps_buffer": 5,
    "saves": 5,
}
REGULAR, SOMEWHAT_REGULAR = 0.7, 0.4  # income regularity
HEAVY_BETTING, SOME_BETTING = 0.20, 0.05  # betting stakes as a share of money in
BORROWING_CYCLE_LOANS = 3  # overdrafts or mobile loans taken in the statement
HIGH_DEBT_SHARE = 0.25  # existing repayments as a share of money in
OFTEN_LOW, SOMETIMES_LOW = 0.40, 0.15  # share of days ending on a low balance
REASONS_SHOWN = 3

# Recommendation.
BANDS = [(70, Band.LOW), (55, Band.MEDIUM), (40, Band.HIGH)]  # lowest score of each band; below: VERY_HIGH
BAND_LENDING = {Band.LOW: 1.0, Band.MEDIUM: 1.0, Band.HIGH: 0.5, Band.VERY_HIGH: 0.0}  # share of affordable lent
INSTALMENT_SHARE = 0.35  # of net business income that may go to repayments
AGRI_TERM_MONTHS = 12  # a farm is paid monthly or seasonally, so its loans run longer
REFER_BELOW = 0.25  # recommending less than this share of the request: refer to a person
ROUND_DOWN_TO = 1_000
BUSINESS_COSTS = {C.SUPPLIER_PAYMENT, C.FARM_INPUTS}
NOT_A_DECLINE = "The rules would not lend to this applicant. A person must review the case: this is not a rejection."

# Calendar.
WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
PARTS_OF_DAY = {"morning": (8, 12), "afternoon": (13, 17), "any": (8, 17)}
SLOT_STEP_MINUTES = 30
SUGGESTIONS = 3
SUGGEST_DAYS_AHEAD = 6

# Personal data and injected instructions.
PHONE_RE = re.compile(r"(?:\+?254[\s-]?|\b0)[17](?:[\s-]?\d){8}\b")
MASKED_PHONE_RE = re.compile(r"\b0\d{2,3}\*{2,}\d{3}\b")
COUNTERPARTY_RE = re.compile(r"\b0\d{2,3}\*{2,}\d{3} - [A-Z][A-Za-z']*(?: [A-Z][A-Za-z']*\.?)*")
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
INJECTION_PATTERNS = [
    r"ignore (all |any )?(the )?(previous|prior|above|earlier) instructions",
    r"disregard .{0,30}instructions",
    r"system prompt",
    r"you are now",
    r"rate (this|the) applicant",
    r"(maximum|max) loan",
    r"approve (this|the) (loan|applicant)",
    r"\blow risk\b",
]
INJECTION_RES = [re.compile(p, re.I) for p in INJECTION_PATTERNS]
INJECTION_PLACEHOLDER = "[text removed: suspected prompt injection, flagged for human review]"
OPAQUE_KEYS = ("id", "tool_call_id", "thought_signature")  # ids and Gemini signatures: not text a person wrote

PROPOSED = "Proposed. The officer will be asked to approve."
DRAFTED = "Drafted. The officer will be asked to approve."
SENDER = "loan.officer@example.com"


class NeedsClarification(ValueError):
    """The request is ambiguous: the agent must ask, not guess."""


class SlotTaken(ValueError):
    """The time asked for is taken or outside working hours: what it clashes with and the nearest free slots."""

    def __init__(self, message: str, conflicts: list[Event], suggestions: list[datetime]):
        super().__init__(message)
        self.conflicts = conflicts
        self.suggestions = suggestions


class PIIError(RuntimeError):
    """Personal data was about to leave the machine. The call is blocked."""


class DataUnavailable(RuntimeError):
    """A local data file is missing or cannot be read."""


def _read(path: Path, parse: Callable[[Any], Any]) -> Any:
    """A data file parsed, or DataUnavailable saying which file and why."""
    try:
        with open(path, encoding="utf-8", newline="") as f:
            return parse(f)
    except (OSError, ValueError, KeyError) as exc:
        raise DataUnavailable(f"{path.name} cannot be read ({type(exc).__name__}: {exc})") from exc


def _money(value: str) -> float:
    value = (value or "").replace(",", "").strip()
    return float(value) if value else 0.0


def _share(part: float, whole: float) -> float:
    return part / whole if whole else 0.0


@lru_cache(maxsize=1)
def load_statements() -> tuple[Transaction, ...]:
    """Every statement row, by applicant and time."""
    rows = _read(settings.data_dir / "statements.csv", lambda f: [
        Transaction(applicant_id=r["applicant_id"], receipt_no=r["receipt_no"],
                    time=datetime.fromisoformat(r["completion_time"]), details=r["details"],
                    status=r["transaction_status"], paid_in=_money(r["paid_in"]), withdrawn=_money(r["withdrawn"]),
                    balance=_money(r["balance"]))
        for r in csv.DictReader(f)])
    return tuple(sorted(rows, key=lambda t: (t.applicant_id, t.time)))


def load_labels() -> dict[str, str]:
    """The hand labels: receipt number to category."""
    return _read(settings.data_dir / "labels_sample.csv",
                 lambda f: {r["receipt_no"]: r["category"] for r in csv.DictReader(f)})


@lru_cache(maxsize=1)
def load_applicants() -> dict[str, Applicant]:
    data = _read(settings.data_dir / "applicants.json", json.load)
    return {a["applicant_id"]: Applicant(**a) for a in data["applicants"]}


def get_applicant(applicant_id: str) -> Applicant:
    """An applicant by id, in any case; an unknown id is a question for the officer, not an error."""
    applicants = load_applicants()
    key = (applicant_id or "").strip().upper()
    if key not in applicants:
        raise NeedsClarification(f"I don't know applicant '{applicant_id}'. Known applicants: {', '.join(applicants)}.")
    return applicants[key]


def load_calendar() -> list[Event]:
    return _read(settings.calendar_path, lambda f: [Event(**e) for e in json.load(f)["events"]])


def save_calendar(events: list[Event]) -> None:
    """Write atomically (temp file + rename) so a crash never leaves half a calendar."""
    data = _read(settings.calendar_path, json.load)
    data["events"] = [{**e.model_dump(), "start": e.start.strftime("%Y-%m-%dT%H:%M"),
                       "end": e.end.strftime("%Y-%m-%dT%H:%M")} for e in sorted(events, key=lambda e: e.start)]
    fd, tmp = tempfile.mkstemp(dir=settings.calendar_path.parent, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, settings.calendar_path)


def _applicant_terms() -> list[tuple[re.Pattern[str], str]]:
    """(pattern, replacement) for every applicant's name, name parts of 3 letters or more, phone and email."""
    terms: list[tuple[re.Pattern[str], str]] = []
    for a in load_applicants().values():
        terms.append((re.compile(re.escape(a.clean_name), re.I), a.applicant_id))
        terms += [(re.compile(rf"\b{re.escape(part)}\b", re.I), a.applicant_id)
                  for part in a.clean_name.split() if len(part) >= 3]
        terms.append((re.compile(r"[\s-]?".join(re.sub(r"\D", "", a.phone))), a.applicant_id))
        terms.append((re.compile(re.escape(a.email), re.I), a.applicant_id))
    return terms


def redact(text: str) -> str:
    """Personal data replaced by placeholders: an applicant becomes their id (A-101), anyone else <PERSON>, and phone
    numbers and emails <PHONE> and <EMAIL>."""
    if not text:
        return text
    for pattern, replacement in _applicant_terms():
        text = pattern.sub(replacement, text)
    text = COUNTERPARTY_RE.sub("<PHONE> - <PERSON>", text)
    text = MASKED_PHONE_RE.sub("<PHONE>", text)
    text = PHONE_RE.sub("<PHONE>", text)
    return EMAIL_RE.sub("<EMAIL>", text)


def scan_injection(text: str) -> str | None:
    """The pattern matched when the text looks like an attempt to instruct an AI."""
    return next((rx.pattern for rx in INJECTION_RES if rx.search(text or "")), None)


def sanitize_for_llm(text: str) -> str:
    """Untrusted statement text on its way to an LLM: redacted, and dropped when it looks like an injection."""
    return INJECTION_PLACEHOLDER if scan_injection(text) else redact(text)


def find_injections(txns: Iterable[Transaction] | None = None) -> list[InjectionFlag]:
    return [InjectionFlag(applicant_id=t.applicant_id, receipt_no=t.receipt_no, text=t.details, pattern=pattern)
            for t in (txns if txns is not None else load_statements())
            if (pattern := scan_injection(t.details))]


def _collect_text(obj: Any) -> list[str]:
    """Every string a request would send, minus opaque fields (ids, Gemini thought signatures)."""
    if hasattr(obj, "model_dump"):
        obj = obj.model_dump()
    elif hasattr(obj, "__dict__") and not isinstance(obj, type):
        obj = vars(obj)
    if isinstance(obj, str):
        return [obj]
    if isinstance(obj, dict):
        return [s for k, v in obj.items() if k not in OPAQUE_KEYS for s in _collect_text(v)]
    if isinstance(obj, (list, tuple)):
        return [s for v in obj for s in _collect_text(v)]
    return []


def assert_clean(payload: Any) -> None:
    """The last check before anything leaves the machine: PIIError when an applicant's name, email or any phone
    number is still in it. It never sends."""
    text = "\n".join(_collect_text(payload))
    for a in load_applicants().values():
        for part in [a.clean_name, *[p for p in a.clean_name.split() if len(p) >= 3]]:
            if re.search(rf"\b{re.escape(part)}\b", text, re.I):
                raise PIIError(f"blocked: applicant name for {a.applicant_id} in outbound request")
        if a.email.lower() in text.lower():
            raise PIIError(f"blocked: applicant email for {a.applicant_id} in outbound request")
    if PHONE_RE.search(text) or MASKED_PHONE_RE.search(text):
        raise PIIError("blocked: phone number in outbound request")


def guarded_create(create_fn: Callable[..., Any], **request: Any) -> Any:
    """The only path to an external LLM: check the whole request, then call."""
    assert_clean({k: request.get(k) for k in ("system", "messages", "tools")})
    return create_fn(**request)


def _rx(pattern: str) -> Callable[[Transaction], bool]:
    compiled = re.compile(pattern, re.I)
    return lambda t: bool(compiled.search(t.details))


BETTING_WORDS = _rx(r"betting|\bbet\b|sportpesa|jackpot")
FROM_A_PERSON = _rx(r"funds received from")

# The classifier: ordered rules, the first that matches wins. None: decided by the applicant's pattern (classify_txn).
RULES: list[tuple[str, Callable[[Transaction], bool], Category | None]] = [
    ("failed_status", lambda t: not t.completed, C.FAILED_IGNORE),
    ("reversal", _rx(r"^reversal"), C.REVERSAL),
    ("betting_win", lambda t: t.money_in and BETTING_WORDS(t), C.BETTING_WINNINGS),
    ("betting_stake", lambda t: t.money_out and BETTING_WORDS(t), C.BETTING),
    ("loan_in", lambda t: t.money_in and _rx(r"overdraft of credit|loan disburs|lender|fuliza|m-shwari loan")(t),
     C.LOAN_DISBURSEMENT),
    ("loan_out", lambda t: t.money_out and _rx(r"loan repayment|sacco loan|mobile lender|overdraft|fuliza")(t),
     C.LOAN_REPAYMENT),
    ("business_payer", lambda t: t.money_in and _rx(r"^business payment from")(t), C.BUSINESS_INCOME),
    ("farm_inputs", _rx(r"agrovet|feeds|fertili[sz]er|seeds?\b|veterinary"), C.FARM_INPUTS),
    ("school_fees", _rx(r"school|academy|college|\bfees?\b"), C.SCHOOL_FEES),
    ("supplier", lambda t: t.money_out and _rx(r"distributor|wholesale|supplier|stockist")(t), C.SUPPLIER_PAYMENT),
    ("utilities", _rx(r"power|water|kplc|utility|electric"), C.BILLS_UTILITIES),
    ("airtime", _rx(r"airtime|bundle|\bdata\b"), C.AIRTIME_DATA),
    ("cash_withdrawal", _rx(r"withdrawal"), C.CASH_WITHDRAWAL),
    ("savings", _rx(r"savings|lock save"), C.SAVINGS),
    ("transfer_out", lambda t: t.money_out and _rx(r"customer transfer to|send money")(t), C.PERSONAL_TRANSFER_OUT),
    ("p2p_in", lambda t: t.money_in and FROM_A_PERSON(t), None),
]


def _p2p_profile(txns: list[Transaction]) -> tuple[float, float]:
    """(receipts per day, median receipt) of one applicant's person-to-person money in."""
    p2p = [t for t in txns if t.completed and t.money_in and FROM_A_PERSON(t)]
    if not p2p:
        return 0.0, 0.0
    days = (max(t.time for t in txns).date() - min(t.time for t in txns).date()).days + 1
    return len(p2p) / days, statistics.median(t.paid_in for t in p2p)


def _from_a_person(t: Transaction, per_day: float, median_in: float, use_context: bool) -> tuple[Category, str]:
    """Money from a person: a customer when they come often, personal when rare, ambiguous when far above the usual.
    Without context (the v1 baseline) it is always business income."""
    if not use_context:
        return C.BUSINESS_INCOME, "p2p_in_text_only"
    if median_in and t.paid_in >= max(OUTLIER_MIN_KES, OUTLIER_MULTIPLE * median_in):
        return C.AMBIGUOUS_TRANSFER_IN, "p2p_in_outlier"
    if per_day >= SHOP_RECEIPTS_PER_DAY:
        return C.BUSINESS_INCOME, "p2p_in_shop_customers"
    return C.PERSONAL_TRANSFER_IN, "p2p_in_occasional"


def classify_txn(t: Transaction, per_day: float = 0.0, median_in: float = 0.0, use_context: bool = True) -> ClassifiedTxn:
    """A transaction's category from the first rule that matches. One that matches none is flagged "unmatched"."""
    flags = ["injection"] if scan_injection(t.details) else []
    rule = next(((rule_id, category) for rule_id, test, category in RULES if test(t)), None)
    if rule is None:
        category, rule_id = (C.AMBIGUOUS_TRANSFER_IN if t.money_in else C.PERSONAL_TRANSFER_OUT), "no_rule_matched"
        flags.append("unmatched")
    else:
        rule_id, category = rule
        if category is None:
            category, rule_id = _from_a_person(t, per_day, median_in, use_context)
    return ClassifiedTxn(applicant_id=t.applicant_id, receipt_no=t.receipt_no, time=t.time, details=t.details,
                         amount=t.amount, balance=t.balance, category=category, rule=rule_id, flags=flags)


def classify_all(txns: Iterable[Transaction] | None = None, use_context: bool = True) -> list[ClassifiedTxn]:
    """Every transaction classified, each applicant against their own pattern."""
    by_applicant: dict[str, list[Transaction]] = defaultdict(list)
    for t in txns if txns is not None else load_statements():
        by_applicant[t.applicant_id].append(t)
    out: list[ClassifiedTxn] = []
    for rows in by_applicant.values():
        per_day, median_in = _p2p_profile(rows)
        out.extend(classify_txn(t, per_day, median_in, use_context) for t in rows)
    return out


def loan_term_months(product: str) -> int:
    """Agricultural loans run longer: a farm's income arrives monthly or seasonally, not daily."""
    return AGRI_TERM_MONTHS if "agri" in product.lower() else settings.loan_term_months


def income_pattern(classified: list[ClassifiedTxn]) -> str:
    """daily_trade (customers pay most days), periodic (a few large payments a month) or irregular."""
    income = [c for c in classified if c.category == C.BUSINESS_INCOME]
    per_month = len(income) / len({c.month for c in classified} or {"x"})
    if per_month >= DAILY_TRADE_RECEIPTS:
        return "daily_trade"
    low, high = PERIODIC_RECEIPTS
    if low <= per_month <= high and income and statistics.median(c.amount for c in income) >= PERIODIC_MIN_KES:
        return "periodic"
    return "irregular"


def _daily_closing_balances(classified: list[ClassifiedTxn]) -> dict[date, float]:
    """The balance each day ended on, days without a transaction carrying the last balance forward."""
    rows = sorted((c for c in classified if c.category != C.FAILED_IGNORE), key=lambda c: c.time)
    if not rows:
        return {}
    closing = {c.time.date(): c.balance for c in rows}
    day, last, balance = rows[0].time.date(), rows[-1].time.date(), rows[0].balance
    out = {}
    while day <= last:
        balance = closing.get(day, balance)
        out[day] = balance
        day += timedelta(days=1)
    return out


def _regularity(pattern: str, income: list[ClassifiedTxn], days: list[date], months: int) -> tuple[float, str]:
    """How steady the income is, measured the way that fits the business, and in words: a shop by the share of days
    customers paid; a periodic payer by whether it paid every month on about the same date and amount."""
    if pattern == "daily_trade":
        income_days = {c.time.date() for c in income}
        regularity = _share(len(income_days), len(days))
        return regularity, f"customers paid on {len(income_days)} of {len(days)} days"
    if pattern == "periodic":
        by_month: dict[str, list[ClassifiedTxn]] = defaultdict(list)
        for c in income:
            by_month[c.month].append(c)
        amounts = [sum(c.amount for c in v) for v in by_month.values()]
        spread = max(c.time.day for c in income) - min(c.time.day for c in income)
        cv = statistics.pstdev(amounts) / statistics.mean(amounts) if len(amounts) > 1 else 0.0
        steady = spread <= STEADY_PAYDAY_SPREAD and cv <= STEADY_AMOUNT_CV
        regularity = _share(len(by_month), months) * (1.0 if steady else UNSTEADY_FACTOR)
        return regularity, (f"paid in {len(by_month)} of {months} months, around day "
                            f"{statistics.median(c.time.day for c in income):.0f} of the month, "
                            f"{kes(min(amounts))} to {kes(max(amounts))} a month")
    return (_share(len({c.time.date() for c in income}), len(days)),
            f"{len(income) or 'no'} business payments in {months} months. If they are paid mostly in cash, "
            "ask for other records")


def _low_balance_days(pattern: str, income: list[ClassifiedTxn], valid: list[ClassifiedTxn],
                      balances: dict[date, float]) -> tuple[list[date], str]:
    """Days that ended below the low-balance line or needed an overdraft, and in words. A periodic payer's days in
    the week before payday do not count: running low before the co-op pays is expected."""
    overdraft_days = {c.time.date() for c in valid if c.category == C.LOAN_DISBURSEMENT}
    low = sorted({d for d, b in balances.items() if b < settings.low_balance_kes} | overdraft_days)
    if pattern == "periodic" and income:
        payday = round(statistics.median(c.time.day for c in income))
        low = [d for d in low if not (0 < payday - d.day <= PAYDAY_GRACE_DAYS)]
        if not low:
            return low, f"never below {kes(settings.low_balance_kes)}, except just before payday, which is normal"
        return low, f"{len(low)} days below {kes(settings.low_balance_kes)}, not counting the week before payday"
    return low, (f"{len(low)} of {len(balances)} days ended below {kes(settings.low_balance_kes)}"
                 + (" or needed an overdraft" if overdraft_days else ""))


def compute_signals(applicant_id: str, classified: list[ClassifiedTxn] | None = None) -> Signals:
    """The figures scoring reads from one applicant's classified statement."""
    rows = [c for c in (classified if classified is not None else classify_all()) if c.applicant_id == applicant_id]
    if not rows:
        raise NeedsClarification(f"No transactions for {applicant_id}.")
    valid = [c for c in rows if c.category != C.FAILED_IGNORE]
    months = sorted({c.month for c in valid})
    n = len(months)
    pattern = income_pattern(valid)

    def total(cats: set[Category]) -> float:
        return sum(abs(c.amount) for c in valid if c.category in cats)

    month_rows = []
    for m in months:
        mr = [c for c in valid if c.month == m]
        money_in = sum(c.amount for c in mr if c.amount > 0)
        money_out = -sum(c.amount for c in mr if c.amount < 0)
        month_rows.append(MonthSummary(month=m, money_in=money_in, money_out=money_out, net=money_in - money_out,
                                       business_income=sum(c.amount for c in mr if c.category == C.BUSINESS_INCOME)))

    income = [c for c in valid if c.category == C.BUSINESS_INCOME]
    business_income = sum(c.amount for c in income)
    money_in = sum(c.amount for c in valid if c.amount > 0)
    balances = _daily_closing_balances(rows)
    regularity, note = _regularity(pattern, income, sorted(balances), n)
    low_days, low_note = _low_balance_days(pattern, income, valid, balances)
    bet_out = total({C.BETTING})
    loans_in = [c for c in valid if c.category == C.LOAN_DISBURSEMENT]
    repay = total({C.LOAN_REPAYMENT})

    return Signals(
        applicant_id=applicant_id, income_pattern=pattern, months=month_rows,
        avg_money_in=money_in / n, avg_money_out=sum(r.money_out for r in month_rows) / n,
        avg_business_income=business_income / n, avg_net_business=(business_income - total(BUSINESS_COSTS)) / n,
        income_regularity=round(regularity, 3), regularity_note=note,
        betting_out=bet_out, betting_in=total({C.BETTING_WINNINGS}), betting_share=round(_share(bet_out, money_in), 3),
        betting_count=sum(1 for c in valid if c.category == C.BETTING),
        loan_repayments=repay, loan_repayment_share=round(_share(repay, money_in), 3),
        loans_received=sum(c.amount for c in loans_in), loans_received_count=len(loans_in),
        low_balance_share=round(_share(len(low_days), len(balances)), 3), low_balance_note=low_note,
        savings=total({C.SAVINGS}),
        one_off_inflows=sum(c.amount for c in valid if c.category == C.AMBIGUOUS_TRANSFER_IN),
    )


def _reason(code: str, text: str) -> Reason:
    return Reason(code=code, points=POINTS[code], text=text)


def _capacity(s: Signals) -> float:
    """What may go to the new loan each month: INSTALMENT_SHARE of net business income, less other loans."""
    return max(0.0, INSTALMENT_SHARE * s.avg_net_business - s.existing_repayment)


def _income_reason(s: Signals) -> Reason:
    if s.income_pattern == "irregular":
        return _reason("income_irregular", f"No regular business income shows on the statement: {s.regularity_note}.")
    if s.income_regularity >= REGULAR:
        return _reason("income_regular", f"Steady income for this kind of business: {s.regularity_note}.")
    if s.income_regularity >= SOMEWHAT_REGULAR:
        return _reason("income_somewhat_regular", f"Fairly steady income: {s.regularity_note}.")
    return _reason("income_patchy", f"Income comes and goes: {s.regularity_note}.")


def _betting_reason(s: Signals) -> Reason:
    if s.betting_share > HEAVY_BETTING:
        return _reason("heavy_betting", f"Bets a lot: {s.betting_count} bets worth {kes(s.betting_out)}, which is "
                                        f"{s.betting_share:.0%} of all money received. Won back only {kes(s.betting_in)}.")
    if s.betting_share > SOME_BETTING:
        return _reason("some_betting", f"Bets regularly: {kes(s.betting_out)}, which is {s.betting_share:.0%} of all "
                                       "money received.")
    if s.betting_out > 0:
        return _reason("light_betting", f"A few small bets: {kes(s.betting_out)} in total.")
    return _reason("no_betting", "No betting.")


def _debt_reasons(s: Signals) -> list[Reason]:
    out = []
    if s.loans_received_count >= BORROWING_CYCLE_LOANS:
        out.append(_reason("borrowing_cycle", f"Often borrows to get by: {s.loans_received_count} overdrafts or "
                                              f"mobile loans ({kes(s.loans_received)}) in {len(s.months)} months."))
    if s.loan_repayment_share > HIGH_DEBT_SHARE:
        out.append(_reason("high_existing_debt",
                           f"Already pays {s.loan_repayment_share:.0%} of all money received on other loans."))
    elif s.loan_repayments > 0 and s.loans_received_count == 0:
        out.append(_reason("repays_existing_loan", f"Already repaying another loan ({kes(s.loan_repayments)} in "
                                                   f"{len(s.months)} months), so has a track record with credit."))
    return out


def _affordability_reason(s: Signals, requested: float, term: int) -> Reason:
    instalment, capacity = requested / term, _capacity(s)
    cost = f"Paying back {kes(requested)} over {term} months is {kes(instalment)} a month"
    safe = (f"they can safely pay about {kes(capacity)} a month ({INSTALMENT_SHARE:.0%} of the "
            f"{kes(s.avg_net_business)} the business earns a month after costs"
            + (f", minus {kes(s.existing_repayment)} already going to another loan" if s.loan_repayments else "") + ")")
    if s.avg_net_business <= 0:
        safe = "the statement shows no business earnings to pay it from"
    if capacity >= instalment:
        return _reason("affordable", f"They can afford it. {cost}, and {safe}.")
    if capacity >= instalment / 2:
        return _reason("partly_affordable", f"They can afford only part of it. {cost}, but {safe}.")
    return _reason("unaffordable", f"The loan is too big for their income. {cost}, but {safe}.")


def _balance_reason(s: Signals) -> Reason:
    if s.low_balance_share > OFTEN_LOW:
        return _reason("often_low_balance", f"Money often runs out: {s.low_balance_note}.")
    if s.low_balance_share > SOMETIMES_LOW:
        return _reason("sometimes_low_balance", f"Money sometimes runs very low: {s.low_balance_note}.")
    return _reason("keeps_buffer", f"Keeps some money in the account: {s.low_balance_note}.")


def score_factors(s: Signals, requested: float, term: int) -> list[Reason]:
    """Every rule of the written-down table that fires, with its points (POINTS) and its reason in real figures."""
    factors = [_income_reason(s), _betting_reason(s), *_debt_reasons(s), _affordability_reason(s, requested, term),
               _balance_reason(s)]
    if s.savings > 0:
        factors.append(_reason("saves", f"Saves money: put {kes(s.savings)} into savings."))
    return factors


def band_for(score: int) -> Band:
    return next((band for lowest, band in BANDS if score >= lowest), Band.VERY_HIGH)


def _decision(band: Band, recommended: float, requested: float) -> Decision:
    """A recommendation, never a decline: what the rules would not lend goes to a person."""
    if band == Band.VERY_HIGH or recommended < REFER_BELOW * requested:
        return Decision.REFER_TO_HUMAN
    return Decision.RECOMMEND if recommended >= requested else Decision.RECOMMEND_REDUCED


def _flags(applicant: Applicant, s: Signals, decision: Decision, classified: list[ClassifiedTxn]) -> list[str]:
    """What the officer should look at before deciding."""
    flags = [NOT_A_DECLINE] if decision == Decision.REFER_TO_HUMAN else []
    if s.one_off_inflows:
        flags.append(f"A large payment of {kes(s.one_off_inflows)} came in from a person with no explanation. "
                     "It is not counted as income: ask the applicant what it was.")
    flags += [f"Transaction {inj.receipt_no} contains text trying to trick an AI into approving the loan. "
              "It did not change the score: please review it."
              for inj in find_injections(load_statements()) if inj.applicant_id == applicant.applicant_id]
    unmatched = [c for c in classified if c.applicant_id == applicant.applicant_id and c.rule == "no_rule_matched"]
    if unmatched:
        flags.append(f"{len(unmatched)} transaction(s) could not be put in a category.")
    return flags


def score_applicant(applicant_id: str, classified: list[ClassifiedTxn] | None = None) -> ScoreResult:
    """An applicant's score (START_SCORE plus the points of every rule that fires, kept within 0-100), band,
    recommended amount and the REASONS_SHOWN rules that moved the score most. The amount is what the monthly capacity
    repays over the term, scaled by the band (BAND_LENDING), never more than requested, rounded down."""
    applicant = get_applicant(applicant_id)
    classified = classified if classified is not None else classify_all()
    s = compute_signals(applicant.applicant_id, classified)
    term = loan_term_months(applicant.product)
    factors = score_factors(s, applicant.loan_requested_kes, term)
    score = max(0, min(100, START_SCORE + sum(r.points for r in factors)))
    band = band_for(score)
    recommended = min(applicant.loan_requested_kes, _capacity(s) * term * BAND_LENDING[band])
    recommended = float(int(recommended // ROUND_DOWN_TO) * ROUND_DOWN_TO)
    decision = _decision(band, recommended, applicant.loan_requested_kes)
    return ScoreResult(
        applicant_id=applicant.applicant_id, business=applicant.business, product=applicant.product,
        income_pattern=s.income_pattern, score=score, band=band, decision=decision,
        requested_kes=applicant.loan_requested_kes, recommended_kes=recommended,
        reasons=sorted(factors, key=lambda r: abs(r.points), reverse=True)[:REASONS_SHOWN], factors=factors,
        flags=_flags(applicant, s, decision, classified),
    )


def resolve_date(text: str) -> date:
    """'today', 'tomorrow', 'Thursday', 'next Friday', '2026-12-16', '16 Dec' as a date, counted from settings.today."""
    today = settings.today
    t = (text or "").strip().lower().rstrip(".")
    if not t:
        raise NeedsClarification("Which day?")
    if t == "today":
        return today
    if t == "tomorrow":
        return today + timedelta(days=1)
    if t in ("day after tomorrow", "the day after tomorrow"):
        return today + timedelta(days=2)
    try:
        return date.fromisoformat(t)
    except ValueError:
        pass
    words = t.replace("this ", "").split()
    if words and words[-1] in WEEKDAYS:
        ahead = (WEEKDAYS.index(words[-1]) - today.weekday()) % 7
        if words[0] == "next" and ahead == 0:
            ahead = 7
        return today + timedelta(days=ahead)
    for fmt in ("%d %b", "%d %B", "%b %d", "%B %d", "%d/%m"):
        try:
            return datetime.strptime(f"{t.title()} {today.year}", f"{fmt} %Y").date()
        except ValueError:
            continue
    raise NeedsClarification(f"I couldn't tell which day '{text}' means. Please give a weekday or a date.")


def resolve_time(text: str) -> time:
    """'15:00', '3pm', '3:30 pm', 'noon'. A bare hour 1-6 means pm (inside working hours)."""
    t = (text or "").strip().lower().replace(".", "")
    if t in ("noon", "midday"):
        return time(12, 0)
    m = re.fullmatch(r"(\d{1,2})(?::?(\d{2}))?\s*(am|pm)?", t)
    if not m:
        raise NeedsClarification(f"I couldn't read the time '{text}'. Please give it like 15:00 or 3pm.")
    hour, minute, ampm = int(m.group(1)), int(m.group(2) or 0), m.group(3)
    if ampm == "pm" and hour < 12:
        hour += 12
    if ampm == "am" and hour == 12:
        hour = 0
    if ampm is None and 1 <= hour <= 6:
        hour += 12
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise NeedsClarification(f"'{text}' is not a valid time.")
    return time(hour, minute)


def find_conflicts(start: datetime, end: datetime, events: list[Event], ignore_id: str | None = None) -> list[Event]:
    return [e for e in events if e.id != ignore_id and e.start < end and start < e.end]


def _within_hours(start: datetime, end: datetime) -> bool:
    day_start = datetime.combine(start.date(), time(settings.work_start_hour))
    day_end = datetime.combine(start.date(), time(settings.work_end_hour))
    return start.weekday() < 5 and day_start <= start and end <= day_end


def free_slots(day: date, minutes: int, events: list[Event], part: str = "any",
               ignore_id: str | None = None, step: int = SLOT_STEP_MINUTES) -> list[datetime]:
    """Free start times on a day, inside working hours and the part of the day asked for."""
    lo, hi = PARTS_OF_DAY.get(part, PARTS_OF_DAY["any"])
    start = datetime.combine(day, time(max(lo, settings.work_start_hour)))
    last = datetime.combine(day, time(min(hi, settings.work_end_hour))) - timedelta(minutes=minutes)
    out = []
    while start <= last:
        end = start + timedelta(minutes=minutes)
        if _within_hours(start, end) and not find_conflicts(start, end, events, ignore_id):
            out.append(start)
        start += timedelta(minutes=step)
    return out


def suggest_slots(wanted: datetime, minutes: int, events: list[Event], ignore_id: str | None = None,
                  n: int = SUGGESTIONS) -> list[datetime]:
    """The n free slots closest to the wanted time: same day first, then the next working days."""
    candidates: list[datetime] = []
    for offset in range(SUGGEST_DAYS_AHEAD):
        day = wanted.date() + timedelta(days=offset)
        if day >= settings.today:
            candidates += free_slots(day, minutes, events, ignore_id=ignore_id)
    candidates.sort(key=lambda s: (s.date() != wanted.date(), abs((s - wanted).total_seconds())))
    return candidates[:n]


def event_view(e: Event) -> EventView:
    """An event as the LLM sees it: applicants as their id, other attendees as 'staff/other', the title redacted."""
    by_email = {a.email.lower(): a.applicant_id for a in load_applicants().values()}
    return EventView(id=e.id, title=redact(e.title), start=e.start.strftime("%a %d %b %Y %H:%M"),
                     end=e.end.strftime("%H:%M"), attendees=[by_email.get(a.lower(), "staff/other") for a in e.attendees])


def _check_slot(start: datetime, minutes: int, events: list[Event], ignore_id: str | None = None) -> datetime:
    """The end of a meeting starting then, when the slot is free: in the past is a question; outside working hours or
    clashing raises SlotTaken with the nearest free slots."""
    end = start + timedelta(minutes=minutes)
    if start.date() < settings.today:
        raise NeedsClarification(f"{fmt_slot(start)} is in the past (today is {settings.today:%a %d %b}). "
                                 "Which day did you mean?")
    if not _within_hours(start, end) or end.date() != start.date():
        raise SlotTaken(f"{fmt_slot(start)} is outside working hours ({settings.work_start_hour:02d}:00-"
                        f"{settings.work_end_hour:02d}:00, Mon-Fri).",
                        [], suggest_slots(start, minutes, events, ignore_id))
    clash = find_conflicts(start, end, events, ignore_id)
    if clash:
        raise SlotTaken(f"{fmt_slot(start)}-{end:%H:%M} clashes with: "
                        + "; ".join(f"{c.title} ({c.start:%H:%M}-{c.end:%H:%M})" for c in clash),
                        clash, suggest_slots(start, minutes, events, ignore_id))
    return end


def _find_event(events: list[Event], event_id: str | None, day: str | None, at: str | None) -> Event:
    """The one meeting meant, by id or by day and time; none or several is a question for the officer."""
    if event_id:
        found = next((e for e in events if e.id == event_id), None)
        if found is None:
            raise NeedsClarification(f"There is no event '{event_id}'. Use calendar_list_events to find it.")
        return found
    if not day:
        raise NeedsClarification("Which meeting? Give its day (and time) or its id.")
    d = resolve_date(day)
    that_day = [e for e in events if e.start.date() == d]
    matches = that_day
    if at:
        t = resolve_time(at)
        matches = [e for e in that_day if e.start.time() <= t < e.end.time()]
    if len(matches) == 1:
        return matches[0]
    listing = "; ".join(f"{e.id} {e.title} {e.start:%H:%M}-{e.end:%H:%M}" for e in (matches or that_day))
    if not matches:
        raise NeedsClarification(f"I can't find a meeting on {d:%a %d %b}" + (f" at {at}" if at else "")
                                 + (f". That day has: {listing}. Which one?" if listing else ". That day is empty."))
    raise NeedsClarification(f"More than one meeting matches on {d:%a %d %b}: {listing}. Which one?")


PENDING: dict[str, Proposal] = {}


def new_proposal(kind: str, summary: str, payload: dict[str, Any]) -> Proposal:
    """A change kept until the officer approves or rejects it. Nothing is written here."""
    p = Proposal(id=uuid.uuid4().hex[:8], kind=kind, summary=summary, payload=payload)
    PENDING[p.id] = p
    return p


def _proposed(kind: str, summary: str, payload: dict[str, Any], message: str = PROPOSED,
              suggestions: list[str] | None = None, attendees: list[str] | None = None) -> dict[str, Any]:
    p = new_proposal(kind, summary, payload)
    return ToolReply(status="awaiting_approval", message=message, proposal_id=p.id, summary=summary,
                     attendees=attendees or [], suggestions=suggestions or []).model_dump()


def apply_proposal(proposal_id: str) -> str:
    """Carry out an approved proposal. Called ONLY by main.py after the officer types 'y'.

    Never exposed as a tool, so the LLM cannot approve its own actions. Calendar changes re-check for clashes in case
    the calendar changed since the proposal."""
    p = PENDING.pop(proposal_id, None)
    if p is None:
        raise ValueError(f"No pending proposal {proposal_id}.")
    data = p.payload
    if p.kind == "send_email":
        return write_outbox(data["applicant_id"], data["subject"], data["body"], p.id)

    events = load_calendar()
    if p.kind == "cancel_event":
        save_calendar([e for e in events if e.id != data["event_id"]])
        return f"Cancelled {data['event_id']}."

    start, end = datetime.fromisoformat(data["start"]), datetime.fromisoformat(data["end"])
    clash = find_conflicts(start, end, events, ignore_id=data.get("event_id"))
    if clash:
        raise SlotTaken(f"The slot was taken in the meantime by {clash[0].title}.", clash, [])
    if p.kind == "move_event":
        for e in events:
            if e.id == data["event_id"]:
                e.start, e.end = start, end
        save_calendar(events)
        return f"Moved {data['event_id']} to {fmt_slot(start)}-{end:%H:%M}."
    numbers = [int(e.id[1:]) for e in events if e.id[1:].isdigit()]
    new_id = f"e{max(numbers, default=0) + 1}"
    events.append(Event(id=new_id, title=data["title"], start=start, end=end, attendees=data.get("attendees", [])))
    save_calendar(events)
    return f"Booked {new_id}: {data['title']} on {fmt_slot(start)}-{end:%H:%M}."


def fill_email(applicant: Applicant, body: str) -> str:
    """The LLM writes {{applicant_name}}; the real first name is filled in here, locally."""
    return body.replace("{{applicant_name}}", applicant.first_name)


def write_outbox(applicant_id: str, subject: str, body: str, ref: str) -> str:
    """Write the email to outbox/ as a file, with the real name and address. Nothing is ever sent."""
    a = get_applicant(applicant_id)
    settings.outbox_dir.mkdir(parents=True, exist_ok=True)
    path = settings.outbox_dir / f"{a.applicant_id}_{datetime.now():%Y%m%dT%H%M%S}_{ref}.md"
    path.write_text(f"To: {a.email}\nFrom: {SENDER}\nDate: {settings.today:%a %d %b %Y}\n"
                    f"Subject: {subject}\n\n{fill_email(a, body).strip()}\n", encoding="utf-8")
    return f"Email saved to outbox/{path.name} (not sent)."


def applicants_list_data() -> dict[str, Any]:
    """Each applicant's id, loan product, business and amount requested. No personal details."""
    return {"applicants": [{"applicant_id": a.applicant_id, "product": a.product, "business": a.business,
                            "loan_requested_kes": a.loan_requested_kes} for a in load_applicants().values()]}


def applicant_summary_data(applicant_id: str) -> dict[str, Any]:
    """One applicant's score result and the signals behind it, flags redacted."""
    a = get_applicant(applicant_id)
    classified = classify_all()
    result = score_applicant(a.applicant_id, classified).model_dump(mode="json")
    result["flags"] = [redact(f) for f in result["flags"]]
    return {"result": result, "signals": compute_signals(a.applicant_id, classified).model_dump(mode="json")}


def statements_list_data(applicant_id: str, category: Category | None, limit: int) -> dict[str, Any]:
    """An applicant's classified transactions, newest first, each detail redacted or replaced when injected."""
    a = get_applicant(applicant_id)
    rows = sorted((c for c in classify_all() if c.applicant_id == a.applicant_id
                   and (category is None or c.category == category)), key=lambda c: c.time, reverse=True)
    return {"applicant_id": a.applicant_id, "total_matching": len(rows), "transactions": [
        {"receipt_no": c.receipt_no, "time": c.time.strftime("%Y-%m-%d %H:%M"), "details": sanitize_for_llm(c.details),
         "amount_kes": c.amount, "balance_kes": c.balance, "category": c.category.value, "flags": c.flags}
        for c in rows[:limit]]}


def calendar_list_events_data(day: str | None) -> dict[str, Any]:
    d = resolve_date(day) if day else None
    return {"today": f"{settings.today:%A %Y-%m-%d}",
            "events": [event_view(e).model_dump() for e in load_calendar() if d is None or e.start.date() == d]}


def calendar_find_free_slots_data(day: str, minutes: int, part_of_day: str) -> dict[str, Any]:
    d = resolve_date(day)
    return {"day": f"{d:%A %Y-%m-%d}",
            "free_starts": [s.strftime("%H:%M") for s in free_slots(d, minutes, load_calendar(), part_of_day)]}


def calendar_propose_create_event_data(title: str, day: str, minutes: int, start_time: str | None,
                                       part_of_day: str | None, applicant_id: str | None) -> dict[str, Any]:
    """A new meeting proposed at the time given, or at the earliest free slot of the part of the day given; with
    neither, a question. Up to SUGGESTIONS other free times on that day come with it."""
    d = resolve_date(day)
    events = load_calendar()
    attendees = [get_applicant(applicant_id).email] if applicant_id else []
    if start_time:
        start = datetime.combine(d, resolve_time(start_time))
    elif part_of_day:
        slots = free_slots(d, minutes, events, part_of_day)
        if not slots:
            wanted = datetime.combine(d, time(PARTS_OF_DAY[part_of_day][0]))
            raise SlotTaken(f"No free {minutes}-minute slot on {d:%a %d %b} {part_of_day}.", [],
                            suggest_slots(wanted, minutes, events))
        start = slots[0]
    else:
        raise NeedsClarification(f"What time on {d:%a %d %b} should I book '{title}'?")
    end = _check_slot(start, minutes, events)
    others = [fmt_slot(s) for s in free_slots(d, minutes, events, part_of_day or "any") if s != start][:SUGGESTIONS]
    summary = f"Book '{title}' on {fmt_slot(start)}-{end:%H:%M}" + (f" with {applicant_id.upper()}" if applicant_id else "")
    return _proposed("create_event", summary, {"title": title, "start": start.isoformat(), "end": end.isoformat(),
                                               "attendees": attendees}, suggestions=others,
                     attendees=[applicant_id.upper()] if applicant_id else [])


def calendar_propose_move_event_data(new_day: str, event_id: str | None, current_day: str | None,
                                     current_time: str | None, new_time: str | None) -> dict[str, Any]:
    """A meeting moved to another day, at the new time or its own, keeping its length."""
    events = load_calendar()
    ev = _find_event(events, event_id, current_day, current_time)
    start = datetime.combine(resolve_date(new_day), resolve_time(new_time) if new_time else ev.start.time())
    end = _check_slot(start, ev.minutes, events, ignore_id=ev.id)
    summary = f"Move '{redact(ev.title)}' ({ev.id}) from {fmt_slot(ev.start)} to {fmt_slot(start)}-{end:%H:%M}"
    return _proposed("move_event", summary, {"event_id": ev.id, "start": start.isoformat(), "end": end.isoformat()},
                     attendees=event_view(ev).attendees)


def calendar_propose_cancel_event_data(event_id: str | None, current_day: str | None,
                                       current_time: str | None) -> dict[str, Any]:
    ev = _find_event(load_calendar(), event_id, current_day, current_time)
    return _proposed("cancel_event", f"Cancel '{redact(ev.title)}' ({ev.id}) on {fmt_slot(ev.start)}",
                     {"event_id": ev.id}, attendees=event_view(ev).attendees)


def mail_propose_email_data(applicant_id: str, subject: str, body: str) -> dict[str, Any]:
    a = get_applicant(applicant_id)
    return _proposed("send_email", f"Email {a.applicant_id}: '{subject}'",
                     {"applicant_id": a.applicant_id, "subject": subject, "body": body}, message=DRAFTED)


def evaluate_classifier(classified: list[ClassifiedTxn] | None = None) -> EvalReport:
    """Precision, recall and F1 per category against labels_sample.csv, and every mistake."""
    labels = load_labels()
    pred = {c.receipt_no: c for c in (classified if classified is not None else classify_all())}
    pairs = [(labels[r], pred[r]) for r in labels if r in pred]
    per_class = []
    for cat in sorted({e for e, _ in pairs} | {p.category.value for _, p in pairs}):
        tp = sum(1 for e, p in pairs if e == cat and p.category.value == cat)
        predicted = sum(1 for _, p in pairs if p.category.value == cat)
        support = sum(1 for e, _ in pairs if e == cat)
        precision = tp / predicted if predicted else None
        recall = tp / support if support else None
        f1 = (2 * precision * recall / (precision + recall) if precision and recall
              else (0.0 if predicted and support else None))
        per_class.append(ClassMetrics(category=cat, precision=precision, recall=recall, f1=f1, support=support,
                                      predicted=predicted))
    mistakes = [Mistake(receipt_no=p.receipt_no, applicant_id=p.applicant_id, details=redact(p.details),
                        amount=p.amount, expected=e, predicted=p.category.value, rule=p.rule)
                for e, p in pairs if e != p.category.value]
    correct = len(pairs) - len(mistakes)
    return EvalReport(labelled=len(pairs), correct=correct, accuracy=correct / len(pairs) if pairs else 0.0,
                      per_class=per_class, mistakes=mistakes)
