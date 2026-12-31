"""Baixa o IPCA (IBGE), as séries do SGS e o Focus, guardando o JSON bruto e um manifesto."""

from __future__ import annotations

import gzip
import hashlib
import json
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

from ipca.cliente import Cliente, ErroApi, Resposta

TABELA = 7060
CLASSIFICACAO = 315
VARIAVEIS = {"63": "variacao_mensal", "69": "variacao_ano", "2265": "variacao_12m", "66": "peso"}
LIMITE_VALORES = 40_000

# A rota /localidades/N7 devolve lista vazia, embora os dados tragam as regiões
# metropolitanas. Por isso a lista esperada fica aqui e é conferida em cada resposta.
LOCALIDADES: dict[str, str] = {
    "1": "N1",
    "1200401": "N6",
    "2111300": "N6",
    "2800308": "N6",
    "5002704": "N6",
    "5208707": "N6",
    "5300108": "N6",
    "1501": "N7",
    "2301": "N7",
    "2601": "N7",
    "2901": "N7",
    "3101": "N7",
    "3201": "N7",
    "3301": "N7",
    "3501": "N7",
    "4101": "N7",
    "4301": "N7",
}

IBGE = f"https://servicodados.ibge.gov.br/api/v3/agregados/{TABELA}"
SGS = "https://api.bcb.gov.br/dados/serie/bcdata.sgs.{serie}/dados"
FOCUS = "https://olinda.bcb.gov.br/olinda/servico/Expectativas/versao/v1/odata/ExpectativaMercadoMensais"
SERIES_SGS = {"433": "IPCA mensal", "432": "Selic meta"}
INICIO_SGS = date(2020, 1, 1)
# O IPCA de jan/2020 saiu em fev/2020; dez/2019 dá folga para a pesquisa anterior.
INICIO_FOCUS = date(2019, 12, 1)
# O SGS recusa (406) janelas acima de 10 anos em séries diárias.
ANOS_POR_JANELA = 9

Avisar = Callable[[str], None]


@dataclass(frozen=True)
class Fatia:
    """Uma consulta: um mês e um conjunto de localidades (None = todas)."""

    periodo: str
    parte: int
    partes: int
    localidades: tuple[str, ...] | None
    valores: int

    @property
    def arquivo(self) -> str:
        return f"ibge/{TABELA}_{self.periodo}_{self.parte}de{self.partes}.json.gz"

    def url(self, niveis: dict[str, str]) -> str:
        por_nivel: dict[str, list[str]] = {}
        for codigo, nivel in niveis.items():
            if self.localidades is None:
                por_nivel[nivel] = ["all"]
            elif codigo in self.localidades:
                por_nivel.setdefault(nivel, []).append(codigo)
        locais = "|".join(f"{nivel}[{','.join(c)}]" for nivel, c in por_nivel.items())
        return (
            f"{IBGE}/periodos/{self.periodo}/variaveis/{'|'.join(VARIAVEIS)}"
            f"?localidades={locais}&classificacao={CLASSIFICACAO}[all]"
        ).replace("|", "%7C")


def fatiar(
    periodos: Sequence[str],
    n_categorias: int,
    localidades: Sequence[str],
    limite: int = LIMITE_VALORES,
) -> list[Fatia]:
    """Divide por mês e, se um mês não couber no limite, também por localidade."""
    por_local = n_categorias * len(VARIAVEIS)
    cabem = limite // por_local
    if cabem < 1:
        raise ValueError(f"Uma localidade em um mês já tem {por_local} valores (limite {limite}).")
    grupos = [tuple(localidades[i : i + cabem]) for i in range(0, len(localidades), cabem)]
    return [
        Fatia(
            periodo,
            parte,
            len(grupos),
            None if len(grupos) == 1 else grupo,
            por_local * len(grupo),
        )
        for periodo in periodos
        for parte, grupo in enumerate(grupos, start=1)
    ]


