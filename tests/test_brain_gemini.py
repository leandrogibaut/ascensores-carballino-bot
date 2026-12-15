"""Paso de Olivia pública a Gemini (Ollama dado de baja, 25/11/2026).

- Modelo por defecto Gemini Flash. Solo falta de saldo activa el respaldo configurado.
- Si Gemini falla o devuelve vacío, reintenta una vez; si vuelve a fallar, mensaje de error fijo.
  Ya no cae a Ollama (dado de baja).
- Con LLM_PROVIDER=ollama sigue funcionando igual (vuelta atrás mientras dure Ollama).
"""
import asyncio
import importlib
from types import SimpleNamespace

import pytest

from agent import brain


class ClienteFalso:
    def __init__(self, respuestas):
        self.respuestas = list(respuestas)  # str, None o Exception, una por llamada
        self.llamadas = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, **kwargs):
        self.llamadas.append(kwargs)
        r = self.respuestas.pop(0)
        if isinstance(r, Exception):
            raise r
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=r))],
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
        )


@pytest.fixture
def gemini(monkeypatch):
    def armar(*respuestas):
        g, o = ClienteFalso(respuestas), ClienteFalso(["respuesta de ollama"])
        monkeypatch.setattr(brain, "LLM_PROVIDER", "gemini")
        monkeypatch.setattr(brain, "_gemini_client", g)
        monkeypatch.setattr(brain, "_ollama_client", o)
        return g, o
    return armar


def responder():
    return asyncio.run(brain.generar_respuesta("hola, se trabó el ascensor", []))


def test_modelo_y_ajuste_por_defecto(monkeypatch):
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    monkeypatch.delenv("GEMINI_REASONING_EFFORT", raising=False)
    recargado = importlib.reload(brain)
    try:
        assert recargado.GEMINI_MODEL == "gemini-3.8-flash"
        assert recargado.GEMINI_REASONING_EFFORT == "low"
    finally:
        importlib.reload(brain)


def test_gemini_usa_modelo_y_pensar_poco(gemini, monkeypatch):
    monkeypatch.setattr(brain, "GEMINI_MODEL", "gemini-4-hydrogen")
    monkeypatch.setattr(brain, "GEMINI_REASONING_EFFORT", "low")
    g, o = gemini("Perfecto, el reclamo quedó registrado.")
    assert responder() == "Perfecto, el reclamo quedó registrado."
    assert g.llamadas[0]["model"] == "gemini-4-hydrogen"
    assert g.llamadas[0]["reasoning_effort"] == "low"
    assert o.llamadas == []


def test_ajuste_vacio_no_se_manda(gemini, monkeypatch):
    monkeypatch.setattr(brain, "GEMINI_REASONING_EFFORT", "")
    g, _ = gemini("ok")
    responder()
    assert "reasoning_effort" not in g.llamadas[0]


@pytest.mark.parametrize("primera", [None, "", "   ", RuntimeError("503")])
def test_vacio_o_error_reintenta_una_vez(gemini, primera):
    g, o = gemini(primera, "Buen día, ¿cuál es la dirección?")
    assert responder() == "Buen día, ¿cuál es la dirección?"
    assert len(g.llamadas) == 2
    assert o.llamadas == []


def test_dos_fallas_da_mensaje_de_error_sin_ollama(gemini):
    g, o = gemini(RuntimeError("caído"), None)
    assert responder() == brain.obtener_mensaje_error()
    assert len(g.llamadas) == 2
    assert o.llamadas == []


def test_ollama_sigue_andando_como_vuelta_atras(monkeypatch):
    o = ClienteFalso(["respuesta de ollama"])
    monkeypatch.setattr(brain, "LLM_PROVIDER", "ollama")
    monkeypatch.setattr(brain, "_ollama_client", o)
    assert responder() == "respuesta de ollama"
    assert "reasoning_effort" not in o.llamadas[0]


def error_google(status):
    import httpx
    from openai import APIStatusError
    response = httpx.Response(status, request=httpx.Request("POST", "https://example.test"))
    return APIStatusError("Falla de prueba", response=response, body=None)


def test_sin_saldo_usa_luna_y_vuelve_a_flash(gemini, monkeypatch):
    g, o = gemini(error_google(402), "vuelve Flash")
    respaldo = ClienteFalso(["respuesta de Luna"])
    monkeypatch.setattr(brain, "_respaldo", respaldo)
    assert responder() == "respuesta de Luna"
    assert len(g.llamadas) == len(respaldo.llamadas) == 1
    llamada = respaldo.llamadas[0]
    assert llamada["model"] == "gpt-6-luna"
    assert llamada["messages"] == g.llamadas[0]["messages"]
    assert llamada["store"] is False
    assert llamada["reasoning_effort"] == "none"
    assert "max_tokens" not in llamada
    assert responder() == "vuelve Flash"
    assert len(respaldo.llamadas) == 1
    assert o.llamadas == []


@pytest.mark.parametrize("estado", [401, 403, 429, 503])
def test_otros_errores_no_gastan_saldo(gemini, monkeypatch, estado):
    g, _ = gemini(error_google(estado), error_google(estado))
    respaldo = ClienteFalso(["no usar"])
    monkeypatch.setattr(brain, "_respaldo", respaldo)
    assert responder() == brain.obtener_mensaje_error()
    assert len(g.llamadas) == 2
    assert not respaldo.llamadas


@pytest.mark.parametrize("respuesta", [None, " ", error_google(429), RuntimeError("sin red")])
def test_respaldo_fallido_conserva_mensaje_seguro(gemini, monkeypatch, respuesta):
    g, o = gemini(error_google(402))
    respaldo = ClienteFalso([respuesta])
    monkeypatch.setattr(brain, "_respaldo", respaldo)
    assert responder() == brain.obtener_mensaje_error()
    assert len(g.llamadas) == len(respaldo.llamadas) == 1
    assert not o.llamadas


def test_sin_clave_no_hay_consumo(gemini, monkeypatch):
    g, o = gemini(error_google(402))
    monkeypatch.setattr(brain, "_respaldo", None)
    assert responder() == brain.obtener_mensaje_error()
    assert len(g.llamadas) == 1
    assert not o.llamadas
