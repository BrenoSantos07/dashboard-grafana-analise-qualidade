"""
Busca no histórico do Azure Boards a data REAL da primeira vez que cada
work item foi marcado "Testado" (correção validada) e entrou em
produção, e corrige work_items / deploys com essas datas (em vez da data
"hoje" que o sync normal grava na primeira vez que vê um card já antigo).

Rodar uma vez após tagear um lote grande de cards antigos. O sync
automático (extract_azure_devops.py, agendado) continua cuidando das
transições novas dali pra frente sozinho — este script é só pra
histórico.

Não sobrescreve `corrigido_em` já preenchido (ex: corrigido manualmente
depois de conferir com o time) — só preenche o que ainda está vazio.

Uso:
    python backfill_datas_reais.py
"""

import os
import base64
import time
import requests
import psycopg2

AZURE_ORG = os.environ["AZURE_ORG"]
AZURE_PAT = os.environ["AZURE_PAT"]
DB_DSN = os.environ.get(
    "DB_DSN",
    "postgresql://grafana:grafana_password_troque_isso@localhost:5432/qa_metrics",
)

API_VERSION = "7.1"
AUTH_HEADER = {
    "Authorization": "Basic "
    + base64.b64encode(f":{AZURE_PAT}".encode()).decode(),
}

COLUNA_PRODUCAO = "produção"
COLUNA_QA_TESTADO_PATTERN = "testado"


def buscar_historico_coluna(wi_id: int) -> list[tuple[str, str]]:
    """Retorna [(data_revisao, novo_valor_coluna), ...] em ordem cronológica."""
    url = f"https://dev.azure.com/{AZURE_ORG}/_apis/wit/workitems/{wi_id}/updates?api-version={API_VERSION}"
    eventos = []
    while url:
        resp = requests.get(url, headers=AUTH_HEADER)
        resp.raise_for_status()
        data = resp.json()
        for u in data.get("value", []):
            campo = u.get("fields", {}).get("System.BoardColumn")
            if campo and "newValue" in campo:
                data_real = u["fields"].get("System.ChangedDate", {}).get("newValue") or u["revisedDate"]
                eventos.append((data_real, campo["newValue"]))
        url = data.get("_links", {}).get("nextPage", {}).get("href")
    return eventos


def primeira_data(eventos: list[tuple[str, str]], padrao: str) -> str | None:
    for data, valor in eventos:
        if padrao in valor.lower():
            return data
    return None


def main():
    conn = psycopg2.connect(DB_DSN)
    cur = conn.cursor()
    cur.execute("SELECT id, titulo FROM work_items ORDER BY id")
    itens = cur.fetchall()
    print(f"Verificando histórico de {len(itens)} work items...")

    corrigidos, deployados = 0, 0
    for wi_id, titulo in itens:
        eventos = buscar_historico_coluna(wi_id)

        data_correcao = primeira_data(eventos, COLUNA_QA_TESTADO_PATTERN)
        if data_correcao:
            cur.execute(
                "UPDATE work_items SET corrigido_em = %s WHERE id = %s AND corrigido_em IS NULL",
                (data_correcao, wi_id),
            )
            if cur.rowcount:
                corrigidos += 1

        data_producao = primeira_data(eventos, COLUNA_PRODUCAO)
        if data_producao:
            cur.execute(
                "SELECT 1 FROM deploys WHERE work_item_id = %s", (wi_id,)
            )
            if not cur.fetchone():
                cur.execute(
                    "INSERT INTO deploys (work_item_id, deploy_em) VALUES (%s, %s)",
                    (wi_id, data_producao),
                )
                deployados += 1

        time.sleep(0.05)  # não martelar a API

    conn.commit()
    print(f"Concluído: {corrigidos} datas de correção preenchidas, {deployados} deploys com data real registrados.")


if __name__ == "__main__":
    main()
