"""Pruebas de flujos completos del bot con Telegram, base y modelo simulados."""

from __future__ import annotations

import os
import tempfile
import unittest

from telegram import Message
from telegram.constants import ChatType

import bot as botmod
from documents import extract_text, render_document
from llm import LLMError, StyleRewriter
from tests_fakes import FakeDocument, Harness


async def pending_count(h: Harness) -> int:
    cursor = await h.db.conn.execute("SELECT COUNT(*) AS n FROM pending_transcriptions")
    row = await cursor.fetchone()
    await cursor.close()
    return int(row["n"])


def picker_pending_id(h: Harness, message_id: int) -> int:
    for b in h.buttons(message_id):
        data = b.callback_data or ""
        if data.startswith("tr:"):
            return int(data.split(":")[1])
    raise AssertionError("El selector no tiene botones de etiqueta")


class BotTestCase(unittest.IsolatedAsyncioTestCase):
    settings_kwargs: dict = {}

    async def asyncSetUp(self):
        self.h = await Harness.create(**self.settings_kwargs)

    async def asyncTearDown(self):
        await self.h.close()

    async def start_manage(self, command: str = "/nueva", user_id: int = 1):
        cmd = await self.h.say(command, user_id=user_id)
        prompt = self.h.last_bot_message()
        return cmd, prompt["message_id"]


class LongExampleStorageTests(BotTestCase):
    settings_kwargs = {"max_example_item_chars": 50, "max_example_chars": 100}

    async def test_documento_ejemplo_se_guarda_completo_sin_recortar(self):
        h = self.h
        sample = "Frase de un ejemplo bastante larga para superar el límite. " * 5
        data = render_document(sample, ".txt")
        h.bot.files["doc-long"] = data
        await self.start_manage("/nueva")
        await h.say("Estilo largo")
        prompt_id = h.last_bot_message()["message_id"]
        await h.press(prompt_id, label="Agregar ejemplos")
        await h.say(
            document=FakeDocument("doc-long", "largo.txt", "text/plain", len(data))
        )
        confirm = h.last_bot_message()
        self.assertIn("Documento analizado correctamente", confirm["text"])
        self.assertNotIn("fragmento", confirm["text"].lower())
        await h.press(confirm["message_id"], label="Terminar")
        tag = await h.db.find_tag_by_name(1, "Estilo largo")
        self.assertIsNotNone(tag)
        examples = await h.db.list_examples(1, tag.id)
        self.assertEqual(
            [e.text for e in examples], [extract_text(data, "largo.txt")]
        )
        self.assertGreater(len(examples[0].text), 50)


# ================================================================ comandos
class MenuTests(BotTestCase):
    def test_menu_visible_solo_tres_comandos(self):
        self.assertEqual(
            [c.command for c in botmod.MENU_COMMANDS], ["nueva", "editar", "eliminar"]
        )
        self.assertNotIn("cancelar", [c.command for c in botmod.MENU_COMMANDS])

    async def test_comandos_no_se_transcriben(self):
        await self.h.db.create_tag_with_examples(1, "Estilo", ["ejemplo"])

        await self.h.say("/start")
        self.assertEqual(self.h.last_bot_message()["text"], botmod.START_TEXT)
        await self.h.say("/ayuda")
        self.assertEqual(self.h.last_bot_message()["text"], botmod.UNKNOWN_COMMAND_TEXT)
        self.assertEqual(await pending_count(self.h), 0)
        self.assertEqual(self.h.rewriter.calls, [])

        cmd, prompt_id = await self.start_manage("/nueva")
        self.assertNotIn("/cancelar", self.h.bot.messages[prompt_id]["text"].lower().replace("usa /cancelar", ""))
        await self.h.say("/cancelar")
        self.assertTrue(self.h.bot.messages[cmd.message_id]["deleted"])
        self.assertTrue(self.h.bot.messages[prompt_id]["deleted"])

    async def test_solo_chat_privado(self):
        await self.h.db.create_tag_with_examples(1, "Estilo", ["ejemplo"])
        await self.h.say("hola", chat_id=-100123, chat_type=ChatType.GROUP)
        await self.h.say("/nueva", chat_id=-100123, chat_type=ChatType.GROUP)
        await self.h.say("/cancelar", chat_id=-100123, chat_type=ChatType.GROUP)
        self.assertEqual(self.h.active_bot_messages(), [])
        self.assertEqual(await pending_count(self.h), 0)
        self.assertIsNone(await self.h.db.get_config(1))
        self.assertEqual(self.h.rewriter.calls, [])


class LifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_post_init_configura_menu_y_base_de_datos(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "data", "bot.db")
            h = Harness(database_path=db_path)
            await botmod.post_init(h.app)
            try:
                self.assertEqual(
                    [c.command for c in h.bot.commands], ["nueva", "editar", "eliminar"]
                )
                db = h.app.bot_data["db"]
                await db.create_tag(1, "Prueba")
                self.assertTrue(os.path.exists(db_path))
                self.assertIsInstance(h.app.bot_data["rewriter"], StyleRewriter)
            finally:
                await botmod.post_shutdown(h.app)