class Manifesto:
    """Registro do que já foi baixado. É regravado a cada mês, então dá para retomar."""

    def __init__(self, bruto: Path) -> None:
        self.bruto = bruto
        self.caminho = bruto / "manifesto.json"
        self.dados: dict[str, Any] = {"versao": 1, "ibge": {}, "divulgacao": {}, "bcb": {}}
        if self.caminho.exists():
            self.dados = json.loads(self.caminho.read_text(encoding="utf-8"))

    def salvar(self) -> None:
        texto = json.dumps(self.dados, ensure_ascii=False, indent=1, sort_keys=True)
        gravar_atomico(self.caminho, texto.encode("utf-8"))

    def mes_completo(self, periodo: str) -> bool:
        mes = self.dados["ibge"].get(periodo)
        return bool(mes) and all((self.bruto / a["arquivo"]).exists() for a in mes["arquivos"])

    def meses_a_baixar(self, disponiveis: Sequence[str], completo: bool = False) -> list[str]:
        """Meses novos (ou com arquivo faltando) e sempre o último mês divulgado."""
        ultimo = max(disponiveis)
        return [p for p in disponiveis if completo or p == ultimo or not self.mes_completo(p)]


def gravar_atomico(caminho: Path, conteudo: bytes) -> None:
    caminho.parent.mkdir(parents=True, exist_ok=True)
    temporario = caminho.with_name(caminho.name + ".tmp")
    temporario.write_bytes(conteudo)
    temporario.replace(caminho)


def guardar(bruto: Path, arquivo: str, conteudo: bytes) -> dict[str, str]:
    # mtime=0 deixa o .gz igual quando o conteúdo é igual.
    gravar_atomico(bruto / arquivo, gzip.compress(conteudo, compresslevel=6, mtime=0))
    return {"arquivo": arquivo, "sha256": hashlib.sha256(conteudo).hexdigest()}


def agora() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def validar_ibge(dados: Any, fatia: Fatia, conhecidas: dict[str, str]) -> int:
    """Confere se a resposta trouxe exatamente o que foi pedido e devolve a contagem."""
    esperadas = set(fatia.localidades or conhecidas)
    recebidas: set[str] = set()
    valores = 0
    for variavel in dados:
        for resultado in variavel["resultados"]:
            for serie in resultado["series"]:
                recebidas.add(serie["localidade"]["id"])
                if set(serie["serie"]) != {fatia.periodo}:
                    raise ErroApi(f"Mês {fatia.periodo}: a resposta trouxe outros períodos.")
                valores += 1
    if recebidas != esperadas:
        raise ErroApi(
            f"Mês {fatia.periodo}: localidades diferentes das esperadas "
            f"(novas: {sorted(recebidas - esperadas)}, faltando: {sorted(esperadas - recebidas)}). "
            "Atualize LOCALIDADES em extrair.py."
        )
    if valores != fatia.valores:
        raise ErroApi(
            f"Mês {fatia.periodo}: vieram {valores} valores e eram esperados {fatia.valores}."
        )
    return valores


