"""Transforma o JSON bruto em um modelo estrela em Parquet, com SQL no DuckDB."""

from __future__ import annotations

import shutil
from collections.abc import Callable
from pathlib import Path

import duckdb

from ipca.extrair import VARIAVEIS, Manifesto

TABELAS = {
    "dim_categoria": "id_categoria",
    "dim_local": "id_local",
    "fato_ipca": "mes, id_local, id_categoria",
    "fato_bcb": "mes",
    "fato_focus": "mes_referencia",
}

SQL_LEITURA = """
CREATE TEMP TABLE valores AS
WITH variaveis AS (
    SELECT id AS variavel, unnest(resultados) AS r
    FROM read_json($arquivos, format = 'array', columns = {
        id: 'VARCHAR',
        resultados: 'STRUCT(
            classificacoes STRUCT(id VARCHAR, categoria MAP(VARCHAR, VARCHAR))[],
            series STRUCT(
                localidade STRUCT(id VARCHAR, nome VARCHAR, nivel STRUCT(id VARCHAR)),
                serie MAP(VARCHAR, VARCHAR)
            )[]
        )[]'
    })
),
series AS (
    SELECT
        variavel,
        map_keys(r.classificacoes[1].categoria)[1] AS categoria_api,
        map_values(r.classificacoes[1].categoria)[1] AS categoria_nome,
        unnest(r.series) AS s
    FROM variaveis
)
SELECT
    variavel,
    categoria_api,
    categoria_nome,
    s.localidade.id AS local_codigo,
    s.localidade.nome AS local_nome,
    s.localidade.nivel.id AS local_nivel,
    map_keys(s.serie)[1] AS periodo,
    -- "-", "..", "..." e "X" marcam ausência: viram nulo, nunca zero.
    -- O zero de verdade chega como "0.00". Qualquer outro símbolo faz o CAST falhar.
    CASE WHEN trim(map_values(s.serie)[1]) NOT IN ('-', '..', '...', 'X')
         THEN CAST(map_values(s.serie)[1] AS DECIMAL(18, 8)) END AS valor
FROM series
"""

# O nome vem como "1101002.Arroz"; o índice geral não tem código e recebe "0".
# Se o nome mudar entre extrações, vale o do mês mais recente para todo o histórico.
SQL_DIM_CATEGORIA = """
CREATE TEMP TABLE categorias AS
WITH recentes AS (
    SELECT categoria_api, arg_max(categoria_nome, periodo) AS rotulo
    FROM valores GROUP BY categoria_api
),
partes AS (
    SELECT
        categoria_api,
        coalesce(nullif(regexp_extract(rotulo, '^([0-9]+)\\.', 1), ''), '0') AS codigo_ibge,
        trim(regexp_replace(rotulo, '^[0-9]+\\.', '')) AS nome
    FROM recentes
)
SELECT
    CAST(dense_rank() OVER (ORDER BY codigo_ibge) AS INTEGER) AS id_categoria,
    codigo_ibge,
    nome,
    CASE WHEN codigo_ibge = '0' THEN 'indice_geral'
         WHEN length(codigo_ibge) = 1 THEN 'grupo'
         WHEN length(codigo_ibge) = 2 THEN 'subgrupo'
         WHEN length(codigo_ibge) = 4 THEN 'item'
         WHEN length(codigo_ibge) = 7 THEN 'subitem' END AS nivel,
    categoria_api
FROM partes;

CREATE TEMP TABLE dim_categoria AS
SELECT c.id_categoria, c.codigo_ibge, c.nome, c.nivel,
       g.nome AS grupo, sg.nome AS subgrupo, i.nome AS item, si.nome AS subitem
FROM categorias c
LEFT JOIN categorias g  ON g.nivel = 'grupo' AND c.nivel <> 'indice_geral'
                       AND g.codigo_ibge = left(c.codigo_ibge, 1)
LEFT JOIN categorias sg ON sg.nivel = 'subgrupo' AND sg.codigo_ibge = left(c.codigo_ibge, 2)
LEFT JOIN categorias i  ON i.nivel = 'item' AND i.codigo_ibge = left(c.codigo_ibge, 4)
LEFT JOIN categorias si ON si.nivel = 'subitem' AND si.codigo_ibge = c.codigo_ibge;
"""

SQL_DIM_LOCAL = """
-- A API escreve "Rio Branco - AC" ou "Rio Branco (AC)", conforme a consulta.
CREATE TEMP TABLE dim_local AS
WITH recentes AS (
    SELECT local_codigo, local_nivel, arg_max(local_nome, periodo) AS rotulo
    FROM valores GROUP BY local_codigo, local_nivel
),
partes AS (
    SELECT local_codigo, local_nivel,
           regexp_replace(rotulo, ' (- [A-Z]{2}|\\([A-Z]{2}\\))$', '') AS nome,
           nullif(regexp_extract(rotulo, ' (- |\\()([A-Z]{2})\\)?$', 2), '') AS uf
    FROM recentes
)
SELECT
    CAST(dense_rank() OVER (ORDER BY CAST(local_codigo AS INTEGER)) AS INTEGER) AS id_local,
    local_codigo AS codigo_ibge,
    nome,
    uf,
    -- O primeiro dígito do código do IBGE é a grande região.
    CASE WHEN local_nivel = 'N1' THEN NULL ELSE
        CASE left(local_codigo, 1)
            WHEN '1' THEN 'Norte' WHEN '2' THEN 'Nordeste' WHEN '3' THEN 'Sudeste'
            WHEN '4' THEN 'Sul' WHEN '5' THEN 'Centro-Oeste' END
    END AS regiao,
    CASE local_nivel WHEN 'N1' THEN 'Brasil' WHEN 'N6' THEN 'Capital'
                     WHEN 'N7' THEN 'Região metropolitana' END AS tipo
FROM partes;
"""

