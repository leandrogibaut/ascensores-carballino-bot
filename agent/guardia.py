"""Guardia de Navidad y control de avisos simultáneos de un mismo incidente."""
import asyncio
import re
import unicodedata
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from weakref import WeakValueDictionary

from sqlalchemy import select, text

from agent.memory import Solicitud, async_session, engine
from agent.reclamos import es_emergencia_critica, menciona_persona_encerrada


def es_navidad(ahora):
    return datetime(2026, 12, 24, 20) <= ahora.replace(tzinfo=None) < datetime(2026, 12, 26)


def aviso_navidad(ahora, historial, direccion="", abre=""):
    # Hora de Buenos Aires. No repetir automáticamente el año próximo.
    local = ahora.replace(tzinfo=None)
    if not es_navidad(ahora):
        return ""
    desde = datetime(2026, 12, 25, 15)
    turno = (
        "Desde las 20 hs del 24 hasta las 15 hs del 25 de diciembre, "
        "nuestra guardia atiende únicamente casos de personas encerradas en el ascensor. "
        "A partir de las 15 hs del 25 atenderemos los demás reclamos"
        if local < desde else
        "Desde las 15 hs de hoy, 25 de diciembre, nuestra guardia ya atiende los reclamos"
    )
    if any(m.get("role") == "assistant" and turno in m.get("content", "") for m in historial):
        return ""
    pedido = ""
    if direccion == "":
        pedido = "Por favor, envianos la dirección completa del edificio e indicanos quién puede abrirle al técnico. "
    elif direccion and (not abre or "no informad" in abre.lower()):
        pedido = "Por favor, indicanos quién puede abrirle al técnico. "
    return (
        f"Buenos días. Por las fiestas, tenemos un horario especial de guardia.\n\n{turno}, "
        "pero no podemos confirmar a qué hora pasarán los técnicos.\n\n"
        f"{pedido}Desde ya, muchas gracias."
    )


def normalizar(valor):
    valor = unicodedata.normalize("NFD", valor.lower())
    return " ".join(re.findall(r"[a-z0-9]+", "".join(c for c in valor if not unicodedata.combining(c))))


def domicilio(valor):
    return re.sub(r"^(?:av|avenida|calle) ", "", normalizar(valor.split(" — ")[-1]))


def incidente(tipo):
    falla = tipo.split(" | Ampliación:")[0]
    if es_emergencia_critica(tipo) or menciona_persona_encerrada(tipo):
        return None
    t = re.sub(r"\basc\b", "ascensor", normalizar(falla))
    t = re.sub(r"\bfamiliar\b", "familia", t)
    if re.search(r"\b(urgente|riesgo|humo|chispa\w*|olor|incendio|caida|golpe\w*|inund\w*|atrap\w*|encerr\w*|adentro|ascensores|ambos|todos)\b", t):
        return None
    equipos = set(re.findall(r"\b(ascensor|cabina|elevador|bomba|montacargas)\b", t))
    equipos = {"ascensor" if e in ("cabina", "elevador") else e for e in equipos}
    if len(equipos) != 1:
        return None
    detalles = re.findall(r"\b(?:familia|familiar|servicio|principal|izquierd[ao]|derech[ao]|frente|fondo|camillero|cochera|interno|externo|par|impar|palier|torre \w+|cuerpo \w+|sector \w+)\b", t)
    detalles.extend(re.findall(r"\b(?:ascensor|cabina|elevador|bomba) (?:de|del) (?!familia\b|servicio\b)(\w+)", t))
    numeros = re.findall(r"\b(?:ascensor|cabina|elevador|bomba|montacargas|familia|servicio|principal|equipo) (?:n(?:ro|umero|o)? )?(\d+|[a-z])\b", t)
    fallas = tuple(k for k, patron in (
        ("abrir", r"no abre\w*"),
        ("cerrar", r"no cierra\w*"),
        ("ruido", r"ruido\w*"),
        ("nivel", r"desnivel\w*|no nivela"),
        ("boton", r"boton\w*"),
        ("agua", r"sin agua|no hay agua"),
    ) if re.search(patron, t))
    if not fallas and re.search(r"\b(no (?:funciona|anda|responde|arranca|se mueve|sube ni baja)|fuera de (?:servicio|funcionamiento)|parad[oa]|detenid[oa]|se (?:paro|detuvo)|averiad[oa]|rot[oa])\b", t):
        fallas = ("parado",)
    return (equipos.pop(), sorted(detalles), numeros, fallas or (t,))


_candados = WeakValueDictionary()
# Dejar conexiones libres para registrar y confirmar los envíos en otras sesiones.
_cupo = asyncio.Semaphore(4)


@asynccontextmanager
async def aviso_previo(direccion, tipo, urgente=False):
    """Mantener el candado hasta guardar el ID de WhatsApp. Un envío fallido no cuenta."""
    clave = domicilio(direccion)
    firma = None if urgente else incidente(tipo)
    if not firma or not re.search(r"\d", clave):
        yield None
        return
    async with _candados.setdefault(clave, asyncio.Lock()), _cupo:
        async with async_session() as sesion:
            if engine.dialect.name == "postgresql":
                await sesion.execute(text("SELECT pg_advisory_xact_lock(hashtext(:clave))"), {"clave": clave})
            filas = await sesion.scalars(select(Solicitud).where(
                Solicitud.timestamp >= datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=24),
                Solicitud.estado.in_(["pendiente", "pendiente_con_nota"]),
                Solicitud.mensaje_grupo_id != "",
            ).order_by(Solicitud.id.desc()))
            previo = next((s for s in filas if domicilio(s.direccion) == clave
                           and incidente(s.tipo) == firma), None)
            yield previo
