"""Pruebas de documentos, base de datos y cliente del modelo (sin red)."""

from __future__ import annotations

import io
import json
import re
import unittest
import zipfile
from dataclasses import replace
from xml.etree import ElementTree as ET

import httpx
from pypdf import PdfReader

from config import Settings
from db import Database, DuplicateTagError, NotFoundError
from documents import (
    CorruptDocumentError,
    EmptyDocumentError,
    UnsupportedFormatError,
    extract_text,
    render_document,
)
from llm import (
    LLMError,
    StyleRewriter,
    build_messages,
    select_examples,
    split_into_chunks,
)


def squash(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def no_space(text: str) -> str:
    return re.sub(r"\s+", "", text)


# ============================================================ documentos
SAMPLE_TEXT = (
    "# Título principal\n\n"
    "Un párrafo con ñ, acentos y símbolos: ¿qué tal? ¡bien!\n\n"
    "- punto uno\n"
    "- punto dos\n\n"
    "1. primero\n"
    "2. segundo\n\n"
    "> Una cita breve"
)


class DocumentTests(unittest.TestCase):
    def test_txt_roundtrip(self):
        data = render_document("Hola, mañana seguimos.", ".txt")
        self.assertEqual(data, "Hola, mañana seguimos.\n".encode("utf-8"))
        self.assertEqual(extract_text(data, "nota.TXT"), "Hola, mañana seguimos.")

    def test_txt_encodings(self):
        self.assertEqual(extract_text("mañana".encode("cp1252"), "a.txt"), "mañana")
        self.assertEqual(
            extract_text("Hola ñ".encode("utf-16"), "a.txt"), "Hola ñ"
        )
        self.assertEqual(
            extract_text("Hola ñ".encode("utf-8-sig"), "a.txt"), "Hola ñ"
        )

    def test_txt_binario_rechazado(self):
        with self.assertRaises(CorruptDocumentError):
            extract_text(b"\x00\x01\x02texto", "a.txt")

    def test_docx_roundtrip(self):
        data = render_document(SAMPLE_TEXT, ".docx")
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            names = set(zf.namelist())
            self.assertIn("[Content_Types].xml", names)
            self.assertIn("word/document.xml", names)
            self.assertIn("word/styles.xml", names)
            for name in ("[Content_Types].xml", "word/document.xml", "word/styles.xml"):
                ET.fromstring(zf.read(name))

        text = extract_text(data, "carta.DOCX")
        self.assertIn("# Título principal", text)
        self.assertIn("Un párrafo con ñ, acentos y símbolos: ¿qué tal? ¡bien!", text)
        self.assertIn("- punto uno\n- punto dos", text)
        self.assertIn("1. primero", text)
        self.assertIn("2. segundo", text)
        self.assertIn("Una cita breve", text)

    def test_docx_tabla_y_estilos(self):
        w = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
        body = (
            f'<w:body xmlns:w="{w}">'
            '<w:p><w:pPr><w:pStyle w:val="Heading2"/></w:pPr>'
            "<w:r><w:t>Sección</w:t></w:r></w:p>"
            "<w:tbl><w:tr>"
            "<w:tc><w:p><w:r><w:t>Celda A</w:t></w:r></w:p></w:tc>"
            "<w:tc><w:p><w:r><w:t>Celda B</w:t></w:r></w:p></w:tc>"
            "</w:tr></w:tbl>"
            "<w:sdt><w:sdtContent><w:p><w:r><w:t>Dentro de sdt</w:t></w:r></w:p>"
            "</w:sdtContent></w:sdt>"
            "</w:body>"
        )
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("word/document.xml", f"<w:document xmlns:w=\"{w}\">{body}</w:document>")
        text = extract_text(buf.getvalue(), "x.docx")
        self.assertIn("## Sección", text)
        self.assertIn("Celda A | Celda B", text)
        self.assertIn("Dentro de sdt", text)

    def test_docx_vacio_y_corrupto(self):
        empty = render_document("   ", ".docx")
        with self.assertRaises(EmptyDocumentError):
            extract_text(empty, "x.docx")
        with self.assertRaises(CorruptDocumentError):
            extract_text(b"esto no es un zip", "x.docx")
        with self.assertRaises(EmptyDocumentError):
            extract_text(b"", "x.docx")

    def test_pdf_roundtrip_multipagina(self):
        parrafos = [
            f"Párrafo {i}: contenido con acentos ñ á é í ó ú ü y signos ¿¡."
            for i in range(45)
        ]
        src = "# Informe anual\n\n" + "\n\n".join(parrafos) + "\n\n- elemento uno\n- elemento dos"
        data = render_document(src, ".pdf")
        self.assertTrue(data.startswith(b"%PDF-1.4"))
        self.assertTrue(data.rstrip().endswith(b"%%EOF"))

        reader = PdfReader(io.BytesIO(data))
        self.assertGreater(len(reader.pages), 1)
        text = extract_text(data, "informe.PDF")
        flat = squash(text)
        self.assertIn("Informe anual", flat)
        self.assertIn("Párrafo 0: contenido con acentos ñ á é í ó ú ü y signos ¿¡.", flat)
        self.assertIn("Párrafo 44: contenido con acentos ñ á é í ó ú ü y signos ¿¡.", flat)
        self.assertIn("elemento uno", flat)
        self.assertIn("elemento dos", flat)

    def test_pdf_escaneado_o_sin_texto_rechazado(self):
        with self.assertRaises(EmptyDocumentError) as ctx:
            extract_text(render_document("", ".pdf"), "escaneado.pdf")
        self.assertIn("escaneado", str(ctx.exception))

        # Un PDF con solo un número de página tampoco tiene texto utilizable.
        with self.assertRaises(EmptyDocumentError):
            extract_text(render_document("12", ".pdf"), "escaneado.pdf")

    def test_pdf_corrupto(self):
        with self.assertRaises(CorruptDocumentError):
            extract_text(b"%PDF-1.4 basura", "roto.pdf")
        with self.assertRaises(CorruptDocumentError):
            extract_text(b"no es pdf", "roto.pdf")

    def test_formatos_no_admitidos(self):
        for name in ("a.doc", "a.rtf", "a.zip", "a.exe", "sin_extension", "a.pdf.exe"):
            with self.subTest(name=name):
                with self.assertRaises(UnsupportedFormatError):
                    extract_text(b"contenido", name)

    def test_texto_con_markdown_se_limpia_en_documentos(self):
        data = render_document("## Título\n\nTexto con **negrita** y [enlace](https://x.test).", ".docx")
        text = extract_text(data, "x.docx")
        self.assertIn("## Título", text)
        self.assertIn("Texto con negrita y enlace.", text)
        self.assertNotIn("**", text)
        self.assertNotIn("https://", text)


# ============================================================ base de datos
class DatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = await Database.connect(":memory:")

    async def asyncTearDown(self):
        await self.db.close()

    async def test_etiquetas_por_usuario_y_nombres_normalizados(self):
        t1 = await self.db.create_tag(1, "Formal")
        self.assertEqual((await self.db.find_tag_by_name(1, "  FORMAL ")).id, t1.id)
        self.assertEqual((await self.db.find_tag_by_name(1, "ＦＯＲＭＡＬ")).id, t1.id)
        with self.assertRaises(DuplicateTagError):
            await self.db.create_tag(1, "formal")
        t2 = await self.db.create_tag(2, "Formal")
        self.assertNotEqual(t1.id, t2.id)
        self.assertEqual([t.name for t in await self.db.list_tags(1)], ["Formal"])
        self.assertIsNone(await self.db.get_tag(2, t1.id))
        self.assertFalse(await self.db.delete_tag(2, t1.id))
        self.assertIsNotNone(await self.db.get_tag(1, t1.id))

        t3 = await self.db.create_tag(1, "Ágil")
        with self.assertRaises(DuplicateTagError):
            await self.db.create_tag(1, "ágil")  # casefold iguala mayúsculas con acento
        t4 = await self.db.create_tag(1, "Nino")
        t5 = await self.db.create_tag(1, "Niño")
        self.assertNotEqual(t4.id, t5.id)

    async def test_crear_con_ejemplos_es_atomico(self):
        tag = await self.db.create_tag_with_examples(
            1, "Poético", ["uno", "   ", "dos"]
        )
        ex = await self.db.list_examples(1, tag.id)
        self.assertEqual([e.text for e in ex], ["uno", "dos"])
        with self.assertRaises(DuplicateTagError):
            await self.db.create_tag_with_examples(1, "poético", ["tres"])
        self.assertEqual([t.name for t in await self.db.list_tags(1)], ["Poético"])
        self.assertEqual(await self.db.count_examples(1, tag.id), 2)

    async def test_ejemplos_agregar_eliminar_y_borrado_en_cascada(self):
        tag = await self.db.create_tag_with_examples(1, "Poético", ["uno"])
        await self.db.add_examples(1, tag.id, ["dos", "tres", "cuatro"])
        ex = await self.db.list_examples(1, tag.id)
        self.assertEqual([e.text for e in ex], ["uno", "dos", "tres", "cuatro"])

        await self.db.delete_examples(1, tag.id, [ex[0].id, ex[2].id, 999999])
        self.assertEqual(
            [e.text for e in await self.db.list_examples(1, tag.id)], ["dos", "cuatro"]
        )

        with self.assertRaises(NotFoundError):
            await self.db.add_examples(2, tag.id, ["ajeno"])
        with self.assertRaises(NotFoundError):
            await self.db.delete_examples(2, tag.id, [ex[1].id])
        with self.assertRaises(NotFoundError):
            await self.db.rename_tag(2, tag.id, "Robada")
        self.assertEqual([e.text for e in await self.db.list_examples(1, tag.id)], ["dos", "cuatro"])

        self.assertTrue(await self.db.delete_tag(1, tag.id))
        self.assertEqual(await self.db.list_examples(1, tag.id), [])
        cursor = await self.db.conn.execute("SELECT COUNT(*) AS n FROM examples")
        row = await cursor.fetchone()
        await cursor.close()
        self.assertEqual(row["n"], 0)

    async def test_renombrar(self):
        a = await self.db.create_tag_with_examples(1, "Uno", ["ejemplo"])
        b = await self.db.create_tag(1, "Dos")
        with self.assertRaises(DuplicateTagError):
            await self.db.rename_tag(1, a.id, "DOS")
        renamed = await self.db.rename_tag(1, a.id, "Nuevo")
        self.assertEqual(renamed.name, "Nuevo")
        self.assertIsNone(await self.db.find_tag_by_name(1, "Uno"))
        self.assertEqual(len(await self.db.list_examples(1, a.id)), 1)
        with self.assertRaises(NotFoundError):
            await self.db.rename_tag(1, 999999, "Fantasma")
        self.assertEqual((await self.db.get_tag(1, b.id)).name, "Dos")

    async def test_listar_solo_con_ejemplos(self):
        await self.db.create_tag_with_examples(1, "Con ejemplos", ["a"])
        await self.db.create_tag_with_examples(1, "Sin ejemplos", [])
        await self.db.add_examples(1, (await self.db.find_tag_by_name(1, "Sin ejemplos")).id, ["b"])
        await self.db.create_tag_with_examples(1, "Vacia de nuevo", [])
        tags = await self.db.list_tags(1, only_with_examples=True)
        self.assertEqual(sorted(t.name for t in tags), ["Con ejemplos", "Sin ejemplos"])

    async def test_sesion_de_configuracion_y_mensajes_del_flujo(self):
        s = await self.db.start_config(1, 20, "nueva", 111, "nueva_name", "tok1")
        self.assertEqual([m.message_id for m in await self.db.get_flow_messages(1)], [111])
        s.step = "new_examples"
        s.state["examples"] = ["a"]
        s.state["prompt_id"] = 112
        self.assertTrue(await self.db.save_config(s))
        loaded = await self.db.get_config(1)
        self.assertEqual(loaded.step, "new_examples")
        self.assertEqual(loaded.state, {"examples": ["a"], "prompt_id": 112})
        self.assertEqual(loaded.token, "tok1")

        stale = replace(s, token="otro", step="edit_action")
        self.assertFalse(await self.db.save_config(stale))
        self.assertEqual((await self.db.get_config(1)).step, "new_examples")

        await self.db.record_flow_message(1, 20, 113)
        await self.db.record_flow_message(1, 20, 113)  # duplicado ignorado
        self.assertEqual(
            [m.message_id for m in await self.db.get_flow_messages(1)], [111, 113]
        )

        other = await self.db.start_config(2, 21, "nueva", 500, "nueva_name", "tok9")
        self.assertEqual(other.user_id, 2)
        self.assertIsNotNone(await self.db.get_config(1))

        s2 = await self.db.start_config(1, 20, "editar", 200, "edit_pick_tag", "tok2")
        self.assertEqual(s2.token, "tok2")
        self.assertEqual((await self.db.get_config(1)).token, "tok2")
        self.assertEqual([m.message_id for m in await self.db.get_flow_messages(1)], [200])
        self.assertEqual([m.message_id for m in await self.db.get_flow_messages(2)], [500])

        await self.db.clear_config(1)
        self.assertIsNone(await self.db.get_config(1))
        self.assertEqual(await self.db.get_flow_messages(1), [])
        self.assertIsNotNone(await self.db.get_config(2))

    async def test_pendientes_de_transcripcion(self):
        p1 = await self.db.create_pending(1, 20, 10, "text", text_content="hola")
        self.assertEqual((await self.db.get_pending(p1.id)).status, "pending")
        p2 = await self.db.create_pending(1, 20, 11, "text", text_content="mundo")
        self.assertEqual((await self.db.get_pending(p1.id)).status, "superseded")
        self.assertFalse(await self.db.cancel_pending(p1.id, 1))
        self.assertFalse(await self.db.cancel_pending(p2.id, 2))
        self.assertTrue(await self.db.cancel_pending(p2.id, 1))
        self.assertEqual((await self.db.get_pending(p2.id)).status, "canceled")

        p3 = await self.db.create_pending(
            1, 20, 12, "document", file_id="f", file_name="a.pdf", mime_type="application/pdf", file_size=3
        )
        claimed = await self.db.claim_pending(p3.id, 1)
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed.status, "processing")
        self.assertIsNone(await self.db.claim_pending(p3.id, 1))
        self.assertIsNone(await self.db.claim_pending(p3.id, 2))
        self.assertFalse(await self.db.cancel_pending(p3.id, 1))
        await self.db.set_pending_status(p3.id, "done")
        self.assertEqual((await self.db.get_pending(p3.id)).status, "done")