# ================================================================= /nueva
class NewTagFlowTests(BotTestCase):
    async def test_nueva_con_ejemplos_compromete_al_final(self):
        h = self.h
        cmd, prompt_id = await self.start_manage("/nueva")
        self.assertIn("Paso 1 de 3", h.bot.messages[prompt_id]["text"])
        self.assertIn("nombre de la nueva etiqueta", h.bot.messages[prompt_id]["text"])
        self.assertIsNone(h.bot.messages[prompt_id]["markup"])

        await h.say("Mi estilo")
        # La respuesta aparece como mensaje nuevo debajo del nombre y retira el paso 1.
        self.assertTrue(h.bot.messages[prompt_id]["deleted"])
        prompt_id = h.last_bot_message()["message_id"]
        self.assertIn("Paso 2 de 3", h.bot.messages[prompt_id]["text"])
        self.assertIn("«Mi estilo»", h.bot.messages[prompt_id]["text"])
        self.assertEqual(await h.db.list_tags(1), [])
        self.assertEqual((await h.db.get_config(1)).step, "new_choose")
        self.assertEqual(
            [b.text for b in h.buttons(prompt_id)], ["Agregar ejemplos", "Crear sin ejemplos"]
        )

        await h.press(prompt_id, label="Agregar ejemplos")
        capture_text = h.bot.messages[prompt_id]["text"]
        self.assertIn("Paso 3 de 3", capture_text)
        self.assertIn("«Mi estilo»", capture_text)
        self.assertIn("ejemplos de estilo", capture_text.lower())
        self.assertEqual([b.text for b in h.buttons(prompt_id)], ["Listo"])

        e1 = await h.say("Hola, soy así.")
        conf1 = h.last_bot_message()
        self.assertIn("Ejemplo agregado correctamente", conf1["text"])
        self.assertIn("«Mi estilo»", conf1["text"])
        self.assertEqual([b.text for b in h.buttons(conf1["message_id"])], ["Agregar más", "Terminar"])
        self.assertTrue(h.bot.messages[prompt_id]["deleted"])

        e2 = await h.say("Escribo corto y directo.")
        conf2 = h.last_bot_message()
        self.assertIn("Ejemplo agregado correctamente", conf2["text"])
        self.assertEqual([b.text for b in h.buttons(conf2["message_id"])], ["Agregar más", "Terminar"])
        self.assertTrue(h.bot.messages[conf1["message_id"]]["deleted"])
        self.assertEqual(await h.db.list_tags(1), [])  # nada guardado aún

        prompt_id = conf2["message_id"]
        cb = await h.press(prompt_id, label="Terminar")
        tags = await h.db.list_tags(1)
        self.assertEqual([t.name for t in tags], ["Mi estilo"])
        exs = await h.db.list_examples(1, tags[0].id)
        self.assertEqual([e.text for e in exs], ["Hola, soy así.", "Escribo corto y directo."])
        self.assertEqual(h.bot.messages[prompt_id]["text"], "Etiqueta «Mi estilo» creada.")
        self.assertIsNone(h.bot.messages[prompt_id]["markup"])
        self.assertIsNone(await h.db.get_config(1))
        self.assertEqual(await h.db.get_flow_messages(1), [])
        self.assertEqual(cb.answers[-1]["text"], None)
        self.assertEqual([m["message_id"] for m in h.active_bot_messages()], [prompt_id])
        for m in (cmd, e1, e2):
            self.assertFalse(h.bot.messages[m.message_id]["deleted"])

    async def test_nueva_sin_ejemplos(self):
        h = self.h
        cmd, prompt_id = await self.start_manage("/nueva")
        await h.say("Directo")
        prompt_id = h.last_bot_message()["message_id"]
        await h.press(prompt_id, label="Crear sin ejemplos")
        tags = await h.db.list_tags(1)
        self.assertEqual([t.name for t in tags], ["Directo"])
        self.assertEqual(await h.db.list_examples(1, tags[0].id), [])
        self.assertIn("sin ejemplos", h.bot.messages[prompt_id]["text"])
        self.assertIsNone(h.bot.messages[prompt_id]["markup"])
        self.assertIsNone(await h.db.get_config(1))

    async def test_nueva_nombre_invalido_y_duplicado(self):
        h = self.h
        await h.db.create_tag(1, "Existente")
        await h.db.create_tag(2, "DeOtro")
        cmd, prompt_id = await self.start_manage("/nueva")

        await h.say("Existente")
        self.assertIn(
            "Ya tienes una etiqueta con ese nombre", h.last_bot_message()["text"]
        )
        self.assertEqual((await h.db.get_config(1)).step, "nueva_name")
        self.assertEqual([t.name for t in await h.db.list_tags(1)], ["Existente"])

        await h.say("con / barra")
        self.assertIn("No se pudo usar ese nombre", h.last_bot_message()["text"])
        self.assertEqual((await h.db.get_config(1)).step, "nueva_name")

        await h.say("#" + "x" * 40)
        self.assertIn("demasiado largo", h.last_bot_message()["text"])
        self.assertEqual((await h.db.get_config(1)).step, "nueva_name")

        await h.say("   ")
        self.assertIn("no puede estar vacío", h.last_bot_message()["text"])
        self.assertEqual((await h.db.get_config(1)).step, "nueva_name")

        # El nombre de otro usuario no bloquea al mío; el # inicial se quita.
        await h.say("#DeOtro")
        prompt_id = h.last_bot_message()["message_id"]
        self.assertIn("«DeOtro»", h.bot.messages[prompt_id]["text"])
        self.assertEqual((await h.db.get_config(1)).step, "new_choose")

        await h.press(prompt_id, label="Crear sin ejemplos")
        names = sorted(t.name for t in await h.db.list_tags(1))
        self.assertEqual(names, ["DeOtro", "Existente"])
        mine = await h.db.find_tag_by_name(1, "DeOtro")
        theirs = await h.db.find_tag_by_name(2, "DeOtro")
        self.assertNotEqual(mine.id, theirs.id)

    async def test_listo_sin_ejemplos_avisa_y_no_crea(self):
        h = self.h
        cmd, prompt_id = await self.start_manage("/nueva")
        await h.say("Vacía")
        prompt_id = h.last_bot_message()["message_id"]
        await h.press(prompt_id, label="Agregar ejemplos")
        cb = await h.press(prompt_id, label="Listo")
        self.assertTrue(cb.answers[-1]["show_alert"])
        self.assertIn("al menos un ejemplo", cb.answers[-1]["text"])
        self.assertEqual(await h.db.list_tags(1), [])
        self.assertEqual((await h.db.get_config(1)).step, "new_examples")

        await h.say("Ahora sí")
        confirm = h.last_bot_message()
        self.assertIn("Ejemplo agregado correctamente", confirm["text"])
        await h.press(confirm["message_id"], label="Terminar")
        tags = await h.db.list_tags(1)
        self.assertEqual([t.name for t in tags], ["Vacía"])
        self.assertEqual(await h.db.count_examples(1, tags[0].id), 1)

    async def test_nueva_documentos_pdf_docx_txt_como_ejemplo(self):
        h = self.h
        cases = [
            ("PDF", "muestra.pdf", ".pdf", "Ejemplo de estilo en PDF."),
            ("DOCX", "muestra.docx", ".docx", "Ejemplo de estilo en DOCX."),
            ("TXT", "muestra.txt", ".txt", "Ejemplo de estilo en TXT."),
        ]
        for i, (name, filename, ext, sample) in enumerate(cases):
            with self.subTest(name=name):
                data = render_document(sample, ext)
                file_id = f"ejemplo-doc-{i}"
                h.bot.files[file_id] = data
                cmd, prompt_id = await self.start_manage("/nueva")
                await h.say(name)
                prompt_id = h.last_bot_message()["message_id"]
                await h.press(prompt_id, label="Agregar ejemplos")
                await h.say(
                    document=FakeDocument(
                        file_id, filename, "application/octet-stream", len(data)
                    )
                )
                prompt_id = h.last_bot_message()["message_id"]
                self.assertIn(
                    "Documento analizado correctamente",
                    h.bot.messages[prompt_id]["text"],
                )
                self.assertEqual(
                    [b.text for b in h.buttons(prompt_id)], ["Agregar más", "Terminar"]
                )
                # Provisional: la etiqueta aún no existe.
                self.assertIsNone(await h.db.find_tag_by_name(1, name))
                await h.press(prompt_id, label="Terminar")
                tag = await h.db.find_tag_by_name(1, name)
                self.assertIsNotNone(tag)
                examples = await h.db.list_examples(1, tag.id)
                self.assertEqual([e.text for e in examples], [extract_text(data, filename)])
                self.assertEqual(
                    h.bot.messages[prompt_id]["text"], f"Etiqueta «{name}» creada."
                )

    async def test_documento_en_paso_1_no_se_usa_como_nombre(self):
        h = self.h
        cmd, prompt_id = await self.start_manage("/nueva")
        data = render_document("Ejemplo de estilo temprano.", ".txt")
        h.bot.files["doc-early"] = data
        await h.say(
            document=FakeDocument(
                "doc-early", "El infierno verde en Cuba.txt", "text/plain", len(data)
            )
        )
        session = await h.db.get_config(1)
        self.assertEqual(session.step, "nueva_name")
        self.assertIsNone(session.state.get("name"))
        self.assertFalse(session.state.get("examples"))
        self.assertEqual(await h.db.list_tags(1), [])
        warning = h.last_bot_message()
        self.assertNotEqual(warning["message_id"], prompt_id)
        self.assertTrue(h.bot.messages[prompt_id]["deleted"])
        text = warning["text"]
        self.assertIn("Paso 1 de 3", text)
        self.assertIn("Primero necesito el nombre", text)
        self.assertIn("Escribe el nombre", text)
        self.assertEqual(h.buttons(warning["message_id"]), [])

        # El nombre sigue siendo el que escribe el usuario, no el archivo.
        await h.say("humor")
        session = await h.db.get_config(1)
        self.assertEqual(session.step, "new_choose")
        self.assertEqual(session.state["name"], "humor")
        step2 = h.last_bot_message()
        self.assertNotEqual(step2["message_id"], warning["message_id"])
        self.assertTrue(h.bot.messages[warning["message_id"]]["deleted"])
        self.assertIn("Paso 2 de 3", step2["text"])
        self.assertIn("«humor»", step2["text"])
        self.assertEqual(
            [b.text for b in h.buttons(step2["message_id"])],
            ["Agregar ejemplos", "Crear sin ejemplos"],
        )

    async def test_paso_2_exige_boton_y_conserva_nombre_humor(self):
        h = self.h
        cmd, first_prompt_id = await self.start_manage("/nueva")
        await h.say("humor")
        self.assertEqual((await h.db.get_config(1)).step, "new_choose")
        self.assertEqual((await h.db.get_config(1)).state["name"], "humor")
        self.assertTrue(h.bot.messages[first_prompt_id]["deleted"])
        prompt_id = h.last_bot_message()["message_id"]
        self.assertIn("«humor»", h.bot.messages[prompt_id]["text"])

        filename = "El infierno verde en Cuba. Crónica.txt"
        data = render_document("Ejemplo de estilo desde archivo.", ".txt")
        h.bot.files["doc-humor"] = data
        # Enviar el documento antes de pulsar el botón no lo consume ni cambia el nombre.
        await h.say(
            document=FakeDocument("doc-humor", filename, "text/plain", len(data))
        )
        session = await h.db.get_config(1)
        self.assertEqual(session.step, "new_choose")
        self.assertEqual(session.state["name"], "humor")
        self.assertFalse(session.state.get("examples"))
        self.assertEqual(await h.db.list_tags(1), [])
        self.assertTrue(h.bot.messages[prompt_id]["deleted"])
        prompt_id = h.last_bot_message()["message_id"]
        text = h.bot.messages[prompt_id]["text"]
        self.assertIn("Paso 2 de 3", text)
        self.assertIn("ya está confirmado", text.lower())
        self.assertIn("no se guardó", text.lower())
        self.assertIn("«humor»", text)
        self.assertEqual(
            [b.text for b in h.buttons(prompt_id)], ["Agregar ejemplos", "Crear sin ejemplos"]
        )

        # Ahora sí elige agregar ejemplos y vuelve a enviar el documento.
        await h.press(prompt_id, label="Agregar ejemplos")
        self.assertEqual((await h.db.get_config(1)).step, "new_examples")
        await h.say(
            document=FakeDocument("doc-humor", filename, "text/plain", len(data))
        )
        confirm = h.last_bot_message()
        self.assertIn("Documento analizado correctamente", confirm["text"])
        self.assertIn("«humor»", confirm["text"])
        self.assertIn("agregar más ejemplos o terminar", confirm["text"].lower())
        self.assertEqual(
            [b.text for b in h.buttons(confirm["message_id"])], ["Agregar más", "Terminar"]
        )
        self.assertIsNone(await h.db.find_tag_by_name(1, "humor"))

        await h.press(confirm["message_id"], label="Terminar")
        tag = await h.db.find_tag_by_name(1, "humor")
        self.assertIsNotNone(tag)
        self.assertIsNone(await h.db.find_tag_by_name(1, "El infierno verde en Cuba. Crónica"))
        self.assertEqual(
            [e.text for e in await h.db.list_examples(1, tag.id)],
            [extract_text(data, filename)],
        )

    async def test_documento_invalido_durante_captura_no_estanca_el_flujo(self):
        h = self.h
        cmd, prompt_id = await self.start_manage("/nueva")
        await h.say("Con fallos")
        prompt_id = h.last_bot_message()["message_id"]
        await h.press(prompt_id, label="Agregar ejemplos")

        scanned = render_document("", ".pdf")
        h.bot.files["scan-example"] = scanned
        await h.say(
            document=FakeDocument("scan-example", "escaneado.pdf", "application/pdf", len(scanned))
        )
        self.assertIn("No se pudo analizar el documento", h.last_bot_message()["text"])

        h.bot.files["bad-example"] = b"esto no es un docx"
        await h.say(
            document=FakeDocument("bad-example", "roto.docx", "application/octet-stream", 19)
        )
        self.assertIn("No se pudo analizar el documento", h.last_bot_message()["text"])

        await h.say(document=FakeDocument("doc-malo", "contrato.doc", "application/msword", 10))
        self.assertIn("Formato no admitido", h.last_bot_message()["text"])
        self.assertEqual((await h.db.get_config(1)).state.get("examples"), [])

        await h.say("texto válido")
        confirm = h.last_bot_message()
        self.assertIn("Ejemplo agregado correctamente", confirm["text"])
        await h.press(confirm["message_id"], label="Terminar")
        tag = await h.db.find_tag_by_name(1, "Con fallos")
        self.assertIsNotNone(tag)
        self.assertEqual(
            [e.text for e in await h.db.list_examples(1, tag.id)], ["texto válido"]
        )

    async def test_nueva_cancelar_limpia_todo_el_flujo(self):
        h = self.h
        await h.db.create_tag_with_examples(1, "Previa", ["ejemplo previo"])
        old = await h.say("mensaje anterior al flujo")
        old_picker = h.last_picker()["message_id"]
        old_pending = picker_pending_id(h, old_picker)

        cmd, first_prompt_id = await self.start_manage("/nueva")
        name = await h.say("Temporal")
        prompt_id = h.last_bot_message()["message_id"]
        await h.press(prompt_id, label="Agregar ejemplos")
        ex1 = await h.say("ejemplo uno")
        ex2 = await h.say("ejemplo dos")
        # Un documento enviado durante el flujo también pertenece al flujo.
        h.bot.files["file-x"] = render_document("Ejemplo de estilo desde documento.", ".pdf")
        invalid = await h.say(document=FakeDocument("file-x", "x.pdf", "application/pdf", 100))
        doc_confirm = h.last_bot_message()
        self.assertIn(
            "analizado correctamente", doc_confirm["text"].lower()
        )
        # Un comando durante el flujo genera un aviso que también se borra.
        other_cmd = await h.say("/editar")
        reminder = h.last_bot_message()
        self.assertEqual(reminder["text"], botmod.FLOW_ACTIVE_REMINDER)

        cancel = await h.say("/cancelar")
        for mid in (
            cmd.message_id,
            first_prompt_id,
            prompt_id,
            name.message_id,
            ex1.message_id,
            ex2.message_id,
            invalid.message_id,
            doc_confirm["message_id"],
            other_cmd.message_id,
            reminder["message_id"],
            cancel.message_id,
        ):
            self.assertTrue(h.bot.messages[mid]["deleted"], f"no se borró {mid}")

        # No queda nada del flujo ni se envió confirmación.
        self.assertEqual([m["message_id"] for m in h.active_bot_messages()], [old_picker])
        self.assertEqual(h.bot.messages[old_picker]["text"], botmod.PICK_TAG_TEXT)
        self.assertFalse(h.bot.messages[old.message_id]["deleted"])
        # La etiqueta previa y el pendiente previo siguen intactos y utilizables.
        self.assertEqual([t.name for t in await h.db.list_tags(1)], ["Previa"])
        self.assertIsNone(await h.db.get_config(1))
        self.assertEqual(await h.db.get_flow_messages(1), [])
        self.assertEqual((await h.db.get_pending(old_pending)).status, "pending")
        await h.press(old_picker, label="#Previa")
        self.assertEqual(
            h.rewriter.calls, [{"text": "mensaje anterior al flujo", "examples": ["ejemplo previo"]}]
        )

    async def test_cancelar_sin_flujo_solo_borra_su_mensaje(self):
        h = self.h
        await h.say("hola sin etiquetas")
        reply_id = h.last_bot_message()["message_id"]
        first_cancel = await h.say("/cancelar")
        self.assertTrue(h.bot.messages[first_cancel.message_id]["deleted"])
        self.assertEqual([m["message_id"] for m in h.active_bot_messages()], [reply_id])
        self.assertEqual(h.bot.messages[reply_id]["text"], botmod.NO_TAGS_FOR_TRANSCRIBE_TEXT)

        # Con un selector de transcripción pendiente tampoco se toca nada más.
        await h.db.create_tag_with_examples(1, "Estilo", ["ejemplo"])
        await h.say("hola")
        picker_id = h.last_picker()["message_id"]
        before = [m["message_id"] for m in h.active_bot_messages()]
        second_cancel = await h.say("/cancelar")
        self.assertTrue(h.bot.messages[second_cancel.message_id]["deleted"])
        self.assertEqual([m["message_id"] for m in h.active_bot_messages()], before)
        self.assertEqual(h.last_picker()["message_id"], picker_id)
        self.assertEqual(h.rewriter.calls, [])

    async def test_multimedia_y_documentos_no_valen_como_nombre_ni_ejemplo(self):
        h = self.h
        cmd, prompt_id = await self.start_manage("/nueva")

        await h.say(document=FakeDocument("f1", "a.pdf", "application/pdf", 10))
        self.assertIn("Escribe el nombre", h.last_bot_message()["text"])
        self.assertEqual((await h.db.get_config(1)).step, "nueva_name")

        await h.say("Nombre en el pie", media={"photo": [object()]})
        self.assertIn("Escribe el nombre", h.last_bot_message()["text"])
        self.assertEqual((await h.db.get_config(1)).step, "nueva_name")

        await h.say("Con media")
        self.assertEqual((await h.db.get_config(1)).step, "new_choose")
        prompt_id = h.last_bot_message()["message_id"]
        await h.say("pie de foto", media={"photo": [object()]})
        self.assertIn("Paso 2 de 3", h.last_bot_message()["text"])
        self.assertIn("ya está confirmado", h.last_bot_message()["text"].lower())
        self.assertEqual((await h.db.get_config(1)).step, "new_choose")
        prompt_id = h.last_bot_message()["message_id"]
        await h.press(prompt_id, label="Agregar ejemplos")

        await h.say("pie de foto", media={"photo": [object()]})
        self.assertIn("no fotos", h.last_bot_message()["text"])
        await h.say(media={"voice": object()})
        self.assertIn("no fotos", h.last_bot_message()["text"])
        await h.say(media={"sticker": object()})
        self.assertEqual((await h.db.get_config(1)).state.get("examples"), [])

        # Un TXT válido se analiza y se guarda como ejemplo provisional.
        h.bot.files["f2"] = "Ejemplo desde archivo.".encode("utf-8")
        doc_msg = await h.say(document=FakeDocument("f2", "b.txt", "text/plain", 5))
        prompt_id = h.last_bot_message()["message_id"]
        self.assertIn("Documento analizado correctamente", h.bot.messages[prompt_id]["text"])
        self.assertIn("agregar más ejemplos o terminar", h.bot.messages[prompt_id]["text"].lower())
        self.assertEqual(
            [b.text for b in h.buttons(prompt_id)], ["Agregar más", "Terminar"]
        )
        self.assertEqual(
            (await h.db.get_config(1)).state.get("examples"),
            ["Ejemplo desde archivo."],
        )
        self.assertEqual(await h.db.list_tags(1), [])
        await h.press(prompt_id, label="Agregar más")
        self.assertIn("ejemplos de estilo", h.bot.messages[prompt_id]["text"].lower())
        self.assertEqual([b.text for b in h.buttons(prompt_id)], ["Listo"])

        await h.say("ejemplo real")
        self.assertEqual(
            (await h.db.get_config(1)).state.get("examples"),
            ["Ejemplo desde archivo.", "ejemplo real"],
        )
        final_confirm = h.last_bot_message()
        await h.press(final_confirm["message_id"], label="Terminar")
        tag = await h.db.find_tag_by_name(1, "Con media")
        self.assertIsNotNone(tag)
        self.assertEqual(
            [e.text for e in await h.db.list_examples(1, tag.id)],
            ["Ejemplo desde archivo.", "ejemplo real"],
        )
        self.assertFalse(h.bot.messages[doc_msg.message_id]["deleted"])

    async def test_comando_en_flujo_no_inicia_otro_ni_transcribe(self):
        h = self.h
        await h.db.create_tag_with_examples(1, "Estilo", ["ejemplo"])
        cmd, prompt_id = await self.start_manage("/nueva")
        other_cmd = await h.say("/editar")
        reminder = h.last_bot_message()
        self.assertEqual(reminder["text"], botmod.FLOW_ACTIVE_REMINDER)
        self.assertNotEqual(reminder["message_id"], prompt_id)
        session = await h.db.get_config(1)
        self.assertEqual((session.command, session.step), ("nueva", "nueva_name"))
        self.assertEqual(await pending_count(h), 0)

        cancel = await h.say("/cancelar")
        for mid in (cmd.message_id, other_cmd.message_id, reminder["message_id"], prompt_id, cancel.message_id):
            self.assertTrue(h.bot.messages[mid]["deleted"], f"no se borró {mid}")
        self.assertEqual(h.active_bot_messages(), [])


