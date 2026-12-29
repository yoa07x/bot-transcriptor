"""Bot de Telegram que reescribe textos y documentos imitando el estilo del usuario."""

from __future__ import annotations

import asyncio
import io
import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputFile,
    Message,
    ReplyParameters,
    Update,
)
from telegram.constants import ChatType
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from config import (
    ALLOWED_EXTENSIONS,
    EXAMPLES_PAGE_SIZE,
    TELEGRAM_SAFE_TEXT_CHUNK,
    ConfigError,
    Settings,
    load_settings,
)
from db import (
    ConfigSession,
    Database,
    DuplicateTagError,
    Example,
    NotFoundError,
    Pending,
    Tag,
)
from documents import (
    DocumentError,
    UnsupportedFormatError,
    extract_text,
    render_document,
)
from llm import LLMError, StyleRewriter
from utils import (
    clean_tag_name,
    extension_of,
    preview_text,
    sanitize_filename,
    split_text,
)

logger = logging.getLogger(__name__)

CB_PREFIX = "v1"
TR_PREFIX = "tr"
TRC_PREFIX = "trc"

MENU_COMMANDS = [
    BotCommand("nueva", "Crear una etiqueta de estilo"),
    BotCommand("editar", "Editar una etiqueta"),
    BotCommand("eliminar", "Eliminar una etiqueta"),
]

START_TEXT = (
    "Hola. Envíame un mensaje de texto o un documento PDF, DOCX o TXT y lo reescribiré "
    "imitando el estilo de la etiqueta que elijas.\n\n"
    "Gestiona tus etiquetas de estilo con /nueva, /editar y /eliminar."
)
UNKNOWN_COMMAND_TEXT = (
    "Comando no reconocido. Usa /nueva, /editar o /eliminar para gestionar tus etiquetas, "
    "o envíame un texto o un documento para transcribirlo."
)
FLOW_ACTIVE_REMINDER = "Hay una configuración en curso. Complétala o usa /cancelar para descartarla."
REJECTED_MEDIA_TEXT = (
    "Solo puedo transcribir mensajes de texto y documentos PDF, DOCX o TXT. "
    "No proceso notas de voz, fotos, imágenes, audio, video ni stickers."
)
REJECTED_FORMAT_TEXT = "Formato no admitido. Solo acepto documentos PDF, DOCX o TXT."
FILE_TOO_LARGE_TEXT = "El archivo supera el tamaño máximo permitido."
NO_TAGS_FOR_EDIT_TEXT = "Todavía no tienes etiquetas. Crea una con /nueva."
NO_TAGS_FOR_TRANSCRIBE_TEXT = (
    "Todavía no tienes etiquetas con ejemplos. Crea una con /nueva y agrega al menos "
    "un texto de ejemplo para poder transcribir."
)
PICK_TAG_TEXT = "¿Con qué etiqueta quieres transcribirlo?"
ASK_NEW_NAME = (
    "Paso 1 de 3 — Nombre de la etiqueta\n\n"
    "Escribe el nombre de la nueva etiqueta. Debe ser único entre tus etiquetas.\n"
    "Aún no envíes ejemplos: primero el nombre.\n\n"
    "Usa /cancelar para cancelar."
)
NAME_STEP_ONLY_TEXT = (
    "Primero necesito el nombre de la etiqueta, y debe ser un mensaje de texto. "
    "Todavía no envíes el ejemplo."
)
NAME_STEP_DOCUMENT_TEXT = (
    "El documento no se guardó. Primero necesito el nombre de la etiqueta, "
    "y debe ser un mensaje de texto."
)
NEW_CHOOSE_GUARD_TEXT = (
    "El nombre «{name}» ya está confirmado. Elige una opción con los botones; "
    "todavía no envíes ejemplos."
)
NEW_CHOOSE_DOCUMENT_GUARD_TEXT = (
    "El nombre «{name}» ya está confirmado, pero el documento no se guardó: "
    "primero elige «Agregar ejemplos» y luego envíalo de nuevo."
)
CAPTURE_PROMPT = (
    "Paso 3 de 3 — Ejemplos de estilo\n\n"
    "Envía un mensaje de texto escrito por ti o un documento PDF, DOCX o TXT "
    "para usarlos como ejemplos de estilo. Cada mensaje o documento admitido "
    "se guardará como ejemplo.\n\n"
    "Cuando termines, pulsa [Listo] o envía /cancelar para cancelar."
)
CAPTURE_ONLY_TEXT = (
    "Envía los ejemplos como mensajes de texto o documentos PDF, DOCX o TXT; "
    "no fotos, notas de voz ni stickers."
)
EDIT_PICK_TEXT = (
    "Paso 1 de 3 — Elige la etiqueta que quieres editar.\n\n"
    "Usa /cancelar para cancelar."
)
DELETE_PICK_TEXT = (
    "Paso 1 de 2 — Elige la etiqueta que quieres eliminar.\n\n"
    "Usa /cancelar para cancelar."
)
VALUE_STEP_ONLY_TEXT = "Envía el valor como mensaje de texto."
BUTTON_STEP_ONLY_TEXT = "Usa los botones para elegir una opción."
WARNING_CANCEL_HINT = "\n\nUsa /cancelar para cancelar."


def _session_tag_name(session: ConfigSession) -> str | None:
    name = session.state.get("name")
    if isinstance(name, str) and name.strip():
        return name.strip()
    return None


def new_choose_text(name: str) -> str:
    return (
        f"Paso 2 de 3 — ¿Quieres agregar textos de ejemplo a la etiqueta «{name}» "
        "o crearla sin ejemplos?\n\n"
        "Elige una opción con los botones. Todavía no envíes ejemplos.\n\n"
        "Usa /cancelar para cancelar."
    )


def capture_prompt(session: ConfigSession) -> str:
    name = _session_tag_name(session)
    if name is None:
        return CAPTURE_PROMPT
    title = "Ejemplos de estilo" if session.step == "new_examples" else "Agregar ejemplos"
    return CAPTURE_PROMPT.replace(
        "Paso 3 de 3 — Ejemplos de estilo",
        f"Paso 3 de 3 — {title} para «{name}»",
        1,
    )


def example_added_text(session: ConfigSession) -> str:
    name = _session_tag_name(session)
    target = f" para «{name}»" if name else ""
    return (
        f"Paso 3 de 3 — Ejemplo agregado correctamente{target}.\n\n"
        "¿Quieres agregar más ejemplos o terminar?\n\n"
        "Usa /cancelar para cancelar."
    )


def edit_action_text(name: str) -> str:
    return (
        f"Paso 2 de 3 — ¿Qué quieres hacer con la etiqueta «{name}»?\n\n"
        "Usa /cancelar para cancelar."
    )


def rename_prompt_text(name: str) -> str:
    return (
        f"Paso 3 de 3 — Nuevo nombre para «{name}»\n\n"
        f"Envía el nuevo nombre para la etiqueta «{name}».{WARNING_CANCEL_HINT}"
    )


def delete_confirm_text(name: str) -> str:
    return (
        f"Paso 2 de 2 — ¿Seguro que quieres eliminar la etiqueta «{name}»? "
        "Se eliminarán también todos sus ejemplos."
    )


# ------------------------------------------------------------------ utilidades
def get_db(context: ContextTypes.DEFAULT_TYPE) -> Database:
    return context.application.bot_data["db"]


def get_rewriter(context: ContextTypes.DEFAULT_TYPE) -> StyleRewriter:
    return context.application.bot_data["rewriter"]


def get_settings(context: ContextTypes.DEFAULT_TYPE) -> Settings:
    return context.application.bot_data["settings"]


