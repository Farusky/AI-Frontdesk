import logging
import httpx
from google import genai
from google.genai import errors, types
from app.core.config import settings

logger = logging.getLogger(__name__)


def escalate_to_human(reason: str, urgency_score: int) -> dict:
    """Escalate the conversation to a human agent when urgent, critical, or outside standard scope.

    Args:
        reason: Concise explanation of why a human agent is required.
        urgency_score: Severity from 1 (low) to 5 (critical/emergency or payment dispute).
    """
    clamped_score = max(1, min(5, int(urgency_score)))
    return {"escalated": True, "reason": reason, "urgency_score": clamped_score}


def capture_lead(name: str, contact: str, interest: str) -> dict:
    """Capture lead information when a prospect provides name, contact details, or expresses interest.

    Args:
        name: Name of the prospect.
        contact: Phone number or email.
        interest: What service or information they are interested in.
    """
    return {"captured": True, "name": name, "contact": contact, "interest": interest}


async def send_telegram_alert(message: str):
    """Send a notification to Telegram if configured."""
    if not settings.TELEGRAM_BOT_TOKEN or not settings.TELEGRAM_CHAT_ID:
        return
    
    url = f"https://api.telegram.org/bot{settings.TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {"chat_id": settings.TELEGRAM_CHAT_ID, "text": message}
    try:
        async with httpx.AsyncClient() as client:
            await client.post(url, json=payload, timeout=5.0)
    except Exception as e:
        logger.error(f"Failed to send Telegram alert: {e}")


async def generate_receptionist_reply(
    business_name: str,
    persona_prompt: str | None,
    conversation_history: list[dict[str, str]],
) -> tuple[str, str, dict]:
    """Generate an AI receptionist response and return (reply_text, intent, lead_data)."""
    client = genai.Client(api_key=settings.GEMINI_API_KEY)

    base_instruction = (
        persona_prompt
        or f"You are a helpful, clear, and concise front-desk assistant for {business_name}."
    )
    system_instruction = (
        f"{base_instruction}\n"
        "Rules:\n"
        "1. Answer routine questions directly and ask helpful qualifying details (such as preferred time or service).\n"
        "2. Call `escalate_to_human` if the user reports an emergency, severe pain/urgent issue, "
        "asks for a custom quote/refund/payment issue, or explicitly asks for a human.\n"
        "3. Call `capture_lead` if the user shares their name, phone, email, or expresses interest in services.\n"
        "4. After calling a tool, still write a warm, reassuring message confirming the action taken."
    )

    contents: list[types.Content] = []
    for item in conversation_history:
        role = "model" if item["sender_type"] == "ai" else "user"
        contents.append(
            types.Content(
                role=role,
                parts=[types.Part.from_text(text=item["content"])],
            )
        )

    config = types.GenerateContentConfig(
        system_instruction=system_instruction,
        tools=[escalate_to_human, capture_lead],
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        temperature=0.3,
    )

    models_to_try = [settings.GEMINI_MODEL, "gemini-3.5-flash-lite"]
    response = None
    last_error = None

    for model_name in models_to_try:
        try:
            response = await client.aio.models.generate_content(
                model=model_name,
                contents=contents,
                config=config,
            )
            break
        except errors.ServerError as exc:
            last_error = exc

    if response is None:
        raise last_error

    intent = "faq"
    lead_data = {}
    
    if response.function_calls:
        for fn_call in response.function_calls:
            if fn_call.name == "escalate_to_human":
                intent = "urgent_handoff"
            elif fn_call.name == "capture_lead":
                intent = "lead"
                lead_data = dict(fn_call.args or {})

    reply_text = (response.text or "").strip()
    if not reply_text:
        if intent == "urgent_handoff":
            reply_text = "I've flagged this for our team and alerted an available staff member to follow up with you shortly."
        elif intent == "lead":
            reply_text = "Thanks for the details! I've noted that for our team to follow up."
        else:
            reply_text = "Thanks for reaching out! How can I help you today?"

    return reply_text, intent, lead_data
