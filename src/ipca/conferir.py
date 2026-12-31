"""Confere o modelo pronto: IBGE contra SGS, soma dos impactos e valores ausentes."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

import duckdb

TOLERANCIA = Decimal("0.01")
NIVEIS = ("indice_geral", "grupo", "subgrupo", "item", "subitem")

SQL_MESES = """
WITH base AS (
    SELECT f.*, c.nivel
    FROM fato_ipca f JOIN dim_categoria c USING (id_categoria) JOIN dim_local l USING (id_local)
    WHERE l.tipo = 'Brasil'
),
geral AS (SELECT mes, variacao_mensal AS ibge FROM base WHERE nivel = 'indice_geral'),
impactos AS (
    SELECT mes, count(peso * variacao_mensal) AS grupos,
           sum(peso * variacao_mensal) / 100 AS soma
    FROM base WHERE nivel = 'grupo' GROUP BY mes
)
SELECT strftime(coalesce(g.mes, b.mes), '%Y-%m') AS mes, g.ibge, b.ipca_sgs AS sgs,
       CAST(i.soma AS DECIMAL(12, 6)) AS soma, coalesce(i.grupos, 0) AS grupos
FROM geral g
FULL JOIN (SELECT * FROM fato_bcb WHERE ipca_sgs IS NOT NULL) b ON b.mes = g.mes
LEFT JOIN impactos i ON i.mes = g.mes
ORDER BY 1
"""

SQL_AUSENTES = """
SELECT l.nome, c.nivel, count(*) AS linhas,
       count(*) - count(f.variacao_mensal) AS sem_mensal,
       count(*) - count(f.variacao_12m) AS sem_12m,
       count(*) FILTER ((f.variacao_mensal IS NULL) <> (f.peso IS NULL)) AS so_um
FROM fato_ipca f JOIN dim_categoria c USING (id_categoria) JOIN dim_local l USING (id_local)
GROUP BY l.id_local, l.nome, c.nivel ORDER BY l.id_local
"""


@dataclass(frozen=True)
class Resultado:
    meses: int
    fora_sgs: list[str]
    fora_impacto: list[str]
    maior_sgs: Decimal
    maior_impacto: Decimal

    @property
    def aprovado(self) -> bool:
        return self.meses > 0 and not self.fora_sgs and not self.fora_impacto


def conferir(
    destino: Path, avisar: Callable[[str], None] = print, tolerancia: Decimal = TOLERANCIA
) -> Resultado:
    with duckdb.connect() as con:
        for tabela in ("fato_ipca", "fato_bcb", "dim_categoria", "dim_local"):
            arquivo = destino / f"{tabela}.parquet"
            if not arquivo.exists():
                raise FileNotFoundError(f"Falta {arquivo}. Rode antes: python -m ipca transformar")
            caminho = arquivo.as_posix().replace("'", "''")
            con.execute(f"CREATE VIEW {tabela} AS SELECT * FROM read_parquet('{caminho}')")
        meses = con.execute(SQL_MESES).fetchall()
        ausentes = con.execute(SQL_AUSENTES).fetchall()

    avisar("Conferências (a) IBGE x SGS e (b) soma dos impactos dos 9 grupos, Brasil, em %")
    avisar(f"{'mês':<8}{'IBGE':>8}{'SGS':>8}{'dif. (a)':>10}{'impactos':>11}{'dif. (b)':>10}")
    fora_sgs, fora_impacto = [], []
    maior_sgs = maior_impacto = Decimal(0)
    for mes, ibge, sgs, soma, grupos in meses:
        dif_a = None if ibge is None or sgs is None else ibge - sgs
        dif_b = None if ibge is None or soma is None or grupos != 9 else soma - ibge
        if dif_a is None or abs(dif_a) > tolerancia:
            fora_sgs.append(mes)
        if dif_b is None or abs(dif_b) > tolerancia:
            fora_impacto.append(mes)
        maior_sgs = max(maior_sgs, abs(dif_a or 0))
        maior_impacto = max(maior_impacto, abs(dif_b or 0))
        marca = "  <-- fora" if mes in (*fora_sgs[-1:], *fora_impacto[-1:]) else ""
        avisar(
            f"{mes:<8}{_n(ibge, 2):>8}{_n(sgs, 2):>8}{_n(dif_a, 2):>10}"
            f"{_n(soma, 4):>11}{_n(dif_b, 4):>10}{marca}"
        )

    avisar(f"\n(a) {_veredito(fora_sgs, len(meses), maior_sgs, tolerancia)}")
    if fora_sgs:
        avisar(
            "    Mês sem par: uma das fontes ainda não publicou. Valor diferente: "
            "uma das fontes foi revisada; rode extrair --completo."
        )
    avisar(f"(b) {_veredito(fora_impacto, len(meses), maior_impacto, tolerancia)}")
    if maior_impacto:
        avisar(
            "    As diferenças pequenas são arredondamento: o IBGE publica as variações com\n"
            "    2 casas, então a soma pode errar até 0,005 e o índice geral outros 0,005\n"
            "    (total 0,01)."
        )

    avisar("\n(c) Valores ausentes da variação mensal, por localidade e nível (ausentes/linhas)")
    avisar(f"{'local':<16}" + "".join(f"{n:>15}" for n in NIVEIS))
    por_local: dict[str, dict[str, str]] = {}
    for nome, nivel, linhas, sem_mensal, _, _ in ausentes:
        por_local.setdefault(nome, {})[nivel] = f"{sem_mensal}/{linhas}"
    for nome, niveis in por_local.items():
        avisar(f"{nome:<16}" + "".join(f"{niveis.get(n, '-'):>15}" for n in NIVEIS))
    total, sem_mensal, sem_12m, so_um = (sum(a[i] for a in ausentes) for i in (2, 3, 4, 5))
    avisar(f"    Total: {sem_mensal} de {total} sem variação mensal; {sem_12m} sem a de 12 meses.")
    avisar(
        f"    Linhas com só um dos dois, peso ou variação mensal: {so_um}. Quando faltam os dois,\n"
        "    a categoria não faz parte da cesta daquela localidade. A variação em 12 meses também\n"
        "    falta no começo da tabela, enquanto não há 12 meses de dados."
    )
    return Resultado(len(meses), fora_sgs, fora_impacto, maior_sgs, maior_impacto)


def _n(valor: Decimal | None, casas: int) -> str:
    return "nulo" if valor is None else f"{valor:z.{casas}f}".replace(".", ",")


def _veredito(fora: list[str], meses: int, maior: Decimal, tolerancia: Decimal) -> str:
    resumo = f"maior diferença {_n(maior, 4)}, tolerância {_n(tolerancia, 2)}"
    if fora:
        return f"DIFERENÇA em {len(fora)} de {meses} meses ({', '.join(fora)}); {resumo}."
    return f"OK nos {meses} meses; {resumo}."
