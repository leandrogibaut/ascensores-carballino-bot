# agent/main.py — Servidor FastAPI + Webhook de WhatsApp
# Generado por AgentKit

"""
Servidor principal del agente de WhatsApp.
Funciona con cualquier proveedor (Whapi, Meta, Twilio) gracias a la capa de providers.
"""

import os
import re
import json
import secrets
import asyncio
import unicodedata
import logging
from contextlib import asynccontextmanager
from datetime import datetime, date, timedelta
from zoneinfo import ZoneInfo
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import PlainTextResponse
from dotenv import load_dotenv
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from agent.brain import generar_respuesta
from agent.memory import (
    inicializar_db, guardar_mensaje, obtener_historial,
    guardar_solicitud,
    actualizar_estado_solicitud, buscar_solicitud_por_direccion,
    buscar_solicitud_por_id, tiene_mensajes_recientes,
    obtener_solicitud_activa_por_telefono,
    agregar_ampliacion_solicitud,
    obtener_solicitud_pendiente_reciente_por_telefono,
    buscar_solicitud_por_mensaje_grupo,
    marcar_intervencion_humana,
    hay_intervencion_reciente,
    guardar_mensaje_grupo, obtener_mensajes_grupo_del_dia,
    obtener_solicitudes_por_fecha, obtener_mensajes_grupo_por_fecha,
)
from agent.reports import generar_reporte_diario_preview  # noqa: F401
from agent.conocimiento import (
    buscar_cliente_por_texto,
    buscar_cliente_registrado, construir_contexto_cliente_registrado,
    buscar_contacto_csv, construir_contexto_desde_csv,
    construir_contexto_multi_sin_match, detectar_direccion_en_mensaje,
)
from agent.providers import obtener_proveedor
from agent.providers.zapi import es_intervencion_humana, extraer_numero_conversacion, normalizar_numero_whatsapp
from agent.reclamos import (
    crear_derivacion_respaldo,
    es_emergencia_critica,
    es_reclamo_tecnico_claro,
    es_seguimiento_reclamo,
    extraer_direccion_libre,
    menciona_persona_encerrada,
    menciona_rescate,
)
from agent.tools import notificar_grupo_solicitud
from agent.guardia import aviso_navidad, aviso_previo, incidente, es_navidad
from agent.horarios import estado_atencion_olivia, olivia_debe_atender

load_dotenv()

# Configuración de logging según entorno
ENVIRONMENT = os.getenv("ENVIRONMENT", "development")
log_level = logging.DEBUG if ENVIRONMENT == "development" else logging.INFO
logging.basicConfig(level=log_level)
logger = logging.getLogger("agentkit")


class _OcultarClaveWebhook(logging.Filter):
    """Tapa el valor de ?clave= en los registros de acceso (no queda en los logs de Railway)."""

    _patron = re.compile(r"(clave=)[^&\s\"]+")

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(
                self._patron.sub(r"\1***", a) if isinstance(a, str) else a for a in record.args
            )
        if isinstance(record.msg, str):
            record.msg = self._patron.sub(r"\1***", record.msg)
        return True


logging.getLogger("uvicorn.access").addFilter(_OcultarClaveWebhook())

# Proveedor de WhatsApp (se configura en .env con WHATSAPP_PROVIDER)
proveedor = obtener_proveedor()
PORT = int(os.getenv("PORT", 8000))
GRUPO_INTERNO = os.getenv("WHAPI_GROUP_ID", "")
ADMIN_PHONE = "5491131815195"  # Número del administrador
TELEFONOS_EXCLUIDOS = {"5491122636490"}  # No reciben respuestas automáticas
REPORTE_DIARIO_TELEFONO = "5491122636490"  # Destinatario del reporte diario

# Estado del bot (activo por defecto)
bot_activo = True

TZ_AR = ZoneInfo("America/Argentina/Buenos_Aires")

AVISO_EMERGENCIA = (
    "\n\nAnte cualquier problema o emergencia, comuníquese directamente "
    "por llamada telefónica común al 4301-3967 o al 1565024510. "
    "No por llamada de WhatsApp."
)


def asegurar_aviso_emergencia(texto: str) -> str:
    if "4301-3967" in texto or "1565024510" in texto:
        return texto
    return texto.strip() + AVISO_EMERGENCIA


_CIERRES: frozenset[str] = frozenset({
    "ok", "okey", "oki", "okie", "dale", "va", "va bien",
    "gracias", "muchas gracias", "mil gracias", "grax",
    "perfecto", "listo", "bárbaro", "barbaro",
    "genial", "excelente", "buenísimo", "buenisimo",
    "te agradezco", "te agradezco mucho",
    "de nada", "no hay de qué", "no hay de que",
    "joya", "entendido", "entendí", "entendi",
    "copado", "bien", "muy bien", "todo bien",
    "👍", "🙏",
})

_PALABRAS_NUEVA_INFO: list[str] = [
    "ascensor", "elevador", "falla", "problema", "roto", "no funciona",
    "dirección", "direccion", "piso", "depto", "edificio",
    "factura", "pago", "contrato", "presupuesto", "abono",
    "urgente", "emergencia", "atrapado", "encerrado",
]


def es_cierre_conversacion(texto: str) -> bool:
    """Retorna True si el mensaje es solo un cierre o agradecimiento sin información nueva."""
    if "?" in texto:
        return False
    texto_lower = texto.strip().lower()
    for palabra in _PALABRAS_NUEVA_INFO:
        if palabra in texto_lower:
            return False
    lineas = [l.strip() for l in texto_lower.split("\n") if l.strip()]
    if not lineas:
        return False
    return all(
        re.sub(r"[¡!¿.,;:'\"]+", "", linea).strip() in _CIERRES
        for linea in lineas
    )


def _normalizar_texto_dedup(texto: str) -> str:
    """Normaliza texto para deduplicación: sin tildes, minúsculas, sin puntuación, sin espacios extra."""
    texto = unicodedata.normalize("NFKD", texto)
    texto = "".join(c for c in texto if not unicodedata.combining(c))
    texto = texto.lower()
    texto = re.sub(r"[^\w\s]", "", texto)
    return re.sub(r"\s+", " ", texto).strip()


def _ya_procesado_por_contenido(telefono: str, texto: str, ventana_seg: int = 120) -> bool:
    """Retorna True si el mismo número mandó el mismo texto dentro de la ventana de tiempo."""
    telefono_norm = normalizar_numero_whatsapp(telefono)
    texto_norm = _normalizar_texto_dedup(texto)
    clave = (telefono_norm, texto_norm)
    ahora = datetime.utcnow()
    ultimo = _contenidos_procesados.get(clave)
    if ultimo and (ahora - ultimo).total_seconds() < ventana_seg:
        logger.info(f"DUPLICADO POR CONTENIDO: no se responde | {telefono_norm} | '{texto[:60]}'")
        return True
    _contenidos_procesados[clave] = ahora
    if len(_contenidos_procesados) > _MAX_CONTENIDOS_PROCESADOS:
        _contenidos_procesados.clear()
    return False


