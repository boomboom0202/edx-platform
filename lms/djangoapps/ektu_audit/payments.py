"""
Course payments for the staff log, read from the Halyk ePay module (halyk_payments).

The module keeps one row per checkout attempt and, once the bank has answered, the bank's last
message about it. There is no separate event table, so the history of a payment is told from the
moments the row records: when the checkout was opened, when the bank answered, when the payment
was confirmed and when the row last changed.
"""
from django.apps import apps
from django.db.models import Q
from django.http import Http404
from django.utils.translation import gettext as _

# What the log calls each state. "unfinished" and "awaiting" are both still "pending" in the
# module: the first never heard back from the bank (the learner left the payment page), the
# second has an answer that is not final yet.
UNFINISHED = "unfinished"
AWAITING = "awaiting"
PAID = "paid"
FAILED = "failed"
CANCELLED = "cancelled"
REFUNDED = "refunded"
STATES = (PAID, REFUNDED, AWAITING, FAILED, CANCELLED, UNFINISHED)

# Fields of the bank's message worth showing, in this order. Everything else stays out of the
# page: the callback secret, the card token, the terminal, the raw IP address and its coordinates.
BANK_FIELDS = (
    "dateTime", "code", "reason", "reasonCode", "amount", "currency", "cardMask", "cardType",
    "issuer", "issuerBankCountry", "secure", "approvalCode", "reference", "name", "email", "phone",
    "ipCountry", "ipCity",
)


def available():
    return apps.is_installed("halyk_payments")


def models():
    """The module's Payment model and statuses; 404 on a site without the module."""
    if not available():
        raise Http404
    from halyk_payments.models import Payment, PaymentStatus  # pylint: disable=import-outside-toplevel
    return Payment, PaymentStatus


def state_of(payment):
    if payment.status == "pending":
        return AWAITING if payment.callback_payload else UNFINISHED
    return payment.status


def state_label(state):
    return {
        PAID: _("Paid"),
        REFUNDED: _("Refunded"),
        AWAITING: _("Awaiting confirmation"),
        FAILED: _("Not completed"),
        CANCELLED: _("Cancelled"),
        UNFINISHED: _("Checkout not finished"),
    }[state]


def state_filter(state):
    """The queryset filter for one state of the log."""
    if state == UNFINISHED:
        return Q(status="pending", callback_payload__isnull=True)
    if state == AWAITING:
        return Q(status="pending", callback_payload__isnull=False)
    return Q(status=state)


def search_filter(text):
    text = text.strip()
    return (
        Q(invoice_id__icontains=text) | Q(transaction_id__icontains=text) | Q(reference__icontains=text)
        | Q(user__username__icontains=text) | Q(user__email__icontains=text)
        | Q(user__profile__name__icontains=text)
    )


def money(amounts):
    """{"KZT": 50000} -> "50 000 ₸"; several currencies are joined with a plus."""
    from halyk_payments.models import CURRENCY_SYMBOLS  # pylint: disable=import-outside-toplevel
    parts = []
    for currency, value in sorted(amounts.items()):
        grouped = f"{int(value):,}".replace(",", " ")
        parts.append(f"{grouped} {CURRENCY_SYMBOLS.get(currency.upper(), currency.upper())}")
    return " + ".join(parts) or "0"


def summary(payments):
    """Counts and money per state for a list of payments."""
    totals = {state: {"count": 0, "money": {}} for state in STATES}
    refunds = {"count": 0, "money": {}}
    for payment in payments:
        state = state_of(payment)
        entry = totals[state]
        entry["count"] += 1
        if state in (PAID, REFUNDED):
            kept = payment.amount - payment.refunded_amount
            if kept:
                entry["money"][payment.currency] = entry["money"].get(payment.currency, 0) + kept
        elif state == AWAITING:
            entry["money"][payment.currency] = entry["money"].get(payment.currency, 0) + payment.amount
        if payment.refunded_amount:
            refunds["count"] += 1
            refunds["money"][payment.currency] = refunds["money"].get(payment.currency, 0) + payment.refunded_amount
    return totals, refunds


def bank_answer(payload):
    """The bank's last message as (label, value) pairs, without the fields kept off the page."""
    if not isinstance(payload, dict):
        return []
    labels = {
        "dateTime": _("Time at the bank"),
        "code": _("Result"),
        "reason": _("Bank's message"),
        "reasonCode": _("Reason code"),
        "amount": _("Amount"),
        "currency": _("Currency"),
        "cardMask": _("Card"),
        "cardType": _("Card type"),
        "issuer": _("Issuing bank"),
        "issuerBankCountry": _("Issuing bank country"),
        "secure": _("3-D Secure"),
        "approvalCode": _("Approval code"),
        "reference": _("Reference (RRN)"),
        "name": _("Cardholder"),
        "email": _("Payer e-mail"),
        "phone": _("Payer phone"),
        "ipCountry": _("Payer country (by IP)"),
        "ipCity": _("Payer city (by IP)"),
    }
    rows = []
    for key in BANK_FIELDS:
        value = payload.get(key)
        if value in (None, ""):
            continue
        rows.append((labels[key], str(value)))
    return rows


def timeline(payment, local):
    """
    What happened to a payment, oldest first, from the moments its row records. The bank's time
    is shown as the bank wrote it; the last step is dated by the row's last change.
    """
    events = [{"when": local(payment.created), "what": _("Checkout opened: {amount}, {mode} track").format(
        amount=payment.display_amount, mode=payment.course_mode)}]
    payload = payment.callback_payload if isinstance(payment.callback_payload, dict) else {}
    if payload:
        events.append({"when": str(payload.get("dateTime") or ""), "what": _("The bank answered: {reason}").format(
            reason=payload.get("reason") or payload.get("code") or "—")})
    if payment.paid_at:
        events.append({"when": local(payment.paid_at), "what": (
            _("Payment confirmed, access to the course granted") if payment.enrolled else _("Payment confirmed"))})
    state = state_of(payment)
    if state == FAILED:
        events.append({"when": local(payment.modified), "what": _("Not completed: {reason}").format(
            reason=payment.failure_reason or "—")})
    elif state == CANCELLED:
        events.append({"when": local(payment.modified), "what": _("Cancelled, the hold on the card released")})
    elif payment.refunded_amount:
        events.append({"when": local(payment.modified), "what": _("Refunded to the card: {amount}").format(
            amount=payment.display_refunded)})
    return events
