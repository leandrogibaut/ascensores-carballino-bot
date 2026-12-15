# agent/brain.py — Cerebro del agente: conexión con LLM (Ollama o Gemini)

import os
import yaml
import logging
from openai import APIStatusError, AsyncOpenAI
from dotenv import load_dotenv

load_dotenv()
logger = logging.getLogger("agentkit")

LLM_PROVIDER = os.getenv("LLM_PROVIDER", "ollama").lower()
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "kimi-k2.6")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.8-flash")
GEMINI_REASONING_EFFORT = os.getenv("GEMINI_REASONING_EFFORT", "low")

# Solo se habilita con la clave dedicada a Olivia. No usar claves de otros servicios.
_respaldo: AsyncOpenAI | None = None
if os.getenv("OLIVIA_OPENAI_API_KEY"):
    _respaldo = AsyncOpenAI(
        api_key=os.environ["OLIVIA_OPENAI_API_KEY"],
        base_url="https://api.openai.com/v1",
        max_retries=0,
        timeout=20.0,
    )

_ollama_client = AsyncOpenAI(
    base_url="https://ollama.com/v1",
    api_key=os.getenv("OLLAMA_API_KEY"),
)

_gemini_client: AsyncOpenAI | None = None
if os.getenv("GEMINI_API_KEY"):
    _gemini_client = AsyncOpenAI(
        base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
        api_key=os.getenv("GEMINI_API_KEY"),
    )


def cargar_config_prompts() -> dict:
    """Lee toda la configuración desde config/prompts.yaml."""
    try:
        with open("config/prompts.yaml", "r", encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except FileNotFoundError:
        logger.error("config/prompts.yaml no encontrado")
        return {}


def cargar_system_prompt() -> str:
    """Lee el system prompt desde config/prompts.yaml."""
    config = cargar_config_prompts()
    return config.get("system_prompt", "Eres un asistente útil. Responde en español.")


def obtener_mensaje_error() -> str:
    config = cargar_config_prompts()
    return config.get("error_message", "Lo siento, estoy teniendo problemas técnicos. Por favor intente nuevamente en unos minutos.")


def obtener_mensaje_fallback() -> str:
    config = cargar_config_prompts()
    return config.get("fallback_message", "Disculpe, no pude interpretar su mensaje. ¿Podría reformularlo, por favor?")


async def _llamar_llm(client: AsyncOpenAI, model: str, system_prompt: str, mensajes: list, **extra) -> str:
    response = await client.chat.completions.create(
        model=model,
        max_tokens=2048,
        messages=[{"role": "system", "content": system_prompt}] + mensajes,
        **extra,
    )
    uso = response.usage
    logger.info(f"Respuesta generada ({uso.prompt_tokens} in / {uso.completion_tokens} out)")
    return response.choices[0].message.content


async def _sin_saldo_gemini(system_prompt: str, mensajes: list) -> str:
    if _respaldo is None:
        logger.error("Gemini sin saldo y respaldo deshabilitado")
        return obtener_mensaje_error()
    try:
        resultado = await _respaldo.chat.completions.create(
            model="gpt-6-luna",
            messages=[{"role": "system", "content": system_prompt}] + mensajes,
            reasoning_effort="none",
            max_completion_tokens=2048,
            store=False,
        )
        opcion = resultado.choices[0]
        texto = opcion.message.content
        if getattr(opcion, "finish_reason", "stop") == "stop" and texto and texto.strip():
            logger.info("LLM usado: openai / gpt-6-luna (Gemini sin saldo)")
            return texto
        logger.warning("Respuesta de respaldo vacía o incompleta")
    except Exception as exc:
        logger.error("Falló respaldo OpenAI: %s, estado %s", type(exc).__name__, getattr(exc, "status_code", None))
    return obtener_mensaje_error()


async def generar_respuesta(mensaje: str, historial: list[dict], contexto_cliente: str = "") -> str:
    """
    Genera una respuesta usando el LLM configurado (Gemini o Ollama).
    Solo el HTTP 402 de Gemini activa el respaldo. Para otros errores o texto vacío,
    reintenta una vez con Gemini y después usa el aviso de error habitual.
    """
    if not mensaje or len(mensaje.strip()) < 2:
        return obtener_mensaje_fallback()

    system_prompt = cargar_system_prompt()
    if contexto_cliente:
        system_prompt = system_prompt + "\n\n" + contexto_cliente
    historial_reciente = historial[-15:] if len(historial) > 15 else historial

    mensajes = [{"role": msg["role"], "content": msg["content"]} for msg in historial_reciente]
    mensajes.append({"role": "user", "content": mensaje})

    try:
        if LLM_PROVIDER == "gemini" and _gemini_client:
            extra = {"reasoning_effort": GEMINI_REASONING_EFFORT} if GEMINI_REASONING_EFFORT else {}
            for intento in (1, 2):
                try:
                    respuesta = await _llamar_llm(_gemini_client, GEMINI_MODEL, system_prompt, mensajes, **extra)
                    if respuesta and respuesta.strip():
                        logger.info(f"LLM usado: gemini / {GEMINI_MODEL}")
                        return respuesta
                    logger.warning(f"Gemini respondió vacío (intento {intento})")
                except Exception as e:
                    if isinstance(e, APIStatusError) and e.status_code == 402:
                        logger.warning("Gemini sin saldo (HTTP 402)")
                        return await _sin_saldo_gemini(system_prompt, mensajes)
                    logger.warning("Gemini falló (intento %s): %s, estado %s", intento, type(e).__name__, getattr(e, "status_code", None))
            logger.error("Gemini falló dos veces, se manda el mensaje de error")
            return obtener_mensaje_error()

        respuesta = await _llamar_llm(_ollama_client, OLLAMA_MODEL, system_prompt, mensajes)
        logger.info(f"LLM usado: ollama / {OLLAMA_MODEL}")
        return respuesta

    except Exception as e:
        logger.error(f"Error LLM: {e}")
        return obtener_mensaje_error()
