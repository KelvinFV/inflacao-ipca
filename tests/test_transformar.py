import gzip
import hashlib
import json
import shutil
from datetime import date
from decimal import Decimal

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from conftest import ApiFalsa, ler, rodar_extracao

from ipca.transformar import TABELAS, ErroModelo, transformar

D2, D4 = pa.decimal128(9, 2), pa.decimal128(9, 4)
ESQUEMAS = {
    "fato_ipca": {
        "mes": pa.date32(),
        "id_local": pa.int32(),
        "id_categoria": pa.int32(),
        "variacao_mensal": D2,
        "variacao_ano": D2,
        "variacao_12m": D2,
        "peso": D4,
    },
    "dim_categoria": {"id_categoria": pa.int32()}
    | dict.fromkeys(
        ("codigo_ibge", "nome", "nivel", "grupo", "subgrupo", "item", "subitem"), pa.string()
    ),
    "dim_local": {"id_local": pa.int32()}
    | dict.fromkeys(("codigo_ibge", "nome", "uf", "regiao", "tipo"), pa.string()),
    "fato_bcb": {"mes": pa.date32(), "ipca_sgs": D2, "selic_meta": D2},
    "fato_focus": {"mes_referencia": pa.date32(), "data_pesquisa": pa.date32(), "mediana": D4},
}


def consultar(modelo, sql):
    with duckdb.connect() as con:
        for tabela in TABELAS:
            caminho = (modelo / "bi" / f"{tabela}.parquet").as_posix()
            con.execute(f"CREATE VIEW {tabela} AS SELECT * FROM read_parquet('{caminho}')")
        return con.execute(sql).fetchall()


def editar_mes(bruto, mes, mudar):
    arquivo = bruto / f"ibge/7060_{mes}_1de1.json.gz"
    texto = gzip.decompress(arquivo.read_bytes()).decode("utf-8")
    arquivo.write_bytes(gzip.compress(mudar(texto).encode("utf-8")))


@pytest.mark.parametrize("tabela", ESQUEMAS)
def test_esquema_e_tipos(modelo, tabela):
    esquema = pq.read_schema(modelo / "bi" / f"{tabela}.parquet")
    assert dict(zip(esquema.names, esquema.types, strict=True)) == ESQUEMAS[tabela]


@pytest.mark.parametrize(("tabela", "chave"), TABELAS.items())
def test_chaves_unicas_e_sem_nulo(modelo, tabela, chave):
    [(total, distintas)] = consultar(
        modelo, f"SELECT count(*), count(DISTINCT ({chave})) FROM {tabela}"
    )
    assert total == distintas > 0
    nulos = " OR ".join(f"{c} IS NULL" for c in chave.split(", "))
    assert consultar(modelo, f"SELECT count(*) FROM {tabela} WHERE {nulos}") == [(0,)]


def test_toda_chave_da_fato_existe_nas_dimensoes(modelo):
    assert consultar(modelo, "SELECT count(*) FROM fato_ipca") == [(2 * 3 * 14,)]
    for dimensao in ("local", "categoria"):
        orfas = f"SELECT * FROM fato_ipca ANTI JOIN dim_{dimensao} USING (id_{dimensao})"
        assert consultar(modelo, orfas) == []


def test_ausente_vira_nulo_e_zero_de_verdade_continua_zero(modelo):
    def linha(codigo, local, mes):
        return consultar(
            modelo,
            f"""SELECT variacao_mensal, variacao_ano, variacao_12m, peso FROM fato_ipca
                JOIN dim_categoria c USING (id_categoria) JOIN dim_local l USING (id_local)
                WHERE c.codigo_ibge = '{codigo}' AND l.codigo_ibge = '{local}'
                AND mes = '{mes}'""",
        )[0]

    # Feijão-macáçar não é pesquisado em Rio Branco ("-") e 12 meses não existe em 2020 ("...").
    assert linha("1101053", "1200401", "2026-11-01") == (None, None, None, None)
    assert linha("0", "1", "2020-01-01")[:3] == (Decimal("0.21"), Decimal("0.21"), None)


def test_zero_publicado_nao_vira_nulo_e_simbolo_estranho_e_recusado(tmp_path):
    rodar_extracao(tmp_path / "bruto", ApiFalsa())
    editar_mes(tmp_path / "bruto", "202611", lambda t: t.replace('"0.36"', '"0.00"'))
    transformar(tmp_path / "bruto", tmp_path / "bi", lambda _: None)
    zeros = consultar(tmp_path, "SELECT count(*) FROM fato_ipca WHERE variacao_mensal = 0")
    assert zeros[0][0] >= 1

    editar_mes(tmp_path / "bruto", "202611", lambda t: t.replace('"0.00"', '"?"'))
    with pytest.raises(duckdb.Error):
        transformar(tmp_path / "bruto", tmp_path / "bi", lambda _: None)