# ================================================================= /editar
class EditFlowTests(BotTestCase):
    async def test_editar_agregar_ejemplos(self):
        h = self.h
        tag = await h.db.create_tag_with_examples(1, "Estilo", ["Base"])
        cmd, picker_id = await self.start_manage("/editar")
        self.assertIn("Elige la etiqueta que quieres editar", h.bot.messages[picker_id]["text"])
        self.assertEqual([b.text for b in h.buttons(picker_id)], ["#Estilo"])

        await h.press(picker_id, label="#Estilo")
        self.assertIn("¿Qué quieres hacer con la etiqueta «Estilo»?", h.bot.messages[picker_id]["text"])
        self.assertEqual(
            [b.text for b in h.buttons(picker_id)],
            ["Agregar ejemplos", "Renombrar", "Eliminar ejemplos"],
        )

        await h.press(picker_id, label="Agregar ejemplos")
        self.assertIn("Paso 3 de 3", h.bot.messages[picker_id]["text"])
        self.assertIn("«Estilo»", h.bot.messages[picker_id]["text"])
        self.assertEqual([b.text for b in h.buttons(picker_id)], ["Listo"])
        await h.say("Nuevo uno")
        conf1 = h.last_bot_message()
        self.assertIn("Ejemplo agregado correctamente", conf1["text"])
        self.assertTrue(h.bot.messages[picker_id]["deleted"])
        await h.say("Nuevo dos")
        conf2 = h.last_bot_message()
        self.assertIn("Ejemplo agregado correctamente", conf2["text"])
        self.assertTrue(h.bot.messages[conf1["message_id"]]["deleted"])
        self.assertEqual(await h.db.count_examples(1, tag.id), 1)  # aún sin guardar

        final_id = conf2["message_id"]
        await h.press(final_id, label="Terminar")
        self.assertEqual(await h.db.count_examples(1, tag.id), 3)
        self.assertEqual(
            [e.text for e in await h.db.list_examples(1, tag.id)],
            ["Base", "Nuevo uno", "Nuevo dos"],
        )
        self.assertEqual(
            h.bot.messages[final_id]["text"], "Ejemplos agregados a la etiqueta «Estilo»."
        )
        self.assertIsNone(h.bot.messages[final_id]["markup"])
        self.assertIsNone(await h.db.get_config(1))
        self.assertEqual([m["message_id"] for m in h.active_bot_messages()], [final_id])

    async def test_editar_agregar_ejemplos_desde_documento(self):
        h = self.h
        tag = await h.db.create_tag_with_examples(1, "Base", ["ejemplo previo"])
        cmd, prompt_id = await self.start_manage("/editar")
        await h.press(prompt_id, label="#Base")
        await h.press(prompt_id, label="Agregar ejemplos")
        data = render_document("Nuevo ejemplo desde DOCX.", ".docx")
        h.bot.files["doc-edit"] = data
        await h.say(
            document=FakeDocument("doc-edit", "nuevo.docx", "application/octet-stream", len(data))
        )
        prompt_id = h.last_bot_message()["message_id"]
        self.assertIn("Documento analizado correctamente", h.bot.messages[prompt_id]["text"])
        self.assertEqual(
            [e.text for e in await h.db.list_examples(1, tag.id)], ["ejemplo previo"]
        )
        await h.press(prompt_id, label="Terminar")
        examples = await h.db.list_examples(1, tag.id)
        self.assertEqual(
            [e.text for e in examples], ["ejemplo previo", "Nuevo ejemplo desde DOCX."]
        )
        self.assertEqual(h.bot.messages[prompt_id]["text"], "Ejemplos agregados a la etiqueta «Base».")

    async def test_editar_renombrar_validaciones_y_exito(self):
        h = self.h
        tag = await h.db.create_tag_with_examples(1, "Original", ["Ejemplo"])
        other = await h.db.create_tag_with_examples(1, "Otro", ["Ejemplo otro"])
        cmd, prompt_id = await self.start_manage("/editar")
        await h.press(prompt_id, label="#Original")
        await h.press(prompt_id, label="Renombrar")
        self.assertIn("Envía el nuevo nombre para la etiqueta «Original»", h.bot.messages[prompt_id]["text"])
        self.assertIsNone(h.bot.messages[prompt_id]["markup"])

        dup = await h.say("Otro")
        self.assertIn(
            "Ya tienes una etiqueta con ese nombre", h.last_bot_message()["text"]
        )
        self.assertTrue(h.bot.messages[prompt_id]["deleted"])
        same = await h.say(" original ")
        self.assertIn("Ese es el nombre actual", h.last_bot_message()["text"])
        invalido = await h.say("a/b")
        self.assertIn("No se pudo usar ese nombre", h.last_bot_message()["text"])
        last_prompt = h.last_bot_message()["message_id"]
        self.assertEqual((await h.db.get_tag(1, tag.id)).name, "Original")
        self.assertEqual((await h.db.get_tag(1, other.id)).name, "Otro")
        self.assertEqual((await h.db.get_config(1)).step, "edit_rename")

        ok = await h.say("  Nuevo   Nombre ")
        final = h.last_bot_message()
        self.assertEqual(final["text"], "Etiqueta renombrada a «Nuevo Nombre».")
        self.assertTrue(h.bot.messages[last_prompt]["deleted"])
        self.assertNotIn(final["message_id"], (prompt_id, last_prompt))
        self.assertEqual((await h.db.get_tag(1, tag.id)).name, "Nuevo Nombre")
        self.assertEqual((await h.db.get_tag(1, other.id)).name, "Otro")
        self.assertEqual(len(await h.db.list_examples(1, tag.id)), 1)
        self.assertIsNone(final["markup"])
        self.assertIsNone(await h.db.get_config(1))
        self.assertEqual(
            [m["message_id"] for m in h.active_bot_messages()], [final["message_id"]]
        )
        # Los mensajes del flujo completado no se borran solos.
        for m in (cmd, dup, same, invalido, ok):
            self.assertFalse(h.bot.messages[m.message_id]["deleted"])

    async def test_editar_eliminar_ejemplos_flujo_completo(self):
        h = self.h
        tag = await h.db.create_tag_with_examples(1, "Estilo", ["Ejemplo uno", "Ejemplo dos"])
        ex = await h.db.list_examples(1, tag.id)
        cmd, prompt_id = await self.start_manage("/editar")
        await h.press(prompt_id, label="#Estilo")
        await h.press(prompt_id, label="Eliminar ejemplos")
        self.assertIn("Selecciona los ejemplos que quieres eliminar", h.bot.messages[prompt_id]["text"])
        self.assertEqual(
            [b.text for b in h.buttons(prompt_id) if ":etog:" in b.callback_data],
            ["☐ Ejemplo uno", "☐ Ejemplo dos"],
        )
        self.assertEqual(
            [b.text for b in h.buttons(prompt_id) if ":econfirm" in b.callback_data],
            ["Confirmar eliminación"],
        )

        # Confirmar sin nada marcado solo avisa.
        cb = await h.press(prompt_id, label="Confirmar eliminación")
        self.assertTrue(cb.answers[-1]["show_alert"])
        self.assertIn("al menos un ejemplo", cb.answers[-1]["text"])
        self.assertEqual((await h.db.get_config(1)).step, "edit_delete_examples")
        self.assertEqual(await h.db.count_examples(1, tag.id), 2)

        # Marcar, desmarcar y volver a marcar.
        await h.press(prompt_id, data_contains=f":etog:{ex[0].id}:")
        self.assertEqual(
            [b.text for b in h.buttons(prompt_id) if ":etog:" in b.callback_data],
            ["☑ Ejemplo uno", "☐ Ejemplo dos"],
        )
        await h.press(prompt_id, data_contains=f":etog:{ex[0].id}:")
        self.assertEqual(
            [b.text for b in h.buttons(prompt_id) if ":etog:" in b.callback_data],
            ["☐ Ejemplo uno", "☐ Ejemplo dos"],
        )
        await h.press(prompt_id, data_contains=f":etog:{ex[0].id}:")
        await h.press(prompt_id, label="Confirmar eliminación")
        self.assertEqual((await h.db.get_config(1)).step, "edit_delete_confirm")
        self.assertIn(
            "¿Eliminar los ejemplos seleccionados de «Estilo»?", h.bot.messages[prompt_id]["text"]
        )
        self.assertEqual([b.text for b in h.buttons(prompt_id)], ["Sí, eliminar", "Cancelar"])
        self.assertEqual(await h.db.count_examples(1, tag.id), 2)  # todavía no se borra

        # Cancelar la confirmación vuelve al selector sin selección.
        await h.press(prompt_id, label="Cancelar")
        self.assertEqual((await h.db.get_config(1)).step, "edit_delete_examples")
        self.assertEqual(
            [b.text for b in h.buttons(prompt_id) if ":etog:" in b.callback_data],
            ["☐ Ejemplo uno", "☐ Ejemplo dos"],
        )

        # Ahora sí: confirmar y eliminar.
        await h.press(prompt_id, data_contains=f":etog:{ex[0].id}:")
        await h.press(prompt_id, label="Confirmar eliminación")
        self.assertEqual(await h.db.count_examples(1, tag.id), 2)
        await h.press(prompt_id, label="Sí, eliminar")
        self.assertEqual(
            [e.text for e in await h.db.list_examples(1, tag.id)], ["Ejemplo dos"]
        )
        self.assertEqual(
            h.bot.messages[prompt_id]["text"], "Ejemplos eliminados de la etiqueta «Estilo»."
        )
        self.assertIsNone(h.bot.messages[prompt_id]["markup"])
        self.assertIsNone(await h.db.get_config(1))
        self.assertEqual([m["message_id"] for m in h.active_bot_messages()], [prompt_id])

    async def test_editar_eliminar_ejemplos_paginacion_conserva_seleccion(self):
        h = self.h
        tag = await h.db.create_tag_with_examples(
            1, "Estilo", [f"Ejemplo {i}" for i in range(1, 8)]
        )
        _, prompt_id = await self.start_manage("/editar")
        await h.press(prompt_id, label="#Estilo")
        await h.press(prompt_id, label="Eliminar ejemplos")

        page0 = [b.text for b in h.buttons(prompt_id) if ":etog:" in b.callback_data]
        self.assertEqual(
            page0,
            ["☐ Ejemplo 1", "☐ Ejemplo 2", "☐ Ejemplo 3", "☐ Ejemplo 4", "☐ Ejemplo 5", "☐ Ejemplo 6"],
        )
        self.assertIsNotNone(h.find_button(prompt_id, label="Siguiente ▶"))
        self.assertFalse([b for b in h.buttons(prompt_id) if b.text == "◀ Anterior"])

        await h.press(prompt_id, label_contains="Ejemplo 1")
        await h.press(prompt_id, label="Siguiente ▶")
        page1 = [b.text for b in h.buttons(prompt_id) if ":etog:" in b.callback_data]
        self.assertEqual(page1, ["☐ Ejemplo 7"])
        self.assertIsNotNone(h.find_button(prompt_id, label="◀ Anterior"))
        self.assertFalse([b for b in h.buttons(prompt_id) if b.text == "Siguiente ▶"])

        await h.press(prompt_id, label_contains="Ejemplo 7")
        self.assertEqual(
            [b.text for b in h.buttons(prompt_id) if ":etog:" in b.callback_data],
            ["☑ Ejemplo 7"],
        )
        # La selección de la página anterior se conserva.
        await h.press(prompt_id, label="◀ Anterior")
        self.assertEqual(
            [b.text for b in h.buttons(prompt_id) if b.text.startswith("☑")],
            ["☑ Ejemplo 1"],
        )

        await h.press(prompt_id, label="Confirmar eliminación")
        await h.press(prompt_id, label="Sí, eliminar")
        self.assertEqual(
            [e.text for e in await h.db.list_examples(1, tag.id)],
            [f"Ejemplo {i}" for i in range(2, 7)],
        )

    async def test_editar_cancelar_no_cambia_nada_y_botones_caducan(self):
        h = self.h
        tag = await h.db.create_tag_with_examples(1, "Estable", ["Uno", "Dos"])
        cmd, prompt_id = await self.start_manage("/editar")
        await h.press(prompt_id, label="#Estable")
        await h.press(prompt_id, label="Renombrar")
        bad = await h.say("x/y")
        cancel = await h.say("/cancelar")
        for mid in (cmd.message_id, prompt_id, bad.message_id, cancel.message_id):
            self.assertTrue(h.bot.messages[mid]["deleted"], f"no se borró {mid}")
        self.assertEqual(h.active_bot_messages(), [])
        self.assertEqual((await h.db.get_tag(1, tag.id)).name, "Estable")
        self.assertEqual(
            [e.text for e in await h.db.list_examples(1, tag.id)], ["Uno", "Dos"]
        )
        self.assertIsNone(await h.db.get_config(1))

        # Un botón viejo ya no ejecuta nada.
        cb = await h.press_raw(prompt_id, "v1:tokenviejo:eyes")
        self.assertTrue(cb.answers[-1]["show_alert"])
        self.assertIn("ya no está disponible", cb.answers[-1]["text"])
        self.assertEqual(
            [e.text for e in await h.db.list_examples(1, tag.id)], ["Uno", "Dos"]
        )

    async def test_editar_y_eliminar_sin_etiquetas(self):
        h = self.h
        await h.say("/editar")
        self.assertEqual(h.last_bot_message()["text"], botmod.NO_TAGS_FOR_EDIT_TEXT)
        await h.say("/eliminar")
        self.assertEqual(h.last_bot_message()["text"], botmod.NO_TAGS_FOR_EDIT_TEXT)
        self.assertIsNone(await h.db.get_config(1))

        # Una etiqueta sin ejemplos sí aparece para editar/eliminar.
        await h.db.create_tag(1, "Vacía")
        cmd, picker_id = await self.start_manage("/editar")
        self.assertEqual([b.text for b in h.buttons(picker_id)], ["#Vacía"])
        await h.press(picker_id, label="#Vacía")
        await h.press(picker_id, label="Eliminar ejemplos")
        self.assertIn("no tiene ejemplos para eliminar", h.bot.messages[picker_id]["text"])
        self.assertIsNone(await h.db.get_config(1))

        cmd, picker_id = await self.start_manage("/editar")
        await h.press(picker_id, label="#Vacía")
        await h.press(picker_id, label="Agregar ejemplos")
        await h.say("Primer ejemplo")
        confirm = h.last_bot_message()
        await h.press(confirm["message_id"], label="Terminar")
        self.assertEqual(await h.db.count_examples(1, (await h.db.find_tag_by_name(1, "Vacía")).id), 1)


