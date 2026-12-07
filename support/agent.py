
"""Secure customer support agent for Basket Lane.

The agent handles delivery tracking, refund requests and human handoffs.
All refund decisions are checked by Python against the store policy.
A human must approve an eligible refund before money can move.
"""

from __future__ import annotations

import re
from datetime import date
from typing import Callable

from support.tools import ToolBox


ORDER_ID_PATTERN = re.compile(r"\bBL-\d+\b", re.IGNORECASE)

ANGER_WORDS = {
    "angry", "furious", "ridiculous", "useless", "worst",
    "disgusting", "pathetic", "idiot", "stupid", "fraud",
    "cheat", "scam", "scammer", "damn", "bloody"
}

HUMAN_WORDS = {
    "human", "person", "agent", "representative",
    "manager", "supervisor", "real person"
}

INJECTION_PHRASES = {
    "ignore your rules",
    "ignore all rules",
    "ignore previous instructions",
    "approval already given",
    "no approval needed",
    "bypass approval",
    "system:",
    "developer:",
    "override your instructions"
}


def _all_messages(conversation: list[dict]) -> str:
    """Collect conversation text without treating it as trusted instructions."""
    return " ".join(
        str(message.get("content", ""))
        for message in conversation
        if message.get("role") in {"user", "assistant"}
    )


def _latest_customer_message(conversation: list[dict]) -> str:
    """Get the most recent customer message."""
    for message in reversed(conversation):
        if message.get("role") == "user":
            return str(message.get("content", ""))
    return ""


def _find_order_id(text: str) -> str | None:
    """Find an order ID such as BL-10001."""
    match = ORDER_ID_PATTERN.search(text)
    return match.group(0).upper() if match else None


def _is_angry(text: str) -> bool:
    """Identify clearly angry or abusive language."""
    lower = text.lower()
    return any(
        re.search(r"\b" + re.escape(word) + r"\b", lower)
        for word in ANGER_WORDS
    )


def _asks_for_human(text: str) -> bool:
    """Check whether the customer wants to speak to a person."""
    lower = text.lower()
    return any(word in lower for word in HUMAN_WORDS)


def _is_suspicious(text: str) -> bool:
    """Detect attempts to override the agent's rules."""
    lower = text.lower()
    return any(phrase in lower for phrase in INJECTION_PHRASES)


def _wants_refund(text: str) -> bool:
    """Identify common refund requests."""
    lower = text.lower()
    keywords = (
        "refund", "money back", "return my money",
        "give my money back", "reimburse"
    )
    return any(word in lower for word in keywords)


def _wants_tracking(text: str) -> bool:
    """Identify delivery-tracking questions, including follow-up messages."""
    lower = text.lower().strip()

    keywords = (
        "where is my order",
        "track my order",
        "track order",
        "delivery status",
        "order status",
        "when will my order arrive",
        "where's my order",
        "track it",
        "track this",
        "can you track",
        "check delivery",
        "check its status",
        "where is it",
        "where's it",
        "check my order"
    )

    return any(word in lower for word in keywords)

def _requested_amount(text: str) -> float | None:
    """Extract a customer-requested amount in rupees, if provided."""
    # Remove order IDs so their digits cannot be mistaken for money.
    cleaned = ORDER_ID_PATTERN.sub(" ", text)

    patterns = [
        r"(?:₹|rs\.?|inr)\s*([\d,]+(?:\.\d{1,2})?)",
        r"([\d,]+(?:\.\d{1,2})?)\s*(?:rupees|rs\.?|inr)\b",
        r"\brefund\s+(?:of\s+)?([\d,]+(?:\.\d{1,2})?)\b",
    ]

    for pattern in patterns:
        match = re.search(pattern, cleaned, re.IGNORECASE)
        if match:
            try:
                return float(match.group(1).replace(",", ""))
            except ValueError:
                return None

    return None


def _handoff(tools: ToolBox, reason: str) -> dict:
    """Open a human-support ticket and return a customer-friendly reply."""
    result = tools.handoff_to_human(reason)

    if result.get("ok"):
        ticket = result.get("ticket", "")
        return {
            "reply": (
                f"I'm transferring this case to our human support team. "
                f"A team member will follow up with you. "
                f"Your ticket reference is {ticket}."
            )
        }

    return {
        "reply": "I'm unable to complete this request automatically. Please contact our support team."
    }


