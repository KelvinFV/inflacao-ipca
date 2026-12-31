from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx
import pytest

from ipca.cliente import Cliente, ErroApi, ler_retry_after


def montar(respostas, **opcoes):
    """Cliente que recebe as respostas em ordem e anota as esperas em vez de dormir."""
    fila, esperas, pedidos = list(respostas), [], []

    def responder(pedido):
        pedidos.append(pedido)
        item = fila.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    # Relógio que salta 1000 s por leitura: o limite por segundo não gera esperas aqui.
    instante = iter(range(0, 10**6, 1000))
    cliente = Cliente(
        transporte=httpx.MockTransport(responder),
        dormir=esperas.append,
        relogio=lambda: float(next(instante)),
        **opcoes,
    )
    return cliente, esperas, pedidos


def test_repete_em_500_com_espera_crescente():
    ok = httpx.Response(200, json=[1])
    cliente, esperas, pedidos = montar([httpx.Response(500), httpx.Response(503), ok])
    assert cliente.obter("https://x.test").dados == [1]
    assert len(pedidos) == 3
    assert 1 <= esperas[0] <= 1.25 and 2 <= esperas[1] <= 2.5


def test_429_respeita_retry_after():
    limite = httpx.Response(429, headers={"Retry-After": "17"})
    cliente, esperas, _ = montar([limite, httpx.Response(200, json={})])
    cliente.obter("https://x.test")
    assert esperas == [17]


def test_429_com_espera_longa_demais_para_em_vez_de_insistir():
    cliente, esperas, pedidos = montar([httpx.Response(429, headers={"Retry-After": "9999"})])
    with pytest.raises(ErroApi, match="mais tarde"):
        cliente.obter("https://x.test")
    assert len(pedidos) == 1 and esperas == []


def test_retry_after_em_data():
    daqui_a_pouco = format_datetime(datetime.now(UTC) + timedelta(seconds=30), usegmt=True)
    assert 25 <= ler_retry_after(daqui_a_pouco) <= 30
    assert ler_retry_after("lixo") is None
    assert ler_retry_after(None) is None


@pytest.mark.parametrize("falha", [httpx.ConnectError("caiu"), httpx.Response(200, text="<html>")])
def test_repete_em_erro_de_rede_e_json_invalido(falha):
    cliente, _, pedidos = montar([falha, httpx.Response(200, json=[])])
    assert cliente.obter("https://x.test").dados == []
    assert len(pedidos) == 2


def test_desiste_depois_do_maximo_de_tentativas():
    cliente, _, pedidos = montar([httpx.Response(500)] * 3, tentativas=3)
    with pytest.raises(ErroApi, match="3 tentativas") as erro:
        cliente.obter("https://x.test")
    assert erro.value.status == 500 and len(pedidos) == 3


def test_nao_repete_em_404():
    cliente, _, pedidos = montar([httpx.Response(404, text="nada")])
    with pytest.raises(ErroApi) as erro:
        cliente.obter("https://x.test")
    assert erro.value.status == 404 and len(pedidos) == 1


def test_limite_por_segundo_e_agente_generico():
    esperas, agentes = [], []

    def responder(pedido):
        agentes.append(pedido.headers["User-Agent"])
        return httpx.Response(200, json=[])

    cliente = Cliente(
        por_segundo=2,
        transporte=httpx.MockTransport(responder),
        dormir=esperas.append,
        relogio=lambda: 100.0,
    )
    for _ in range(3):
        cliente.obter("https://x.test")
    assert esperas == [0.5, 1.0]
    assert agentes[0].startswith("inflacao-ipca/") and "@" not in agentes[0]
