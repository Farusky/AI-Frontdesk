from google import genai
from google.genai import errors, types
from app.core.config import settings


def escalate_to_human(reason: str, urgency_score: int) -> dict:
    """Escalate the conversation to a human agent when urgent, critical, or outside standard scope.

    Args:
        reason: Concise explanation of why a human agent is required.
        urgency_score: Severity from 1 (low) to 5 (critical/emergency or payment dispute).
    """
    clamped_score = max(1, min(5, int(urgency_score)))
    return {"escalated": True, "reason": reason, "urgency_score": clamped_score}


async def generate_receptionist_reply(
    business_name: str,
    persona_prompt: str | None,
    conversation_history: list[dict[str, str]],
) -> tuple[str, list[dict]]:
    """Generate an AI receptionist response and return (reply_text, executed_tool_calls)."""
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
        "3. After calling `escalate_to_human`, still write a reassuring message letting the user know a team member is being alerted."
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
        tools=[escalate_to_human],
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

    executed_calls: list[dict] = []
    if response.function_calls:
        for fn_call in response.function_calls:
            if fn_call.name == "escalate_to_human":
                args = dict(fn_call.args or {})
                result = escalate_to_human(
                    reason=str(args.get("reason", "Escalated by AI assistant")),
                    urgency_score=int(args.get("urgency_score", 3)),
                )
                executed_calls.append({"name": fn_call.name, "args": args, "result": result})

    reply_text = (response.text or "").strip()
    if not reply_text and executed_calls:
        reply_text = (
            "I've flagged this for our team and alerted an available staff member to follow up with you shortly."
        )
    elif not reply_text:
        reply_text = "Thanks for reaching out! How can I help you today?"

    return reply_text, executed_calls