# ==================================================================== LLM
def make_settings(**overrides) -> Settings:
    defaults = dict(
        bot_token="123456:TEST",
        llm_api_key="k-test",
        llm_model="primary",
        llm_fallback_models=("fallback",),
        llm_min_request_interval=0.0,
        llm_max_attempts_per_model=1,
        llm_retry_backoff_seconds=0.0,
        llm_max_tokens=512,
    )
    defaults.update(overrides)
    return Settings(**defaults)


def ok_response(text: str) -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"message": {"content": text}}]})


class LLMUnitTests(unittest.TestCase):
    def test_select_examples_respeta_presupuesto(self):
        self.assertEqual(select_examples([]), [])
        self.assertEqual(select_examples(["a", "  ", "", "b"]), ["a", "b"])
        self.assertEqual(
            select_examples(["a" * 50, "b" * 50, "c" * 50, "d" * 50], max_chars=100, max_item_chars=1000),
            ["c" * 50, "d" * 50],
        )
        self.assertEqual(select_examples(["x" * 100], max_chars=10, max_item_chars=1000), ["x" * 10])
        self.assertEqual(select_examples(["y" * 100], max_chars=1000, max_item_chars=10), ["y" * 10])
        # Siempre deja al menos un ejemplo si hay alguno disponible.
        self.assertEqual(select_examples(["z" * 30, "w" * 30], max_chars=5, max_item_chars=1000), ["w" * 5])

    def test_build_messages(self):
        msgs = build_messages(
            "Texto original",
            ["Ejemplo uno", "Ejemplo dos"],
            fragment=(2, 3),
            max_example_chars=1000,
            max_item_chars=1000,
        )
        self.assertEqual([m["role"] for m in msgs], ["system", "user"])
        self.assertIn("Ejemplo uno", msgs[1]["content"])
        self.assertIn("Ejemplo dos", msgs[1]["content"])
        self.assertIn("FRAGMENTO 2 DE 3", msgs[1]["content"])
        self.assertIn("Texto original", msgs[1]["content"])
        sin_fragmento = build_messages("Texto", ["Ejemplo"])
        self.assertNotIn("FRAGMENTO", sin_fragmento[1]["content"])
        with self.assertRaises(LLMError):
            build_messages("Texto", [])

    def test_prompt_deduce_estilo_y_humor_de_los_ejemplos(self):
        system = build_messages("Texto", ["Ejemplo"])[0]["content"]
        self.assertIn("Deduce el estilo solo de los ejemplos", system)
        self.assertIn("humorísticos", system)
        self.assertIn("no inventes datos", system)

    def test_ejemplo_largo_cabe_completo_con_limites_por_defecto(self):
        cfg = make_settings()
        ejemplo = "a" * 17953
        self.assertEqual(
            select_examples([ejemplo], cfg.max_example_chars, cfg.max_example_item_chars),
            [ejemplo],
        )

    def test_split_into_chunks_respeta_limite_y_contenido(self):
        text = " ".join(f"palabra{i}" for i in range(500))
        chunks = split_into_chunks(text, 500)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(c) <= 500 for c in chunks))
        self.assertEqual(no_space("".join(chunks)), no_space(text))

        parrafos = [f"Párrafo {i} " + "texto variado " * 20 for i in range(10)]
        original = "\n\n".join(parrafos)
        chunks = split_into_chunks(original, 300)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(c) <= 300 for c in chunks))
        self.assertEqual(no_space("".join(chunks)), no_space(original))

        self.assertEqual(split_into_chunks("   ", 500), [])
        self.assertEqual(split_into_chunks("corto", 500), ["corto"])