def test_hierarquia_sem_buracos(modelo):
    linhas = consultar(
        modelo,
        "SELECT codigo_ibge, nivel, grupo, subgrupo, item, subitem FROM dim_categoria ORDER BY 1",
    )
    preenchidas = {"indice_geral": 0, "grupo": 1, "subgrupo": 2, "item": 3, "subitem": 4}
    for codigo, nivel, *colunas in linhas:
        n = preenchidas[nivel]
        assert all(colunas[:n]) and not any(colunas[n:]), codigo
    assert linhas[4][2:] == (
        "Alimentação e bebidas",
        "Alimentação no domicílio",
        "Cereais, leguminosas e oleaginosas",
        "Arroz",
    )


def test_hierarquia_com_buraco_e_recusada_e_mantem_os_arquivos_antigos(tmp_path):
    rodar_extracao(tmp_path / "bruto", ApiFalsa())
    transformar(tmp_path / "bruto", tmp_path / "bi", lambda _: None)
    antes = hashes(tmp_path / "bi")
    for mes in ("202001", "202611"):
        editar_mes(tmp_path / "bruto", mes, lambda t: t.replace('"1101.Cereais', '"1199.Cereais'))
    with pytest.raises(ErroModelo, match="buraco"):
        transformar(tmp_path / "bruto", tmp_path / "bi", lambda _: None)
    assert hashes(tmp_path / "bi") == antes


def test_categoria_renomeada_usa_o_nome_mais_recente(tmp_path):
    rodar_extracao(tmp_path / "bruto", ApiFalsa())
    editar_mes(
        tmp_path / "bruto", "202001", lambda t: t.replace("1101002.Arroz", "1101002.Arroz velho")
    )
    mensagens = []
    transformar(tmp_path / "bruto", tmp_path / "bi", mensagens.append)
    nomes = consultar(tmp_path, "SELECT nome FROM dim_categoria WHERE codigo_ibge = '1101002'")
    assert nomes == [("Arroz",)]
    assert any("mudou de nome" in m and "Arroz velho" in m for m in mensagens)


def test_dim_local(modelo):
    assert consultar(modelo, "SELECT * FROM dim_local ORDER BY 1") == [
        (1, "1", "Brasil", None, None, "Brasil"),
        (2, "1501", "Belém", "PA", "Norte", "Região metropolitana"),
        (3, "1200401", "Rio Branco", "AC", "Norte", "Capital"),
    ]


def test_nome_do_local_aceita_os_dois_formatos_da_api(tmp_path):
    rodar_extracao(tmp_path / "bruto", ApiFalsa())
    editar_mes(tmp_path / "bruto", "202611", lambda t: t.replace("Belém (PA)", "Belém - PA"))
    transformar(tmp_path / "bruto", tmp_path / "bi", lambda _: None)
    assert consultar(tmp_path, "SELECT nome, uf FROM dim_local WHERE id_local = 2") == [
        ("Belém", "PA")
    ]


def test_fato_bcb_usa_a_selic_do_ultimo_dia_do_mes(modelo):
    # Dezembro só tem os dias 1 e 2 na fixture: sem o último dia, o mês não entra.
    assert consultar(modelo, "SELECT * FROM fato_bcb ORDER BY 1") == [
        (date(2020, 1, 1), Decimal("0.21"), Decimal("4.50")),
        (date(2026, 11, 1), Decimal("0.36"), selic_de("30/11/2026")),
    ]


def selic_de(dia):
    return next(Decimal(x["valor"]) for x in ler("sgs_432.json") if x["data"] == dia)


def test_focus_guarda_a_ultima_pesquisa_antes_da_divulgacao(modelo):
    # Dez/2026 tem pesquisa, mas ainda não foi divulgado: fica de fora.
    assert consultar(modelo, "SELECT * FROM fato_focus ORDER BY 1") == [
        (date(2020, 1, 1), date(2020, 2, 6), Decimal("0.3400")),
        (date(2026, 11, 1), date(2026, 12, 10), Decimal("0.3600")),
    ]


def test_focus_ignora_pesquisa_feita_no_dia_da_divulgacao(tmp_path):
    rodar_extracao(tmp_path / "bruto", ApiFalsa())
    caminho = tmp_path / "bruto/manifesto.json"
    manifesto = json.loads(caminho.read_text(encoding="utf-8"))
    manifesto["divulgacao"]["202611"] = "2026-12-10"
    caminho.write_text(json.dumps(manifesto), encoding="utf-8")
    transformar(tmp_path / "bruto", tmp_path / "bi", lambda _: None)
    datas = consultar(tmp_path, "SELECT max(data_pesquisa) FROM fato_focus")
    assert datas == [(date(2026, 12, 9),)]


def hashes(pasta):
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in pasta.glob("*.parquet")}


def test_idempotencia(modelo, tmp_path):
    shutil.copytree(modelo / "bruto", tmp_path / "bruto")
    rodar_extracao(tmp_path / "bruto", ApiFalsa())  # carga incremental por cima
    transformar(tmp_path / "bruto", tmp_path / "bi", lambda _: None)
    assert hashes(tmp_path / "bi") == hashes(modelo / "bi")
    assert len(hashes(modelo / "bi")) == 5
    assert not (modelo / "bi/.tmp").exists()


def test_sem_dados_brutos_explica_o_que_fazer(tmp_path):
    with pytest.raises(ErroModelo, match="extrair"):
        transformar(tmp_path / "bruto", tmp_path / "bi", lambda _: None)
