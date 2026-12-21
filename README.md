# Dashboard Grafana para Análise de Qualidade

Pipeline que extrai bugs, incidentes e melhorias de um board no **Azure Boards**, grava os dados em um **PostgreSQL** e alimenta um **dashboard no Grafana** com métricas de qualidade em tempo quase real — sem nenhuma intervenção manual além de mover o card no board.

Este repositório é uma versão genérica/portfólio de um projeto que rodou em produção monitorando o board de QA de uma equipe real. Nomes de organização, projeto e URLs foram removidos; a arquitetura e o código de extração/automação são os mesmos.

![Dashboard de qualidade no Grafana: KPIs de bugs, incidentes e melhorias abertos, distribuição por tipo e novos cards por mês](docs/dashboard.png)

*Exemplo do dashboard gerado pelo pipeline (valores agregados, sem dados identificáveis).*

---

## Sumário

- [O problema](#o-problema)
- [Arquitetura](#arquitetura)
- [A API do Azure DevOps](#a-api-do-azure-devops)
- [Lógica de classificação e automação](#lógica-de-classificação-e-automação)
- [Banco de dados](#banco-de-dados)
- [Painéis do dashboard](#painéis-do-dashboard)
- [Variáveis de ambiente](#variáveis-de-ambiente)
- [Executar localmente](#executar-localmente)
- [Decisões técnicas](#decisões-técnicas)
- [Caminho de migração para Azure](#caminho-de-migração-para-azure)

---

## O problema

Times de QA e engenharia costumam acompanhar bugs e incidentes olhando manualmente o board do Azure DevOps — sem histórico, sem tendência ao longo do tempo, e sem visibilidade fácil para gestores que não entram no board todo dia.

Este projeto resolve isso com um pipeline de extração que roda sozinho a cada 5 minutos, transformando o estado do board em métricas versionadas no tempo (quantos bugs abertos, tempo médio até resolver, quando cada item foi para produção) e expostas em um dashboard.

---

## Arquitetura

```
Azure Boards  →  GitHub Actions (cron 5 min)  →  PostgreSQL (Neon.tech)  →  Grafana Cloud
   (leitura)       extract_azure_devops.py         work_items / deploys       Dashboard
```

| Componente | Tecnologia | Papel |
|---|---|---|
| Extração de dados | Python + Azure DevOps REST API v7.1 | Consulta o board e normaliza os dados |
| Agendamento | GitHub Actions (`*/5 * * * *`) | Roda o script periodicamente sem servidor dedicado |
| Banco | PostgreSQL (Neon.tech serverless) | Guarda o estado atual + histórico de deploys |
| Dashboard | Grafana Cloud | Painéis com SQL direto nas tabelas |
| Segredos | GitHub Secrets | PAT e connection string nunca ficam no código |

> **Restrição de segurança:** o script é **somente leitura** no Azure DevOps. O Personal Access Token usado tem escopo apenas de consulta (WIQL / work items) e o código nunca cria, edita ou exclui work items.

---

## A API do Azure DevOps

A extração usa a [Azure DevOps REST API](https://learn.microsoft.com/azure/devops/integrate/) diretamente via `requests`, sem SDK — o volume de chamadas é pequeno (poucas dezenas de work items a cada 5 minutos) e a superfície da API usada é enxuta o suficiente para não valer a dependência extra.

Duas chamadas por ciclo de sync:

**1. WIQL (Work Item Query Language)** — busca só os IDs que interessam:

```sql
SELECT [System.Id] FROM WorkItems
WHERE [System.AreaPath] = '<area path configurada>'
AND ([System.Tags] Contains 'BUG'
   OR [System.Tags] Contains 'INCIDENTE'
   OR [System.Tags] Contains 'MELHORIA')
ORDER BY [System.CreatedDate] DESC
```

WIQL é basicamente "SQL para work items" — permite filtrar por area path e tags sem trazer o board inteiro.

**2. Batch de detalhes** — com os IDs em mãos, busca os campos relevantes (`System.Title`, `System.State`, `System.Tags`, `System.CreatedDate`, `Microsoft.VSTS.Common.ClosedDate`, `System.BoardColumn`) em lotes de até 200 IDs por chamada, respeitando o limite da API.

Autenticação é HTTP Basic com o PAT como senha (usuário vazio), codificado em base64 no header `Authorization` — é o padrão que o Azure DevOps espera para PATs:

```python
AUTH_HEADER = {
    "Authorization": "Basic " + base64.b64encode(f":{AZURE_PAT}".encode()).decode(),
}
```

O campo-chave para toda a automação é `System.BoardColumn`: é o nome da coluna visual onde o card está posicionado no board (ex: "Em Homologação", "Em Produção"), e é isso que o script usa para inferir o status sem precisar de nenhuma ação manual do time.

---

## Lógica de classificação e automação

Cada work item é classificado pelas **tags** do Azure DevOps:

| Tag no Azure | Tipo no dashboard |
|---|---|
| `BUG` | Bug |
| `INCIDENTE` | Incidente |
| `MELHORIA` | Melhoria |
| (sem nenhuma dessas) | Ignorado — não entra no dashboard |

Uma segunda tag opcional define a **área** do card: `FRONTEND`, `BACKEND`, `ANDROID`, `IOS` ou `RPA` (sem nenhuma delas, `sem_area`).

E o **status** é inferido pela coluna do board (`System.BoardColumn`), sem nenhuma ação manual além de mover o card:

| Coluna do board contém | O que acontece |
|---|---|
| `"testado"` | QA validou a correção: grava `corrigido_em` (a primeira vez que é visto) |
| `"homologa"` | Card tratado como **fechado** nas métricas (fila de deploy) |
| `"produção"` | **Deploy registrado automaticamente** na tabela `deploys`, uma vez por card |
| Qualquer outra coluna ativa | Card contado nos KPIs de "abertos" |
| Card removido do filtro (sem tag / fora do board) | Removido do banco no próximo sync |

O casamento é por substring (`LIKE '%homologa%'`), não por nome exato de coluna — assim o script tolera pequenas variações de nome de coluna no board (`"Em Homologação"`, `"Homologado"`, etc.) sem precisar de configuração extra.

A cada execução, o script também faz uma limpeza: work items que saíram do filtro WIQL (tag removida, item excluído, etc.) são deletados da tabela `work_items`, mantendo o banco sempre espelhando o estado atual do board.

---

## Banco de dados

Schema criado automaticamente (`CREATE TABLE IF NOT EXISTS`) na primeira execução — não há migrations separadas, o próprio script de sync é idempotente.

### `work_items`

| Coluna | Tipo | Descrição |
|---|---|---|
| `id` | INTEGER PK | ID do work item no Azure (mesmo ID do board) |
| `titulo` | TEXT | Título do card |
| `tipo` | TEXT | `bug`, `incidente`, `melhoria` ou `sem_classificacao` |
| `area` | TEXT | `frontend`, `backend`, `android`, `ios`, `rpa` ou `sem_area` (pela tag) |
| `estado` | TEXT | Estado nativo do Azure (`Active`, `New`, `Closed`, etc.) |
| `criado_em` | TIMESTAMPTZ | Data de criação no Azure |
| `fechado_em` | TIMESTAMPTZ | Data de fechamento no Azure (se houver) |
| `coluna_board` | TEXT | Coluna visual do board no momento do último sync |
| `corrigido_em` | TIMESTAMPTZ | Quando o card foi visto pela primeira vez na coluna de teste validado |
| `atualizado_em` | TIMESTAMPTZ | Timestamp do último sync que tocou esse registro |

Upsert via `INSERT ... ON CONFLICT (id) DO UPDATE` — cada sync atualiza o item existente em vez de duplicar.

### `deploys`

| Coluna | Tipo | Descrição |
|---|---|---|
| `id` | SERIAL PK | ID interno do registro de deploy |
| `work_item_id` | INTEGER FK → `work_items.id` (`ON DELETE CASCADE`) | Qual card foi para produção |
| `deploy_em` | TIMESTAMPTZ | Data/hora do deploy |
| `observacao` | TEXT | Automático (`"Auto: entrou em produção"`) ou manual, via `registrar_deploy.py` |

Separar `deploys` de `work_items` permite, em teoria, múltiplos deploys por card ao longo do tempo (retrabalho, reabertura) sem perder o histórico — mesmo que o caso comum seja um deploy só.

---

## Painéis do dashboard

Todos os painéis consultam as tabelas diretamente via SQL no datasource PostgreSQL do Grafana — sem camada intermediária de API.

| Painel | Descrição |
|---|---|
| Bugs / Incidentes / Melhorias Abertos | KPIs em tempo quase real por tipo |
| Total Abertos | Soma dos três tipos |
| Tempo médio para fechar | Média de dias entre a criação e a validação pelo QA (`corrigido_em`) |
| Distribuição dos cards abertos | Pizza com proporção por tipo |
| Novos cards por mês | Volume de cards criados por tipo em cada mês |
| Cards fechados | Lista: ID, título, tipo, data de criação, data em que foi corrigido |
| Deploys realizados | Lista: ID, título, tipo, data de deploy |

---

## Variáveis de ambiente

| Variável | Descrição |
|---|---|
| `AZURE_ORG` | Nome da organização no Azure DevOps |
| `AZURE_PROJECT` | Nome do projeto |
| `AZURE_AREA_PATH` | Area path do board a monitorar (ex: `Projeto\Area\Subarea`) |
| `AZURE_PAT` | Personal Access Token — permissão somente leitura em Work Items |
| `DB_DSN` | Connection string do PostgreSQL |

No GitHub Actions, configurar como **Secrets** (`Settings → Secrets and variables → Actions`). Para rodar local, copiar `env.example` para `.env` e preencher.

---

## Executar localmente

```bash
# Subir Postgres + Grafana localmente (alternativa ao Neon/Grafana Cloud)
docker compose up -d

# Instalar dependências
pip install -r requirements.txt

# Copiar e preencher variáveis
cp env.example .env

# Rodar sync manualmente
python extract_azure_devops.py

# Corrigir datas de cards antigos pelo histórico do Azure (somente leitura)
python backfill_datas_reais.py

# Registrar deploy manualmente (quando o board não refletir automaticamente)
python registrar_deploy.py --id 4045
python registrar_deploy.py --id 4045 --data 2026-08-05
python registrar_deploy.py --listar
```

Em produção, `sync.sh` + cron (ou o workflow `.github/workflows/sync.yml`) substitui a execução manual, rodando a cada 5 minutos. Neste repositório o workflow está configurado apenas com `workflow_dispatch` (execução manual); para reativar o agendamento, adicione `schedule: - cron: '*/5 * * * *'` no bloco `on:`.

---

## Decisões técnicas

- **WIQL em vez de trazer o board inteiro** — filtrar por area path + tags direto na query evita paginar work items irrelevantes e mantém o sync rápido mesmo em boards grandes.
- **Status inferido pela coluna do board, não por campo dedicado** — evita pedir ao time para preencher um campo extra; o board já é a fonte da verdade, o script só observa.
- **Upsert idempotente em vez de append-only** — como o board muda de estado (card volta de coluna, tag é removida), gravar por `ON CONFLICT DO UPDATE` mantém o banco consistente com o estado atual sem precisar de lógica de reconciliação separada.
- **GitHub Actions em vez de um servidor dedicado** — para o volume de dados (um sync a cada 5 min, poucas dezenas de work items), um cron serverless é mais barato e sem manutenção que manter um worker rodando.
- **Deploys em tabela separada** — desacopla "o card existe e está em tal coluna" de "o card foi implantado em produção", permitindo histórico de deploys sem sobrescrever o estado do work item.
- **Datas reais pelo histórico, não pela data do sync** — quando um lote de cards antigos ganha tag, o sync os vê "pela primeira vez" e, sem cuidado, gravaria "hoje" como data de deploy/correção, distorcendo o tempo médio. Por isso o sync só registra transições de cards que já existiam no banco, e `backfill_datas_reais.py` recupera a data verdadeira pela API de revisões (`/workitems/{id}/updates`), sem escrever nada no Azure.
- **Marco de "corrigido" definido pelo fluxo do time, não pelo nome da coluna** — o `ClosedDate` do Azure também é preenchido em cancelamentos, e "homologação" costuma ser só fila de deploy. Usar a coluna em que o QA valida a correção dá uma métrica de tempo de correção que reflete o trabalho real.

---

## Caminho de migração para Azure

A stack atual usa serviços externos (Neon, Grafana Cloud, GitHub Actions) para validar o projeto rapidamente sem depender de infra interna. A mesma arquitetura migra para o ecossistema Azure sem reescrever o código de extração:

```
Azure Boards
     │  REST API v7.1 (somente leitura)
     ▼
Azure Functions — Timer Trigger (*/5 * * * *)
     │  extract_azure_devops.py (sem alteração)
     ▼
Azure Database for PostgreSQL (Flexible Server)
     │  datasource
     ▼
Azure Managed Grafana
     │  acesso via Azure Active Directory
     ▼
Gestores / Time de QA
```

| Peça atual | Equivalente Azure |
|---|---|
| GitHub Actions (cron) | Azure Functions Timer Trigger |
| Neon.tech PostgreSQL | Azure Database for PostgreSQL |
| Grafana Cloud | Azure Managed Grafana |
| GitHub Secrets | Azure Key Vault |

Passos: provisionar a Function com `extract_azure_devops.py` como entry point → criar o banco e deixar o script rodar uma vez para gerar o schema (migrar dados existentes com `pg_dump`/`pg_restore` se necessário) → mover PAT e connection string para o Key Vault → criar o workspace do Managed Grafana e importar o JSON do dashboard exportado do Grafana Cloud → desligar os serviços externos.
