"""Linha de comando: python -m ipca extrair | transformar | conferir | tudo."""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

import duckdb

from ipca.cliente import Cliente, ErroApi
from ipca.conferir import conferir
from ipca.extrair import extrair
from ipca.transformar import ErroModelo, transformar


def criar_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ipca", description=__doc__)
    parser.add_argument("etapa", choices=("extrair", "transformar", "conferir", "tudo"))
    parser.add_argument(
        "--dados", type=Path, default=Path("data"), help="pasta de dados (padrão: data)"
    )
    parser.add_argument(
        "--por-segundo", type=float, default=2.0, help="limite de requisições por segundo"
    )
    parser.add_argument(
        "--completo", action="store_true", help="baixa tudo de novo, ignorando o manifesto"
    )
    return parser


def avisar(texto: str) -> None:
    print(texto, flush=True)


def main(argumentos: list[str] | None = None) -> int:
    for saida in (sys.stdout, sys.stderr):
        if hasattr(saida, "reconfigure"):
            saida.reconfigure(errors="replace")
    args = criar_parser().parse_args(argumentos)
    bruto, destino = args.dados / "bruto", args.dados / "bi"
    inicio = time.monotonic()
    codigo = 0
    try:
        if args.etapa in ("extrair", "tudo"):
            with Cliente(por_segundo=args.por_segundo) as cliente:
                extrair(bruto, cliente, avisar, completo=args.completo)
        if args.etapa in ("transformar", "tudo"):
            transformar(bruto, destino, avisar)
        if args.etapa in ("conferir", "tudo"):
            codigo = 0 if conferir(destino, avisar).aprovado else 1
    except (ErroApi, ErroModelo, FileNotFoundError, ValueError, duckdb.Error) as erro:
        print(f"Erro: {erro}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("Interrompido. O que já foi baixado está guardado; é só rodar de novo.")
        return 130
    avisar(f"Tempo total: {time.monotonic() - inicio:.0f} s")
    return codigo