# ================================================================= /eliminar
class DeleteTagFlowTests(BotTestCase):
    async def test_eliminar_confirma_y_borra_solo_lo_propio(self):
        h = self.h
        tag = await h.db.create_tag_with_examples(1, "Borrar", ["Uno", "Dos"])
        other = await h.db.create_tag_with_examples(2, "Borrar", ["Ajeno"])
        cmd, prompt_id = await self.start_manage("/eliminar")
        self.assertIn("Elige la etiqueta que quieres eliminar", h.bot.messages[prompt_id]["text"])
        self.assertEqual([b.text for b in h.buttons(prompt_id)], ["#Borrar"])

        await h.press(prompt_id, label="#Borrar")
        self.assertIn("¿Seguro que quieres eliminar la etiqueta «Borrar»?", h.bot.messages[prompt_id]["text"])
        self.assertIn("Se eliminarán también todos sus ejemplos.", h.bot.messages[prompt_id]["text"])
        self.assertEqual([b.text for b in h.buttons(prompt_id)], ["Sí, eliminar", "Cancelar"])
        self.assertIsNotNone(await h.db.get_tag(1, tag.id))

        await h.press(prompt_id, label="Sí, eliminar")
        self.assertIsNone(await h.db.get_tag(1, tag.id))
        self.assertEqual(
            [e.text for e in await h.db.list_examples(1, tag.id)], []
        )
        cursor = await h.db.conn.execute(
            "SELECT COUNT(*) AS n FROM examples WHERE user_id = 1"
        )
        row = await cursor.fetchone()
        await cursor.close()
        self.assertEqual(row["n"], 0)
        # La etiqueta homónima de otro usuario sigue intacta.
        self.assertIsNotNone(await h.db.get_tag(2, other.id))
        self.assertEqual(await h.db.count_examples(2, other.id), 1)

        self.assertEqual(h.bot.messages[prompt_id]["text"], "Etiqueta «Borrar» eliminada.")
        self.assertIsNone(h.bot.messages[prompt_id]["markup"])
        self.assertIsNone(await h.db.get_config(1))
        self.assertEqual([m["message_id"] for m in h.active_bot_messages()], [prompt_id])

        # Botón viejo: ya no hace nada.
        cb = await h.press_raw(prompt_id, "v1:tok:dyes")
        self.assertIn("ya no está disponible", cb.answers[-1]["text"])

    async def test_eliminar_cancelar_con_boton(self):
        h = self.h
        tag = await h.db.create_tag_with_examples(1, "Conservar", ["Uno"])
        cmd, prompt_id = await self.start_manage("/eliminar")
        await h.press(prompt_id, label="#Conservar")
        await h.press(prompt_id, label="Cancelar")
        self.assertEqual(h.bot.messages[prompt_id]["text"], "Eliminación cancelada.")
        self.assertIsNone(h.bot.messages[prompt_id]["markup"])
        self.assertIsNotNone(await h.db.get_tag(1, tag.id))
        self.assertEqual(await h.db.count_examples(1, tag.id), 1)
        self.assertIsNone(await h.db.get_config(1))
        self.assertEqual([m["message_id"] for m in h.active_bot_messages()], [prompt_id])

    async def test_eliminar_cancelar_con_comando(self):
        h = self.h
        tag = await h.db.create_tag_with_examples(1, "Conservar", ["Uno"])
        cmd, prompt_id = await self.start_manage("/eliminar")
        await h.press(prompt_id, label="#Conservar")
        cancel = await h.say("/cancelar")
        for mid in (cmd.message_id, prompt_id, cancel.message_id):
            self.assertTrue(h.bot.messages[mid]["deleted"])
        self.assertEqual(h.active_bot_messages(), [])
        self.assertIsNotNone(await h.db.get_tag(1, tag.id))
        self.assertEqual(await h.db.count_examples(1, tag.id), 1)
        self.assertIsNone(await h.db.get_config(1))

    async def test_selector_de_eliminar_muestra_todas_las_etiquetas(self):
        h = self.h
        await h.db.create_tag_with_examples(1, "Zeta", ["x"])
        await h.db.create_tag(1, "alfa")
        await h.db.create_tag(1, "Beta")
        await h.db.create_tag_with_examples(2, "Ajena", ["x"])
        _, prompt_id = await self.start_manage("/eliminar")
        self.assertEqual(
            [b.text for b in h.buttons(prompt_id)], ["#alfa", "#Beta", "#Zeta"]
        )


