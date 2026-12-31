"""Servidor falso com respostas reais das APIs, recortadas. Nenhum teste usa a internet."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import httpx
import pytest

from ipca.cliente import Cliente
from ipca.extrair import extrair
from ipca.transformar import transformar

FIXTURES = Path(__file__).parent / "fixtures"
LOCAIS = {"1": "N1", "1200401": "N6", "1501": "N7"}
HOJE = date(2026, 12, 2)


def ler(nome: str):
    return json.loads((FIXTURES / nome).read_text(encoding="utf-8"))


class ApiFalsa:
    def __init__(self) -> None:
        self.urls: list[str] = []
        self.periodos = ler("ibge_periodos.json")

    def __call__(self, pedido: httpx.Request) -> httpx.Response:
        url = str(pedido.url)
        self.urls.append(url)
        if url.endswith("/metadados"):
            return httpx.Response(200, json=ler("ibge_metadados.json"))
        if url.endswith("/periodos"):
            return httpx.Response(200, json=self.periodos)
        if "/variaveis/" in url:
            periodo = url.split("/periodos/")[1][:6]
            return httpx.Response(200, json=ler(f"ibge_{periodo}.json"))
        if "bcdata.sgs." in url:
            serie = url.split("bcdata.sgs.")[1][:3]
            ini, fim = (_data(pedido.url.params[p]) for p in ("dataInicial", "dataFinal"))
            linhas = [x for x in ler(f"sgs_{serie}.json") if ini <= _data(x["data"]) <= fim]
            if not linhas:
                return httpx.Response(404, json={"erro": {"detail": "Value(s) not found"}})
            return httpx.Response(200, json=linhas)
        if "ExpectativaMercadoMensais" in url:
            assert "+" not in url.split("?")[1], "o Olinda recusa + como espaço"
            desde = pedido.url.params["$filter"].split("Data ge '")[1][:10]
            linhas = [x for x in ler("focus.json")["value"] if x["Data"] >= desde]
            return httpx.Response(200, json={"value": linhas})
        raise AssertionError(f"URL inesperada: {url}")

    def meses_pedidos(self) -> list[str]:
        return sorted(u.split("/periodos/")[1][:6] for u in self.urls if "/variaveis/" in u)


def _data(texto: str) -> date:
    dia, mes, ano = texto.split("/")
    return date(int(ano), int(mes), int(dia))


def rodar_extracao(bruto: Path, api: ApiFalsa, **opcoes) -> list[str]:
    mensagens: list[str] = []
    with Cliente(transporte=httpx.MockTransport(api), dormir=lambda _: None) as cliente:
        extrair(bruto, cliente, mensagens.append, localidades=LOCAIS, hoje=HOJE, **opcoes)
    return mensagens


@pytest.fixture
def api() -> ApiFalsa:
    return ApiFalsa()


@pytest.fixture(scope="session")
def modelo(tmp_path_factory) -> Path:
    """Pasta de dados com extração e transformação prontas. Só para leitura."""
    raiz = tmp_path_factory.mktemp("modelo")
    rodar_extracao(raiz / "bruto", ApiFalsa())
    transformar(raiz / "bruto", raiz / "bi", lambda _: None)
    return raiz