def extrair_ibge(
    cliente: Cliente,
    manifesto: Manifesto,
    avisar: Avisar,
    completo: bool,
    localidades: dict[str, str],
    limite: int,
    paralelo: int,
) -> None:
    bruto = manifesto.bruto
    metadados = cliente.obter(f"{IBGE}/metadados")
    guardar(bruto, "ibge/metadados.json.gz", metadados.conteudo)
    periodos = cliente.obter(f"{IBGE}/periodos").dados
    classificacao = next(
        c for c in metadados.dados["classificacoes"] if str(c["id"]) == str(CLASSIFICACAO)
    )
    n_categorias = len(classificacao["categorias"])

    modificacoes = {
        p["id"]: datetime.strptime(p["modificacao"], "%d/%m/%Y").date().isoformat()
        for p in periodos
    }
    for periodo, data in modificacoes.items():
        # Guarda a primeira data vista: uma revisão futura não muda a data de divulgação.
        manifesto.dados["divulgacao"].setdefault(periodo, data)

    meses = manifesto.meses_a_baixar(sorted(modificacoes), completo)
    revisados = [
        p
        for p, mes in manifesto.dados["ibge"].items()
        if p not in meses and mes["modificacao"] != modificacoes.get(p)
    ]
    if revisados:
        avisar(
            f"Aviso: o IBGE alterou meses já baixados ({', '.join(sorted(revisados))}). "
            "Use --completo para baixar tudo de novo."
        )

    fatias = fatiar(meses, n_categorias, list(localidades), limite)
    avisar(
        f"IBGE: {len(modificacoes)} meses disponíveis, {len(meses)} a baixar "
        f"em {len(fatias)} consultas."
    )
    prontas: dict[str, list[dict[str, Any]]] = {}
    inicio = time.monotonic()

    def baixar(fatia: Fatia) -> tuple[Fatia, Resposta, int]:
        resposta = cliente.obter(fatia.url(localidades))
        return fatia, resposta, validar_ibge(resposta.dados, fatia, localidades)

    with ThreadPoolExecutor(max_workers=paralelo) as executor:
        futuros = [executor.submit(baixar, f) for f in fatias]
        try:
            for feitas, futuro in enumerate(as_completed(futuros), start=1):
                # Solta a referência para não acumular as respostas na memória.
                futuros[futuros.index(futuro)] = None
                fatia, resposta, valores = futuro.result()
                registro = guardar(bruto, fatia.arquivo, resposta.conteudo)
                partes = prontas.setdefault(fatia.periodo, [])
                partes.append({**registro, "valores": valores})
                if len(partes) == fatia.partes:
                    manifesto.dados["ibge"][fatia.periodo] = {
                        "arquivos": sorted(partes, key=lambda p: p["arquivo"]),
                        "baixado_em": agora(),
                        "modificacao": modificacoes[fatia.periodo],
                    }
                    manifesto.salvar()
                avisar(
                    f"  [{feitas:>3}/{len(fatias)}] {fatia.periodo[:4]}-{fatia.periodo[4:]} "
                    f"parte {fatia.parte}/{fatia.partes}: {valores} valores "
                    f"({time.monotonic() - inicio:.0f} s)"
                )
        except BaseException:
            executor.shutdown(wait=False, cancel_futures=True)
            raise
    manifesto.salvar()


def janelas(desde: date, ate: date, anos: int = ANOS_POR_JANELA) -> list[tuple[date, date]]:
    saida = []
    while desde <= ate:
        fim = min(date(desde.year + anos, desde.month, 1) - timedelta(days=1), ate)
        saida.append((desde, fim))
        desde = fim + timedelta(days=1)
    return saida


def url_sgs(serie: str, desde: date, ate: date) -> str:
    return (
        f"{SGS.format(serie=serie)}?formato=json"
        f"&dataInicial={desde:%d/%m/%Y}&dataFinal={ate:%d/%m/%Y}"
    )


def url_focus(desde: date) -> str:
    # O Olinda não entende "+" como espaço: os espaços precisam ir como %20.
    parametros = {
        "$filter": f"Indicador eq 'IPCA' and baseCalculo eq 0 and Data ge '{desde.isoformat()}'",
        "$select": "Data,DataReferencia,Mediana",
        "$orderby": "Data,DataReferencia",
        "$format": "json",
    }
    consulta = "&".join(f"{k}={quote(v, safe='')}" for k, v in parametros.items())
    return f"{FOCUS}?{consulta}"