SQL_FATO_IPCA = f"""
CREATE TEMP TABLE fato_ipca AS
SELECT
    CAST(strptime(v.periodo, '%Y%m') AS DATE) AS mes,
    l.id_local,
    c.id_categoria,
    {
    ", ".join(
        f"CAST(max(v.valor) FILTER (v.variavel = '{codigo}') "
        f"AS DECIMAL(9, {4 if nome == 'peso' else 2})) AS {nome}"
        for codigo, nome in VARIAVEIS.items()
    )
}
FROM valores v
JOIN categorias c USING (categoria_api)
JOIN dim_local l ON l.codigo_ibge = v.local_codigo
GROUP BY ALL;
"""

SQL_FATO_BCB = """
CREATE TEMP TABLE sgs AS
WITH linhas AS (
    SELECT regexp_extract(filename, 'sgs_([0-9]+)_', 1) AS serie,
           CAST(strptime(data, '%d/%m/%Y') AS DATE) AS dia,
           CAST(valor AS DECIMAL(9, 2)) AS valor,
           filename
    FROM read_json($arquivos, format = 'array', filename = true,
                   columns = {data: 'VARCHAR', valor: 'VARCHAR'})
)
-- Onde os arquivos se sobrepõem, vale o de data inicial mais recente.
SELECT serie, dia, arg_max(valor, regexp_extract(filename, 'desde_([0-9-]+)', 1)) AS valor
FROM linhas GROUP BY serie, dia;

CREATE TEMP TABLE fato_bcb AS
SELECT mes,
       max(valor) FILTER (serie = '433') AS ipca_sgs,
       -- Mês em curso sem o último dia publicado fica nulo.
       max(valor) FILTER (serie = '432' AND dia = last_day(dia)) AS selic_meta
FROM (SELECT *, CAST(date_trunc('month', dia) AS DATE) AS mes FROM sgs)
GROUP BY mes
HAVING ipca_sgs IS NOT NULL OR selic_meta IS NOT NULL;
"""

SQL_FATO_FOCUS = """
CREATE TEMP TABLE fato_focus AS
WITH linhas AS (
    SELECT unnest(value) AS v, filename
    FROM read_json($arquivos, format = 'unstructured', filename = true, columns = {
        value: 'STRUCT(Data VARCHAR, DataReferencia VARCHAR, Mediana VARCHAR)[]'
    })
),
pesquisas AS (
    SELECT CAST(strptime(v.DataReferencia, '%m/%Y') AS DATE) AS mes_referencia,
           CAST(v.Data AS DATE) AS data_pesquisa,
           arg_max(CAST(v.Mediana AS DECIMAL(9, 4)),
                   regexp_extract(filename, 'desde_([0-9-]+)', 1)) AS mediana
    FROM linhas GROUP BY ALL
)
SELECT p.mes_referencia, max(p.data_pesquisa) AS data_pesquisa,
       arg_max(p.mediana, p.data_pesquisa) AS mediana
FROM pesquisas p
JOIN divulgacao d ON d.mes = p.mes_referencia AND p.data_pesquisa < d.dia
GROUP BY p.mes_referencia;
"""


class ErroModelo(RuntimeError):
    """O modelo gerado não passou nas validações; os arquivos antigos foram mantidos."""


