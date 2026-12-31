import json
from datetime import date
from itertools import pairwise

import httpx
import pytest
from conftest import LOCAIS, ApiFalsa, ler, rodar_extracao

from ipca.cliente import Cliente, ErroApi
from ipca.extrair import LIMITE_VALORES, LOCALIDADES, extrair, fatiar, janelas


def test_tabela_inteira_cabe_em_uma_consulta_por_mes():
    meses = [f"{a}{m:02d}" for a in range(2020, 2027) for m in range(1, 13)][:83]
    fatias = fatiar(meses, 457, list(LOCALIDADES))
    assert len(fatias) == 83
    assert max(f.valores for f in fatias) == 31_076 <= LIMITE_VALORES
    assert "[all]" in fatias[0].url(LOCALIDADES)


def test_mes_grande_e_dividido_por_localidade_sem_perder_nenhuma():
    fatias = fatiar(["202001", "202002"], 457, list(LOCALIDADES), limite=10_000)
    assert all(f.valores <= 10_000 for f in fatias)
    for mes in ("202001", "202002"):
        locais = [c for f in fatias if f.periodo == mes for c in f.localidades]
        assert locais == list(LOCALIDADES)
    assert len({f.arquivo for f in fatias}) == len(fatias)
    assert "N1[1]%7CN6[1200401,2111300" in fatias[0].url(LOCALIDADES)


def test_limite_impossivel_e_recusado():
    with pytest.raises(ValueError, match="limite"):
        fatiar(["202001"], 457, ["1"], limite=100)


def test_segunda_rodada_so_refaz_o_ultimo_mes(tmp_path):
    primeira, segunda = ApiFalsa(), ApiFalsa()
    rodar_extracao(tmp_path, primeira)
    rodar_extracao(tmp_path, segunda)
    assert primeira.meses_pedidos() == ["202001", "202611"]
    assert segunda.meses_pedidos() == ["202611"]
    assert any("dataInicial=01/11/2026" in u for u in segunda.urls)
    assert any("dataInicial=01/12/2026" in u for u in segunda.urls)


def test_mes_novo_e_baixado(tmp_path):
    antes, depois = ApiFalsa(), ApiFalsa()
    antes.periodos = antes.periodos[:1]
    rodar_extracao(tmp_path, antes)
    rodar_extracao(tmp_path, depois)
    assert antes.meses_pedidos() == ["202001"]
    assert depois.meses_pedidos() == ["202611"]


def test_arquivo_apagado_e_baixado_de_novo(tmp_path):
    rodar_extracao(tmp_path, ApiFalsa())
    (tmp_path / "ibge/7060_202001_1de1.json.gz").unlink()
    api = ApiFalsa()
    rodar_extracao(tmp_path, api)
    assert api.meses_pedidos() == ["202001", "202611"]


def test_revisao_avisa_e_preserva_a_data_de_divulgacao(tmp_path):
    rodar_extracao(tmp_path, ApiFalsa())
    revisada = ApiFalsa()
    revisada.periodos[0]["modificacao"] = "15/12/2026"
    mensagens = rodar_extracao(tmp_path, revisada)
    assert any("202001" in m and "--completo" in m for m in mensagens)
    manifesto = json.loads((tmp_path / "manifesto.json").read_text(encoding="utf-8"))
    assert manifesto["divulgacao"]["202001"] == "2020-02-07"


def test_falha_no_meio_guarda_o_que_ja_veio(tmp_path):
    class Quebrada(ApiFalsa):
        def __call__(self, pedido):
            if "/periodos/202611/" in str(pedido.url):
                return httpx.Response(500)
            return super().__call__(pedido)

    with pytest.raises(ErroApi):
        rodar_extracao(tmp_path, Quebrada(), paralelo=1)
    api = ApiFalsa()
    rodar_extracao(tmp_path, api)
    assert api.meses_pedidos() == ["202611"]


def test_resposta_incompleta_e_localidade_nova_sao_recusadas(tmp_path):
    class Faltando(ApiFalsa):
        def __call__(self, pedido):
            if "/variaveis/" in str(pedido.url):
                dados = ler(
                    "ibge_202001.json" if "/202001/" in str(pedido.url) else "ibge_202611.json"
                )
                dados[0]["resultados"].pop()
                return httpx.Response(200, json=dados)
            return super().__call__(pedido)

    with pytest.raises(ErroApi, match="eram esperados"):
        rodar_extracao(tmp_path / "a", Faltando())
    sem_belem = {k: v for k, v in LOCAIS.items() if k != "1501"}
    with (
        Cliente(transporte=httpx.MockTransport(ApiFalsa()), dormir=lambda _: None) as cliente,
        pytest.raises(ErroApi, match="1501"),
    ):
        extrair(tmp_path / "b", cliente, lambda _: None, localidades=sem_belem)


def test_janelas_do_sgs_ficam_abaixo_de_dez_anos():
    partes = janelas(date(2020, 1, 1), date(2040, 6, 15))
    assert partes[0][0] == date(2020, 1, 1) and partes[-1][1] == date(2040, 6, 15)
    assert all((fim - ini).days < 3650 for ini, fim in partes)
    assert all((b[0] - a[1]).days == 1 for a, b in pairwise(partes))
