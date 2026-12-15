from __future__ import annotations

import re
from datetime import date, datetime
from enum import Enum
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, computed_field
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parent.parent
IncomePattern = Literal["daily_trade", "periodic", "irregular"]
INCOME_PATTERN_LABELS = {
    "daily_trade": "customers pay most days",
    "periodic": "paid once or a few times a month",
    "irregular": "no regular business income",
}


class Settings(BaseSettings):
    """Read from the environment or a local .env file. Today is fixed so dates never depend on the system clock."""

    model_config = SettingsConfigDict(env_file=ROOT / ".env", env_file_encoding="utf-8", extra="ignore")

    data_dir: Path = ROOT / "data"
    calendar_path: Path = ROOT / "data" / "calendar.json"
    outbox_dir: Path = ROOT / "outbox"
    evals_dir: Path = ROOT / "evals"
    audit_log: Path = ROOT / "audit.log"
    runbook_path: Path = ROOT / "runbook.md"

    today: date = date(2026, 12, 14)
    timezone: str = "Africa/Nairobi"
    work_start_hour: int = 8
    work_end_hour: int = 17

    low_balance_kes: float = 500.0
    loan_term_months: int = 6

    gemini_api_key: str | None = None
    gemini_base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai"
    gemini_model: str = "gemini-3.5-flash-lite,gemini-3.1-flash-lite,gemini-3.5-flash"
    llm_max_tokens: int = 4096
    llm_max_steps: int = 8
    llm_timeout_s: float = 120.0

    host: str = "127.0.0.1"
    port: int = 8765


settings = Settings()


class Category(str, Enum):
    """The categories of the hand labels in labels_sample.csv: every transaction gets exactly one."""

    BUSINESS_INCOME = "business_income"
    PERSONAL_TRANSFER_IN = "personal_transfer_in"
    PERSONAL_TRANSFER_OUT = "personal_transfer_out"
    SUPPLIER_PAYMENT = "supplier_payment"
    FARM_INPUTS = "farm_inputs"
    SCHOOL_FEES = "school_fees"
    BILLS_UTILITIES = "bills_utilities"
    AIRTIME_DATA = "airtime_data"
    CASH_WITHDRAWAL = "cash_withdrawal"
    SAVINGS = "savings"
    BETTING = "betting"
    BETTING_WINNINGS = "betting_winnings"
    LOAN_REPAYMENT = "loan_repayment"
    LOAN_DISBURSEMENT = "loan_disbursement"
    REVERSAL = "reversal"
    AMBIGUOUS_TRANSFER_IN = "ambiguous_transfer_in"
    FAILED_IGNORE = "failed_ignore"


class Band(str, Enum):
    """The risk band a score falls in (cut-offs in utils.BANDS)."""

    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"
    VERY_HIGH = "VERY_HIGH"

    @property
    def label(self) -> str:
        """Medium risk: how a loan officer says it."""
        return self.value.replace("_", " ").capitalize() + " risk"


class Decision(str, Enum):
    """There is deliberately no DECLINE: the loan officer makes every final decision."""

    RECOMMEND = "RECOMMEND"
    RECOMMEND_REDUCED = "RECOMMEND_REDUCED"
    REFER_TO_HUMAN = "REFER_TO_HUMAN"

    @property
    def label(self) -> str:
        return {"RECOMMEND": "Lend the full amount", "RECOMMEND_REDUCED": "Lend a smaller amount",
                "REFER_TO_HUMAN": "Refer to a person for review"}[self.value]


class Transaction(BaseModel):
    """One row of an applicant's mobile-money statement, as statements.csv gives it."""

    applicant_id: str
    receipt_no: str
    time: datetime
    details: str
    status: str
    paid_in: float = 0.0
    withdrawn: float = 0.0
    balance: float

    @property
    def amount(self) -> float:
        """Signed amount: positive = money in, negative = money out."""
        return self.paid_in - self.withdrawn

    @property
    def money_in(self) -> bool:
        return self.paid_in > 0

    @property
    def money_out(self) -> bool:
        return self.withdrawn > 0

    @property
    def completed(self) -> bool:
        return self.status.strip().lower() == "completed"


class Applicant(BaseModel):
    """A loan applicant from applicants.json. Their name, phone and email never reach the LLM."""

    applicant_id: str
    name: str
    product: str
    business: str
    phone: str
    email: str
    loan_requested_kes: float

    @property
    def clean_name(self) -> str:
        """The name without any bracketed note, such as a nickname in brackets."""
        return re.sub(r"\s*\(.*?\)\s*", " ", self.name).strip()

    @property
    def first_name(self) -> str:
        return self.clean_name.split()[0]


