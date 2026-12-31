import shutil
from decimal import Decimal

import duckdb
import pytest

from ipca.cli import main
from ipca.conferir import conferir


def test_dados_reais_passam_nas_duas_conferencias(modelo):
    mensagens = []
    resultado = conferir(modelo / "bi", mensagens.append)
    assert resultado.aprovado and resultado.meses == 2
    assert resultado.maior_sgs == 0
    assert 0 < resultado.maior_impacto <= Decimal("0.01")
    texto = "\n".join(mensagens)
    assert "Rio Branco" in texto and "1/2" not in texto.split("(c)")[0]


@pytest.mark.parametrize(
    ("alteracao", "campo"),
    [
        ("ipca_sgs + 0.05", "fora_sgs"),
        ("CASE WHEN mes < '2021-01-01' THEN ipca_sgs END", "fora_sgs"),
    ],
)
def test_diferenca_e_mes_sem_par_sao_apontados(modelo, tmp_path, alteracao, campo):
    shutil.copytree(modelo / "bi", tmp_path / "bi")
    origem = (modelo / "bi/fato_bcb.parquet").as_posix()
    destino = (tmp_path / "bi/fato_bcb.parquet").as_posix()
    duckdb.sql(
        f"COPY (SELECT mes, CAST({alteracao} AS DECIMAL(9, 2)) AS ipca_sgs, selic_meta "
        f"FROM '{origem}') TO '{destino}' (FORMAT parquet)"
    )
    resultado = conferir(tmp_path / "bi", lambda _: None)
    assert not resultado.aprovado and "2026-11" in getattr(resultado, campo)
    assert main(["conferir", "--dados", str(tmp_path)]) == 1


def test_grupo_faltando_e_apontado(modelo, tmp_path):
    shutil.copytree(modelo / "bi", tmp_path / "bi")
    origem = (modelo / "bi/fato_ipca.parquet").as_posix()
    dim = (modelo / "bi/dim_categoria.parquet").as_posix()
    destino = (tmp_path / "bi/fato_ipca.parquet").as_posix()
    duckdb.sql(
        f"COPY (SELECT * FROM '{origem}' WHERE id_categoria NOT IN "
        f"(SELECT id_categoria FROM '{dim}' WHERE codigo_ibge = '9')) "
        f"TO '{destino}' (FORMAT parquet)"
    )
    assert conferir(tmp_path / "bi", lambda _: None).fora_impacto == ["2020-01", "2026-11"]


def test_cli_sem_dados_devolve_erro(tmp_path, capsys):
    assert main(["conferir", "--dados", str(tmp_path)]) == 2
    assert "transformar" in capsys.readouterr().err
