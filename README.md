# Bot Transcriptor

Bot de Telegram (privado, por chat directo) que reescribe textos y documentos **PDF, DOCX y TXT**
para que suenen como si los hubiera escrito el propio usuario. Cada usuario crea sus etiquetas de
estilo privadas y las alimenta con textos de ejemplo escritos por él mismo.

Bot: [@SrMateoX_bot](https://t.me/SrMateoX_bot)

## Comportamiento

- **Entrada admitida:** mensajes de texto y documentos `.pdf`, `.docx` o `.txt`.
  Todo lo demás (notas de voz, fotos, imágenes, audio, video, stickers, otros formatos y PDF
  escaneados sin texto seleccionable) se rechaza con un aviso. No hay OCR ni voz.
- **Ejemplos desde documento:** se aceptan PDF, DOCX o TXT en el paso 3 de `/nueva` y al agregar
  ejemplos con `/editar`, siempre después de elegir **Agregar ejemplos**. El bot extrae el texto, lo
  suma a los ejemplos provisionales y envía un mensaje nuevo: «Documento analizado correctamente…»
  con el nombre de la etiqueta y los botones **Agregar más** y **Terminar**. Si el documento llega
  antes (paso del nombre o de elegir si lleva ejemplos), no se guarda ni se usa su nombre como
  etiqueta: el bot lo avisa y recuerda el paso que falta. Nada se guarda en la base hasta confirmar.
- **Sin etiqueta activa fija:** ante cada texto o documento admitido el bot detecta la entrada,
  muestra las etiquetas del usuario que tengan al menos un ejemplo y pregunta con cuál transcribir.
- **Se conserva el formato:** texto → mensajes de texto; PDF → PDF; DOCX → DOCX; TXT → TXT.
  Los documentos salen como `<nombre>_transcrito.<ext>`.
- **Comandos visibles:** `/nueva`, `/editar`, `/eliminar`.
- **Comando oculto:** `/cancelar`.
  - Si hay una configuración en curso, borra el `/cancelar`, el comando que la inició, todos los
    mensajes del bot del flujo y todos los mensajes del usuario enviados durante el flujo; descarta
    los cambios provisionales y no envía confirmación.
  - Si no hay configuración en curso, solo borra el mensaje `/cancelar`.
- **Transacciones:** en `/nueva` y al agregar ejemplos en `/editar`, los ejemplos se guardan en
  memoria hasta pulsar **[Listo]** o **Terminar**. Nada se escribe en la base hasta confirmar.

### Gestión de etiquetas

| Comando | Flujo |
| --- | --- |
| `/nueva` | **Paso 1 de 3:** nombre único (solo texto) → **Paso 2 de 3:** botones **Agregar ejemplos** o **Crear sin ejemplos** → **Paso 3 de 3:** captura de textos o documentos hasta **[Listo]**/**Terminar**, y crea etiqueta + ejemplos. |
| `/editar` | **Paso 1 de 3:** elige etiqueta → **Paso 2 de 3:** **Agregar ejemplos** (paso 3, hasta **[Listo]**/**Terminar**), **Renombrar** (nombre único válido) o **Eliminar ejemplos** (casillas ☐/☑ paginadas, confirmar y borrar seleccionados). |
| `/eliminar` | **Paso 1 de 2:** elige etiqueta → **Paso 2 de 2:** confirmación → borra la etiqueta y todos sus ejemplos. |

Cada usuario solo ve y modifica sus propias etiquetas. Los botones usan un token por flujo y las
acciones se validan contra el usuario y el chat. La interfaz nunca muestra conteos.

## Modelo

Reescritura con la API compatible con OpenAI de Google Gemini (Google AI Studio):

- Endpoint: `https://generativelanguage.googleapis.com/v1beta/openai`
- Principal: `gemini-3.5-flash-lite`
- Respaldo: `gemini-flash-lite-latest`
- Respaldo opcional Groq (`https://api.groq.com/openai/v1`): se activa con `GROQ_API_KEY` y usa
  por defecto `llama-3.3-70b-versatile` y `llama-3.1-8b-instant` (configurables con `GROQ_MODELS`).

El orden de intentos es: Gemini principal y su respaldo; si ambos fallan (por ejemplo, cuota
diaria agotada) y Groq está configurado, prueba los modelos de Groq.

`llm.py` limita las peticiones por minuto, reintenta con espera exponencial ante 429/5xx/red y
pasa al siguiente modelo. Fragmenta documentos largos por párrafos. El estilo (género, tono, voz,
humor y recursos expresivos) se deduce solo del contenido de los ejemplos de la etiqueta, nunca de
su nombre. Los documentos enviados como ejemplo se guardan completos en la base; el presupuesto de
caracteres (por defecto 24 000 en total y 20 000 por ejemplo) se aplica solo al armar el prompt. El
prompt pide reproducir los recursos del ejemplo (incluido su humor si lo tiene) y conservar
hechos, cifras y formato básico (títulos y listas).

> Aviso: la disponibilidad y los límites dependen de tu cuenta de Google AI Studio. Según la
> configuración de tu cuenta, el proveedor podría registrar o usar los prompts. Revisa esa
> configuración antes de enviar documentos sensibles.

## Estructura

```
bot.py          Comandos, callbacks, flujos transaccionales y entrega de resultados
config.py       Variables de entorno y valores por defecto
db.py           SQLite (aiosqlite): usuarios, etiquetas, ejemplos, sesiones y pendientes
documents.py    Extracción/generación de TXT, DOCX (zip+XML) y PDF (pypdf + escritor propio)
llm.py          Cliente de reescritura con reintentos, respaldo y fragmentación
utils.py        Nombres de etiqueta, troceado de textos y nombres de archivo
tests_fakes.py  Dobles de prueba (Telegram, reescritor)
test_core.py    Pruebas de documentos, base de datos y cliente del modelo
test_bot.py     Pruebas de flujos completos del bot
Dockerfile      Imagen para Railway (Python 3.12)
railway.json    Configuración de build/despliegue
```

## Ejecutar en local

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env   # rellena BOT_TOKEN y LLM_API_KEY
.\.venv\Scripts\python.exe bot.py
```

Variables principales: `BOT_TOKEN`, `LLM_API_KEY`, `LLM_BASE_URL`, `LLM_MODEL`,
`LLM_FALLBACK_MODELS`, `DATABASE_PATH`. Opcionales para el respaldo Groq: `GROQ_API_KEY`,
`GROQ_BASE_URL`, `GROQ_MODELS`. En local `DATABASE_PATH=data/bot.db`; en Railway
`DATABASE_PATH=/data/bot.db` sobre un volumen persistente montado en `/data`.

## Pruebas

```powershell
.\.venv\Scripts\python.exe -m unittest test_core test_bot -v
```

## Despliegue en Railway

1. Sube el repositorio a GitHub.
2. En Railway crea un servicio desde el repo (o `railway up` con la CLI). El `Dockerfile` se usa
   automáticamente.
3. Agrega un volumen montado en `/data`.
4. Define las variables `BOT_TOKEN`, `LLM_API_KEY`, `LLM_BASE_URL`, `LLM_MODEL`,
   `LLM_FALLBACK_MODELS` y `DATABASE_PATH=/data/bot.db`. Si tienes una clave de Groq, agrega
   `GROQ_API_KEY` (opcional) para usarla como respaldo adicional.
5. El proceso usa long polling (`run_polling`), no necesita dominio ni puerto público.
