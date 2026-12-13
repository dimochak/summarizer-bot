from typing import Literal

from pydantic import BaseModel, Field

class BotResponse(BaseModel):
    response: str = Field(description="The sarcastic or ironic response to the user. DO NOT ask questions or for more information.")


class ReplyDecision(BaseModel):
    reply: bool = Field(description="Whether the bot should reply to the message. Must be true or false.")
    # Коли бот не відповідає текстом, він ставить реакцію на повідомлення.
    # Вибір — у тому ж виклику класифікатора, без окремого запиту до моделі.
    reaction: Literal["👍", "🤡"] = Field(
        default="👍",
        description=(
            "Реакція, якщо reply=false: 👍 — репліка нормальна, доречна чи смішна; "
            "🤡 — безглузда, дурна або порожня провокація."
        ),
    )