def validar(con: duckdb.DuckDBPyConnection) -> None:
    """Cada consulta conta linhas com problema. Nada é publicado se alguma passar de zero."""
    regras = {
        f"chave repetida em {tabela}": (
            f"SELECT count(*) FROM (SELECT 1 FROM {tabela} GROUP BY {chave} HAVING count(*) > 1)"
        )
        for tabela, chave in TABELAS.items()
    }
    regras |= {
        "código do IBGE repetido em dim_categoria": (
            "SELECT count(*) - count(DISTINCT codigo_ibge) FROM dim_categoria"
        ),
        "categoria sem nível conhecido": "SELECT count(*) FROM dim_categoria WHERE nivel IS NULL",
        "hierarquia com buraco": """
            SELECT count(*) FROM dim_categoria WHERE
                (grupo IS NOT NULL) <> (nivel <> 'indice_geral')
                OR (subgrupo IS NOT NULL) <> (nivel IN ('subgrupo', 'item', 'subitem'))
                OR (item IS NOT NULL) <> (nivel IN ('item', 'subitem'))
                OR (subitem IS NOT NULL) <> (nivel = 'subitem')""",
        "local sem região ou tipo": """
            SELECT count(*) FROM dim_local
            WHERE tipo IS NULL OR (tipo <> 'Brasil' AND (uf IS NULL OR regiao IS NULL))""",
        "chave da fato sem dimensão": """
            SELECT count(*) FROM fato_ipca f
            LEFT JOIN dim_local l USING (id_local) LEFT JOIN dim_categoria c USING (id_categoria)
            WHERE l.id_local IS NULL OR c.id_categoria IS NULL""",
        "valor bruto perdido ou repetido no caminho": """
            SELECT abs((SELECT count(valor) FROM valores)
                - (SELECT count(variacao_mensal) + count(variacao_ano)
                        + count(variacao_12m) + count(peso) FROM fato_ipca))""",
        "valor com mais casas decimais que o tipo da coluna": """
            SELECT count(*) FROM valores
            WHERE valor <> CASE WHEN variavel = '66' THEN round(valor, 4)
                                ELSE round(valor, 2) END""",
    }
    problemas = [
        f"{nome} ({n})" for nome, sql in regras.items() if (n := con.execute(sql).fetchone()[0])
    ]
    if problemas:
        raise ErroModelo("Modelo recusado: " + "; ".join(problemas))


def publicar(con: duckdb.DuckDBPyConnection, destino: Path) -> dict[str, int]:
    """Grava tudo em uma pasta temporária e só no fim troca os arquivos."""
    temporaria = destino / ".tmp"
    shutil.rmtree(temporaria, ignore_errors=True)
    temporaria.mkdir(parents=True)
    linhas = {}
    try:
        for tabela, chave in TABELAS.items():
            arquivo = (temporaria / f"{tabela}.parquet").as_posix().replace("'", "''")
            con.execute(
                f"COPY (SELECT * FROM {tabela} ORDER BY {chave}) TO '{arquivo}' "
                "(FORMAT parquet, COMPRESSION zstd)"
            )
            linhas[tabela] = con.execute(f"SELECT count(*) FROM {tabela}").fetchone()[0]
        for tabela in TABELAS:
            nome = f"{tabela}.parquet"
            try:
                (temporaria / nome).replace(destino / nome)
            except PermissionError as erro:
                raise ErroModelo(
                    f"Não consegui trocar {nome}: feche o programa que está com ele aberto "
                    "(o Power BI atualizando, por exemplo) e rode de novo."
                ) from erro
    finally:
        shutil.rmtree(temporaria, ignore_errors=True)
    return linhas


def transformar(
    bruto: Path, destino: Path, avisar: Callable[[str], None] = print
) -> dict[str, int]:
    manifesto = Manifesto(bruto).dados
    if not manifesto["ibge"] or not {"sgs_433", "sgs_432", "focus"} <= set(manifesto["bcb"]):
        raise ErroModelo("Faltam dados brutos. Rode antes: python -m ipca extrair")

    def caminhos(itens: list[dict]) -> list[str]:
        return [(bruto / i["arquivo"]).as_posix() for i in itens]

    ibge = caminhos([a for _, m in sorted(manifesto["ibge"].items()) for a in m["arquivos"]])
    bcb = manifesto["bcb"]
    with duckdb.connect() as con:
        con.execute("SET memory_limit = '2GB'")
        con.execute(SQL_LEITURA, {"arquivos": ibge})
        con.execute(SQL_DIM_CATEGORIA)
        con.execute(SQL_DIM_LOCAL)
        con.execute(SQL_FATO_IPCA)
        criar, fato = SQL_FATO_BCB.split(";", 1)
        con.execute(
            criar, {"arquivos": caminhos(bcb["sgs_433"]["arquivos"] + bcb["sgs_432"]["arquivos"])}
        )
        con.execute(fato)
        con.execute("CREATE TEMP TABLE divulgacao (mes DATE, dia DATE)")
        con.executemany(
            "INSERT INTO divulgacao VALUES (CAST(strptime(?, '%Y%m') AS DATE), CAST(? AS DATE))",
            sorted(manifesto["divulgacao"].items()),
        )
        con.execute(SQL_FATO_FOCUS, {"arquivos": caminhos(bcb["focus"]["arquivos"])})
        validar(con)
        renomeadas = con.execute("""
            SELECT categoria_api, arg_max(categoria_nome, periodo),
                   string_agg(DISTINCT categoria_nome, ' | ' ORDER BY categoria_nome)
            FROM valores GROUP BY categoria_api HAVING count(DISTINCT categoria_nome) > 1
            ORDER BY 1""").fetchall()
        linhas = publicar(con, destino)

    for _, atual, nomes in renomeadas:
        avisar(f"Aviso: categoria mudou de nome; usei o mais recente ({atual}). Nomes: {nomes}")
    for tabela, n in linhas.items():
        tamanho = (destino / f"{tabela}.parquet").stat().st_size / 1024
        avisar(f"  {tabela + '.parquet':<22} {n:>8} linhas {tamanho:>9.1f} KB")
    return linhas