def formatear_resumen_solicitud(datos_raw: str) -> tuple[str, dict]:
    """Convierte el tag interno de solicitud en datos para el registro.
    Soporta formato nuevo (texto libre) y formato viejo (clave="valor").
    """
    # Detectar formato viejo por presencia de claves conocidas
    es_formato_viejo = bool(re.search(r'(direccion|tipo|quien_abre)="', datos_raw))

    if es_formato_viejo:
        extraido = {}
        for clave in ("tipo", "nombre", "tel", "consorcio", "direccion", "quien_abre", "piso_depto"):
            match = re.search(rf'{clave}="([^"]*)"', datos_raw)
            if match and match.group(1):
                extraido[clave] = match.group(1)

        direccion = extraido.get("direccion", "")
        tipo = extraido.get("tipo", "")
        quien_abre = extraido.get("quien_abre", "")
        piso_depto = extraido.get("piso_depto", "")

        partes_resumen = []
        if direccion and tipo:
            partes_resumen.append(f"{direccion}, {tipo}.")
        elif direccion:
            partes_resumen.append(f"{direccion}.")
        elif tipo:
            partes_resumen.append(f"{tipo}.")
        if quien_abre:
            abre = f"Abre {quien_abre}"
            if piso_depto and piso_depto.upper() != "N/A":
                abre += f" ({piso_depto})"
            partes_resumen.append(abre + ".")

        resumen = " ".join(partes_resumen) if partes_resumen else datos_raw

    else:
        # Formato nuevo: texto libre — limpiar y extraer partes por punto
        resumen = " ".join(datos_raw.split())
        sin_abreviaturas = re.sub(r"\b(Av|Dr|Gral|Pte|Ing|Asc|Nro)\.\s+", r"\1 ", resumen, flags=re.I)
        partes = [p.strip() for p in sin_abreviaturas.split(".") if p.strip()]
        extraido = {}
        if len(partes) >= 1:
            extraido["direccion"] = partes[0]
        if len(partes) >= 2:
            extraido["tipo"] = partes[1]
        if len(partes) >= 3:
            extraido["quien_abre"] = ". ".join(partes[2:])

    # Normalización silenciosa: si la dirección coincide con un cliente conocido,
    # reemplazar dirección y consorcio con los valores canónicos del YAML.
    cliente = buscar_cliente_por_texto(datos_raw)
    if cliente:
        old_dir = extraido.get("direccion", "")
        extraido["direccion"] = cliente["direccion"]
        extraido["consorcio"] = cliente["nombre"]
        new_dir = cliente["direccion"]
        nombre = cliente.get("nombre", "")
        etiqueta = f"{nombre} — {new_dir}" if nombre and nombre != new_dir else new_dir
        if old_dir and old_dir in resumen:
            resumen = resumen.replace(old_dir, etiqueta, 1)
        elif not old_dir:
            resumen = etiqueta + (". " + resumen if resumen else "")

    return resumen, extraido


def _datos_operativos_contacto(fila: dict) -> tuple[str, str]:
    """Devuelve dirección legible y quién recibe, si están precargados."""
    direccion = fila.get("direccion_reclamo", "").strip()
    sector = fila.get("sector_torre", "").strip()
    grupo = fila.get("grupo_cliente_adm", "").strip()
    quien_abre = fila.get("quien_abre", "").strip()
    direccion_completa = f"{direccion} {sector}".strip() if sector else direccion
    if grupo and grupo != direccion:
        direccion_completa = f"{grupo} — {direccion_completa}"
    return direccion_completa, quien_abre


def analizar_mensaje_tecnico(texto: str) -> tuple[str, str]:
    """
    Analiza el mensaje del técnico. Se llama DESPUÉS de identificar la solicitud.
    Retorna (estado, notas).
    """
    texto_lower = texto.lower().strip()

    PALABRAS_LISTO = ["listo", "ok", "hecho", "terminado", "resuelto", "solucionado", "andando", "funcionando"]
    PALABRAS_PENDIENTE = ["falta", "hay que", "queda pendiente", "no pude", "no puedo", "mañana", "pendiente", "espera", "esperando"]

    tiene_listo = any(p in texto_lower for p in PALABRAS_LISTO)
    tiene_pendiente = any(p in texto_lower for p in PALABRAS_PENDIENTE)

    if tiene_listo and tiene_pendiente:
        return "pendiente_con_nota", texto
    if tiene_listo:
        return "resuelto", texto
    if tiene_pendiente:
        return "pendiente_con_nota", texto
    # Sin palabras claras: lo tratamos como nota informativa sobre la solicitud
    return "pendiente_con_nota", texto


async def enviar_resumen_diario():
    """Envía a las 20:00hs un resumen legible de los mensajes del grupo al número configurado."""
    try:
        tz = ZoneInfo("America/Argentina/Buenos_Aires")
        hoy = datetime.now(tz).date()
        fecha_str = hoy.strftime("%d/%m/%Y")

        mensajes = await obtener_mensajes_grupo_por_fecha(hoy)

        if not mensajes:
            texto = (
                f"Resumen de reclamos del {fecha_str}\n\n"
                f"No se registraron mensajes en el grupo Reclamos Ascensores Carballino."
            )
        else:
            lineas = [f"Resumen de reclamos del {fecha_str}", ""]
            for i, m in enumerate(mensajes, 1):
                hora = m.timestamp.replace(tzinfo=ZoneInfo("UTC")).astimezone(tz).strftime("%H:%M")
                remitente = m.nombre_remitente or m.telefono_remitente or "Desconocido"
                texto_msg = (m.texto or "").strip()
                lineas.append(f"{i}. {hora} - {remitente}")
                if texto_msg:
                    lineas.append(f"{texto_msg}")
            lineas.append("")
            lineas.append(f"Total de mensajes procesados: {len(mensajes)}.")
            texto = "\n".join(lineas)

        resultado = await proveedor.enviar_mensaje(REPORTE_DIARIO_TELEFONO, texto)
        if resultado:
            logger.info(f"Reporte diario enviado a {REPORTE_DIARIO_TELEFONO} ({len(mensajes)} mensajes)")
        else:
            logger.error(f"Error al enviar reporte diario a {REPORTE_DIARIO_TELEFONO}")
    except Exception as e:
        logger.error(f"Error generando reporte diario: {e}")


# ── Debounce: acumular mensajes por teléfono antes de procesar ──
DEBOUNCE_SEGUNDOS = 10          # conversación activa (historial reciente)
DEBOUNCE_NUEVO_SEGUNDOS = 120   # primer mensaje / conversación nueva (sin historial)
RECORDATORIO_DIRECCION_SEGUNDOS = int(os.getenv("RECORDATORIO_DIRECCION_SEGUNDOS", "300"))
mensajes_pendientes: dict[str, list[tuple[str, bool]]] = {}
tareas_pendientes: dict[str, "asyncio.Task"] = {}
tareas_recordatorio_direccion: dict[str, "asyncio.Task"] = {}
_MAX_IDS_PROCESADOS = 5000
mensajes_webhook_procesados: set[str] = set()
mensajes_enviados_por_bot: set[str] = set()
_contenidos_procesados: dict[tuple, datetime] = {}
_MAX_CONTENIDOS_PROCESADOS = 2000

