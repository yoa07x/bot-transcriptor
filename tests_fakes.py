"""Dobles de prueba para ejercitar los handlers del bot sin red ni Telegram real."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from telegram.constants import ChatType
from telegram.error import BadRequest

import bot as botmod
from config import Settings
from db import Database


def markup_repr(markup) -> tuple | None:
    if markup is None:
        return None
    return tuple(
        tuple((getattr(b, "text", None), getattr(b, "callback_data", None)) for b in row)
        for row in markup.inline_keyboard
    )


class FakeUser:
    def __init__(self, user_id: int):
        self.id = user_id
        self.first_name = f"User{user_id}"
        self.username = f"user{user_id}"
        self.is_bot = False


class FakeChat:
    def __init__(self, chat_id: int, chat_type: str = ChatType.PRIVATE):
        self.id = chat_id
        self.type = chat_type


class FakeDocument:
    def __init__(
        self,
        file_id: str,
        file_name: str,
        mime_type: str = "application/octet-stream",
        file_size: int | None = None,
    ):
        self.file_id = file_id
        self.file_name = file_name
        self.mime_type = mime_type
        self.file_size = file_size


class FakeTgFile:
    def __init__(self, data: bytes):
        self._data = data
        self.file_size = len(data)

    async def download_as_bytearray(self) -> bytearray:
        return bytearray(self._data)


class FakeMessage:
    def __init__(
        self,
        bot: "FakeBot",
        chat: FakeChat,
        message_id: int,
        text: str | None = None,
        document: Any = None,
        media: dict[str, Any] | None = None,
    ):
        self.bot = bot
        self.chat = chat
        self.message_id = message_id
        self.text = text
        self.document = document
        for name, value in (media or {}).items():
            setattr(self, name, value)

    async def reply_text(self, text, reply_markup=None, **kwargs):
        return await self.bot.send_message(
            chat_id=self.chat.id, text=text, reply_markup=reply_markup
        )


class FakeBot:
    def __init__(self):
        self.messages: dict[int, dict[str, Any]] = {}
        self._next_id = 10_000
        self.files: dict[str, bytes] = {}
        self.sent_documents: list[dict[str, Any]] = []
        self.commands: list[Any] | None = None
        self.deleted: list[int] = []

    def alloc_id(self) -> int:
        self._next_id += 1
        return self._next_id

    def register_user_message(self, message_id: int, chat_id: int, text: str | None = None) -> None:
        self.messages[message_id] = {
            "chat_id": chat_id,
            "text": text,
            "markup": None,
            "deleted": False,
            "is_user": True,
            "kind": "text",
        }

    async def send_message(
        self, chat_id, text, reply_markup=None, reply_parameters=None, **kwargs
    ):
        mid = self.alloc_id()
        self.messages[mid] = {
            "chat_id": chat_id,
            "text": text,
            "markup": reply_markup,
            "deleted": False,
            "is_user": False,
            "reply_to": getattr(reply_parameters, "message_id", None),
            "kind": "text",
        }
        return FakeMessage(bot=self, chat=FakeChat(chat_id), message_id=mid, text=text)

    async def edit_message_text(
        self, chat_id=None, message_id=None, text=None, reply_markup=None, **kwargs
    ):
        rec = self.messages.get(message_id)
        if rec is None or rec["deleted"] or rec["is_user"]:
            raise BadRequest("Message to edit not found")
        if rec["text"] == text and markup_repr(rec["markup"]) == markup_repr(reply_markup):
            raise BadRequest(
                "Message is not modified: specified new message content and reply "
                "markup are exactly the same as a current content and reply markup of the message"
            )
        rec["text"] = text
        rec["markup"] = reply_markup
        return True

    async def delete_message(self, chat_id, message_id):
        rec = self.messages.get(message_id)
        if rec is None or rec["deleted"]:
            raise BadRequest("Message to delete not found")
        rec["deleted"] = True
        self.deleted.append(message_id)
        return True

    async def send_document(self, chat_id, document, reply_parameters=None, **kwargs):
        mid = self.alloc_id()
        content = document.input_file_content
        raw = content.getvalue() if hasattr(content, "getvalue") else bytes(content)
        rec = {
            "chat_id": chat_id,
            "text": None,
            "markup": None,
            "deleted": False,
            "is_user": False,
            "reply_to": getattr(reply_parameters, "message_id", None),
            "kind": "document",
            "filename": document.filename,
            "content": raw,
        }
        self.messages[mid] = rec
        self.sent_documents.append(rec)
        return FakeMessage(bot=self, chat=FakeChat(chat_id), message_id=mid)

    async def get_file(self, file_id):
        if file_id not in self.files:
            raise BadRequest("Bad Request: invalid file_id")
        return FakeTgFile(self.files[file_id])

    async def set_my_commands(self, commands):
        self.commands = list(commands)

    def active_messages(self, *, is_user: bool | None = None) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for mid, rec in sorted(self.messages.items()):
            if rec["deleted"]:
                continue
            if is_user is not None and rec["is_user"] != is_user:
                continue
            out.append(dict(rec, message_id=mid))
        return out


class FakeCallbackQuery:
    def __init__(self, bot: FakeBot, user_id: int, message: FakeMessage, data: str):
        self.bot = bot
        self.from_user = FakeUser(user_id)
        self.message = message
        self.data = data
        self.answers: list[dict[str, Any]] = []
        self.id = str(bot.alloc_id())

    async def answer(self, text=None, show_alert=False):
        self.answers.append({"text": text, "show_alert": show_alert})
        return True

    async def edit_message_text(self, text=None, reply_markup=None, **kwargs):
        return await self.bot.edit_message_text(
            chat_id=self.message.chat.id,
            message_id=self.message.message_id,
            text=text,
            reply_markup=reply_markup,
        )


class FakeRewriter:
    def __init__(self, result: str = "TEXTO REESCRITO", error: Exception | None = None):
        self.calls: list[dict[str, Any]] = []
        self.result = result
        self.error = error

    async def rewrite(self, text: str, examples) -> str:
        self.calls.append({"text": text, "examples": list(examples)})
        if self.error is not None:
            raise self.error
        return self.result


class Harness:
    """Simula un chat privado con el bot usando una base SQLite en memoria."""

    def __init__(self, **settings_kwargs):
        defaults = dict(
            bot_token="123456:TEST",
            llm_api_key="test-key",
            database_path=":memory:",
            llm_min_request_interval=0.0,
        )
        defaults.update(settings_kwargs)
        self.bot = FakeBot()
        self.settings = Settings(**defaults)
        self.rewriter = FakeRewriter()
        self.db: Database | None = None
        self.app = SimpleNamespace(
            bot_data={"settings": self.settings, "rewriter": self.rewriter}, bot=self.bot
        )
        self.ctx = SimpleNamespace(application=self.app, bot=self.bot)

    @classmethod
    async def create(cls, **settings_kwargs) -> "Harness":
        h = cls(**settings_kwargs)
        h.db = await Database.connect(":memory:")
        h.app.bot_data["db"] = h.db
        return h

    async def close(self) -> None:
        if self.db is not None:
            await self.db.close()

    def _update(self, user_id, chat, message=None, callback=None):
        return SimpleNamespace(
            effective_message=message,
            effective_user=FakeUser(user_id),
            effective_chat=chat,
            callback_query=callback,
        )

    async def say(
        self,
        text: str | None = None,
        *,
        user_id: int = 1,
        message_id: int | None = None,
        document: Any = None,
        media: dict[str, Any] | None = None,
        chat_id: int | None = None,
        chat_type: str = ChatType.PRIVATE,
    ) -> FakeMessage:
        chat_id = user_id if chat_id is None else chat_id
        chat = FakeChat(chat_id, chat_type)
        mid = self.bot.alloc_id() if message_id is None else message_id
        msg = FakeMessage(self.bot, chat, mid, text=text, document=document, media=media)
        self.bot.register_user_message(mid, chat.id, text)
        update = self._update(user_id, chat, message=msg)
        if (
            text is not None
            and text.startswith("/")
            and document is None
            and media is None
        ):
            cmd = text.split()[0][1:].split("@")[0].lower()
            handler = {
                "cancelar": botmod.cmd_cancelar,
                "nueva": botmod.cmd_manage,
                "editar": botmod.cmd_manage,
                "eliminar": botmod.cmd_manage,
                "start": botmod.cmd_start,
            }.get(cmd, botmod.handle_unknown_command)
            await handler(update, self.ctx)
        else:
            await botmod.on_message(update, self.ctx)
        return msg

    def buttons(self, message_id: int) -> list[Any]:
        rec = self.bot.messages[message_id]
        markup = rec["markup"]
        if markup is None:
            return []
        return [b for row in markup.inline_keyboard for b in row]

    def find_button(
        self,
        message_id: int,
        *,
        label: str | None = None,
        label_contains: str | None = None,
        data_contains: str | None = None,
        data_equals: str | None = None,
    ):
        for b in self.buttons(message_id):
            if label is not None and b.text != label:
                continue
            if label_contains is not None and label_contains not in b.text:
                continue
            if data_contains is not None and data_contains not in (b.callback_data or ""):
                continue
            if data_equals is not None and b.callback_data != data_equals:
                continue
            return b
        raise AssertionError(
            f"Botón no encontrado en {message_id}: "
            f"{[(b.text, b.callback_data) for b in self.buttons(message_id)]}"
        )

    async def press(
        self,
        message_id: int,
        *,
        user_id: int = 1,
        label: str | None = None,
        label_contains: str | None = None,
        data_contains: str | None = None,
        data_equals: str | None = None,
    ) -> FakeCallbackQuery:
        rec = self.bot.messages[message_id]
        if rec["deleted"]:
            raise AssertionError("El mensaje fue eliminado")
        button = self.find_button(
            message_id,
            label=label,
            label_contains=label_contains,
            data_contains=data_contains,
            data_equals=data_equals,
        )
        chat = FakeChat(rec["chat_id"])
        msg = FakeMessage(self.bot, chat, message_id)
        callback = FakeCallbackQuery(self.bot, user_id, msg, button.callback_data)
        update = self._update(user_id, chat, callback=callback)
        await botmod.on_callback(update, self.ctx)
        return callback

    async def press_raw(self, message_id: int, data: str, *, user_id: int = 1) -> FakeCallbackQuery:
        """Envía un callback arbitrario (p. ej. de un botón viejo o ajeno)."""
        rec = self.bot.messages.get(message_id)
        chat_id = rec["chat_id"] if rec is not None else user_id
        chat = FakeChat(chat_id)
        msg = FakeMessage(self.bot, chat, message_id)
        callback = FakeCallbackQuery(self.bot, user_id, msg, data)
        update = self._update(user_id, chat, callback=callback)
        await botmod.on_callback(update, self.ctx)
        return callback

    def active_bot_messages(self) -> list[dict[str, Any]]:
        return self.bot.active_messages(is_user=False)

    def last_bot_message(self) -> dict[str, Any]:
        msgs = self.active_bot_messages()
        if not msgs:
            raise AssertionError("No hay mensajes activos del bot")
        return msgs[-1]

    def last_picker(self) -> dict[str, Any]:
        for rec in reversed(self.active_bot_messages()):
            markup = rec["markup"]
            if markup is None:
                continue
            for row in markup.inline_keyboard:
                for b in row:
                    if (b.callback_data or "").startswith("tr:"):
                        return rec
        raise AssertionError("No hay selector de transcripción activo")