class StyleRewriterTests(unittest.IsolatedAsyncioTestCase):
    async def _make(self, handler, **overrides):
        settings = make_settings(**overrides)
        sleeps: list[float] = []

        async def fake_sleep(seconds: float) -> None:
            sleeps.append(seconds)

        rw = StyleRewriter(
            settings,
            transport=httpx.MockTransport(handler),
            sleep=fake_sleep,
            clock=lambda: 0.0,
        )
        self.addAsyncCleanup(rw.aclose)
        return rw, sleeps

    async def test_peticion_correcta_y_resultado_limpio(self):
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return ok_response("  Texto reescrito.  ")

        rw, sleeps = await self._make(handler)
        result = await rw.rewrite("  Texto original  ", ["Ejemplo de estilo"])
        self.assertEqual(result, "Texto reescrito.")
        self.assertEqual(sleeps, [])
        self.assertEqual(len(seen), 1)
        req = seen[0]
        self.assertEqual(
            str(req.url),
            "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
        )
        self.assertEqual(req.headers["authorization"], "Bearer k-test")
        self.assertEqual(req.headers["http-referer"], "https://github.com/yoa07x/bot-transcriptor")
        body = json.loads(req.content)
        self.assertEqual(body["model"], "primary")
        self.assertEqual(body["max_tokens"], 512)
        self.assertEqual(body["messages"][0]["role"], "system")
        self.assertIn("Ejemplo de estilo", body["messages"][1]["content"])
        self.assertIn("Texto original", body["messages"][1]["content"])
        self.assertNotIn("reasoning", body)

    async def test_reintenta_y_usa_respaldo_ante_429(self):
        models_called: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            models_called.append(body["model"])
            if body["model"] == "primary":
                return httpx.Response(
                    429,
                    json={
                        "error": {
                            "message": "primary is temporarily rate-limited upstream",
                            "metadata": {"raw": "upstream_provider_shared_pool"},
                        }
                    },
                )
            return ok_response("desde el respaldo")

        rw, sleeps = await self._make(
            handler, llm_max_attempts_per_model=2, llm_retry_backoff_seconds=2.0
        )
        result = await rw.rewrite("hola", ["ejemplo"])
        self.assertEqual(result, "desde el respaldo")
        self.assertEqual(models_called, ["primary", "primary", "fallback"])
        self.assertEqual(sleeps, [2.0])

    async def test_error_no_reintentable_pasa_al_respaldo_sin_reintentar(self):
        models_called: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            models_called.append(body["model"])
            if body["model"] == "primary":
                return httpx.Response(400, json={"error": {"message": "bad request"}})
            return ok_response("respaldo")

        rw, sleeps = await self._make(handler, llm_max_attempts_per_model=3)
        self.assertEqual(await rw.rewrite("hola", ["ejemplo"]), "respaldo")
        self.assertEqual(models_called, ["primary", "fallback"])
        self.assertEqual(sleeps, [])

    async def test_error_de_autenticacion_es_fatal(self):
        models_called: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            models_called.append(json.loads(request.content)["model"])
            return httpx.Response(401, json={"error": {"message": "No auth credentials found"}})

        rw, _ = await self._make(handler, llm_max_attempts_per_model=2)
        with self.assertRaises(LLMError) as ctx:
            await rw.rewrite("hola", ["ejemplo"])
        self.assertIn("autenticar", ctx.exception.user_message)
        self.assertEqual(models_called, ["primary"])

    async def test_todos_los_modelos_fallan(self):
        models_called: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            models_called.append(json.loads(request.content)["model"])
            if len(models_called) == 1:
                raise httpx.ReadTimeout("agotado", request=request)
            return httpx.Response(503, json={"error": {"message": "sin proveedores"}})

        rw, sleeps = await self._make(handler, llm_max_attempts_per_model=2)
        with self.assertRaises(LLMError) as ctx:
            await rw.rewrite("hola", ["ejemplo"])
        self.assertEqual(ctx.exception.user_message, "El servicio de reescritura no está disponible en este momento. Inténtalo de nuevo más tarde.")
        self.assertEqual(models_called, ["primary", "primary", "fallback", "fallback"])
        self.assertIn("primary", ctx.exception.detail)
        self.assertIn("fallback", ctx.exception.detail)

    async def test_usa_groq_cuando_los_modelos_de_gemini_se_agotan(self):
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            seen.append(request)
            if "generativelanguage.googleapis.com" in str(request.url):
                return httpx.Response(
                    429,
                    json={
                        "error": {
                            "code": 429,
                            "message": "You exceeded your current quota",
                            "status": "RESOURCE_EXHAUSTED",
                        }
                    },
                )
            return ok_response("desde Groq")

        rw, sleeps = await self._make(
            handler,
            groq_api_key="g-test",
            groq_base_url="https://api.groq.com/openai/v1",
            groq_models=("groq-a", "groq-b"),
            llm_max_attempts_per_model=1,
        )
        result = await rw.rewrite("hola", ["ejemplo"])
        self.assertEqual(result, "desde Groq")
        self.assertEqual(
            [json.loads(r.content)["model"] for r in seen],
            ["primary", "fallback", "groq-a"],
        )
        groq_req = seen[-1]
        self.assertEqual(
            str(groq_req.url), "https://api.groq.com/openai/v1/chat/completions"
        )
        self.assertEqual(groq_req.headers["authorization"], "Bearer g-test")
        self.assertEqual(sleeps, [])

    async def test_sin_clave_groq_no_se_intenta(self):
        models_called: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            models_called.append(body["model"])
            if "generativelanguage.googleapis.com" in str(request.url):
                return httpx.Response(503, json={"error": {"message": "no disponible"}})
            return ok_response("no debería llegar a Groq")

        rw, _ = await self._make(
            handler,
            groq_api_key="",
            groq_models=("groq-a",),
            llm_max_attempts_per_model=1,
        )
        with self.assertRaises(LLMError):
            await rw.rewrite("hola", ["ejemplo"])
        self.assertEqual(models_called, ["primary", "fallback"])

    async def test_error_de_autenticacion_en_gemini_pasa_a_groq(self):
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            if "generativelanguage.googleapis.com" in str(request.url):
                return httpx.Response(401, json={"error": {"message": "API key not valid"}})
            return ok_response("respaldo groq")

        rw, _ = await self._make(
            handler,
            groq_api_key="g-test",
            groq_models=("groq-a",),
            llm_max_attempts_per_model=2,
        )
        self.assertEqual(await rw.rewrite("hola", ["ejemplo"]), "respaldo groq")
        self.assertEqual(
            [json.loads(r.content)["model"] for r in seen], ["primary", "groq-a"]
        )
        # Los modelos de Gemini comparten la misma clave inválida: no se reintentan.
        self.assertTrue(all("generativelanguage" in str(r.url) for r in seen[:1]))

    async def test_respuesta_vacia_se_rechaza(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"choices": [{"message": {"content": "   "}}]})

        rw, _ = await self._make(handler)
        with self.assertRaises(LLMError) as ctx:
            await rw.rewrite("hola", ["ejemplo"])
        self.assertIn("no está disponible", ctx.exception.user_message)

    async def test_documento_largo_se_divide_en_fragmentos(self):
        bodies: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            bodies.append(body)
            return ok_response(f"Parte {len(bodies)} reescrita.")

        rw, _ = await self._make(handler, max_chunk_chars=600)
        paragraphs = [
            f"Párrafo {i}: " + "contenido variado " * 8 for i in range(4)
        ]
        text = "\n\n".join(paragraphs)
        expected_chunks = split_into_chunks(text, 600)
        self.assertGreater(len(expected_chunks), 1)

        result = await rw.rewrite(text, ["ejemplo"])
        self.assertEqual(len(bodies), len(expected_chunks))
        self.assertIn(f"FRAGMENTO 1 DE {len(expected_chunks)}", bodies[0]["messages"][1]["content"])
        self.assertIn(f"FRAGMENTO 2 DE {len(expected_chunks)}", bodies[1]["messages"][1]["content"])
        self.assertEqual(
            result,
            "\n\n".join(f"Parte {i} reescrita." for i in range(1, len(bodies) + 1)),
        )

    async def test_validaciones_previas_sin_red(self):
        llamado = False

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal llamado
            llamado = True
            return ok_response("no debería llamarse")

        rw, _ = await self._make(handler, max_input_chars=10)
        with self.assertRaises(LLMError):
            await rw.rewrite("hola", [])
        with self.assertRaises(LLMError):
            await rw.rewrite("   ", ["ejemplo"])
        with self.assertRaises(LLMError):
            await rw.rewrite("x" * 11, ["ejemplo"])
        self.assertFalse(llamado)

        rw_sin_clave, _ = await self._make(handler, llm_api_key="")
        with self.assertRaises(LLMError) as ctx:
            await rw_sin_clave.rewrite("hola", ["ejemplo"])
        self.assertIn("clave", ctx.exception.user_message)
        self.assertFalse(llamado)


if __name__ == "__main__":
    unittest.main()