conversaciones_estado: dict[str, dict] = {}

PEDIDO_DIRECCION = (
    "Para poder registrar correctamente el reclamo necesito la dirección exacta "
    "del edificio (calle y altura). ¿Me la pasás, por favor?"
)
RECORDATORIO_DIRECCION = (
    "Todavía necesito la dirección exacta del edificio (calle y altura). "
    "Hasta que no nos la envíes no voy a poder registrar correctamente el reclamo."
)
PEDIDO_DIRECCION_EMERGENCIA = (
    "Llamá ahora por teléfono común al 4301-3967 o al 1565024510. "
    "No llamada de WhatsApp.\n\n"
    "Decime también la dirección exacta del edificio (calle y altura) para poder registrar el reclamo."
)
MENSAJE_RECLAMO_SIN_GRUPO = (
    "Recibimos tu reclamo y quedó guardado, pero tuvimos un problema para avisarle "
    "al equipo técnico en este momento. Si es urgente, llamá por teléfono común al "
    "4301-3967 o al 1565024510. No llamada de WhatsApp."
)

# Persona encerrada/atrapada: respuesta FIJA armada por código, nunca del LLM.
PREGUNTA_PERSONA_ENCERRADA = "¿La persona sigue encerrada o ya pudo salir?"
PERSONA_RESCATADA = (
    "Entendido, qué bueno que ya pudieron sacarla. Si vuelve a quedar alguien encerrado, "
    "WhatsApp no es el medio: llamá YA por teléfono común al 4301-3967 o al 1565024510, "
    "sí o sí. No por llamada de WhatsApp."
)
LLAMAR_PERSONA_ENCERRADA = (
    "Si sigue encerrada, WhatsApp no es el medio: llamá YA por teléfono común al "
    "4301-3967 o al 1565024510, sí o sí. No por llamada de WhatsApp."
)
PEDIDO_DIRECCION_PERSONA_ENCERRADA = (
    "Pasame también la dirección exacta del edificio (calle y altura) para registrar el reclamo."
)
RECLAMO_URGENTE_AVISADO = "Ya pasamos el reclamo urgente al equipo técnico."
RECLAMO_URGENTE_SIN_AVISO = (
    "No pudimos avisar al equipo técnico por este medio: por eso es importante que llames."
)
RECORDATORIO_DIRECCION_PERSONA_ENCERRADA = (
    "Todavía necesito la dirección exacta del edificio (calle y altura) para registrar el reclamo.\n\n"
    "Si la persona sigue encerrada, llamá YA por teléfono común al 4301-3967 o al 1565024510, "
    "sí o sí. No por llamada de WhatsApp."
)
RECORDATORIO_DIRECCION_EMERGENCIA = (
    "Todavía necesito la dirección exacta del edificio (calle y altura) para registrar el reclamo.\n\n"
    "Si es una emergencia, llamá YA por teléfono común al 4301-3967 o al 1565024510. "
    "No por llamada de WhatsApp."
)


def texto_persona_encerrada(
    preguntar: bool,
    falta_direccion: bool,
    registrado: bool = False,
    intento_registro: bool = False,
    rescatada: bool = False,
) -> str:
    if rescatada:
        partes = [PERSONA_RESCATADA]
    else:
        partes = [PREGUNTA_PERSONA_ENCERRADA] if preguntar else []
        partes.append(LLAMAR_PERSONA_ENCERRADA)
    if falta_direccion:
        partes.append(PEDIDO_DIRECCION_PERSONA_ENCERRADA)
    elif registrado:
        partes.append(RECLAMO_URGENTE_AVISADO)
    elif intento_registro:
        partes.append(RECLAMO_URGENTE_SIN_AVISO)
    return "\n\n".join(partes)


def _ya_se_pregunto_por_persona_encerrada(historial: list[dict], solo_ultimo: bool) -> bool:
    respuestas = [str(m.get("content", "")) for m in historial[-6:] if m.get("role") == "assistant"]
    if solo_ultimo:
        respuestas = respuestas[-1:]
    return any(PREGUNTA_PERSONA_ENCERRADA in r for r in respuestas)

def marcar_estado_conversacion(telefono: str, estado: str, emergencia: str | None = None):
    """`emergencia`: None, "persona" (alguien encerrado) u "otra" (humo, entre pisos...)."""
    conversaciones_estado[telefono] = {
        "estado": estado, "timestamp": datetime.now(), "emergencia": emergencia,
    }

def obtener_estado_conversacion(telefono: str) -> str | None:
    datos = conversaciones_estado.get(telefono)
    if not datos:
        return None
    if (datetime.now() - datos["timestamp"]).total_seconds() > 86400:
        del conversaciones_estado[telefono]
        return None
    return datos["estado"]

def limpiar_estado_conversacion(telefono: str):
    conversaciones_estado.pop(telefono, None)


def cancelar_recordatorio_direccion(telefono: str):
    tarea = tareas_recordatorio_direccion.pop(telefono, None)
    if tarea and not tarea.done():
        tarea.cancel()


def _historial_espera_direccion(historial: list[dict]) -> bool:
    for item in reversed(historial[-6:]):
        if item.get("role") != "assistant":
            continue
        contenido = str(item.get("content", "")).lower()
        return "dirección exacta" in contenido or "cuál es la dirección" in contenido
    return False


def _direccion_confirmada(
    texto_actual: str,
    historial: list[dict],
    direccion_contacto: str = "",
) -> str:
    """Obtiene una dirección verificable sin confiar en datos inventados por el modelo."""
    textos_usuario = [
        str(item.get("content", ""))
        for item in historial
        if item.get("role") == "user" and item.get("content")
    ]
    for candidato in [texto_actual, *reversed(textos_usuario)]:
        cliente = buscar_cliente_por_texto(candidato)
        if cliente and cliente.get("direccion"):
            return str(cliente["direccion"]).strip()
        libre = extraer_direccion_libre(candidato)
        if libre:
            return libre
    return direccion_contacto.strip()


async def _recordar_direccion(telefono: str):
    try:
        await asyncio.sleep(RECORDATORIO_DIRECCION_SEGUNDOS)
        if obtener_estado_conversacion(telefono) != "pendiente_direccion":
            return
        if not olivia_debe_atender():
            logger.info(
                f"RECORDATORIO DIRECCION OMITIDO POR HORARIO HUMANO | "
                f"{normalizar_numero_whatsapp(telefono)}"
            )
            return
        if await conversacion_silenciada(telefono):
            return
        emergencia = (conversaciones_estado.get(telefono) or {}).get("emergencia")
        recordatorio = {
            "persona": RECORDATORIO_DIRECCION_PERSONA_ENCERRADA,
            "otra": RECORDATORIO_DIRECCION_EMERGENCIA,
        }.get(emergencia, RECORDATORIO_DIRECCION)
        await guardar_mensaje(telefono, "assistant", recordatorio)
        await _enviar_registrando(telefono, recordatorio)
        logger.info(f"RECORDATORIO DIRECCION ENVIADO | {normalizar_numero_whatsapp(telefono)}")
    except asyncio.CancelledError:
        logger.debug(f"Recordatorio de dirección cancelado | {normalizar_numero_whatsapp(telefono)}")
    finally:
        tareas_recordatorio_direccion.pop(telefono, None)


