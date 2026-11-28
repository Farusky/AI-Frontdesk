import uuid
from sqlalchemy import select
from app.core.db import AsyncSessionLocal
from app.core.redis import get_redis_settings
from app.models import Lead, Message, Tenant
from app.modules.ai_engine.service import generate_receptionist_reply, send_telegram_alert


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

        reply_text, intent, lead_data = await generate_receptionist_reply(
            business_name=tenant.name,
            persona_prompt=tenant.ai_persona_prompt,
            conversation_history=history,
        )

        escalated = False
        if intent == "urgent_handoff":
            lead.status = "needs_human"
            escalated = True
            db.add(
                Message(
                    tenant_id=tenant.id,
                    lead_id=lead.id,
                    sender_type="system",
                    channel=lead.source_channel,
                    content="Escalated to human due to urgency.",
                )
            )
            await send_telegram_alert(f"Urgent escalation for {tenant.name}: Lead {lead.id}")
        
        elif intent == "lead" and lead_data:
            lead.prospect_name = lead_data.get("name") or lead.prospect_name
            contact = lead_data.get("contact")
            if contact:
                if "@" in contact:
                    lead.prospect_email = contact
                else:
                    lead.prospect_phone = contact
            
            # Using metadata_ to store interest
            if "interest" in lead_data:
                lead.metadata_["interest"] = lead_data["interest"]
            
            await send_telegram_alert(f"New lead captured for {tenant.name}: {lead.prospect_name}")

        ai_msg = Message(
            tenant_id=tenant.id,
            lead_id=lead.id,
            sender_type="ai",
            channel=lead.source_channel,
            content=reply_text,
        )
        db.add(ai_msg)
        await db.commit()

        return {
            "status": "processed",
            "lead_id": str(lead.id),
            "lead_status": lead.status,
            "escalated": escalated,
            "intent": intent,
        }


class WorkerSettings:
    functions = [process_incoming_message]
    redis_settings = get_redis_settings()