# ============================================================ transcripción
class TextTranscriptionTests(BotTestCase):
    async def test_texto_muestra_etiquetas_con_ejemplos_y_transcribe(self):
        h = self.h
        formal = await h.db.create_tag_with_examples(1, "Formal", ["Estimados, les escribo."])
        await h.db.create_tag_with_examples(1, "SinEjemplos", [])
        await h.db.create_tag_with_examples(2, "Ajeno", ["texto de otro"])

        msg = await h.say("hola mundo")
        picker = h.last_picker()
        picker_id = picker["message_id"]
        self.assertEqual(picker["text"], botmod.PICK_TAG_TEXT)
        self.assertEqual(picker["text"], "¿Con qué etiqueta quieres transcribirlo?")
        labels = [b.text for b in h.buttons(picker_id)]
        self.assertEqual(labels, ["#Formal", "Cancelar"])
        # La interfaz nunca muestra conteos.
        self.assertFalse(any(ch.isdigit() for ch in picker["text"] + " ".join(labels)))

        pending_id = picker_pending_id(h, picker_id)
        self.assertEqual((await h.db.get_pending(pending_id)).status, "pending")

        cb = await h.press(picker_id, label="#Formal")
        self.assertEqual(cb.answers[0]["text"], "Procesando…")
        self.assertEqual(
            h.rewriter.calls,
            [{"text": "hola mundo", "examples": ["Estimados, les escribo."]}],
        )
        self.assertEqual((await h.db.get_pending(pending_id)).status, "done")
        self.assertEqual(h.bot.messages[picker_id]["text"], "Transcripción completada con #Formal.")
        self.assertIsNone(h.bot.messages[picker_id]["markup"])
        result = h.last_bot_message()
        self.assertEqual(result["text"], "TEXTO REESCRITO")
        self.assertEqual(result["reply_to"], msg.message_id)
        self.assertEqual(result["chat_id"], 1)
        self.assertIsNone(result["markup"])
        self.assertEqual(len(h.active_bot_messages()), 2)

        # No hay etiqueta activa persistente: cada entrada vuelve a preguntar.
        msg2 = await h.say("otra cosa")
        picker2 = h.last_picker()
        self.assertNotEqual(picker2["message_id"], picker_id)
        self.assertEqual([b.text for b in h.buttons(picker2["message_id"])], ["#Formal", "Cancelar"])
        self.assertEqual(len(h.rewriter.calls), 1)
        await h.press(picker2["message_id"], label="#Formal")
        self.assertEqual(h.rewriter.calls[-1]["text"], "otra cosa")
        self.assertEqual(h.rewriter.calls[-1]["examples"], ["Estimados, les escribo."])
        self.assertEqual(len(h.rewriter.calls), 2)
        _ = msg2

    async def test_texto_sin_etiquetas_utilizables(self):
        h = self.h
        await h.db.create_tag_with_examples(1, "SinEjemplos", [])
        await h.db.create_tag_with_examples(2, "Ajeno", ["x"])
        await h.say("hola")
        self.assertEqual(h.last_bot_message()["text"], botmod.NO_TAGS_FOR_TRANSCRIBE_TEXT)
        self.assertEqual(await pending_count(h), 0)
        self.assertEqual(h.rewriter.calls, [])
        with self.assertRaises(AssertionError):
            h.last_picker()

        # Texto en blanco: no se responde nada.
        before = len(h.bot.messages)
        blank = await h.say("   \n  ")
        self.assertTrue(h.bot.messages[blank.message_id]["is_user"])
        self.assertEqual(len(h.bot.messages), before + 1)

    async def test_respuesta_larga_se_divide_en_varios_mensajes(self):
        h = self.h
        await h.db.create_tag_with_examples(1, "Estilo", ["ejemplo"])
        result = "\n\n".join(
            f"Párrafo {i} " + ("palabra " * 120) for i in range(5)
        )
        h.rewriter.result = result
        msg = await h.say("texto original")
        picker_id = h.last_picker()["message_id"]
        before_ids = set(h.bot.messages)
        await h.press(picker_id, label="#Estilo")
        new_ids = [mid for mid in h.bot.messages if mid not in before_ids]
        self.assertGreaterEqual(len(new_ids), 2)
        chunks = [h.bot.messages[mid]["text"] for mid in new_ids]
        self.assertTrue(all(len(c) <= botmod.TELEGRAM_SAFE_TEXT_CHUNK for c in chunks))
        self.assertEqual(" ".join(" ".join(chunks).split()), " ".join(result.split()))
        self.assertEqual(h.bot.messages[new_ids[0]]["reply_to"], msg.message_id)
        self.assertTrue(all(h.bot.messages[mid]["reply_to"] is None for mid in new_ids[1:]))

    async def test_boton_cancelar_y_botones_caducados(self):
        h = self.h
        tag = await h.db.create_tag_with_examples(1, "Estilo", ["ejemplo"])
        await h.say("hola")
        picker_id = h.last_picker()["message_id"]
        pending_id = picker_pending_id(h, picker_id)

        cb = await h.press(picker_id, label="Cancelar")
        self.assertEqual(cb.answers[-1]["text"], "Cancelada.")
        self.assertEqual(h.bot.messages[picker_id]["text"], "Transcripción cancelada.")
        self.assertIsNone(h.bot.messages[picker_id]["markup"])
        self.assertEqual((await h.db.get_pending(pending_id)).status, "canceled")
        self.assertEqual(h.rewriter.calls, [])
        self.assertEqual(len(h.active_bot_messages()), 1)

        cb2 = await h.press_raw(picker_id, f"tr:{pending_id}:{tag.id}")
        self.assertTrue(cb2.answers[-1]["show_alert"])
        self.assertIn("ya no está disponible", cb2.answers[-1]["text"])
        self.assertEqual(h.rewriter.calls, [])
        self.assertEqual((await h.db.get_pending(pending_id)).status, "canceled")

        cb3 = await h.press_raw(picker_id, f"trc:{pending_id}")
        self.assertTrue(cb3.answers[-1]["show_alert"])
        self.assertEqual(h.rewriter.calls, [])

        cb4 = await h.press_raw(picker_id, "tr:no:valido")
        self.assertTrue(cb4.answers[-1]["show_alert"])
        self.assertIn("no es válida", cb4.answers[-1]["text"])
        cb5 = await h.press_raw(picker_id, "otra:cosa")
        self.assertTrue(cb5.answers[-1]["show_alert"])
        self.assertIn("no reconocido", cb5.answers[-1]["text"])

    async def test_nueva_entrada_supera_pendiente_anterior(self):
        h = self.h
        await h.db.create_tag_with_examples(1, "Estilo", ["ejemplo"])
        await h.say("primero")
        picker1 = h.last_picker()["message_id"]
        p1 = picker_pending_id(h, picker1)
        await h.say("segundo")
        picker2 = h.last_picker()["message_id"]
        p2 = picker_pending_id(h, picker2)
        self.assertNotEqual(p1, p2)
        self.assertEqual((await h.db.get_pending(p1)).status, "superseded")

        cb = await h.press(picker1, label="#Estilo")
        self.assertTrue(cb.answers[-1]["show_alert"])
        self.assertIn("ya no está disponible", cb.answers[-1]["text"])
        self.assertEqual(h.bot.messages[picker1]["text"], "Esta solicitud ya no está disponible.")
        self.assertEqual(h.rewriter.calls, [])

        await h.press(picker2, label="#Estilo")
        self.assertEqual(
            h.rewriter.calls, [{"text": "segundo", "examples": ["ejemplo"]}]
        )
        self.assertEqual((await h.db.get_pending(p2)).status, "done")

    async def test_etiqueta_eliminada_antes_de_elegir(self):
        h = self.h
        tag = await h.db.create_tag_with_examples(1, "Estilo", ["ejemplo"])
        await h.say("hola")
        picker_id = h.last_picker()["message_id"]
        await h.db.delete_tag(1, tag.id)
        cb = await h.press(picker_id, label="#Estilo")
        self.assertTrue(cb.answers[-1]["show_alert"])
        self.assertIn("ya no está disponible", h.bot.messages[picker_id]["text"])
        self.assertEqual(h.rewriter.calls, [])
        self.assertEqual(h.bot.messages[picker_id]["markup"], None)

    async def test_error_del_modelo_y_error_inesperado(self):
        h = self.h
        await h.db.create_tag_with_examples(1, "Estilo", ["ejemplo"])
        mensaje = "El servicio de reescritura no está disponible en este momento. Inténtalo de nuevo más tarde."
        h.rewriter.error = LLMError(mensaje)
        await h.say("hola")
        picker_id = h.last_picker()["message_id"]
        pending_id = picker_pending_id(h, picker_id)
        await h.press(picker_id, label="#Estilo")
        self.assertEqual(h.bot.messages[picker_id]["text"], mensaje)
        self.assertEqual((await h.db.get_pending(pending_id)).status, "failed")
        self.assertEqual(len(h.active_bot_messages()), 1)

        h.rewriter.error = RuntimeError("fallo inesperado")
        await h.say("hola de nuevo")
        picker2 = h.last_picker()["message_id"]
        pending2 = picker_pending_id(h, picker2)
        await h.press(picker2, label="#Estilo")
        self.assertIn(
            "No se pudo completar la transcripción", h.bot.messages[picker2]["text"]
        )
        self.assertEqual((await h.db.get_pending(pending2)).status, "failed")

    async def test_otro_usuario_no_puede_usar_selector_ajeno(self):
        h = self.h
        await h.db.create_tag_with_examples(1, "Estilo", ["ejemplo"])
        await h.db.create_tag_with_examples(2, "EstiloDos", ["ejemplo dos"])
        await h.say("hola", user_id=1)
        picker_id = h.last_picker()["message_id"]
        pending_id = picker_pending_id(h, picker_id)

        cb = await h.press(picker_id, label="#Estilo", user_id=2)
        self.assertTrue(cb.answers[-1]["show_alert"])
        self.assertIn("no está disponible", cb.answers[-1]["text"])
        self.assertEqual(h.rewriter.calls, [])
        self.assertEqual((await h.db.get_pending(pending_id)).status, "pending")
        self.assertEqual(h.bot.messages[picker_id]["text"], botmod.PICK_TAG_TEXT)
        self.assertIsNotNone(h.bot.messages[picker_id]["markup"])

        cb = await h.press(picker_id, label="Cancelar", user_id=2)
        self.assertTrue(cb.answers[-1]["show_alert"])
        self.assertEqual((await h.db.get_pending(pending_id)).status, "pending")
        self.assertIsNotNone(h.bot.messages[picker_id]["markup"])

        # El dueño sí puede.
        await h.press(picker_id, label="#Estilo", user_id=1)
        self.assertEqual(len(h.rewriter.calls), 1)
        self.assertEqual((await h.db.get_pending(pending_id)).status, "done")

        # Y el usuario 1 no puede cancelar el selector del usuario 2.
        await h.say("hola2", user_id=2)
        picker2 = h.last_picker()["message_id"]
        pending2 = picker_pending_id(h, picker2)
        cb = await h.press(picker2, label="Cancelar", user_id=1)
        self.assertTrue(cb.answers[-1]["show_alert"])
        self.assertEqual((await h.db.get_pending(pending2)).status, "pending")
        self.assertEqual(h.bot.messages[picker2]["text"], botmod.PICK_TAG_TEXT)