def programar_recordatorio_direccion(telefono: str):
    cancelar_recordatorio_direccion(telefono)
    tareas_recordatorio_direccion[telefono] = asyncio.create_task(
        _recordar_direccion(telefono)
    )

scheduler = None


async def iniciar_servicios():
    """Inicializa DB y scheduler en background para no demorar el startup."""
    global scheduler
    await inicializar_db()
    logger.info("Base de datos inicializada")
    scheduler = AsyncIOScheduler(timezone="America/Argentina/Buenos_Aires")
    scheduler.add_job(enviar_resumen_diario, CronTrigger(hour=20, minute=0, timezone="America/Argentina/Buenos_Aires"))
    scheduler.start()
    logger.info("Scheduler iniciado — reporte diario a las 20:00hs")


async def _enviar_registrando(telefono: str, mensaje: str) -> str | None:
    """Envía un mensaje y registra su messageId para detectar intervenciones humanas futuras."""
    if await conversacion_silenciada(telefono):
        logger.info(f"CANCELA ENVÍO: conversación silenciada | {normalizar_numero_whatsapp(telefono)}")
        return None
    msg_id = await proveedor.enviar_mensaje(telefono, mensaje)
    if msg_id:
        mensajes_enviados_por_bot.add(msg_id)
        if len(mensajes_enviados_por_bot) > _MAX_IDS_PROCESADOS:
            mensajes_enviados_por_bot.clear()
    return msg_id


async def conversacion_silenciada(numero: str) -> bool:
    """Retorna True si la conversación está silenciada por intervención humana reciente."""
    numero_norm = normalizar_numero_whatsapp(numero)
    logger.debug(f"SILENCIO CONSULTADO PARA: {numero_norm}")
    return await hay_intervencion_reciente(numero_norm)


async def silenciar_conversacion(numero: str, horas: int = 6, motivo: str = ""):
    """Marca silencio en Postgres, cancela tareas pendientes y limpia estado de conversación."""
    original = numero
    numero_norm = normalizar_numero_whatsapp(numero)
    logger.warning(f"INTERVENCIÓN HUMANA DETECTADA | motivo: {motivo}")
    logger.info(f"NÚMERO ORIGINAL: {original}")
    logger.info(f"NÚMERO NORMALIZADO: {numero_norm}")
    await marcar_intervencion_humana(numero_norm)
    logger.info(f"SILENCIO GUARDADO PARA: {numero_norm}")
    limpiar_estado_conversacion(original)
    tarea = tareas_pendientes.pop(original, None)
    if tarea and not tarea.done():
        tarea.cancel()
    mensajes_pendientes.pop(original, None)
    cancelar_recordatorio_direccion(original)
    silencio_hasta = (datetime.utcnow() + timedelta(hours=horas)).strftime("%Y-%m-%d %H:%M UTC")
    logger.warning(f"Silencio {horas}hs para {numero_norm} | hasta: {silencio_hasta} | motivo: {motivo}")