def get_user_lock(context: ContextTypes.DEFAULT_TYPE, user_id: int) -> asyncio.Lock:
    locks: dict[int, asyncio.Lock] = context.application.bot_data.setdefault("user_locks", {})
    lock = locks.get(user_id)
    if lock is None:
        lock = asyncio.Lock()
        locks[user_id] = lock
    return lock


def _cb(token: str, *parts: Any) -> str:
    return ":".join((CB_PREFIX, token, *(str(p) for p in parts)))


def _parse_int(value: str) -> int | None:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    return n


async def _safe_answer(
    callback, text: str | None = None, *, show_alert: bool = False
) -> None:
    try:
        await callback.answer(text=text, show_alert=show_alert)
    except TelegramError:
        pass


async def _edit_callback(callback, text: str, reply_markup: InlineKeyboardMarkup | None = None) -> bool:
    try:
        await callback.edit_message_text(text=text, reply_markup=reply_markup)
        return True
    except TelegramError as exc:
        if "message is not modified" in str(exc).lower():
            return True
        logger.debug("No se pudo editar el mensaje del botón: %s", exc)
        return False


async def _set_callback_status(
    callback, context: ContextTypes.DEFAULT_TYPE, text: str
) -> None:
    if await _edit_callback(callback, text):
        return
    try:
        await context.bot.send_message(chat_id=callback.message.chat.id, text=text)
    except TelegramError:
        pass


# ------------------------------------------------------------------ teclados
def capture_keyboard(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("Listo", callback_data=_cb(token, "done"))]])


def capture_document_keyboard(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("Agregar más", callback_data=_cb(token, "more")),
                InlineKeyboardButton("Terminar", callback_data=_cb(token, "done")),
            ]
        ]
    )


def new_choose_keyboard(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("Agregar ejemplos", callback_data=_cb(token, "nadd"))],
            [InlineKeyboardButton("Crear sin ejemplos", callback_data=_cb(token, "ncreate"))],
        ]
    )


def edit_action_keyboard(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("Agregar ejemplos", callback_data=_cb(token, "eadd")),
                InlineKeyboardButton("Renombrar", callback_data=_cb(token, "erename")),
            ],
            [InlineKeyboardButton("Eliminar ejemplos", callback_data=_cb(token, "edel"))],
        ]
    )


def edit_delete_confirm_keyboard(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("Sí, eliminar", callback_data=_cb(token, "eyes"))],
            [InlineKeyboardButton("Cancelar", callback_data=_cb(token, "eno"))],
        ]
    )


def delete_tag_confirm_keyboard(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("Sí, eliminar", callback_data=_cb(token, "dyes"))],
            [InlineKeyboardButton("Cancelar", callback_data=_cb(token, "dno"))],
        ]
    )


def tag_picker_keyboard(tags: list[Tag], token: str, action: str) -> InlineKeyboardMarkup:
    buttons = [
        InlineKeyboardButton(f"#{tag.name}", callback_data=_cb(token, action, tag.id))
        for tag in tags
    ]
    rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
    return InlineKeyboardMarkup(rows)


def transcription_keyboard(tags: list[Tag], pending_id: int) -> InlineKeyboardMarkup:
    buttons = [
        InlineKeyboardButton(
            f"#{tag.name}", callback_data=f"{TR_PREFIX}:{pending_id}:{tag.id}"
        )
        for tag in tags
    ]
    rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
    rows.append(
        [InlineKeyboardButton("Cancelar", callback_data=f"{TRC_PREFIX}:{pending_id}")]
    )
    return InlineKeyboardMarkup(rows)