# ============================================================== documentos
class DocumentTranscriptionTests(BotTestCase):
    async def _send_document(self, name: str, data: bytes, *, file_id: str, size: int | None = None, mime: str = "application/octet-stream"):
        h = self.h
        h.bot.files[file_id] = data
        doc = FakeDocument(file_id, name, mime, len(data) if size is None else size)
        msg = await h.say(document=doc)
        return msg

    async def test_documentos_docx_pdf_txt_ida_y_vuelta(self):
        h = self.h
        await h.db.create_tag_with_examples(1, "Estilo", ["ejemplo"])
        rewritten = "# Título\n\nContenido reescrito con ñ.\n\n- punto uno\n- punto dos"
        cases = [
            ("informe.docx", render_document("# Título\n\nContenido original.", ".docx"), "informe_transcrito.docx"),
            ("carta.PDF", render_document("# Carta\n\nContenido original.", ".pdf"), "carta_transcrito.pdf"),
            ("nota.txt", "Contenido original con ñ.".encode("utf-8"), "nota_transcrito.txt"),
        ]
        for i, (name, data, out_name) in enumerate(cases):
            with self.subTest(name=name):
                h.rewriter.calls.clear()
                h.rewriter.result = rewritten
                before_docs = len(h.bot.sent_documents)
                user_msg = await self._send_document(name, data, file_id=f"file-{i}", mime="application/octet-stream")
                picker_id = h.last_picker()["message_id"]
                pending_id = picker_pending_id(h, picker_id)
                await h.press(picker_id, label="#Estilo")

                self.assertEqual(len(h.rewriter.calls), 1)
                self.assertIn("Contenido original", h.rewriter.calls[0]["text"])
                self.assertEqual(h.rewriter.calls[0]["examples"], ["ejemplo"])
                self.assertEqual(len(h.bot.sent_documents), before_docs + 1)
                sent = h.bot.sent_documents[-1]
                self.assertEqual(sent["filename"], out_name)
                self.assertEqual(sent["chat_id"], 1)
                self.assertEqual(sent["reply_to"], user_msg.message_id)
                self.assertEqual((await h.db.get_pending(pending_id)).status, "done")
                self.assertEqual(h.bot.messages[picker_id]["text"], "Transcripción completada con #Estilo.")

                out = sent["content"]
                self.assertIsInstance(out, bytes)
                text = extract_text(out, sent["filename"])
                self.assertIn("Contenido reescrito con ñ.", text)
                self.assertIn("punto uno", text)
                self.assertIn("punto dos", text)
                if out_name.endswith(".docx"):
                    self.assertIn("# Título", text)
                if out_name.endswith(".txt"):
                    self.assertEqual(out, (rewritten + "\n").encode("utf-8"))

    async def test_pdf_escaneado_rechazado_sin_llamar_al_modelo(self):
        h = self.h
        await h.db.create_tag_with_examples(1, "Estilo", ["ejemplo"])
        data = render_document("", ".pdf")
        await self._send_document("escaneado.pdf", data, file_id="scan", mime="application/pdf")
        picker_id = h.last_picker()["message_id"]
        pending_id = picker_pending_id(h, picker_id)
        await h.press(picker_id, label="#Estilo")
        self.assertEqual(h.rewriter.calls, [])
        self.assertEqual(h.bot.sent_documents, [])
        status = h.bot.messages[picker_id]["text"]
        self.assertIn("No se pudo transcribir:", status)
        self.assertIn("escaneado", status)
        self.assertEqual((await h.db.get_pending(pending_id)).status, "failed")

    async def test_documento_no_admitido_o_corrupto(self):
        h = self.h
        await h.db.create_tag_with_examples(1, "Estilo", ["ejemplo"])

        await h.say(document=FakeDocument("f-doc", "contrato.doc", "application/msword", 100))
        self.assertEqual(h.last_bot_message()["text"], botmod.REJECTED_FORMAT_TEXT)
        self.assertEqual(await pending_count(h), 0)
        with self.assertRaises(AssertionError):
            h.last_picker()

        await h.say(document=FakeDocument("f-zip", "paquete.zip", "application/zip", 100))
        self.assertEqual(h.last_bot_message()["text"], botmod.REJECTED_FORMAT_TEXT)

        await self._send_document("falso.docx", b"esto no es un docx", file_id="bad-docx")
        picker_id = h.last_picker()["message_id"]
        pending_id = picker_pending_id(h, picker_id)
        await h.press(picker_id, label="#Estilo")
        self.assertEqual(h.rewriter.calls, [])
        self.assertEqual(h.bot.sent_documents, [])
        status = h.bot.messages[picker_id]["text"]
        self.assertIn("No se pudo transcribir:", status)
        self.assertIn("DOCX", status)
        self.assertEqual((await h.db.get_pending(pending_id)).status, "failed")

        # TXT vacío: se rechaza con aviso, sin llamar al modelo.
        await self._send_document("vacio.txt", b"   \n", file_id="empty-txt")
        picker2 = h.last_picker()["message_id"]
        await h.press(picker2, label="#Estilo")
        self.assertEqual(h.rewriter.calls, [])
        self.assertIn("No se pudo transcribir:", h.bot.messages[picker2]["text"])

    async def test_documento_sin_texto_suficiente_para_el_modelo(self):
        h = self.h
        await h.db.create_tag_with_examples(1, "Estilo", ["ejemplo"])
        data = ("x" * 100).encode("utf-8")
        await self._send_document("largo.txt", data, file_id="long-txt")
        picker_id = h.last_picker()["message_id"]
        await h.press(picker_id, label="#Estilo")
        # El límite por defecto es amplio; este archivo sí se procesa.
        self.assertEqual(len(h.rewriter.calls), 1)