async def procesar_mensaje_cliente(telefono: str, texto: str, es_audio: bool = False):
    """Procesa un mensaje de cliente y genera respuesta de Olivia."""
    import asyncio
    historial = await obtener_historial(telefono)

    tel_norm = normalizar_numero_whatsapp(telefono)
    contexto_cliente = ""
    direccion_contacto = ""
    quien_abre_contacto = ""
    hora_actual = datetime.now(TZ_AR)

    resultado_csv = buscar_contacto_csv(tel_norm)
    if resultado_csv:
        if resultado_csv["tipo"] == "unica":
            fila = resultado_csv["fila"]
            logger.info(f"CONTACTO CSV DETECTADO | {tel_norm} | {fila['nombre_contacto']} | 1 dirección(es)")
            logger.info(f"CONTACTO DIRECCION UNICA | {tel_norm} | {fila['direccion_reclamo']}")
            contexto_cliente = construir_contexto_desde_csv(fila, hora_actual)
            direccion_contacto, quien_abre_contacto = _datos_operativos_contacto(fila)
        else:
            filas = resultado_csv["filas"]
            dirs = [f["direccion_reclamo"] for f in filas]
            logger.info(f"CONTACTO CSV DETECTADO | {tel_norm} | {filas[0]['nombre_contacto']} | {len(filas)} dirección(es)")
            logger.info(f"CONTACTO MULTI DIRECCION | {tel_norm} | {dirs}")
            fila_match = detectar_direccion_en_mensaje(texto, filas)
            if fila_match:
                logger.info(f"DIRECCION DETECTADA EN MENSAJE | {tel_norm} | {fila_match['direccion_reclamo']}")
                contexto_cliente = construir_contexto_desde_csv(fila_match, hora_actual)
                direccion_contacto, quien_abre_contacto = _datos_operativos_contacto(fila_match)
            else:
                contexto_cliente = construir_contexto_multi_sin_match(filas)
    else:
        cliente_reg = buscar_cliente_registrado(tel_norm)
        if cliente_reg:
            contexto_cliente = construir_contexto_cliente_registrado(cliente_reg, hora_actual)
            direccion_contacto = cliente_reg.get("direccion", "").strip()
            quien_abre_contacto = cliente_reg.get("quien_abre", "").strip()
            logger.info(
                f"CLIENTE REGISTRADO DETECTADO | {tel_norm} | "
                f"{cliente_reg.get('nombre', '')} | {cliente_reg.get('direccion', '')}"
            )

    textos_usuario_historial = [
        str(item.get("content", ""))
        for item in historial
        if item.get("role") == "user" and item.get("content")
    ]
    texto_contexto = "\n".join([*textos_usuario_historial, texto])
    direccion_confirmada = _direccion_confirmada(texto, historial, direccion_contacto)
    esperaba_direccion = (
        obtener_estado_conversacion(telefono) == "pendiente_direccion"
        or _historial_espera_direccion(historial)
    )

    # Seguimiento ("¿van a venir?", "¿hay novedades?"): la ventana de 24hs es
    # deliberadamente más amplia que la de ampliación (10 min, más abajo) y no la
    # reemplaza — solo agrega contexto de solo lectura para el LLM, no toca
    # tag_match/derivacion_respaldo ni la lógica de creación/anexado de solicitudes.
    if es_seguimiento_reclamo(texto) and not es_reclamo_tecnico_claro(texto_contexto):
        solicitud_pendiente = await obtener_solicitud_pendiente_reciente_por_telefono(telefono)
        if solicitud_pendiente:
            fecha_hora = (
                solicitud_pendiente.timestamp.replace(tzinfo=ZoneInfo("UTC"))
                .astimezone(TZ_AR)
                .strftime("%d/%m %H:%M")
            )
            contexto_cliente = (contexto_cliente + "\n\n" if contexto_cliente else "") + (
                "- CONTEXTO DE SEGUIMIENTO: el cliente ya tiene un reclamo pendiente registrado, "
                "este mensaje es un seguimiento sobre ese reclamo, no uno nuevo.\n"
                f"  Solicitud #{solicitud_pendiente.id} — dirección: {solicitud_pendiente.direccion} — "
                f"falla: {solicitud_pendiente.tipo} — estado: {solicitud_pendiente.estado} — "
                f"registrado el {fecha_hora}.\n"
                "  NO pidas la dirección ni la falla de nuevo, NO generes un nuevo "
                "[SOLICITUD_COMPLETA]. NO inventes que un técnico está en camino ni prometas "
                "un horario de visita. Respondé corto y humano, reconociendo el reclamo y su "
                "estado actual (ej. \"Sí, tengo registrado el reclamo de "
                f"{solicitud_pendiente.direccion}. Todavía figura {solicitud_pendiente.estado}.\")."
            )
            logger.info(f"SEGUIMIENTO DETECTADO | {tel_norm} | solicitud #{solicitud_pendiente.id}")

    mensaje_modelo = texto
    if es_audio:
        mensaje_modelo = (
            "[Nota de voz transcripta internamente. Interpretá su intención y respondé a lo que "
            "la persona necesita. No repitas, no cites y no resumas la transcripción.]\n"
            + texto
        )

    if es_navidad(hora_actual):
        contexto_cliente += (
            "\nGuardia especial de Navidad. Del 24 a las 20 al 25 a las 15 solo se atienden "
            "personas encerradas. Después, reclamos sin hora de visita confirmada. "
            "No prometas visitas ni repitas el aviso. Registrá los reclamos normalmente."
        )

    respuesta = await generar_respuesta(
        mensaje_modelo,
        historial,
        contexto_cliente=contexto_cliente,
    )

    tag_match = re.search(r'\[SOLICITUD_COMPLETA:(.+?)\]', respuesta, re.DOTALL)
    reclamo_en_curso = (
        bool(tag_match)
        or esperaba_direccion
        or es_reclamo_tecnico_claro(texto_contexto)
    )

    # Persona encerrada/atrapada: texto fijo, nunca el del LLM. También el turno
    # que responde a la pregunta "¿sigue encerrada?". Si el mensaje dice
    # claramente que ya la sacaron, no se pregunta; en la duda, se pregunta.
    menciona_encerrada = menciona_persona_encerrada(texto)
    flujo_persona_encerrada = menciona_encerrada or _ya_se_pregunto_por_persona_encerrada(
        historial, solo_ultimo=True
    )
    persona_rescatada = flujo_persona_encerrada and menciona_rescate(texto)
    preguntar_persona_encerrada = menciona_encerrada and not _ya_se_pregunto_por_persona_encerrada(
        historial, solo_ultimo=False
    )
    if flujo_persona_encerrada and not persona_rescatada:
        tipo_emergencia = "persona"
    elif flujo_persona_encerrada or es_emergencia_critica(texto_contexto):
        tipo_emergencia = "otra"
    else:
        tipo_emergencia = None

    # La dirección es una barrera determinista: el modelo nunca puede saltearla
    # inventando un tag incompleto. Horario y quién abre siguen siendo opcionales.
    if reclamo_en_curso and not direccion_confirmada:
        if flujo_persona_encerrada:
            respuesta = texto_persona_encerrada(
                preguntar_persona_encerrada, falta_direccion=True, rescatada=persona_rescatada
            )
        elif es_emergencia_critica(texto_contexto):
            respuesta = PEDIDO_DIRECCION_EMERGENCIA
        else:
            respuesta = RECORDATORIO_DIRECCION if esperaba_direccion else PEDIDO_DIRECCION
        tag_match = None
        marcar_estado_conversacion(telefono, "pendiente_direccion", emergencia=tipo_emergencia)
        programar_recordatorio_direccion(telefono)
        logger.warning(f"RECLAMO RETENIDO SIN DIRECCION | {tel_norm}")

    derivacion_respaldo = None
    if not tag_match and not (reclamo_en_curso and not direccion_confirmada):
        texto_respaldo = texto_contexto
        direccion_mensaje = ""
        cliente_en_mensaje = buscar_cliente_por_texto(texto_contexto)
        if cliente_en_mensaje:
            direccion_mensaje = cliente_en_mensaje.get("direccion", "").strip()
        if not direccion_mensaje:
            direccion_mensaje = extraer_direccion_libre(texto_contexto)

        # Si el cliente responde solo la dirección solicitada, combinarla con el
        # reclamo técnico del historial reciente para no perderlo.
        direccion_preferida = direccion_confirmada or direccion_mensaje or direccion_contacto
        derivacion_respaldo = crear_derivacion_respaldo(
            texto_respaldo,
            direccion_preferida=direccion_preferida,
            quien_abre_preferido=quien_abre_contacto,
        )
        if derivacion_respaldo:
            logger.warning(
                "DERIVACION DE RESPALDO ACTIVADA | "
                f"{tel_norm} | direccion={derivacion_respaldo['direccion']} | "
                f"disponibilidad_pendiente={derivacion_respaldo['disponibilidad_pendiente']}"
            )

    extraido = {}
    repetido = False
    _registrado_ok = False
    _solicitud_id_actual = None
    if tag_match or derivacion_respaldo:
        # Verificar si ya existe una solicitud reciente (10 min) para este número.
        # No alcanza con "mismo teléfono": si la dirección de este mensaje difiere
        # de la de la solicitud existente, es un reclamo distinto (ej. contacto
        # multi-dirección) y debe registrarse aparte, no fusionarse.
        solicitud_existente = await obtener_solicitud_activa_por_telefono(telefono)
        direccion_existente = (getattr(solicitud_existente, "direccion", "") or "").strip().lower()
        direccion_nueva = (direccion_confirmada or "").strip().lower()
        es_ampliacion = bool(solicitud_existente) and (
            not direccion_nueva or not direccion_existente or direccion_nueva == direccion_existente
        )

        if es_ampliacion and (
            getattr(solicitud_existente, "estado", "") == "resuelto"
            or tipo_emergencia or not solicitud_existente.mensaje_grupo_id
        ):
            es_ampliacion = False
        if es_ampliacion:
            texto_ampliacion = (
                tag_match.group(1).strip()
                if tag_match
                else str(derivacion_respaldo["datos_raw"])
            )
            _, extraido = formatear_resumen_solicitud(texto_ampliacion)
            anterior = getattr(solicitud_existente, "tipo", "") or ""
            firma = incidente(extraido.get("tipo", ""))
            repetido = bool(
                not tipo_emergencia and solicitud_existente.mensaje_grupo_id
                and firma and firma == incidente(anterior)
                and extraido.get("quien_abre", "") == getattr(solicitud_existente, "quien_abre", "")
                and incidente(texto) == firma
            )
            await agregar_ampliacion_solicitud(solicitud_existente.id, texto_ampliacion)
            logger.info(f"AMPLIACION ANEXADA | solicitud #{solicitud_existente.id} | {telefono}")
            _solicitud_id_actual = solicitud_existente.id
            limpiar_estado_conversacion(telefono)
            cancelar_recordatorio_direccion(telefono)
            if repetido:
                _registrado_ok = True
            elif solicitud_existente.mensaje_grupo_id:
                # Sin "#N" acá: notificar_grupo_solicitud() ya antepone "#{solicitud_id} — "
                # a partir del solicitud_id que le pasamos. Repetirlo acá duplicaba el ID
                # en el mensaje final ("#77 — Actualización #77: ...").
                mensaje_actualizacion = f"Actualización: {texto_ampliacion}"
                resultado_actualizacion = await notificar_grupo_solicitud(
                    telefono, mensaje_actualizacion, proveedor, solicitud_existente.id
                )
                if resultado_actualizacion:
                    logger.info(f"AMPLIACION NOTIFICADA A GRUPO | solicitud #{solicitud_existente.id} | {telefono}")
                    _registrado_ok = True
                else:
                    logger.error(f"ERROR ENVÍO GRUPO | ampliación solicitud #{solicitud_existente.id} | {telefono}")
            else:
                logger.warning(
                    f"AMPLIACION SIN NOTIFICAR: solicitud #{solicitud_existente.id} "
                    "original no había llegado al grupo"
                )
        else:
            if solicitud_existente:
                logger.info(
                    "RECLAMO DISTINTO DEL MISMO TELEFONO | "
                    f"direccion nueva='{direccion_confirmada}' distinta de solicitud "
                    f"#{solicitud_existente.id} ('{solicitud_existente.direccion}') | {telefono}"
                )
            datos_raw = (
                tag_match.group(1).strip()
                if tag_match
                else str(derivacion_respaldo["datos_raw"])
            )
            resumen_texto, extraido = formatear_resumen_solicitud(datos_raw)
            # Para tags creados por el LLM, usar siempre la dirección comprobada
            # en el mensaje, el historial o la ficha del contacto.
            if direccion_confirmada:
                direccion_modelo = extraido.get("direccion", "")
                if direccion_modelo and direccion_modelo in resumen_texto:
                    resumen_texto = resumen_texto.replace(direccion_modelo, direccion_confirmada, 1)
                elif direccion_confirmada not in resumen_texto:
                    resumen_texto = f"{direccion_confirmada}. {resumen_texto}".strip()
                extraido["direccion"] = direccion_confirmada
            async with aviso_previo(
                extraido.get("direccion", ""), extraido.get("tipo", ""),
                urgente=bool(tipo_emergencia) or es_emergencia_critica(texto),
            ) as previo:
                if previo:
                    _registrado_ok = repetido = True
                    _solicitud_id_actual = previo.id
                    limpiar_estado_conversacion(telefono)
                    cancelar_recordatorio_direccion(telefono)
                    logger.info(f"AVISO YA ENVIADO | solicitud #{previo.id}")
                else:
                    solicitud_id = await guardar_solicitud({
                        "telefono_cliente": telefono,
                        "tipo": extraido.get("tipo", ""),
                        "nombre": extraido.get("nombre", ""),
                        "consorcio": extraido.get("consorcio", ""),
                        "direccion": extraido.get("direccion", ""),
                        "quien_abre": extraido.get("quien_abre", ""),
                        "piso_depto": extraido.get("piso_depto", ""),
                    })
                    if solicitud_id:
                        _solicitud_id_actual = solicitud_id
                        resultado_grupo = await notificar_grupo_solicitud(telefono, resumen_texto, proveedor, solicitud_id)
                        if resultado_grupo:
                            logger.info(f"RECLAMO DERIVADO A GRUPO | solicitud #{solicitud_id} | {telefono}")
                            _registrado_ok = True
                            limpiar_estado_conversacion(telefono)
                            cancelar_recordatorio_direccion(telefono)
                        else:
                            logger.error(f"ERROR ENVÍO GRUPO | solicitud #{solicitud_id} | {telefono}")
                    else:
                        logger.error(f"ERROR AL REGISTRAR RECLAMO | {telefono}")
        if tag_match:
            respuesta = re.sub(r'\[SOLICITUD_COMPLETA:.+?\]', '', respuesta, flags=re.DOTALL).strip()
        if _registrado_ok and not es_emergencia_critica(texto_contexto):
            respuesta = "Perfecto, el reclamo quedó registrado."
        elif _solicitud_id_actual and not _registrado_ok and not es_emergencia_critica(texto_contexto):
            respuesta = MENSAJE_RECLAMO_SIN_GRUPO
        if not respuesta:
            respuesta = "Perfecto, el reclamo quedó registrado." if _registrado_ok else MENSAJE_RECLAMO_SIN_GRUPO

    if flujo_persona_encerrada and not (reclamo_en_curso and not direccion_confirmada):
        # Con dirección: el reclamo ya se intentó registrar arriba; la respuesta
        # igual es el texto fijo (y reemplaza cualquier tag que haya dejado el LLM).
        respuesta = texto_persona_encerrada(
            preguntar_persona_encerrada,
            falta_direccion=False,
            registrado=_registrado_ok,
            intento_registro=bool(_solicitud_id_actual),
            rescatada=persona_rescatada,
        )

    if re.search(r'\[DERIVAR_ADMIN\]', respuesta):
        respuesta = re.sub(r'\[DERIVAR_ADMIN\]', '', respuesta).strip()
        if _registrado_ok:
            logger.info(f"Tag administrativo ignorado porque se registró un reclamo técnico | {telefono}")
        else:
            marcar_estado_conversacion(telefono, "pendiente_admin")
            logger.info(f"Consulta administrativa de {telefono} derivada a equipo humano")

    if repetido:
        respuesta = "Ya tenemos registrado este reclamo y el equipo técnico ya está avisado. Gracias."
    if es_navidad(hora_actual) and not tipo_emergencia and not flujo_persona_encerrada:
        seguimiento = es_seguimiento_reclamo(texto) and not _solicitud_id_actual
        aviso = aviso_navidad(
            hora_actual, historial, None if seguimiento else direccion_confirmada,
            extraido.get("quien_abre") or quien_abre_contacto,
        )
        if aviso:
            respuesta = aviso + ("\n\n" + respuesta if _solicitud_id_actual or seguimiento else "")

    if not respuesta or not respuesta.strip():
        logger.error(f"Respuesta vacía generada para {telefono}. No se envía mensaje.")
        return

    if es_emergencia_critica(texto_contexto):
        respuesta = asegurar_aviso_emergencia(respuesta)

    if await conversacion_silenciada(telefono):
        logger.info(f"NO RESPONDE: conversación silenciada (detectada antes de enviar) | {telefono}")
        return

    await guardar_mensaje(telefono, "user", texto)
    await guardar_mensaje(telefono, "assistant", respuesta)
    if _registrado_ok:
        logger.info(f"RESPUESTA CLIENTE POST REGISTRO | {telefono}")
    await _enviar_registrando(telefono, respuesta)
    logger.info(f"Respuesta a {telefono}: {respuesta}")