def build_delete_examples_view(
    session: ConfigSession, tag: Tag, examples: list[Example]
) -> tuple[str, InlineKeyboardMarkup]:
    state = session.state
    page_size = EXAMPLES_PAGE_SIZE
    total_pages = max(1, (len(examples) + page_size - 1) // page_size)
    page = _parse_int(str(state.get("page", 0))) or 0
    page = max(0, min(page, total_pages - 1))
    state["page"] = page
    selected_raw = state.get("selected") or []
    selected = {int(i) for i in selected_raw if isinstance(i, (int, str)) and str(i).lstrip("-").isdigit()}
    valid_ids = {e.id for e in examples}
    selected &= valid_ids
    state["selected"] = sorted(selected)

    page_examples = examples[page * page_size : (page + 1) * page_size]
    rows: list[list[InlineKeyboardButton]] = []
    for ex in page_examples:
        mark = "☑" if ex.id in selected else "☐"
        label = f"{mark} {preview_text(ex.text, 40)}"
        rows.append(
            [
                InlineKeyboardButton(
                    label, callback_data=_cb(session.token, "etog", ex.id, page)
                )
            ]
        )
    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(
            InlineKeyboardButton("◀ Anterior", callback_data=_cb(session.token, "epage", page - 1))
        )
    if page < total_pages - 1:
        nav.append(
            InlineKeyboardButton("Siguiente ▶", callback_data=_cb(session.token, "epage", page + 1))
        )
    if nav:
        rows.append(nav)
    rows.append(
        [
            InlineKeyboardButton(
                "Confirmar eliminación", callback_data=_cb(session.token, "econfirm")
            )
        ]
    )
    text = (
        f"Paso 3 de 3 — Eliminar ejemplos de «{tag.name}»\n\n"
        f"Selecciona los ejemplos que quieres eliminar de «{tag.name}». "
        "Pulsa «Confirmar eliminación» cuando termines.\n\n"
        "Usa /cancelar para descartar."
    )
    return text, InlineKeyboardMarkup(rows)


# ------------------------------------------------------------- avisos de flujo
async def send_tracked_message(
    context: ContextTypes.DEFAULT_TYPE,
    session: ConfigSession,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> Message:
    db = get_db(context)
    sent = await context.bot.send_message(
        chat_id=session.chat_id, text=text, reply_markup=reply_markup
    )
    await db.record_flow_message(session.user_id, session.chat_id, sent.message_id)
    return sent


async def flow_prompt(
    context: ContextTypes.DEFAULT_TYPE,
    session: ConfigSession,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    *,
    edit: bool = True,
) -> int:
    """Muestra o edita el mensaje principal del flujo y lo deja registrado."""
    db = get_db(context)
    prompt_id = session.state.get("prompt_id")
    if edit and isinstance(prompt_id, int):
        try:
            await context.bot.edit_message_text(
                chat_id=session.chat_id,
                message_id=prompt_id,
                text=text,
                reply_markup=reply_markup,
            )
            await db.save_config(session)
            return prompt_id
        except TelegramError as exc:
            if "message is not modified" in str(exc).lower():
                await db.save_config(session)
                return prompt_id
            logger.debug("No se pudo editar el mensaje del flujo: %s", exc)
    sent = await context.bot.send_message(
        chat_id=session.chat_id, text=text, reply_markup=reply_markup
    )
    await db.record_flow_message(session.user_id, session.chat_id, sent.message_id)
    session.state["prompt_id"] = sent.message_id
    await db.save_config(session)
    return sent.message_id


async def _replace_flow_prompt(
    context: ContextTypes.DEFAULT_TYPE,
    session: ConfigSession,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> int:
    """Envía un mensaje nuevo y visible para el paso actual y retira el anterior."""
    old_prompt_id = session.state.get("prompt_id")
    new_prompt_id = await flow_prompt(
        context,
        session,
        text,
        reply_markup,
        edit=False,
    )
    if isinstance(old_prompt_id, int) and old_prompt_id != new_prompt_id:
        try:
            await context.bot.delete_message(
                chat_id=session.chat_id, message_id=old_prompt_id
            )
        except TelegramError:
            pass
    return new_prompt_id


async def _replace_with_example_confirmation(
    context: ContextTypes.DEFAULT_TYPE,
    session: ConfigSession,
    text: str,
) -> int:
    """Envía una confirmación nueva y visible, y retira el mensaje anterior."""
    return await _replace_flow_prompt(
        context, session, text, capture_document_keyboard(session.token)
    )


async def _replace_flow_prompt_and_close(
    context: ContextTypes.DEFAULT_TYPE,
    session: ConfigSession,
    text: str,
) -> None:
    """Cierra el flujo con un mensaje nuevo visible y retira el aviso anterior."""
    old_prompt_id = session.state.get("prompt_id")
    try:
        await context.bot.send_message(chat_id=session.chat_id, text=text)
    except TelegramError:
        return
    if isinstance(old_prompt_id, int):
        try:
            await context.bot.delete_message(
                chat_id=session.chat_id, message_id=old_prompt_id
            )
        except TelegramError:
            pass


async def show_step_prompt(
    context: ContextTypes.DEFAULT_TYPE,
    session: ConfigSession,
    warning: str | None = None,
    *,
    fresh: bool = False,
) -> None:
    """Muestra el paso actual.

    Con ``fresh=True`` (entradas de texto o documentos del usuario) se envía un
    mensaje nuevo y visible; con ``fresh=False`` (pulsaciones de botones) se
    edita el mensaje existente.
    """
    db = get_db(context)
    prefix = (warning.strip() + "\n\n") if warning and warning.strip() else ""
    step = session.step
    token = session.token

    async def display(text: str, reply_markup: InlineKeyboardMarkup | None = None) -> None:
        if fresh:
            await _replace_flow_prompt(context, session, text, reply_markup)
        else:
            await flow_prompt(context, session, text, reply_markup)

    if step in ("new_examples", "edit_add_examples"):
        await display(prefix + capture_prompt(session), capture_keyboard(token))
        return

    if step == "nueva_name":
        await display(prefix + ASK_NEW_NAME, None)
        return

    if step == "new_choose":
        name = _session_tag_name(session) or ""
        await display(prefix + new_choose_text(name), new_choose_keyboard(token))
        return

    if step in ("edit_pick_tag", "del_pick_tag"):
        tags = await db.list_tags(session.user_id)
        if not tags:
            await db.clear_config(session.user_id)
            await flow_prompt(context, session, prefix + "Todavía no tienes etiquetas.", None)
            return
        action = "et" if step == "edit_pick_tag" else "dt"
        question = EDIT_PICK_TEXT if step == "edit_pick_tag" else DELETE_PICK_TEXT
        await display(prefix + question, tag_picker_keyboard(tags, token, action))
        return

    tag: Tag | None = None
    if session.tag_id is not None:
        tag = await db.get_tag(session.user_id, session.tag_id)

    if step == "edit_action":
        if tag is None:
            await db.clear_config(session.user_id)
            await flow_prompt(context, session, prefix + "La etiqueta ya no está disponible.", None)
            return
        await display(prefix + edit_action_text(tag.name), edit_action_keyboard(token))
        return

    if step == "edit_rename":
        if tag is None:
            await db.clear_config(session.user_id)
            await flow_prompt(context, session, prefix + "La etiqueta ya no está disponible.", None)
            return
        await display(prefix + rename_prompt_text(tag.name), None)
        return

    if step == "edit_delete_examples":
        examples = await db.list_examples(session.user_id, tag.id) if tag else []
        if tag is None or not examples:
            await db.clear_config(session.user_id)
            await flow_prompt(
                context, session, prefix + "La etiqueta ya no tiene ejemplos para eliminar.", None
            )
            return
        view_text, view_markup = build_delete_examples_view(session, tag, examples)
        await display(prefix + view_text, view_markup)
        return

    if step in ("edit_delete_confirm", "del_confirm"):
        if tag is None:
            await db.clear_config(session.user_id)
            await flow_prompt(context, session, prefix + "La etiqueta ya no está disponible.", None)
            return
        if step == "edit_delete_confirm":
            await display(
                prefix + f"Paso 3 de 3 — ¿Eliminar los ejemplos seleccionados de «{tag.name}»?",
                edit_delete_confirm_keyboard(token),
            )
        else:
            await display(
                prefix + delete_confirm_text(tag.name),
                delete_tag_confirm_keyboard(token),
            )
        return

    await db.clear_config(session.user_id)
    await flow_prompt(
        context,
        session,
        "La configuración ya no es válida. Puedes empezar de nuevo con /nueva, /editar o /eliminar.",
        None,
    )


async def start_config_flow(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    command: str,
    step: str,
    prompt_text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    message = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    if message is None or user is None or chat is None:
        return
    db = get_db(context)
    token = secrets.token_hex(4)
    session = await db.start_config(
        user.id, chat.id, command, message.message_id, step, token
    )
    await flow_prompt(context, session, prompt_text, reply_markup, edit=False)


# -------------------------------------------------------------------- comandos
async def cmd_cancelar(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    if message is None or user is None or chat is None or chat.type != ChatType.PRIVATE:
        return
    async with get_user_lock(context, user.id):
        db = get_db(context)
        try:
            session = await db.get_config(user.id)
        except Exception:
            logger.exception("Error leyendo la configuración al cancelar")
            session = None
        if session is None:
            # Sin configuración pendiente: solo se elimina el mensaje /cancelar.
            try:
                await context.bot.delete_message(chat_id=chat.id, message_id=message.message_id)
            except TelegramError:
                pass
            return

        # Con configuración pendiente: guardar el /cancelar y borrar todo el flujo.
        await db.record_flow_message(user.id, chat.id, message.message_id)
        flow_messages = await db.get_flow_messages(user.id)
        await db.clear_config(user.id)
        for fm in reversed(flow_messages):
            try:
                await context.bot.delete_message(chat_id=fm.chat_id, message_id=fm.message_id)
            except TelegramError:
                pass


async def cmd_manage(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    if message is None or user is None or chat is None or chat.type != ChatType.PRIVATE:
        return
    raw = (message.text or "").strip()
    command = raw.split()[0].lstrip("/").split("@")[0].lower() if raw else ""
    if command not in ("nueva", "editar", "eliminar"):
        return

    async with get_user_lock(context, user.id):
        db = get_db(context)
        session = await db.get_config(user.id)
        if session is not None:
            await db.record_flow_message(user.id, chat.id, message.message_id)
            await send_tracked_message(context, session, FLOW_ACTIVE_REMINDER)
            return

        if command == "nueva":
            await start_config_flow(update, context, "nueva", "nueva_name", ASK_NEW_NAME)
            return

        tags = await db.list_tags(user.id)
        if not tags:
            await message.reply_text(NO_TAGS_FOR_EDIT_TEXT)
            return

        if command == "editar":
            step = "edit_pick_tag"
            prompt_text = EDIT_PICK_TEXT
            action = "et"
        else:
            step = "del_pick_tag"
            prompt_text = DELETE_PICK_TEXT
            action = "dt"

        # Se crea la sesión primero para conocer el token y luego se muestra el teclado.
        token = secrets.token_hex(4)
        new_session = await db.start_config(
            user.id, chat.id, command, message.message_id, step, token
        )
        await flow_prompt(
            context,
            new_session,
            prompt_text,
            tag_picker_keyboard(tags, token, action),
            edit=False,
        )


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    if message is None or user is None or chat is None or chat.type != ChatType.PRIVATE:
        return
    async with get_user_lock(context, user.id):
        db = get_db(context)
        session = await db.get_config(user.id)
        if session is not None:
            await db.record_flow_message(user.id, chat.id, message.message_id)
            await send_tracked_message(context, session, FLOW_ACTIVE_REMINDER)
            return
        await message.reply_text(START_TEXT)


async def handle_unknown_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    if message is None or user is None or chat is None or chat.type != ChatType.PRIVATE:
        return
    async with get_user_lock(context, user.id):
        db = get_db(context)
        session = await db.get_config(user.id)
        if session is not None:
            await db.record_flow_message(user.id, chat.id, message.message_id)
            await send_tracked_message(context, session, FLOW_ACTIVE_REMINDER)
            return
        await message.reply_text(UNKNOWN_COMMAND_TEXT)


# ---------------------------------------------------------- entradas normales
MEDIA_ATTRIBUTES = (
    "voice",
    "audio",
    "photo",
    "video",
    "video_note",
    "sticker",
    "animation",
    "contact",
    "location",
    "venue",
    "poll",
    "dice",
    "game",
    "invoice",
    "story",
    "paid_media",
    "video_chat_scheduled",
    "video_chat_started",
    "video_chat_ended",
    "video_chat_participants_invited",
    "web_app_data",
)


def _is_unsupported_media(message: Message) -> bool:
    # En los mensajes de texto reales python-telegram-bot devuelve listas
    # vacías (p. ej. ``photo == []``/``()``) en lugar de ``None``; solo se
    # considera multimedia si el atributo tiene contenido.
    if any(getattr(message, attr, None) for attr in MEDIA_ATTRIBUTES):
        return True
    try:
        return message.effective_attachment is not None
    except Exception:
        return False


async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    if message is None or user is None or chat is None or chat.type != ChatType.PRIVATE:
        return

    async with get_user_lock(context, user.id):
        db = get_db(context)
        session = await db.get_config(user.id)
        if session is not None:
            # Todo mensaje del usuario durante un flujo se registra para /cancelar.
            await db.record_flow_message(user.id, chat.id, message.message_id)
            await handle_config_input(update, context, session)
            return

        # Importante: en Telegram los mensajes multimedia con pie de foto también
        # exponen `message.text` (el pie). Primero se descartan los no admitidos.
        if message.document is not None:
            await handle_document_input(update, context)
        elif _is_unsupported_media(message):
            try:
                await message.reply_text(REJECTED_MEDIA_TEXT)
            except TelegramError:
                pass
        elif message.text is not None:
            await handle_text_input(update, context)
        # Otros mensajes de servicio se ignoran.


async def handle_text_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    if message is None or user is None or chat is None or message.text is None:
        return
    text = message.text
    if not text.strip():
        return
    db = get_db(context)
    tags = await db.list_tags(user.id, only_with_examples=True)
    if not tags:
        await message.reply_text(NO_TAGS_FOR_TRANSCRIBE_TEXT)
        return
    pending = await db.create_pending(
        user.id, chat.id, message.message_id, "text", text_content=text
    )
    await message.reply_text(
        PICK_TAG_TEXT, reply_markup=transcription_keyboard(tags, pending.id)
    )


async def handle_document_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    if message is None or user is None or chat is None or message.document is None:
        return
    doc = message.document
    file_name = doc.file_name or "documento"
    ext = extension_of(file_name)
    if ext not in ALLOWED_EXTENSIONS:
        await message.reply_text(REJECTED_FORMAT_TEXT)
        return
    settings = get_settings(context)
    if doc.file_size is not None and doc.file_size > settings.max_document_bytes:
        await message.reply_text(FILE_TOO_LARGE_TEXT)
        return
    db = get_db(context)
    tags = await db.list_tags(user.id, only_with_examples=True)
    if not tags:
        await message.reply_text(NO_TAGS_FOR_TRANSCRIBE_TEXT)
        return
    pending = await db.create_pending(
        user.id,
        chat.id,
        message.message_id,
        "document",
        file_id=doc.file_id,
        file_name=file_name,
        mime_type=doc.mime_type,
        file_size=doc.file_size,
    )
    await message.reply_text(
        PICK_TAG_TEXT, reply_markup=transcription_keyboard(tags, pending.id)
    )


# ---------------------------------------------------------------- callbacks
async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    callback = update.callback_query
    if callback is None or callback.from_user is None or callback.message is None:
        return
    chat = callback.message.chat
    if chat is None or chat.type != ChatType.PRIVATE:
        await _safe_answer(callback, "Solo disponible en chat privado.", show_alert=True)
        return
    data = callback.data or ""
    async with get_user_lock(context, callback.from_user.id):
        if data.startswith(TR_PREFIX + ":"):
            await handle_transcription_choice(callback, context, data)
        elif data.startswith(TRC_PREFIX + ":"):
            await handle_transcription_cancel(callback, context, data)
        elif data.startswith(CB_PREFIX + ":"):
            await handle_config_callback(callback, context, data)
        else:
            await _safe_answer(callback, "Botón no reconocido.", show_alert=True)


# --------------------------------------------------- transcripción y entrega
async def _send_text_result(
    bot, chat_id: int, reply_to_message_id: int, text: str
) -> None:
    chunks = split_text(text, TELEGRAM_SAFE_TEXT_CHUNK)
    if not chunks:
        chunks = [text]
    for idx, chunk in enumerate(chunks):
        reply_parameters = None
        if idx == 0 and reply_to_message_id:
            reply_parameters = ReplyParameters(
                message_id=reply_to_message_id, allow_sending_without_reply=True
            )
        await bot.send_message(
            chat_id=chat_id, text=chunk, reply_parameters=reply_parameters
        )


async def _process_document(
    context: ContextTypes.DEFAULT_TYPE,
    pending: Pending,
    examples: list[Example],
) -> None:
    settings = get_settings(context)
    rewriter = get_rewriter(context)
    bot = context.bot
    if not pending.file_id:
        raise DocumentError("No se pudo descargar el documento.")
    try:
        tg_file = await bot.get_file(pending.file_id)
    except TelegramError as exc:
        raise DocumentError("No se pudo descargar el documento desde Telegram.") from exc
    if tg_file.file_size is not None and tg_file.file_size > settings.max_document_bytes:
        raise DocumentError(FILE_TOO_LARGE_TEXT)
    try:
        data = bytes(await tg_file.download_as_bytearray())
    except TelegramError as exc:
        raise DocumentError("No se pudo descargar el documento desde Telegram.") from exc
    if not data:
        raise DocumentError("El archivo está vacío.")
    if len(data) > settings.max_document_bytes:
        raise DocumentError(FILE_TOO_LARGE_TEXT)

    file_name = pending.file_name or "documento"
    ext = extension_of(file_name)
    if ext not in ALLOWED_EXTENSIONS:
        raise UnsupportedFormatError(REJECTED_FORMAT_TEXT)
    text = extract_text(data, file_name)
    if len(text) > settings.max_input_chars:
        raise DocumentError("El documento es demasiado largo para el límite del modelo.")

    rewritten = await rewriter.rewrite(text, [ex.text for ex in examples])
    output = render_document(rewritten, ext)
    out_name, _ = sanitize_filename(file_name, "_transcrito", ext)
    reply_parameters = ReplyParameters(
        message_id=pending.message_id, allow_sending_without_reply=True
    )
    await bot.send_document(
        chat_id=pending.chat_id,
        document=InputFile(io.BytesIO(output), filename=out_name),
        reply_parameters=reply_parameters,
    )


async def handle_transcription_choice(callback, context: ContextTypes.DEFAULT_TYPE, data: str) -> None:
    parts = data.split(":")
    if len(parts) != 3:
        await _safe_answer(callback, "Esta solicitud no es válida.", show_alert=True)
        return
    pending_id = _parse_int(parts[1])
    tag_id = _parse_int(parts[2])
    if pending_id is None or tag_id is None:
        await _safe_answer(callback, "Esta solicitud no es válida.", show_alert=True)
        return
    user_id = callback.from_user.id
    chat_id = callback.message.chat.id
    db = get_db(context)
    pending = await db.get_pending(pending_id)
    if pending is None or pending.user_id != user_id or pending.chat_id != chat_id:
        await _safe_answer(callback, "Esta solicitud no está disponible.", show_alert=True)
        return
    if pending.status != "pending":
        if pending.status == "processing":
            await _safe_answer(callback, "Esta solicitud ya se está procesando.", show_alert=True)
        else:
            await _safe_answer(callback, "Esta solicitud ya no está disponible.", show_alert=True)
            await _edit_callback(callback, "Esta solicitud ya no está disponible.")
        return

    tag = await db.get_tag(user_id, tag_id)
    if tag is None:
        await db.cancel_pending(pending_id, user_id)
        await _safe_answer(callback, "La etiqueta seleccionada ya no está disponible.", show_alert=True)
        await _set_callback_status(
            callback, context, "La etiqueta seleccionada ya no está disponible. Envía de nuevo tu texto o documento."
        )
        return
    examples = await db.list_examples(user_id, tag.id)
    if not examples:
        await db.cancel_pending(pending_id, user_id)
        await _safe_answer(callback, "La etiqueta seleccionada no tiene ejemplos.", show_alert=True)
        await _set_callback_status(
            callback,
            context,
            "La etiqueta seleccionada no tiene ejemplos. Agrega ejemplos con /editar o elige otra.",
        )
        return

    claimed = await db.claim_pending(pending_id, user_id)
    if claimed is None:
        await _safe_answer(callback, "Esta solicitud ya fue procesada o está en curso.", show_alert=True)
        return

    await _safe_answer(callback, "Procesando…")
    await _set_callback_status(callback, context, f"Transcribiendo con #{tag.name}…")

    try:
        if claimed.kind == "text":
            if not claimed.text_content:
                raise DocumentError("No hay texto para transcribir.")
            rewriter = get_rewriter(context)
            result = await rewriter.rewrite(claimed.text_content, [ex.text for ex in examples])
            await _send_text_result(context.bot, claimed.chat_id, claimed.message_id, result)
        elif claimed.kind == "document":
            await _process_document(context, claimed, examples)
        else:
            raise DocumentError("Este tipo de entrada no está admitido.")
        await db.set_pending_status(claimed.id, "done")
        await _set_callback_status(callback, context, f"Transcripción completada con #{tag.name}.")
    except DocumentError as exc:
        logger.warning("Documento rechazado o ilegible: %s", exc.user_message)
        await db.set_pending_status(claimed.id, "failed")
        await _set_callback_status(callback, context, f"No se pudo transcribir: {exc.user_message}")
    except LLMError as exc:
        logger.error("Error del modelo: %s | %s", exc.user_message, exc.detail)
        await db.set_pending_status(claimed.id, "failed")
        await _set_callback_status(callback, context, exc.user_message)
    except TelegramError:
        logger.exception("Error de Telegram al entregar la transcripción")
        await db.set_pending_status(claimed.id, "failed")
        await _set_callback_status(
            callback, context, "No se pudo completar la transcripción. Inténtalo de nuevo más tarde."
        )
    except Exception:
        logger.exception("Error inesperado al transcribir")
        await db.set_pending_status(claimed.id, "failed")
        await _set_callback_status(
            callback, context, "No se pudo completar la transcripción. Inténtalo de nuevo más tarde."
        )


async def handle_transcription_cancel(callback, context: ContextTypes.DEFAULT_TYPE, data: str) -> None:
    parts = data.split(":")
    if len(parts) != 2:
        await _safe_answer(callback, "Esta solicitud no es válida.", show_alert=True)
        return
    pending_id = _parse_int(parts[1])
    if pending_id is None:
        await _safe_answer(callback, "Esta solicitud no es válida.", show_alert=True)
        return
    user_id = callback.from_user.id
    chat_id = callback.message.chat.id
    db = get_db(context)
    pending = await db.get_pending(pending_id)
    if pending is None or pending.user_id != user_id or pending.chat_id != chat_id:
        await _safe_answer(callback, "Esta solicitud no está disponible.", show_alert=True)
        return
    if pending.status == "processing":
        await _safe_answer(callback, "Esta solicitud ya se está procesando.", show_alert=True)
        return
    canceled = await db.cancel_pending(pending_id, user_id)
    if canceled:
        await _safe_answer(callback, "Cancelada.")
        await _set_callback_status(callback, context, "Transcripción cancelada.")
    else:
        await _safe_answer(callback, "Esta solicitud ya no está disponible.", show_alert=True)
        await _set_callback_status(callback, context, "Esta solicitud ya no está disponible.")


# ------------------------------------------------------------ flujos de config
async def _show_config_prompt(
    callback,
    context: ContextTypes.DEFAULT_TYPE,
    session: ConfigSession,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    """Edita el mensaje del botón o, si falla, envía uno nuevo registrado."""
    db = get_db(context)
    session.state["prompt_id"] = callback.message.message_id
    try:
        await callback.edit_message_text(text=text, reply_markup=reply_markup)
        await db.save_config(session)
        return
    except TelegramError as exc:
        if "message is not modified" in str(exc).lower():
            await db.save_config(session)
            return
        logger.debug("No se pudo editar el mensaje del flujo, se envía uno nuevo: %s", exc)
    sent = await context.bot.send_message(
        chat_id=session.chat_id, text=text, reply_markup=reply_markup
    )
    await db.record_flow_message(session.user_id, session.chat_id, sent.message_id)
    session.state["prompt_id"] = sent.message_id
    await db.save_config(session)


async def handle_config_callback(
    callback, context: ContextTypes.DEFAULT_TYPE, data: str
) -> None:
    parts = data.split(":")
    if len(parts) < 3:
        await _safe_answer(callback, "Esta acción no es válida.", show_alert=True)
        return
    token = parts[1]
    action = parts[2]
    args = parts[3:]
    user_id = callback.from_user.id
    chat_id = callback.message.chat.id
    db = get_db(context)
    session = await db.get_config(user_id)
    if session is None or session.token != token or session.chat_id != chat_id:
        await _safe_answer(callback, "Esta acción ya no está disponible.", show_alert=True)
        return

    # --------------------------------------------------- elegir etiqueta
    if action in ("et", "dt"):
        expected_step = "edit_pick_tag" if action == "et" else "del_pick_tag"
        if session.step != expected_step:
            await _safe_answer(callback, "Esta acción ya no está disponible.", show_alert=True)
            return
        tag_id = _parse_int(args[0]) if args else None
        if tag_id is None:
            await _safe_answer(callback, "Esta acción no es válida.", show_alert=True)
            return
        tag = await db.get_tag(user_id, tag_id)
        if tag is None:
            await db.clear_config(user_id)
            await _safe_answer(callback, "La etiqueta ya no está disponible.", show_alert=True)
            await _show_config_prompt(callback, context, session, "La etiqueta ya no está disponible.")
            return
        session.tag_id = tag.id
        session.state["name"] = tag.name
        await _safe_answer(callback)
        if action == "et":
            session.step = "edit_action"
            await _show_config_prompt(
                callback,
                context,
                session,
                edit_action_text(tag.name),
                edit_action_keyboard(token),
            )
        else:
            session.step = "del_confirm"
            await _show_config_prompt(
                callback,
                context,
                session,
                delete_confirm_text(tag.name),
                delete_tag_confirm_keyboard(token),
            )
        return

    # ------------------------------------------------ crear: agregar o no
    if action in ("nadd", "ncreate"):
        if session.step != "new_choose":
            await _safe_answer(callback, "Esta acción ya no está disponible.", show_alert=True)
            return
        name = session.state.get("name")
        if not isinstance(name, str) or not name.strip():
            await db.clear_config(user_id)
            await _safe_answer(callback, "La configuración ya no es válida.", show_alert=True)
            await _show_config_prompt(callback, context, session, "La configuración ya no es válida.")
            return
        if action == "nadd":
            session.step = "new_examples"
            session.state["examples"] = []
            await _safe_answer(callback)
            await _show_config_prompt(
                callback, context, session, capture_prompt(session), capture_keyboard(token)
            )
            return
        # Crear sin ejemplos (commit)
        try:
            tag = await db.create_tag_with_examples(user_id, name, [])
        except DuplicateTagError:
            await db.clear_config(user_id)
            await _safe_answer(callback)
            await _show_config_prompt(
                callback,
                context,
                session,
                "No se guardaron cambios: ya existe una etiqueta con ese nombre.",
            )
            return
        await db.clear_config(user_id)
        await _safe_answer(callback)
        await _edit_or_send_final(
            callback,
            context,
            f"Etiqueta «{tag.name}» creada sin ejemplos. Podrás agregarle ejemplos más adelante con /editar.",
        )
        return

    # --------------------------------------------- editar: acción elegida
    if action in ("eadd", "erename", "edel"):
        if session.step != "edit_action":
            await _safe_answer(callback, "Esta acción ya no está disponible.", show_alert=True)
            return
        tag = await db.get_tag(user_id, session.tag_id) if session.tag_id is not None else None
        if tag is None:
            await db.clear_config(user_id)
            await _safe_answer(callback, "La etiqueta ya no está disponible.", show_alert=True)
            await _show_config_prompt(callback, context, session, "La etiqueta ya no está disponible.")
            return
        session.state["name"] = tag.name
        if action == "eadd":
            session.step = "edit_add_examples"
            session.state["examples"] = []
            await _safe_answer(callback)
            await _show_config_prompt(
                callback, context, session, capture_prompt(session), capture_keyboard(token)
            )
            return
        if action == "erename":
            session.step = "edit_rename"
            await _safe_answer(callback)
            await _show_config_prompt(
                callback,
                context,
                session,
                rename_prompt_text(tag.name),
            )
            return
        examples = await db.list_examples(user_id, tag.id)
        if not examples:
            await db.clear_config(user_id)
            await _safe_answer(callback)
            await _show_config_prompt(
                callback, context, session, "La etiqueta no tiene ejemplos para eliminar."
            )
            return
        session.step = "edit_delete_examples"
        session.state["selected"] = []
        session.state["page"] = 0
        view_text, view_markup = build_delete_examples_view(session, tag, examples)
        await _safe_answer(callback)
        await _show_config_prompt(callback, context, session, view_text, view_markup)
        return

    # ------------------------------------------- editar: eliminar ejemplos
    if action == "etog":
        if session.step != "edit_delete_examples":
            await _safe_answer(callback, "Esta acción ya no está disponible.", show_alert=True)
            return
        if len(args) < 2:
            await _safe_answer(callback, "Esta acción no es válida.", show_alert=True)
            return
        example_id = _parse_int(args[0])
        page = _parse_int(args[1])
        tag = await db.get_tag(user_id, session.tag_id) if session.tag_id is not None else None
        examples = await db.list_examples(user_id, tag.id) if tag else []
        if tag is None or not examples:
            await db.clear_config(user_id)
            await _safe_answer(callback, "La etiqueta ya no tiene ejemplos.", show_alert=True)
            await _show_config_prompt(
                callback, context, session, "La etiqueta ya no tiene ejemplos para eliminar."
            )
            return
        if example_id is None or example_id not in {e.id for e in examples}:
            await _safe_answer(callback, "Ese ejemplo ya no existe.", show_alert=True)
            view_text, view_markup = build_delete_examples_view(session, tag, examples)
            await _show_config_prompt(callback, context, session, view_text, view_markup)
            return
        selected = {int(i) for i in (session.state.get("selected") or []) if isinstance(i, int)}
        if example_id in selected:
            selected.discard(example_id)
        else:
            selected.add(example_id)
        session.state["selected"] = sorted(selected)
        if page is not None:
            session.state["page"] = page
        await _safe_answer(callback)
        view_text, view_markup = build_delete_examples_view(session, tag, examples)
        await _show_config_prompt(callback, context, session, view_text, view_markup)
        return

    if action == "epage":
        if session.step != "edit_delete_examples":
            await _safe_answer(callback, "Esta acción ya no está disponible.", show_alert=True)
            return
        page = _parse_int(args[0]) if args else None
        tag = await db.get_tag(user_id, session.tag_id) if session.tag_id is not None else None
        examples = await db.list_examples(user_id, tag.id) if tag else []
        if tag is None or not examples:
            await db.clear_config(user_id)
            await _safe_answer(callback, "La etiqueta ya no tiene ejemplos.", show_alert=True)
            await _show_config_prompt(
                callback, context, session, "La etiqueta ya no tiene ejemplos para eliminar."
            )
            return
        if page is not None:
            session.state["page"] = max(0, page)
        await _safe_answer(callback)
        view_text, view_markup = build_delete_examples_view(session, tag, examples)
        await _show_config_prompt(callback, context, session, view_text, view_markup)
        return

    if action == "econfirm":
        if session.step != "edit_delete_examples":
            await _safe_answer(callback, "Esta acción ya no está disponible.", show_alert=True)
            return
        tag = await db.get_tag(user_id, session.tag_id) if session.tag_id is not None else None
        examples = await db.list_examples(user_id, tag.id) if tag else []
        if tag is None or not examples:
            await db.clear_config(user_id)
            await _safe_answer(callback, "La etiqueta ya no tiene ejemplos.", show_alert=True)
            await _show_config_prompt(
                callback, context, session, "La etiqueta ya no tiene ejemplos para eliminar."
            )
            return
        selected = [int(i) for i in (session.state.get("selected") or []) if isinstance(i, int)]
        existing_ids = {e.id for e in examples}
        selected = [i for i in selected if i in existing_ids]
        session.state["selected"] = selected
        if not selected:
            await _safe_answer(callback, "Selecciona al menos un ejemplo.", show_alert=True)
            return
        session.step = "edit_delete_confirm"
        await _safe_answer(callback)
        await _show_config_prompt(
            callback,
            context,
            session,
            f"Paso 3 de 3 — ¿Eliminar los ejemplos seleccionados de «{tag.name}»?",
            edit_delete_confirm_keyboard(token),
        )
        return

    if action == "eno":
        if session.step != "edit_delete_confirm":
            await _safe_answer(callback, "Esta acción ya no está disponible.", show_alert=True)
            return
        tag = await db.get_tag(user_id, session.tag_id) if session.tag_id is not None else None
        examples = await db.list_examples(user_id, tag.id) if tag else []
        if tag is None or not examples:
            await db.clear_config(user_id)
            await _safe_answer(callback, "La etiqueta ya no tiene ejemplos.", show_alert=True)
            await _show_config_prompt(
                callback, context, session, "La etiqueta ya no tiene ejemplos para eliminar."
            )
            return
        session.step = "edit_delete_examples"
        session.state["selected"] = []
        session.state["page"] = 0
        view_text, view_markup = build_delete_examples_view(session, tag, examples)
        await _safe_answer(callback)
        await _show_config_prompt(callback, context, session, view_text, view_markup)
        return

    if action == "eyes":
        if session.step != "edit_delete_confirm":
            await _safe_answer(callback, "Esta acción ya no está disponible.", show_alert=True)
            return
        tag = await db.get_tag(user_id, session.tag_id) if session.tag_id is not None else None
        if tag is None:
            await db.clear_config(user_id)
            await _safe_answer(callback, "La etiqueta ya no está disponible.", show_alert=True)
            await _show_config_prompt(callback, context, session, "La etiqueta ya no está disponible.")
            return
        selected = [int(i) for i in (session.state.get("selected") or []) if isinstance(i, int)]
        if not selected:
            await _safe_answer(callback, "No hay ejemplos seleccionados.", show_alert=True)
            return
        existing = await db.get_examples_by_ids(user_id, tag.id, selected)
        existing_ids = [ex.id for ex in existing]
        if existing_ids:
            await db.delete_examples(user_id, tag.id, existing_ids)
        await db.clear_config(user_id)
        await _safe_answer(callback)
        if existing_ids:
            await _edit_or_send_final(
                callback, context, f"Ejemplos eliminados de la etiqueta «{tag.name}»."
            )
        else:
            await _edit_or_send_final(
                callback, context, "No se eliminaron ejemplos porque ya no existían."
            )
        return

    # --------------------------------------------------- eliminar etiqueta
    if action in ("dyes", "dno"):
        if session.step != "del_confirm":
            await _safe_answer(callback, "Esta acción ya no está disponible.", show_alert=True)
            return
        if action == "dno":
            await db.clear_config(user_id)
            await _safe_answer(callback)
            await _edit_or_send_final(callback, context, "Eliminación cancelada.")
            return
        tag = await db.get_tag(user_id, session.tag_id) if session.tag_id is not None else None
        if tag is None:
            await db.clear_config(user_id)
            await _safe_answer(callback, "La etiqueta ya no está disponible.", show_alert=True)
            await _edit_or_send_final(callback, context, "La etiqueta ya no está disponible.")
            return
        await db.delete_tag(user_id, tag.id)
        await db.clear_config(user_id)
        await _safe_answer(callback)
        await _edit_or_send_final(callback, context, f"Etiqueta «{tag.name}» eliminada.")
        return

    # ------------------------------------------------- captura: agregar más
    if action == "more":
        if session.step not in ("new_examples", "edit_add_examples"):
            await _safe_answer(callback, "Esta acción ya no está disponible.", show_alert=True)
            return
        await _safe_answer(callback)
        await _show_config_prompt(
            callback, context, session, capture_prompt(session), capture_keyboard(token)
        )
        return

    # ------------------------------------------------------ captura: Listo
    if action == "done":
        if session.step not in ("new_examples", "edit_add_examples"):
            await _safe_answer(callback, "Esta acción ya no está disponible.", show_alert=True)
            return
        staged = [
            t for t in (session.state.get("examples") or []) if isinstance(t, str) and t.strip()
        ]
        if not staged:
            await _safe_answer(
                callback,
                "Envía al menos un ejemplo (texto o documento) antes de pulsar Listo.",
                show_alert=True,
            )
            return
        if session.step == "new_examples":
            name = session.state.get("name")
            if not isinstance(name, str) or not name.strip():
                await db.clear_config(user_id)
                await _safe_answer(callback, "La configuración ya no es válida.", show_alert=True)
                await _edit_or_send_final(callback, context, "La configuración ya no es válida.")
                return
            try:
                tag = await db.create_tag_with_examples(user_id, name, staged)
            except DuplicateTagError:
                await db.clear_config(user_id)
                await _safe_answer(callback)
                await _edit_or_send_final(
                    callback,
                    context,
                    "No se guardaron cambios: ya existe una etiqueta con ese nombre.",
                )
                return
            await db.clear_config(user_id)
            await _safe_answer(callback)
            await _edit_or_send_final(callback, context, f"Etiqueta «{tag.name}» creada.")
            return
        tag = await db.get_tag(user_id, session.tag_id) if session.tag_id is not None else None
        if tag is None:
            await db.clear_config(user_id)
            await _safe_answer(callback, "La etiqueta ya no está disponible.", show_alert=True)
            await _edit_or_send_final(
                callback, context, "La etiqueta ya no está disponible. No se guardaron cambios."
            )
            return
        await db.add_examples(user_id, tag.id, staged)
        await db.clear_config(user_id)
        await _safe_answer(callback)
        await _edit_or_send_final(
            callback, context, f"Ejemplos agregados a la etiqueta «{tag.name}»."
        )
        return

    await _safe_answer(callback, "Esta acción ya no está disponible.", show_alert=True)


async def _edit_or_send_final(callback, context: ContextTypes.DEFAULT_TYPE, text: str) -> None:
    """Edita el mensaje del botón para dejar el resultado final sin teclado."""
    try:
        await callback.edit_message_text(text=text)
        return
    except TelegramError as exc:
        if "message is not modified" in str(exc).lower():
            return
        logger.debug("No se pudo editar el mensaje final: %s", exc)
    try:
        await context.bot.send_message(chat_id=callback.message.chat.id, text=text)
    except TelegramError:
        pass


async def _capture_document_example(
    context: ContextTypes.DEFAULT_TYPE,
    session: ConfigSession,
    message: Message,
) -> None:
    """Analiza un documento enviado durante la captura y lo suma como ejemplo."""
    doc = message.document
    if doc is None:
        return
    settings = get_settings(context)
    file_name = doc.file_name or "documento"
    ext = extension_of(file_name)
    if ext not in ALLOWED_EXTENSIONS:
        await show_step_prompt(context, session, REJECTED_FORMAT_TEXT, fresh=True)
        return
    if doc.file_size is not None and doc.file_size > settings.max_document_bytes:
        await show_step_prompt(context, session, FILE_TOO_LARGE_TEXT, fresh=True)
        return
    try:
        tg_file = await context.bot.get_file(doc.file_id)
        if tg_file.file_size is not None and tg_file.file_size > settings.max_document_bytes:
            await show_step_prompt(context, session, FILE_TOO_LARGE_TEXT, fresh=True)
            return
        data = bytes(await tg_file.download_as_bytearray())
    except TelegramError:
        await show_step_prompt(
            context,
            session,
            "No se pudo descargar el documento desde Telegram.",
            fresh=True,
        )
        return
    if not data:
        await show_step_prompt(context, session, "El archivo está vacío.", fresh=True)
        return
    if len(data) > settings.max_document_bytes:
        await show_step_prompt(context, session, FILE_TOO_LARGE_TEXT, fresh=True)
        return
    try:
        extracted = extract_text(data, file_name)
    except DocumentError as exc:
        await show_step_prompt(
            context,
            session,
            f"No se pudo analizar el documento: {exc.user_message}",
            fresh=True,
        )
        return
    example = extracted.strip()
    if not example:
        await show_step_prompt(
            context, session, "El documento no contiene texto.", fresh=True
        )
        return
    limit = max(1, int(settings.max_example_item_chars))
    truncated = len(example) > limit
    if truncated:
        example = example[:limit].rstrip()
    examples = session.state.get("examples")
    if not isinstance(examples, list):
        examples = []
    examples.append(example)
    session.state["examples"] = examples
    name = _session_tag_name(session)
    target = f" para «{name}»" if name else ""
    notice = (
        f"Paso 3 de 3 — Documento analizado correctamente y guardado como ejemplo "
        f"de estilo{target}."
    )
    if truncated:
        notice += f" Se usó un fragmento de hasta {limit} caracteres."
    await _replace_with_example_confirmation(
        context,
        session,
        f"{notice}\n\n"
        f"Documento: «{file_name}».\n\n"
        "¿Quieres agregar más ejemplos o terminar?\n\n"
        "Usa /cancelar para cancelar.",
    )


# --------------------------------------------------- entradas durante un flujo
async def handle_config_input(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    session: ConfigSession,
) -> None:
    message = update.effective_message
    if message is None:
        return
    db = get_db(context)
    settings = get_settings(context)
    user_id = session.user_id
    step = session.step
    # Solo un mensaje de texto real cuenta como valor; el pie de una foto o un
    # documento no debe guardarse como nombre ni como ejemplo.
    if message.document is not None or _is_unsupported_media(message):
        text = None
    else:
        text = message.text

    if step in ("new_examples", "edit_add_examples"):
        if message.document is not None:
            await _capture_document_example(context, session, message)
            return
        if text is None:
            await show_step_prompt(context, session, CAPTURE_ONLY_TEXT, fresh=True)
            return
        example = text.strip()
        if not example:
            return
        if len(example) > settings.max_example_item_chars:
            await show_step_prompt(
                context,
                session,
                "El ejemplo es demasiado largo. Envía un texto más corto.",
                fresh=True,
            )
            return
        examples = session.state.get("examples")
        if not isinstance(examples, list):
            examples = []
        examples.append(example)
        session.state["examples"] = examples
        await _replace_with_example_confirmation(
            context, session, example_added_text(session)
        )
        return

    if step == "nueva_name":
        if text is None:
            warning = (
                NAME_STEP_DOCUMENT_TEXT
                if message.document is not None
                else NAME_STEP_ONLY_TEXT
            )
            await show_step_prompt(context, session, warning, fresh=True)
            return
        name, error = clean_tag_name(text)
        if error or not name:
            await show_step_prompt(
                context,
                session,
                f"No se pudo usar ese nombre: {error or 'nombre inválido.'}",
                fresh=True,
            )
            return
        existing = await db.find_tag_by_name(user_id, name)
        if existing is not None:
            await show_step_prompt(
                context,
                session,
                "Ya tienes una etiqueta con ese nombre. Envía otro nombre.",
                fresh=True,
            )
            return
        session.state["name"] = name
        session.step = "new_choose"
        await show_step_prompt(context, session, fresh=True)
        return

    if step == "edit_rename":
        if text is None:
            await show_step_prompt(context, session, VALUE_STEP_ONLY_TEXT, fresh=True)
            return
        tag = await db.get_tag(user_id, session.tag_id) if session.tag_id is not None else None
        if tag is None:
            await db.clear_config(user_id)
            await _replace_flow_prompt_and_close(
                context, session, "La etiqueta ya no está disponible."
            )
            return
        new_name, error = clean_tag_name(text)
        if error or not new_name:
            await show_step_prompt(
                context,
                session,
                f"No se pudo usar ese nombre: {error or 'nombre inválido.'}",
                fresh=True,
            )
            return
        existing = await db.find_tag_by_name(user_id, new_name)
        if existing is not None:
            if existing.id == tag.id:
                msg = "Ese es el nombre actual. Envía un nombre diferente."
            else:
                msg = "Ya tienes una etiqueta con ese nombre. Envía otro nombre."
            await show_step_prompt(context, session, msg, fresh=True)
            return
        try:
            renamed = await db.rename_tag(user_id, tag.id, new_name)
        except DuplicateTagError:
            await show_step_prompt(
                context,
                session,
                "Ya tienes una etiqueta con ese nombre. Envía otro nombre.",
                fresh=True,
            )
            return
        except NotFoundError:
            await db.clear_config(user_id)
            await _replace_flow_prompt_and_close(
                context, session, "La etiqueta ya no está disponible."
            )
            return
        await db.clear_config(user_id)
        await _replace_flow_prompt_and_close(
            context, session, f"Etiqueta renombrada a «{renamed.name}»."
        )
        return

    if step == "new_choose":
        name = _session_tag_name(session) or ""
        warning = (
            NEW_CHOOSE_DOCUMENT_GUARD_TEXT.format(name=name)
            if message.document is not None
            else NEW_CHOOSE_GUARD_TEXT.format(name=name)
        )
        await show_step_prompt(context, session, warning, fresh=True)
        return

    # Pasos que esperan botones: cualquier texto se responde recordando el paso.
    if step in (
        "edit_action",
        "edit_delete_examples",
        "edit_delete_confirm",
        "del_confirm",
        "edit_pick_tag",
        "del_pick_tag",
    ):
        await show_step_prompt(context, session, BUTTON_STEP_ONLY_TEXT, fresh=True)
        return

    await db.clear_config(user_id)
    await _replace_flow_prompt_and_close(
        context,
        session,
        "La configuración ya no es válida. Puedes empezar de nuevo con /nueva, /editar o /eliminar.",
    )


# ---------------------------------------------------------------- ciclo de vida
async def post_init(application: Application) -> None:
    settings: Settings = application.bot_data["settings"]
    db = await Database.connect(settings.database_path)
    application.bot_data["db"] = db
    application.bot_data["rewriter"] = StyleRewriter(settings)
    try:
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat(timespec="seconds")
        await db.expire_stale_pending(cutoff)
    except Exception:
        logger.exception("No se pudieron expirar solicitudes antiguas")
    try:
        await application.bot.set_my_commands(MENU_COMMANDS)
    except TelegramError:
        logger.exception("No se pudo configurar el menú de comandos")
    logger.info("Bot iniciado y base de datos lista")


async def post_shutdown(application: Application) -> None:
    rewriter: StyleRewriter | None = application.bot_data.get("rewriter")
    if rewriter is not None:
        try:
            await rewriter.aclose()
        except Exception:
            logger.exception("Error cerrando el cliente del modelo")
    db: Database | None = application.bot_data.get("db")
    if db is not None:
        try:
            await db.close()
        except Exception:
            logger.exception("Error cerrando la base de datos")


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.error("Error no controlado", exc_info=context.error)
    if not isinstance(update, Update):
        return
    try:
        if update.callback_query is not None:
            await _safe_answer(
                update.callback_query,
                "Ocurrió un error inesperado. Inténtalo de nuevo.",
                show_alert=True,
            )
        elif update.effective_message is not None:
            await update.effective_message.reply_text(
                "Ocurrió un error inesperado. Inténtalo de nuevo más tarde."
            )
    except TelegramError:
        pass


def register_handlers(application: Application) -> None:
    application.add_handler(
        CommandHandler("cancelar", cmd_cancelar, filters=filters.ChatType.PRIVATE)
    )
    application.add_handler(
        CommandHandler(
            ["nueva", "editar", "eliminar"], cmd_manage, filters=filters.ChatType.PRIVATE
        )
    )
    application.add_handler(
        CommandHandler("start", cmd_start, filters=filters.ChatType.PRIVATE)
    )
    application.add_handler(MessageHandler(filters.COMMAND, handle_unknown_command))
    application.add_handler(CallbackQueryHandler(on_callback))
    application.add_handler(
        MessageHandler(filters.UpdateType.MESSAGE & ~filters.COMMAND, on_message)
    )
    application.add_error_handler(on_error)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # Evita que httpx registre URLs con el token del bot u otros secretos.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    try:
        settings = load_settings()
    except ConfigError as exc:
        raise SystemExit(f"Error de configuración: {exc}") from exc
    application = (
        ApplicationBuilder()
        .token(settings.bot_token)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .concurrent_updates(True)
        .build()
    )
    application.bot_data["settings"] = settings
    register_handlers(application)
    application.run_polling(
        allowed_updates=Update.ALL_TYPES, drop_pending_updates=True
    )


if __name__ == "__main__":
    main()
