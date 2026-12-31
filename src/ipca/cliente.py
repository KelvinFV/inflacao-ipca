"""Cliente HTTP educado: tempo limite, novas tentativas e limite de requisições por segundo."""

from __future__ import annotations

import json
import random
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from ipca import __version__

AGENTE = f"inflacao-ipca/{__version__} (projeto de estudo)"


class ErroApi(RuntimeError):
    """A API não respondeu como esperado, mesmo após as novas tentativas."""

    def __init__(self, mensagem: str, status: int | None = None) -> None:
        super().__init__(mensagem)
        self.status = status


@dataclass(frozen=True)
class Resposta:
    conteudo: bytes
    dados: Any


class Cliente:
    """Pode ser usado por várias threads: o limite por segundo vale para todas somadas."""

    def __init__(
        self,
        por_segundo: float = 2.0,
        tempo_limite: float = 60.0,
        tentativas: int = 5,
        espera_inicial: float = 1.0,
        espera_maxima: float = 60.0,
        retry_after_maximo: float = 300.0,
        transporte: httpx.BaseTransport | None = None,
        dormir: Callable[[float], None] = time.sleep,
        relogio: Callable[[], float] = time.monotonic,
    ) -> None:
        if por_segundo <= 0:
            raise ValueError("O limite de requisições por segundo precisa ser maior que zero.")
        if tentativas < 1:
            raise ValueError("É preciso ao menos uma tentativa.")
        self._intervalo = 1.0 / por_segundo
        self._tentativas = tentativas
        self._espera_inicial = espera_inicial
        self._espera_maxima = espera_maxima
        self._retry_after_maximo = retry_after_maximo
        self._dormir = dormir
        self._relogio = relogio
        self._trava = threading.Lock()
        self._proxima = 0.0
        self.requisicoes = 0
        self._http = httpx.Client(
            timeout=tempo_limite,
            transport=transporte,
            headers={"User-Agent": AGENTE, "Accept": "application/json"},
            follow_redirects=True,
        )

    def __enter__(self) -> Cliente:
        return self

    def __exit__(self, *_: object) -> None:
        self._http.close()

    def _aguardar_vez(self) -> None:
        with self._trava:
            agora = self._relogio()
            vez = max(agora, self._proxima)
            self._proxima = vez + self._intervalo
            self.requisicoes += 1
        if vez > agora:
            self._dormir(vez - agora)

    def _espera(self, tentativa: int, resposta: httpx.Response | None) -> float:
        crescente = min(self._espera_inicial * 2 ** (tentativa - 1), self._espera_maxima)
        crescente += random.uniform(0, crescente / 4)
        pedida = ler_retry_after(resposta.headers.get("Retry-After")) if resposta else None
        if pedida is None:
            return crescente
        if pedida > self._retry_after_maximo:
            raise ErroApi(
                f"A API pediu {pedida:.0f} s de espera. Rode de novo mais tarde.",
                resposta.status_code,
            )
        return max(pedida, crescente)

    def obter(self, url: str) -> Resposta:
        """GET que devolve JSON. Repete em erro de rede, 429, 5xx e JSON incompleto."""
        motivo = ""
        status: int | None = None
        for tentativa in range(1, self._tentativas + 1):
            self._aguardar_vez()
            resposta: httpx.Response | None = None
            try:
                resposta = self._http.get(url)
                status = resposta.status_code
                if status == 200:
                    return Resposta(resposta.content, json.loads(resposta.content))
                motivo = f"HTTP {status}"
                if status != 429 and status < 500:
                    raise ErroApi(f"{motivo} em {url}: {resposta.text[:200]}", status)
            except httpx.TransportError as erro:
                status = None
                motivo = f"erro de rede ({type(erro).__name__})"
            except ValueError:
                motivo = "resposta que não é JSON válido"
            if tentativa < self._tentativas:
                self._dormir(self._espera(tentativa, resposta))
        raise ErroApi(f"Falhou após {self._tentativas} tentativas: {motivo} em {url}", status)


def ler_retry_after(valor: str | None) -> float | None:
    """Retry-After pode vir em segundos ou como data HTTP."""
    if not valor:
        return None
    try:
        return max(0.0, float(valor))
    except ValueError:
        pass
    try:
        quando = parsedate_to_datetime(valor)
    except ValueError:
        return None
    if quando.tzinfo is None:
        quando = quando.replace(tzinfo=UTC)
    return max(0.0, (quando - datetime.now(UTC)).total_seconds())
