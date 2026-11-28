import uuid
from sqlalchemy import select
from app.core.db import AsyncSessionLocal
from app.core.redis import get_redis_settings
from app.models import Lead, Message, Tenant
from app.modules.ai_engine.service import generate_receptionist_reply


async def process_incoming_message(ctx, tenant_id_str: str, lead_id_str: str, message_id_str: str) -> dict:
    tenant_id = uuid.UUID(tenant_id_str)
    lead_id = uuid.UUID(lead_id_str)
    _ = uuid.UUID(message_id_str)

    async with AsyncSessionLocal() as db:
        tenant = (await db.execute(select(Tenant).where(Tenant.id == tenant_id))).scalar_one_or_none()
        lead = (
            await db.execute(select(Lead).where(Lead.id == lead_id, Lead.tenant_id == tenant_id))
        ).scalar_one_or_none()

        if tenant is None or lead is None:
            return {"status": "skipped", "reason": "missing_tenant_or_lead"}

        if lead.status == "claimed":
            return {"status": "skipped", "reason": "human_claimed"}

        history_rows = (
            await db.execute(
                select(Message)
                .where(Message.lead_id == lead.id, Message.tenant_id == tenant.id)
                .order_by(Message.created_at.desc())
                .limit(12)
            )
        ).scalars().all()

        history = [
            {"sender_type": row.sender_type, "content": row.content}
            for row in reversed(history_rows)
            if row.sender_type in ("prospect", "ai")
        ]

        reply_text, tool_calls = await generate_receptionist_reply(
            business_name=tenant.name,
            persona_prompt=tenant.ai_persona_prompt,
            conversation_history=history,
        )

        escalated_reason: str | None = None
        max_urgency = lead.urgency_score
        for call in tool_calls:
            if call.get("name") == "escalate_to_human":
                res = call.get("result", {})
                escalated_reason = res.get("reason")
                max_urgency = max(max_urgency, int(res.get("urgency_score", 3)))

        if escalated_reason is not None:
            lead.status = "needs_human"
            lead.urgency_score = max_urgency
            db.add(
                Message(
                    tenant_id=tenant.id,
                    lead_id=lead.id,
                    sender_type="system",
                    channel=lead.source_channel,
                    content=f"Escalated to human ({max_urgency}/5): {escalated_reason}",
                )
            )

        ai_msg = Message(
            tenant_id=tenant.id,
            lead_id=lead.id,
            sender_type="ai",
            channel=lead.source_channel,
            content=reply_text,
            tool_calls=tool_calls or None,
        )
        db.add(ai_msg)
        await db.commit()

        return {
            "status": "processed",
            "lead_id": str(lead.id),
            "lead_status": lead.status,
            "escalated": escalated_reason is not None,
        }


class WorkerSettings:
    functions = [process_incoming_message]
    redis_settings = get_redis_settings()