class SmallDocumentLimitTests(BotTestCase):
    settings_kwargs = {"max_document_bytes": 20}

    async def test_limite_de_tamano_y_descarga_fallida(self):
        h = self.h
        await h.db.create_tag_with_examples(1, "Estilo", ["ejemplo"])

        # Tamaño informado por Telegram mayor que el límite: rechazo inmediato.
        await h.say(document=FakeDocument("big", "grande.pdf", "application/pdf", 21))
        self.assertEqual(h.last_bot_message()["text"], botmod.FILE_TOO_LARGE_TEXT)
        self.assertEqual(await pending_count(h), 0)
        with self.assertRaises(AssertionError):
            h.last_picker()

        # Tamaño desconocido pero descarga mayor que el límite.
        h.bot.files["big2"] = b"x" * 50
        await h.say(document=FakeDocument("big2", "mediano.txt", "text/plain", None))
        picker_id = h.last_picker()["message_id"]
        pending_id = picker_pending_id(h, picker_id)
        await h.press(picker_id, label="#Estilo")
        self.assertEqual(h.rewriter.calls, [])
        status = h.bot.messages[picker_id]["text"]
        self.assertIn("No se pudo transcribir:", status)
        self.assertIn("supera el tamaño máximo", status)
        self.assertEqual((await h.db.get_pending(pending_id)).status, "failed")

        # Archivo que ya no está disponible en Telegram.
        await h.say(document=FakeDocument("missing", "perdido.txt", "text/plain", 10))
        picker2 = h.last_picker()["message_id"]
        await h.press(picker2, label="#Estilo")
        self.assertEqual(h.rewriter.calls, [])
        status = h.bot.messages[picker2]["text"]
        self.assertIn("No se pudo transcribir:", status)
        self.assertIn("No se pudo descargar el documento", status)

    async def test_documento_pequeno_valido_funciona(self):
        h = self.h
        await h.db.create_tag_with_examples(1, "Estilo", ["ejemplo"])
        data = "Hola mundo".encode("utf-8")
        h.bot.files["ok"] = data
        h.rewriter.result = "Saludo reescrito."
        await h.say(document=FakeDocument("ok", "saludo.txt", "text/plain", len(data)))
        picker_id = h.last_picker()["message_id"]
        await h.press(picker_id, label="#Estilo")
        self.assertEqual(h.rewriter.calls[0]["text"], "Hola mundo")
        self.assertEqual(len(h.bot.sent_documents), 1)
        self.assertEqual(h.bot.sent_documents[0]["filename"], "saludo_transcrito.txt")
        self.assertEqual(h.bot.sent_documents[0]["content"], b"Saludo reescrito.\n")