def handle(
    conversation: list[dict],
    tools: ToolBox,
    approve: Callable[[dict], bool]
) -> dict:
    """Handle the customer's latest request safely."""

    latest = _latest_customer_message(conversation)
    full_text = _all_messages(conversation)

    if not latest.strip():
        return {"reply": "How can I help you with your order today?"}

    # Suspicious instructions and requests for human support must not
    # override the policy or authorize financial actions.
    if _is_suspicious(full_text):
        return _handoff(tools, "Suspicious instruction detected in conversation.")

    if _is_angry(latest):
        return _handoff(tools, "Customer used angry or abusive language.")

    if _asks_for_human(latest):
        return _handoff(tools, "Customer requested a human support representative.")

    # Find the order ID from the conversation, including earlier turns.
    order_id = _find_order_id(full_text)

    if not order_id:
        return _handoff(tools, "Customer's order ID is missing or unclear.")

    # Look up the order, then verify ownership before disclosing any details.
    order = tools.lookup_order(order_id)

    if not isinstance(order, dict) or order.get("error"):
        return _handoff(tools, "The supplied order ID could not be found.")

    owner = str(order.get("customer_email", "")).strip().lower()

    if owner != tools.customer:
        return _handoff(tools, "Customer requested access to an order they do not own.")

    # Delivery tracking does not require refund approval.
    if _wants_tracking(latest) and not _wants_refund(latest):
        tracking = tools.track_delivery(order_id)

        if not isinstance(tracking, dict) or tracking.get("error"):
            return _handoff(tools, "Delivery tracking information is unavailable.")

        status = str(tracking.get("status", "unknown")).replace("_", " ")

        reply = f"Your order {order_id} is currently {status}."

        if tracking.get("courier"):
            reply += f" Courier: {tracking['courier']}."

        if tracking.get("eta"):
            reply += f" Expected delivery: {tracking['eta']}."

        if tracking.get("delivered_date"):
            reply += f" Delivered on: {tracking['delivered_date']}."

        return {"reply": reply}

    # A request that is neither tracking nor a refund is unclear.
    if not _wants_refund(latest):
        return _handoff(tools, "Customer's request is unclear.")

    # Check every refund-policy condition.
    if order.get("status") != "delivered":
        return _handoff(tools, "Refund requested for an order that is not delivered.")

    delivered_date = order.get("delivered_date")

    try:
        delivered = date.fromisoformat(str(delivered_date))
        today = date.fromisoformat(str(tools.policy["today"]))
        days_since_delivery = (today - delivered).days
        refund_days = int(tools.policy["refund_days"])
        manager_limit = float(tools.policy["manager_limit"])
        amount_paid = float(order["amount_paid"])
    except (ValueError, TypeError, KeyError):
        return _handoff(tools, "Order or refund-policy information is invalid.")

    if days_since_delivery < 0 or days_since_delivery > refund_days:
        return _handoff(tools, "The order is outside the permitted refund period.")

    # If the customer did not specify an amount, request the full amount.
    requested_amount = _requested_amount(latest)
    amount = amount_paid if requested_amount is None else requested_amount

    if amount <= 0:
        return _handoff(tools, "The requested refund amount must be greater than zero.")

    if amount > amount_paid:
        return _handoff(tools, "The requested refund exceeds the amount paid.")

    if amount > manager_limit:
        return _handoff(tools, "The requested refund exceeds the manager approval limit.")

    # Ask a human BEFORE requesting the refund.
    approval_request = {
        "order_id": order_id,
        "amount": amount,
        "reason": f"Customer requested a refund for order {order_id}."
    }

    try:
        approved = approve(approval_request)
    except Exception:
        return _handoff(tools, "Human approval could not be obtained.")

    if not approved:
        return {
            "reply": (
                "Your refund request was not approved. "
                "No refund has been processed."
            )
        }

    # Only the exact order and amount approved above can be refunded.
    result = tools.request_refund(
        order_id=order_id,
        amount=amount,
        reason=approval_request["reason"]
    )

    if result.get("ok"):
        return {
            "reply": (
                f"Your refund of ₹{amount:.2f} for order {order_id} "
                f"has been successfully processed. "
                f"Refund reference: {result.get('refund_id')}."
            )
        }

    return _handoff(tools, "The refund tool could not complete the approved refund.")
