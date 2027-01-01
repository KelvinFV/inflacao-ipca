# Inflação no Brasil: IPCA por categoria e região

Projeto de portfólio que baixa o IPCA aberto por categoria e localidade (IBGE), a Selic e as
expectativas do Focus (Banco Central), confere os números e gera um modelo estrela em Parquet
para um painel no Power BI Desktop.

![Página Visão geral do painel, com cinco cartões e quatro gráficos](docs/imagens/visao-geral.png)

## Fontes

Dados extraídos em **31/12/2026**, cobrindo de janeiro de 2020 a novembro de 2026.

| Dado | Fonte | Detalhe |
|---|---|---|
| IPCA por categoria e localidade | [API de agregados do IBGE](https://servicodados.ibge.gov.br/api/docs/agregados?versao=3) | Tabela [7060](https://sidra.ibge.gov.br/tabela/7060), variáveis 63, 69, 2265 e 66 |
| IPCA mensal | Banco Central, SGS | Série 433 |
| Selic meta | Banco Central, SGS | Série 432 (diária) |
| Expectativa do IPCA mensal | [Banco Central, Olinda](https://olinda.bcb.gov.br/olinda/servico/Expectativas/versao/v1/documentacao) | `ExpectativaMercadoMensais`, `baseCalculo` 0 |

## Como rodar

Precisa de Python 3.12 ou mais novo. No PowerShell, dentro da pasta do projeto:

```powershell
py -m venv .venv
.venv\Scripts\python -m pip install -e ".[dev]"
.venv\Scripts\python -m ipca tudo
```

| Comando | O que faz |
|---|---|
| `python -m ipca extrair` | Baixa só o que falta para `data/bruto/` |
| `python -m ipca transformar` | Gera os Parquet em `data/bi/` |
| `python -m ipca conferir` | Compara as fontes e conta os valores ausentes |
| `python -m ipca tudo` | As três etapas, em ordem |

Opções: `--completo` baixa tudo de novo, `--por-segundo 1` reduz o ritmo das requisições e
`--dados PASTA` troca a pasta de dados. O comando termina com código 1 se uma conferência
encontrar diferença e 2 se houver erro.

Testes e estilo, sem internet:

```powershell
.venv\Scripts\python -m pytest
.venv\Scripts\python -m ruff check .
```

## Arquitetura

```text
IBGE (7060) ─┐
SGS 433/432 ─┼─> extrair ──> data/bruto/ ──> transformar ──> data/bi/ ──> Power BI
Focus ───────┘   (httpx)     JSON .gz +      (SQL no         5 Parquet
                             manifesto       DuckDB)            │
                                                             conferir
```

| Arquivo | Papel |
|---|---|
| `src/ipca/cliente.py` | Tempo limite, novas tentativas, `Retry-After` e limite por segundo |
| `src/ipca/extrair.py` | Fatiamento, carga incremental e manifesto |
| `src/ipca/transformar.py` | Modelo estrela, validações e troca dos arquivos no fim |
| `src/ipca/conferir.py` | Conferências entre as fontes |

### Modelo de dados

| Tabela | Uma linha por | Linhas | Colunas |
|---|---|---:|---|
| `fato_ipca` | mês, local e categoria | 644.827 | `mes`, `id_local`, `id_categoria`, `variacao_mensal`, `variacao_ano`, `variacao_12m`, `peso` |
| `fato_bcb` | mês | 84 | `mes`, `ipca_sgs`, `selic_meta` |
| `fato_focus` | mês de referência | 83 | `mes_referencia`, `data_pesquisa`, `mediana` |
| `dim_categoria` | categoria | 457 | `id_categoria`, `codigo_ibge`, `nome`, `nivel`, `grupo`, `subgrupo`, `item`, `subitem` |
| `dim_local` | localidade | 17 | `id_local`, `codigo_ibge`, `nome`, `uf`, `regiao`, `tipo` |

- Todos os níveis estão na mesma fato. **Filtre um `nivel` antes de somar pesos ou impactos**,
  senão o mesmo item conta várias vezes. O mesmo vale para `tipo`: o Brasil já inclui as regiões.
- Na hierarquia, os níveis abaixo da própria categoria ficam nulos. Um grupo tem só `grupo`
  preenchido; um subitem tem os quatro.
- `codigo_ibge` da categoria é o código da estrutura do IPCA (`1101002` é o arroz). O índice geral
  não tem código no IBGE e recebeu `0`.
- `uf` e `regiao` são nulos na linha do Brasil.

## Decisões

- **Consultas fatiadas.** O IBGE aceita até 100 mil valores por consulta e responde erro 500 acima
  disso. O projeto se limita a 40 mil. Um mês inteiro tem 457 categorias × 17 localidades ×
  4 variáveis = 31.076 valores, então a tabela sai em uma consulta por mês. Se um mês deixar de
  caber, ele é dividido por localidade.
- **Carga incremental no Python.** Um manifesto registra cada mês baixado. A rodada seguinte busca
  os meses novos e refaz o último divulgado. Se o IBGE alterar um mês antigo, o programa avisa e
  sugere `--completo`.
- **Até três downloads ao mesmo tempo,** sempre dentro do limite de 2 requisições por segundo.
- **Taxas compostas, não somadas.** Para acumular a inflação de vários meses, multiplique os
  fatores: `(1 + v1/100) × (1 + v2/100) − 1`. Somar variações mensais dá um número errado. O que
  se soma é o impacto (peso × variação / 100), dentro de um mesmo mês e nível.
- **Valores ausentes viram nulo, nunca zero.** A documentação do IBGE descreve `-` como zero, mas
  nesta tabela ele aparece sempre na variação e no peso juntos: o subitem não faz parte da cesta
  daquela localidade. O zero de verdade chega como `0.00` e continua zero. As linhas só com nulos
  ficam na fato, para que a ausência possa ser contada.
- **Categoria que muda de nome.** A chave é o código, e vale o nome do mês mais recente para todo o
  histórico. A API devolve um nome só por categoria, então a mudança só aparece entre extrações;
  quando ocorre, o programa avisa. Nenhuma ocorreu nesta extração.
- **Focus antes da divulgação.** Fica só a última pesquisa anterior ao dia em que o IPCA do mês
  saiu. A data vem do IBGE, e o manifesto guarda a primeira data vista.
- **Selic do mês** é a meta vigente no último dia. Sem esse dia publicado, fica nula.
- **Identificadores estáveis.** São gerados por `dense_rank` sobre o código do IBGE, e as linhas
  são ordenadas antes de gravar: os mesmos dados geram arquivos idênticos. Uma categoria nova pode
  deslocar os números, por isso as cinco tabelas são sempre geradas juntas.

## Conferências

| Conferência (Brasil, 83 meses) | Maior diferença | Tolerância | Resultado |
|---|---:|---:|---|
| Índice geral no IBGE contra a série 433 | 0,00 | 0,01 | OK |
| Soma dos impactos dos 9 grupos contra o índice geral | 0,0066 | 0,01 | OK |

A diferença na soma é arredondamento: as variações são publicadas com 2 casas, então a soma pode
errar até 0,005 e o índice geral outros 0,005.

Faltam 196.212 variações mensais (30% das linhas), todas em subitens fora da cesta local. No Brasil
não falta nenhuma. A variação em 12 meses também não existe de janeiro a novembro de 2020.

## Limitações

- A tabela 7060 começa em janeiro de 2020. Períodos anteriores estão em outras tabelas, com outra
  estrutura de categorias.
- O IPCA cobre 16 áreas urbanas, não todos os estados.
- A data de divulgação vem do campo `modificacao` do IBGE. Um mês revisado antes da primeira
  extração apareceria com a data da revisão.
- A lista de localidades é fixa no código, porque a rota de localidades do IBGE devolve vazio para
  as regiões metropolitanas. Uma localidade nova interrompe a extração com aviso.

## Power BI

O painel está em `powerbi/`, no formato de projeto (`.pbip`): modelo e páginas são arquivos de
texto, e cada mudança aparece no histórico do Git.

### Páginas

**Visão geral**, no topo deste README: IPCA no mês, no ano e em 12 meses, Selic e impacto de cada
grupo.

**Categorias e regiões**: hierarquia de grupo a subitem, maiores impactos e IPCA por localidade.

![Página Categorias e regiões, com tabela por grupo, dez maiores impactos e IPCA por local](docs/imagens/categorias-regioes.png)

**Focus e juros**: IPCA contra a expectativa do Focus, surpresa do mês e juro real.

![Página Focus e juros, com IPCA e expectativa, surpresa do mês e juro real](docs/imagens/focus-juros.png)

### Como abrir

1. Abra `powerbi/inflacao-ipca.pbip` no Power BI Desktop.
2. Em **Transformar dados > Editar parâmetros**, ajuste `PastaDados` para o caminho completo de
   `data\bi` no seu computador.
3. Clique em **Atualizar**. Os dados não vão junto com o projeto, só a estrutura.

### Construção do modelo

Os cinco Parquet de `data/bi/` viram cinco tabelas. No Power BI entram mais duas: o calendário e
uma tabela que só guarda as medidas.

![Diagrama do modelo: três dimensões ligadas às tabelas de fatos](docs/imagens/modelo.png)

Os cinco relacionamentos são de um para muitos, da dimensão para a fato. O olho riscado marca o que
fica oculto para quem monta gráficos.

**`fato_ipca`**: uma linha por mês, local e categoria, só com códigos e números.

![Linhas da fato_ipca com códigos, variações e peso](docs/imagens/fato-ipca.png)

**`dim_categoria`**: dá nome aos códigos e guarda a hierarquia. A coluna `categoria` foi criada no
Power BI para diferenciar subitens com o mesmo nome.

![Linhas da dim_categoria com grupo, subgrupo, item e subitem](docs/imagens/dim-categoria.png)

**`dim_calendario`**: criada em DAX, um dia por linha, do primeiro ao último ano dos dados.

![Fórmula DAX da dim_calendario e as primeiras linhas](docs/imagens/dim-calendario.png)

### Medidas

O modelo tem 15 medidas. Os valores delas foram comparados
com cálculos feitos à parte no DuckDB, por mês, grupo, localidade e subitem.

- As medidas mostram o **último mês do período filtrado**, menos `IPCA acumulado no período` e
  `Erro médio do Focus`, que usam o período todo. Sem filtro de local, valem para o Brasil.
- `Peso` e `Impacto no mês` escolhem um só nível da hierarquia, para não contar em dobro.
- Use a coluna `categoria`, e não `nome`: cinco subitens, como cerveja e sorvete, existem dentro e
  fora do domicílio com o mesmo nome.
- O juro real é a Selic meta descontada do IPCA dos 12 meses anteriores, uma aproximação.

### Cores

O tema está em [`powerbi/tema-ipca.json`](powerbi/tema-ipca.json), com uma cor fixa por grupo:

| Grupo | Cor |
|---|---|
| Alimentação e bebidas | `#0b4f8a` (destaque) |
| Habitação | `#ee9e10` |
| Artigos de residência | `#af5f9e` |
| Vestuário | `#bfa1e5` |
| Transportes | `#971d08` |
| Saúde e cuidados pessoais | `#2eb88f` |
| Despesas pessoais | `#997c30` |
| Educação | `#2d8afc` |
| Comunicação | `#7334cf` |

As cores foram testadas em simulação de protanopia e deuteranopia, comparando todos os pares. Três
delas são claras sobre fundo branco; use rótulos de dados junto com a cor.