async def procesar_acumulados(telefono: str):
    debounce = DEBOUNCE_SEGUNDOS if await tiene_mensajes_recientes(telefono) else DEBOUNCE_NUEVO_SEGUNDOS
    await asyncio.sleep(debounce)
    entradas = mensajes_pendientes.pop(telefono, [])
    tareas_pendientes.pop(telefono, None)
    if not entradas:
        return
    textos = [texto for texto, _es_audio in entradas]
    contiene_audio = any(es_audio for _texto, es_audio in entradas)
    texto_combinado = "\n".join(textos)
    logger.info(f"Procesando {len(textos)} mensaje(s) de {telefono}: {texto_combinado}")

    # Segunda barrera por si el debounce comenzó fuera de horario y terminó
    # durante la franja atendida por el personal de la empresa.
    if not olivia_debe_atender():
        logger.info(f"NO RESPONDE: horario de atención humana | {telefono}")
        return

    if await conversacion_silenciada(telefono):
        logger.info(f"NO RESPONDE: conversación silenciada | {telefono}")
        return

    if obtener_estado_conversacion(telefono) == "pendiente_admin":
        logger.info(f"{telefono} en pendiente_admin — esperando intervención humana")
        return

    if es_cierre_conversacion(texto_combinado):
        logger.info(f"CIERRE DETECTADO: no se responde | {telefono} | '{texto_combinado}'")
        return

    await procesar_mensaje_cliente(telefono, texto_combinado, es_audio=contiene_audio)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Arranca servicios en background y cede control inmediatamente."""
    import asyncio
    asyncio.create_task(iniciar_servicios())
    logger.info(f"Servidor AgentKit corriendo en puerto {PORT}")
    logger.info(f"Proveedor de WhatsApp: {proveedor.__class__.__name__}")
    yield
    if scheduler and scheduler.running:
        scheduler.shutdown()


app = FastAPI(
    title="AgentKit — Ascensores Carballino",
    version="1.0.0",
    lifespan=lifespan
)


@app.get("/")
async def health_check():
    """Endpoint de salud para Railway/monitoreo."""
    horario = estado_atencion_olivia()
    return {
        "status": "ok",
        "service": "agentkit",
        "agente": "Olivia",
        "respuestas_automaticas": horario["respuestas_automaticas"],
        "motivo_horario": horario["motivo"],
        "hora_local": horario["hora_local"],
    }


def _clave_lectura_valida(request: Request) -> bool:
    """
    Valida la clave del header X-Api-Key contra API_LECTURA_CLAVE.
    Cerrado por defecto: si la variable no está configurada, nadie puede leer.
    """
    esperada = os.getenv("API_LECTURA_CLAVE", "").strip()
    recibida = request.headers.get("X-Api-Key", "").strip()
    if not esperada or not recibida:
        return False
    return secrets.compare_digest(recibida.encode(), esperada.encode())


@app.get("/api/mensajes-grupo-hoy")
async def mensajes_grupo_hoy(request: Request):
    """Retorna todos los mensajes del grupo interno recibidos hoy (requiere X-Api-Key)."""
    if not _clave_lectura_valida(request):
        raise HTTPException(status_code=401, detail="No autorizado")
    mensajes = await obtener_mensajes_grupo_del_dia()
    return [
        {
            "telefono": m.telefono_remitente,
            "nombre": m.nombre_remitente,
            "texto": m.texto,
            "hora": m.timestamp.strftime("%H:%M"),
        }
        for m in mensajes
    ]


@app.get("/webhook")
async def webhook_verificacion(request: Request):
    """Verificación GET del webhook (requerido por Meta Cloud API, no-op para otros)."""
    resultado = await proveedor.validar_webhook(request)
    if resultado is not None:
        return PlainTextResponse(str(resultado))
    return {"status": "ok"}


def _webhook_autorizado(request: Request) -> bool:
    """
    Valida la clave del webhook (?clave=... en la URL configurada en Z-API).
    Si WEBHOOK_CLAVE no está configurada, acepta todo (comportamiento anterior):
    así se puede publicar el código primero, cambiar la URL en Z-API después,
    y recién al final activar la exigencia cargando la variable en Railway.
    """
    esperada = os.getenv("WEBHOOK_CLAVE", "").strip()
    if not esperada:
        return True
    recibida = request.query_params.get("clave", "").strip()
    if not recibida:
        return False
    return secrets.compare_digest(recibida.encode(), esperada.encode())


@app.post("/webhook/messages")
@app.post("/webhook")
async def webhook_handler(request: Request):
    """
    Recibe mensajes de WhatsApp via el proveedor configurado.
    Procesa el mensaje, genera respuesta con Claude y la envía de vuelta.
    """
    if not _webhook_autorizado(request):
        logger.warning("WEBHOOK RECHAZADO: clave ausente o incorrecta")
        raise HTTPException(status_code=401, detail="No autorizado")
    try:
        # ── Early return: detectar intervención humana en el payload crudo ──
        # Se hace ANTES de parsear para no depender del tipo de webhook de Z-API.
        payload = await request.json()
        if es_intervencion_humana(payload) and not payload.get("fromApi") and not payload.get("isGroup"):
            numero = extraer_numero_conversacion(payload)
            if numero:
                await silenciar_conversacion(numero, horas=6, motivo="intervencion_humana")
                return {"ok": True, "silenciado": True}

        # Durante el horario de oficina los chats privados quedan exclusivamente
        # en manos del personal. El corte ocurre antes de descargar/transcribir
        # audios para evitar cualquier respuesta o procesamiento innecesario.
        if not payload.get("isGroup") and not payload.get("fromMe") and not olivia_debe_atender():
            telefono_horario = extraer_numero_conversacion(payload)
            logger.info(
                "NO RESPONDE: horario de atención humana | "
                f"{telefono_horario or 'numero_no_disponible'}"
            )
            return {
                "ok": True,
                "respuesta_automatica": False,
                "motivo": "horario_de_atencion_humana",
            }

        mensajes = await proveedor.parsear_webhook(request)

        for msg in mensajes:
            logger.info(
                f"WEBHOOK | de: {msg.telefono} | fromMe: {msg.es_propio} "
                f"| fromApi: {getattr(msg, 'from_api', False)} "
                f"| senderName: {getattr(msg, 'nombre_remitente', '')} "
                f"| messageId: {getattr(msg, 'message_id', '')}"
            )

            # Fallback: mensajes propios que llegaron a parsear (bot o grupo)
            if msg.es_propio:
                if not msg.from_api:
                    es_del_bot = bool(msg.message_id and msg.message_id in mensajes_enviados_por_bot)
                    if not es_del_bot:
                        telefono_norm_p = msg.telefono.replace("-group", "").replace("@g.us", "")
                        grupo_norm_p = GRUPO_INTERNO.replace("-group", "").replace("@g.us", "")
                        es_grupo_p = telefono_norm_p == grupo_norm_p and bool(grupo_norm_p)
                        if not es_grupo_p:
                            await silenciar_conversacion(msg.telefono, horas=6, motivo="intervencion_humana_fallback")
                continue

            if not msg.texto:
                continue

            # Descartar mensajes enviados por la API (no por un humano)
            if msg.from_api:
                logger.debug(f"Mensaje fromApi ignorado: {msg.telefono}")
                continue

            # ── Números excluidos de respuestas automáticas ──
            telefono_limpio = msg.telefono.replace("@s.whatsapp.net", "").replace("+", "")
            if telefono_limpio in TELEFONOS_EXCLUIDOS:
                logger.info(f"Teléfono {msg.telefono} está excluido de respuesta automática, no responder")
                continue

            # ── Comandos del administrador ──
            global bot_activo
            if telefono_limpio == ADMIN_PHONE or msg.telefono == ADMIN_PHONE:
                comando = msg.texto.strip().upper()
                if comando == "PAUSA BOT":
                    bot_activo = False
                    await _enviar_registrando(msg.telefono, "⏸️ Bot pausado. Los mensajes no serán respondidos automáticamente.")
                    continue
                elif comando == "ACTIVAR BOT":
                    bot_activo = True
                    await _enviar_registrando(msg.telefono, "▶️ Bot activado. Olivia vuelve a responder automáticamente.")
                    continue
                elif msg.texto.strip().lower().startswith("/silencio "):
                    numero_raw = msg.texto.strip().split(" ", 1)[1].strip()
                    numero_norm = normalizar_numero_whatsapp(numero_raw)
                    await silenciar_conversacion(numero_norm, horas=6, motivo="comando_manual")
                    await _enviar_registrando(msg.telefono, f"Listo, silencio activado por 6 horas para {numero_norm}.")
                    continue

            # ── Si el bot está pausado, ignorar mensajes ──
            if not bot_activo:
                continue

            # ── Mensajes del grupo interno (técnicos reportando) ──
            # Normalizar formato: Z-API usa "123-group", Whapi usa "123@g.us"
            telefono_norm = msg.telefono.replace("-group", "").replace("@g.us", "")
            grupo_norm = GRUPO_INTERNO.replace("-group", "").replace("@g.us", "")
            if telefono_norm == grupo_norm and grupo_norm:
                await guardar_mensaje_grupo(
                    msg.telefono,
                    msg.nombre_remitente,
                    msg.texto,
                    mensaje_id=msg.mensaje_id or msg.message_id,
                    reference_message_id=msg.reference_message_id,
                    texto_citado=msg.texto_citado,
                )

                solicitud = None

                # Prioridad 1: si es un reply, buscar por el messageId al que responde
                if msg.reference_message_id:
                    solicitud = await buscar_solicitud_por_mensaje_grupo(msg.reference_message_id)
                    if solicitud:
                        logger.info(f"Solicitud #{solicitud.id} identificada por reply (referenceMessageId={msg.reference_message_id})")

                # Prioridad 2: matching por #N
                if not solicitud:
                    id_match = re.search(r'#(\d+)', msg.texto)
                    if id_match:
                        solicitud = await buscar_solicitud_por_id(int(id_match.group(1)))
                        if solicitud:
                            logger.info(f"Solicitud #{solicitud.id} identificada por #N")

                # Prioridad 3: matching por dirección o consorcio
                if not solicitud:
                    solicitud = await buscar_solicitud_por_direccion(msg.texto)
                    if solicitud:
                        logger.info(f"Solicitud #{solicitud.id} identificada por dirección")

                if solicitud:
                    estado, notas = analizar_mensaje_tecnico(msg.texto)
                    await actualizar_estado_solicitud(solicitud.id, estado, notas)
                    logger.info(f"Solicitud #{solicitud.id} actualizada a '{estado}': {msg.texto}")
                else:
                    logger.warning(f"Mensaje técnico sin solicitud coincidente: {msg.texto}")
                continue

            # ── Respuesta automática a audio sin transcripción ──
            if msg.texto == "__audio_sin_transcripcion__":
                await _enviar_registrando(
                    msg.telefono,
                    "No pude escuchar bien el audio. ¿Me lo podés mandar por escrito?"
                )
                continue

            # ── Respuesta automática a intentos de llamada ──
            if msg.texto == "__llamada_whatsapp__":
                aviso = (
                    "Hola, por este número no atendemos llamadas de WhatsApp. "
                    "Para emergencias llamá al 4301-3967 o escribinos aquí y te atendemos enseguida."
                )
                await _enviar_registrando(msg.telefono, aviso)
                continue

            # ── Chequeo de intervención humana (solo chats 1-a-1) ──
            telefono_norm_iv = msg.telefono.replace("-group", "").replace("@g.us", "")
            grupo_norm_iv = GRUPO_INTERNO.replace("-group", "").replace("@g.us", "")
            if not (telefono_norm_iv == grupo_norm_iv and grupo_norm_iv):
                if await conversacion_silenciada(msg.telefono):
                    logger.info(f"NO RESPONDE: conversación silenciada | {msg.telefono}")
                    continue

            # Si el cliente cita un mensaje no enviado por Olivia → intervención humana manual
            # (Z-API no envía webhook del mensaje humano, pero sí del reply del cliente)
            if msg.reference_message_id and msg.reference_message_id not in mensajes_enviados_por_bot:
                await silenciar_conversacion(msg.telefono, horas=6, motivo="intervencion_humana_reference")
                continue

            # Deduplicar por message_id (protege contra webhooks duplicados de Z-API)
            if msg.message_id:
                if msg.message_id in mensajes_webhook_procesados:
                    logger.debug(f"Webhook duplicado ignorado: {msg.message_id}")
                    continue
                mensajes_webhook_procesados.add(msg.message_id)
                if len(mensajes_webhook_procesados) > _MAX_IDS_PROCESADOS:
                    mensajes_webhook_procesados.clear()

            # Deduplicar por contenido (Z-API puede reenviar mismo texto con distinto messageId)
            if _ya_procesado_por_contenido(msg.telefono, msg.texto):
                continue

            logger.info(f"Mensaje de {msg.telefono}: {msg.texto}")

            # ── Debounce: acumular mensajes y esperar 10 segundos de silencio ──
            import asyncio
            if msg.telefono not in mensajes_pendientes:
                mensajes_pendientes[msg.telefono] = []
            mensajes_pendientes[msg.telefono].append((msg.texto, msg.es_audio))

            # Cancelar tarea anterior si existe
            tarea_anterior = tareas_pendientes.get(msg.telefono)
            if tarea_anterior and not tarea_anterior.done():
                tarea_anterior.cancel()

            # Programar nueva tarea con el timer reseteado
            tareas_pendientes[msg.telefono] = asyncio.create_task(
                procesar_acumulados(msg.telefono)
            )

        return {"status": "ok"}

    except Exception as e:
        logger.error(f"Error en webhook: {e}")
        raise HTTPException(status_code=500, detail=str(e))
