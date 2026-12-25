import asyncio
import os
from datetime import datetime
from uuid import uuid4

os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///./data/prueba-guardia.db")
os.environ.setdefault("OLLAMA_API_KEY", "prueba-local")

from agent import memory
from agent.guardia import aviso_navidad, aviso_previo, incidente


def test_turnos_de_guardia():
    def aviso(dia, hora, historial=None):
        return aviso_navidad(datetime(2026, 12, dia, hora), historial or [])

    assert not aviso(24, 19)
    primero = aviso(24, 20)
    assert "únicamente" in primero and "quién puede abrir" in primero
    historial = [{"role": "assistant", "content": primero}]
    assert not aviso(25, 14, historial)
    assert "ya atiende" in aviso(25, 15, historial)
    assert not aviso(26, 0)
    assert not aviso_navidad(datetime(2027, 12, 25), [])


def test_separar_fallas_y_emergencias():
    base = incidente("Ascensor 1 parado")
    assert base and base == incidente("No funciona el ascensor 1")
    for otro in ["Ascensor 2 parado", "Bomba 1 parada", "Ascensor 1 no abre",
                 "Ascensor 1 parado en torre B", "Ascensor 1 parado con una persona encerrada"]:
        assert base != incidente(otro)


def test_cinco_vecinos_concurrentes():
    async def simular():
        await memory.inicializar_db()
        calle = "Prueba " + str(uuid4().int)[:12]
        envios = []

        async def vecino(n, exito=True):
            direccion = "Av. " + calle if n % 2 else calle.upper()
            tipo = "Ascensor parado" if n % 2 else "No funciona el ascensor"
            async with aviso_previo(direccion, tipo) as previo:
                if previo:
                    return previo.id
                sid = await memory.guardar_solicitud(dict(
                    telefono_cliente=str(n), direccion=direccion, tipo=tipo))
                await asyncio.sleep(0.01)
                if exito:
                    envios.append(sid)
                    await memory.actualizar_mensaje_grupo_id(sid, str(sid))
                return sid

        await vecino(0, exito=False)
        ids = await asyncio.gather(*(vecino(n) for n in range(1, 6)))
        assert len(envios) == 1 and ids == envios * 5
        await memory.actualizar_estado_solicitud(ids[0], "resuelto")
        assert await vecino(6) != ids[0]
        assert len(envios) == 2

    asyncio.run(simular())


def test_abreviatura_y_accesos():
    from agent.main import formatear_resumen_solicitud
    _, datos = formatear_resumen_solicitud("Av. Ejemplo 100. Asc. de Uriburu parado. Abre Juan.")
    assert incidente(datos["tipo"]) == incidente("Ascensor de Uriburu no funciona")
    assert incidente(datos["tipo"]) != incidente("Ascensor de Corrientes parado")


def test_fiestas_en_conversacion(monkeypatch):
    from agent import main
    from unittest.mock import AsyncMock, Mock

    reloj = Mock()
    reloj.now.return_value = datetime(2026, 12, 25, 14, 55, tzinfo=main.TZ_AR)
    monkeypatch.setattr(main, "datetime", reloj)
    monkeypatch.setattr(main, "obtener_historial", AsyncMock(return_value=[]))
    monkeypatch.setattr(main, "guardar_mensaje", AsyncMock())
    monkeypatch.setattr(main, "conversacion_silenciada", AsyncMock(return_value=False))
    monkeypatch.setattr(main, "generar_respuesta", AsyncMock(return_value="Hola, ¿cómo puedo ayudarte?"))
    enviar = AsyncMock()
    monkeypatch.setattr(main, "_enviar_registrando", enviar)
    asyncio.run(main.procesar_mensaje_cliente("5491100005566", "Buenos días"))
    assert "únicamente" in enviar.await_args.args[1]
    assert "dirección completa" in enviar.await_args.args[1]