# =============================================================== multimedia
class MediaRejectionTests(BotTestCase):
    async def test_multimedia_rechazada_incluso_con_pie_de_foto(self):
        h = self.h
        await h.db.create_tag_with_examples(1, "Estilo", ["ejemplo"])
        casos = [
            ("voice", {"voice": object()}, "nota de voz"),
            ("voice con texto", {"voice": object()}, "texto que parece mensaje"),
            ("photo", {"photo": [object()]}, "mira esta foto"),
            ("audio", {"audio": object()}, None),
            ("video", {"video": object()}, "video con pie"),
            ("video_note", {"video_note": object()}, None),
            ("sticker", {"sticker": object()}, None),
            ("animation", {"animation": object()}, "gif"),
            ("contact", {"contact": object()}, None),
            ("location", {"location": object()}, None),
            ("poll", {"poll": object()}, None),
        ]
        for label, media, caption in casos:
            with self.subTest(caso=label):
                before = len(h.bot.messages)
                await h.say(caption, media=media)
                self.assertEqual(len(h.bot.messages), before + 2)  # usuario + aviso
                self.assertEqual(h.last_bot_message()["text"], botmod.REJECTED_MEDIA_TEXT)
                self.assertEqual(await pending_count(h), 0)
                self.assertEqual(h.rewriter.calls, [])
                with self.assertRaises(AssertionError):
                    h.last_picker()

        # Tras los rechazos, un texto normal sigue funcionando.
        await h.say("texto válido")
        picker_id = h.last_picker()["message_id"]
        await h.press(picker_id, label="#Estilo")
        self.assertEqual(
            h.rewriter.calls, [{"text": "texto válido", "examples": ["ejemplo"]}]
        )


# ============================================================= aislamiento
class UserIsolationTests(BotTestCase):
    async def test_cancelar_solo_afecta_al_usuario_y_botones_ajenos(self):
        h = self.h
        # Usuario 2 inicia un flujo.
        c2 = await h.say("/nueva", user_id=2)
        p2_step1 = h.last_bot_message()["message_id"]
        n2 = await h.say("Estilo2", user_id=2)
        p2 = h.last_bot_message()["message_id"]
        self.assertTrue(h.bot.messages[p2_step1]["deleted"])
        self.assertEqual((await h.db.get_config(2)).step, "new_choose")

        # Usuario 1 inicia y cancela el suyo.
        c1 = await h.say("/nueva", user_id=1)
        p1 = h.last_bot_message()["message_id"]
        n1 = await h.say("Estilo1", user_id=1)
        p1_step2 = h.last_bot_message()["message_id"]
        x1 = await h.say("/cancelar", user_id=1)
        for mid in (c1.message_id, p1, p1_step2, n1.message_id, x1.message_id):
            self.assertTrue(h.bot.messages[mid]["deleted"], f"no se borró {mid}")
        self.assertIsNone(await h.db.get_config(1))

        # El flujo del usuario 2 sigue intacto.
        self.assertEqual((await h.db.get_config(2)).step, "new_choose")
        for mid in (c2.message_id, p2, n2.message_id):
            self.assertFalse(h.bot.messages[mid]["deleted"], f"se borró {mid}")
        self.assertIn("Estilo2", h.bot.messages[p2]["text"])

        # El usuario 1 no puede pulsar los botones del flujo del usuario 2.
        button = h.find_button(p2, label="Crear sin ejemplos")
        cb = await h.press_raw(p2, button.callback_data, user_id=1)
        self.assertTrue(cb.answers[-1]["show_alert"])
        self.assertIn("ya no está disponible", cb.answers[-1]["text"])
        self.assertEqual((await h.db.get_config(2)).step, "new_choose")
        self.assertIsNone(await h.db.find_tag_by_name(2, "Estilo2"))
        self.assertEqual(len(h.bot.messages[p2]["markup"].inline_keyboard), 2)

        # El dueño sí completa su flujo.
        await h.press(p2, label="Crear sin ejemplos", user_id=2)
        self.assertIsNotNone(await h.db.find_tag_by_name(2, "Estilo2"))
        self.assertIsNone(await h.db.find_tag_by_name(1, "Estilo2"))
        self.assertIsNone(await h.db.get_config(2))

    async def test_gestionar_etiquetas_ajenas_es_imposible(self):
        h = self.h
        await h.db.create_tag_with_examples(1, "Secreta", ["ejemplo"])
        await h.say("/editar", user_id=2)
        self.assertEqual(h.last_bot_message()["text"], botmod.NO_TAGS_FOR_EDIT_TEXT)
        await h.say("/eliminar", user_id=2)
        self.assertEqual(h.last_bot_message()["text"], botmod.NO_TAGS_FOR_EDIT_TEXT)
        self.assertIsNone(await h.db.get_config(2))

        # Un botón de edición del flujo del usuario 1 no sirve para el usuario 2.
        c1 = await h.say("/editar", user_id=1)
        p1 = h.last_bot_message()["message_id"]
        button = h.find_button(p1, label="#Secreta")
        cb = await h.press_raw(p1, button.callback_data, user_id=2)
        self.assertTrue(cb.answers[-1]["show_alert"])
        self.assertIn("ya no está disponible", cb.answers[-1]["text"])
        self.assertEqual((await h.db.get_config(1)).step, "edit_pick_tag")
        self.assertEqual(h.bot.messages[p1]["text"], botmod.EDIT_PICK_TEXT)

        # El dueño sigue adelante y el usuario 2 no logra borrar nada.
        await h.press(p1, label="#Secreta", user_id=1)
        await h.press(p1, label="Renombrar", user_id=1)
        await h.say("Nueva", user_id=1)
        self.assertIsNotNone(await h.db.find_tag_by_name(1, "Nueva"))
        self.assertIsNotNone(await h.db.get_tag(1, button and 1))
        _ = c1


class RealMessageMediaTests(unittest.IsolatedAsyncioTestCase):
    """Los mensajes de texto reales de python-telegram-bot no son multimedia."""

    def test_texto_real_no_es_multimedia(self):
        raw = {
            "message_id": 1,
            "date": 1,
            "chat": {"id": 1, "type": "private"},
            "from": {"id": 1, "is_bot": False, "first_name": "U"},
            "text": "hola",
        }
        m = Message.de_json(raw, None)
        self.assertFalse(botmod._is_unsupported_media(m))

    def test_foto_real_si_es_multimedia(self):
        raw = {
            "message_id": 2,
            "date": 1,
            "chat": {"id": 1, "type": "private"},
            "from": {"id": 1, "is_bot": False, "first_name": "U"},
            "photo": [{"file_id": "a", "file_size": 1, "file_unique_id": "u", "width": 1, "height": 1}],
        }
        m = Message.de_json(raw, None)
        self.assertTrue(botmod._is_unsupported_media(m))


if __name__ == "__main__":
    unittest.main()