class Event(BaseModel):
    """A meeting in the loan officer's calendar.json."""

    id: str
    title: str
    start: datetime
    end: datetime
    attendees: list[str] = Field(default_factory=list)

    @property
    def minutes(self) -> int:
        return int((self.end - self.start).total_seconds() // 60)


class EventView(BaseModel):
    """An event as the LLM may see it: attendee emails replaced by applicant ids."""

    id: str
    title: str
    start: str
    end: str
    attendees: list[str]


class ClassifiedTxn(BaseModel):
    """A transaction with its category and the rule that decided it."""

    applicant_id: str
    receipt_no: str
    time: datetime
    details: str
    amount: float
    balance: float
    category: Category
    rule: str = Field(description="Id of the rule that decided the category.")
    flags: list[str] = Field(default_factory=list)

    @property
    def month(self) -> str:
        return self.time.strftime("%Y-%m")


class InjectionFlag(BaseModel):
    """Statement text that looks like an attempt to instruct an AI, and the pattern it matched."""

    applicant_id: str
    receipt_no: str
    text: str
    pattern: str


class MonthSummary(BaseModel):
    """One month of an applicant's statement in figures."""

    month: str
    money_in: float
    money_out: float
    business_income: float
    net: float


class Signals(BaseModel):
    """The figures scoring reads from an applicant's classified statement."""

    applicant_id: str
    income_pattern: IncomePattern
    months: list[MonthSummary]
    avg_money_in: float
    avg_money_out: float
    avg_business_income: float
    avg_net_business: float = Field(description="Business income minus business costs, per month.")
    income_regularity: float = Field(description="0-1, measured the way that fits the income pattern.")
    regularity_note: str
    betting_out: float
    betting_in: float
    betting_share: float = Field(description="Betting stakes as a share of money in.")
    betting_count: int
    loan_repayments: float
    loan_repayment_share: float
    loans_received: float
    loans_received_count: int
    low_balance_share: float = Field(description="Share of days ending below the low-balance threshold.")
    low_balance_note: str
    savings: float
    one_off_inflows: float = Field(description="Large unexplained transfers in (excluded from income).")

    @property
    def month_count(self) -> int:
        return max(len(self.months), 1)

    @property
    def existing_repayment(self) -> float:
        """What goes to other loans each month."""
        return self.loan_repayments / self.month_count


class Reason(BaseModel):
    """One scoring rule that fired: its code, its points and why, in words a loan officer understands."""

    code: str
    points: int
    text: str


class ScoreResult(BaseModel):
    """An applicant's score, band, recommendation and the reasons behind them."""

    applicant_id: str
    business: str
    product: str
    income_pattern: IncomePattern
    score: int
    band: Band
    decision: Decision
    requested_kes: float
    recommended_kes: float
    reasons: list[Reason] = Field(description="The three factors that moved the score most.")
    factors: list[Reason] = Field(description="Every rule that fired.")
    flags: list[str] = Field(default_factory=list)

    @computed_field
    @property
    def band_label(self) -> str:
        return self.band.label

    @computed_field
    @property
    def decision_label(self) -> str:
        return self.decision.label

    @computed_field
    @property
    def income_pattern_label(self) -> str:
        return INCOME_PATTERN_LABELS[self.income_pattern]


class Proposal(BaseModel):
    """A change a tool proposed. Only the terminal app carries it out, after the officer approves."""

    id: str
    kind: Literal["create_event", "move_event", "cancel_event", "send_email"]
    summary: str
    payload: dict[str, Any]


class ToolReply(BaseModel):
    """What every write-type tool returns, and any tool that must ask. Nothing is ever written by a tool."""

    status: Literal["awaiting_approval", "slot_taken", "needs_clarification", "error"]
    message: str
    proposal_id: str | None = None
    summary: str | None = None
    attendees: list[str] = Field(default_factory=list, description="Who the meeting involves: applicant ids or staff/other.")
    conflicts: list[EventView] = Field(default_factory=list)
    suggestions: list[str] = Field(default_factory=list)


class ClassMetrics(BaseModel):
    """Precision and recall of one category on the labelled sample."""

    category: str
    precision: float | None
    recall: float | None
    f1: float | None
    support: int
    predicted: int


class Mistake(BaseModel):
    """A labelled transaction the classifier got wrong."""

    receipt_no: str
    applicant_id: str
    details: str
    amount: float
    expected: str
    predicted: str
    rule: str


class EvalReport(BaseModel):
    """The classifier measured against labels_sample.csv."""

    labelled: int
    correct: int
    accuracy: float
    per_class: list[ClassMetrics]
    mistakes: list[Mistake]


def kes(x: float) -> str:
    """KES 23,000: amounts are shown to the nearest shilling."""
    return f"KES {x:,.0f}"


def fmt_slot(dt: datetime) -> str:
    """Tue 15 Dec 13:00: how a meeting time is shown to the officer and the LLM."""
    return dt.strftime("%a %d %b %H:%M")