def _extrair_bcb(
    manifesto: Manifesto,
    chave: str,
    inicio: date,
    completo: bool,
    buscar: Callable[[date], list[tuple[date, bytes, list[date]]]],
) -> int:
    """Busca a partir do 1º dia do último mês guardado e devolve quantas linhas vieram.

    Cada arquivo leva no nome a data inicial. Onde dois se sobrepõem, a transformação
    fica com o de início mais recente, que também foi o último a ser baixado.
    """
    bruto = manifesto.bruto
    antes = manifesto.dados["bcb"].get(chave)
    intacto = antes and all((bruto / a["arquivo"]).exists() for a in antes["arquivos"])
    recomecar = completo or not intacto
    desde = inicio if recomecar else date.fromisoformat(antes["ate"]).replace(day=1)
    pedacos = buscar(desde)
    datas = [d for _, _, ds in pedacos for d in ds]
    if not datas:
        if recomecar:
            raise ErroApi(f"{chave}: a API não devolveu nenhum dado.")
        return 0

    novos = [
        {
            **guardar(bruto, f"bcb/{chave}_desde_{ini.isoformat()}.json.gz", conteudo),
            "linhas": len(d),
        }
        for ini, conteudo, d in pedacos
        if d
    ]
    nomes = {n["arquivo"] for n in novos}
    antigos = [a for a in antes["arquivos"] if a["arquivo"] not in nomes] if antes else []
    if recomecar:
        for antigo in antigos:
            (bruto / antigo["arquivo"]).unlink(missing_ok=True)
        antigos = []
    manifesto.dados["bcb"][chave] = {
        "arquivos": sorted(antigos + novos, key=lambda a: a["arquivo"]),
        "ate": max(datas).isoformat(),
        "baixado_em": agora(),
    }
    manifesto.salvar()
    return len(datas)


def extrair_bcb(
    cliente: Cliente, manifesto: Manifesto, avisar: Avisar, completo: bool, hoje: date
) -> None:
    def buscar_sgs(serie: str, desde: date) -> list[tuple[date, bytes, list[date]]]:
        pedacos = []
        for ini, fim in janelas(desde, hoje):
            try:
                resposta = cliente.obter(url_sgs(serie, ini, fim))
            except ErroApi as erro:
                if erro.status == 404:  # é assim que o SGS diz "não há dados no período"
                    continue
                raise
            datas = [datetime.strptime(x["data"], "%d/%m/%Y").date() for x in resposta.dados]
            pedacos.append((ini, resposta.conteudo, datas))
        return pedacos

    def buscar_focus(desde: date) -> list[tuple[date, bytes, list[date]]]:
        resposta = cliente.obter(url_focus(desde))
        datas = [date.fromisoformat(x["Data"]) for x in resposta.dados["value"]]
        return [(desde, resposta.conteudo, datas)]

    for serie, nome in SERIES_SGS.items():
        linhas = _extrair_bcb(
            manifesto, f"sgs_{serie}", INICIO_SGS, completo, lambda d, s=serie: buscar_sgs(s, d)
        )
        avisar(f"SGS {serie} ({nome}): {linhas} linhas baixadas.")
    linhas = _extrair_bcb(manifesto, "focus", INICIO_FOCUS, completo, buscar_focus)
    avisar(f"Focus (IPCA mensal): {linhas} linhas baixadas.")


def extrair(
    bruto: Path,
    cliente: Cliente,
    avisar: Avisar = print,
    completo: bool = False,
    localidades: dict[str, str] | None = None,
    limite: int = LIMITE_VALORES,
    paralelo: int = 3,
    hoje: date | None = None,
) -> Manifesto:
    inicio = time.monotonic()
    manifesto = Manifesto(bruto)
    extrair_ibge(cliente, manifesto, avisar, completo, localidades or LOCALIDADES, limite, paralelo)
    extrair_bcb(cliente, manifesto, avisar, completo, hoje or date.today())
    avisar(
        f"Extração pronta: {cliente.requisicoes} requisições em {time.monotonic() - inicio:.0f} s."
    )
    return manifesto
