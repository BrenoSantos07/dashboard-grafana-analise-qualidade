"""
Extrai work items do Azure Boards (via WIQL) e grava no Postgres
para o Grafana ler.

Classifica cada item pela tag do Azure DevOps: BUG, INCIDENTE ou
MELHORIA. Itens sem nenhuma dessas tags ficam como "sem_classificacao".

Comportamentos automáticos:
- Card na coluna de produção (ex: "Em Produção") → registra deploy automaticamente
- Card na coluna "Testado" (correção validada pelo QA) → grava `corrigido_em`
  na PRIMEIRA vez que isso é detectado. Usado para o tempo médio de correção:
  o `ClosedDate` do Azure não serve, pois também é preenchido quando o card é
  cancelado, não só quando é resolvido.
- Card na coluna de homologação (ex: "Homologado") → tratado como fechado nas
  métricas (é só fila de deploy, não conta como correção)

Os nomes das colunas são casados por trecho do texto (constantes COLUNA_* abaixo);
ajuste-os ao seu board.

Uso:
    1. Copie env.example para .env e preencha as variáveis
    2. pip install -r requirements.txt
    3. python extract_azure_devops.py
"""

import os
import base64
import requests
import psycopg2
from datetime import datetime, timezone

# --- Configuração (via variáveis de ambiente) ---
AZURE_ORG = os.environ["AZURE_ORG"]
AZURE_PROJECT = os.environ["AZURE_PROJECT"]
AZURE_PAT = os.environ["AZURE_PAT"]
AZURE_AREA_PATH = os.environ.get("AZURE_AREA_PATH", "").strip()  # opcional
DB_DSN = os.environ.get(
    "DB_DSN",
    "postgresql://grafana:grafana_password_troque_isso@localhost:5432/qa_metrics",
)

API_VERSION = "7.1"
AUTH_HEADER = {
    "Authorization": "Basic "
    + base64.b64encode(f":{AZURE_PAT}".encode()).decode(),
    "Content-Type": "application/json",
}

FIELDS = [
    "System.Id",
    "System.Title",
    "System.WorkItemType",
    "System.State",
    "System.Tags",
    "System.CreatedDate",
    "Microsoft.VSTS.Common.ClosedDate",
    "System.BoardColumn",
]

COLUNA_PRODUCAO = "produção"
# Qualquer coluna que contenha "homologa" é tratada como fechado (fila de deploy)
# Cobre variações como "Em Homologação" e "Homologado"
COLUNA_HOMOLOGACAO_PATTERN = "homologa"
# Marco real de "correção pronta" (testada e validada) — NÃO é deploy
COLUNA_QA_TESTADO_PATTERN = "testado"


def classificar_tipo(tags_raw: str) -> str:
    tags = {t.strip().upper() for t in tags_raw.split(";")} if tags_raw else set()
    if "INCIDENTE" in tags:
        return "incidente"
    if "BUG" in tags:
        return "bug"
    if "MELHORIA" in tags:
        return "melhoria"
    return "sem_classificacao"


def classificar_area(tags_raw: str) -> str:
    tags = {t.strip().upper() for t in tags_raw.split(";")} if tags_raw else set()
    if "FRONTEND" in tags:
        return "frontend"
    if "BACKEND" in tags:
        return "backend"
    if "ANDROID" in tags:
        return "android"
    if "IOS" in tags:
        return "ios"
    if "RPA" in tags:
        return "rpa"
    return "sem_area"


def buscar_ids_work_items() -> list[int]:
    url = f"https://dev.azure.com/{AZURE_ORG}/{AZURE_PROJECT}/_apis/wit/wiql?api-version={API_VERSION}"
    area_filtro = ""
    if AZURE_AREA_PATH:
        area_filtro = "[System.AreaPath] = '" + AZURE_AREA_PATH.replace("'", "''") + "' AND "
    query = {
        "query": (
            "SELECT [System.Id] FROM WorkItems "
            "WHERE " + area_filtro +
            "([System.Tags] Contains 'BUG' "
            "   OR [System.Tags] Contains 'INCIDENTE' "
            "   OR [System.Tags] Contains 'MELHORIA') "
            "ORDER BY [System.CreatedDate] DESC"
        )
    }
    resp = requests.post(url, headers=AUTH_HEADER, json=query)
    resp.raise_for_status()
    return [item["id"] for item in resp.json()["workItems"]]


def buscar_detalhes(ids: list[int]) -> list[dict]:
    detalhes = []
    for i in range(0, len(ids), 200):
        lote = ids[i : i + 200]
        url = (
            f"https://dev.azure.com/{AZURE_ORG}/_apis/wit/workitems"
            f"?ids={','.join(map(str, lote))}"
            f"&fields={','.join(FIELDS)}"
            f"&api-version={API_VERSION}"
        )
        resp = requests.get(url, headers=AUTH_HEADER)
        resp.raise_for_status()
        detalhes.extend(resp.json()["value"])
    return detalhes


def garantir_tabela(cur):
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS work_items (
            id INTEGER PRIMARY KEY,
            titulo TEXT NOT NULL,
            tipo TEXT NOT NULL,
            estado TEXT NOT NULL,
            criado_em TIMESTAMPTZ NOT NULL,
            fechado_em TIMESTAMPTZ,
            coluna_board TEXT,
            atualizado_em TIMESTAMPTZ NOT NULL DEFAULT now()
        );
        """
    )
    # Migração: adiciona coluna_board se tabela já existia sem ela
    cur.execute(
        "ALTER TABLE work_items ADD COLUMN IF NOT EXISTS coluna_board TEXT;"
    )
    # Migração: adiciona area (frontend/backend/android/ios) se tabela já existia sem ela
    cur.execute(
        "ALTER TABLE work_items ADD COLUMN IF NOT EXISTS area TEXT;"
    )
    # Migração: adiciona corrigido_em (data real da primeira vez na coluna "Testado")
    cur.execute(
        "ALTER TABLE work_items ADD COLUMN IF NOT EXISTS corrigido_em TIMESTAMPTZ;"
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS deploys (
            id SERIAL PRIMARY KEY,
            work_item_id INTEGER NOT NULL REFERENCES work_items(id),
            deploy_em TIMESTAMPTZ NOT NULL DEFAULT now(),
            observacao TEXT
        );
        """
    )
    # Migração: garante ON DELETE CASCADE na FK de deploys, senão a limpeza
    # de work_items que saíram do filtro (ex: perderam a tag) quebra quando
    # o card tem deploy registrado.
    cur.execute(
        "SELECT confdeltype FROM pg_constraint WHERE conname = 'deploys_work_item_id_fkey'"
    )
    row = cur.fetchone()
    if row and row[0] != "c":
        cur.execute("ALTER TABLE deploys DROP CONSTRAINT deploys_work_item_id_fkey")
        cur.execute(
            "ALTER TABLE deploys ADD CONSTRAINT deploys_work_item_id_fkey "
            "FOREIGN KEY (work_item_id) REFERENCES work_items(id) ON DELETE CASCADE"
        )


def salvar(cur, item: dict):
    fields = item["fields"]
    titulo = fields.get("System.Title", "")
    tags = fields.get("System.Tags", "") or ""
    coluna_board = fields.get("System.BoardColumn", "") or ""
    cur.execute(
        """
        INSERT INTO work_items (id, titulo, tipo, area, estado, criado_em, fechado_em, coluna_board, atualizado_em)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (id) DO UPDATE SET
            titulo = EXCLUDED.titulo,
            tipo = EXCLUDED.tipo,
            area = EXCLUDED.area,
            estado = EXCLUDED.estado,
            fechado_em = EXCLUDED.fechado_em,
            coluna_board = EXCLUDED.coluna_board,
            atualizado_em = EXCLUDED.atualizado_em;
        """,
        (
            item["id"],
            titulo,
            classificar_tipo(tags),
            classificar_area(tags),
            fields.get("System.State", ""),
            fields.get("System.CreatedDate"),
            fields.get("Microsoft.VSTS.Common.ClosedDate"),
            coluna_board,
            datetime.now(timezone.utc),
        ),
    )


def registrar_deploys_automaticos(cur, itens, ids_conhecidos):
    """Registra deploy automaticamente quando card entra na coluna de produção.

    Só considera cards que já existiam no banco antes deste sync: um card
    visto pela primeira vez (ex: acabou de ganhar tag) que já está em
    produção há tempos não tem deploy "hoje" de verdade — não dá pra saber
    a data real, então não registramos nada em vez de inventar uma data.

    Dedup é por card (já teve ALGUM deploy registrado, em qualquer data),
    não por dia — um card que fica parado em produção por vários dias não
    pode ganhar um deploy novo a cada sync só porque ainda não tem deploy
    "hoje".
    """
    for item in itens:
        wi_id = item["id"]
        if wi_id not in ids_conhecidos:
            continue
        coluna = (item["fields"].get("System.BoardColumn", "") or "").lower()
        if COLUNA_PRODUCAO not in coluna:
            continue
        # Só registra se o card nunca teve deploy registrado
        cur.execute(
            "SELECT 1 FROM deploys WHERE work_item_id = %s",
            (wi_id,),
        )
        if cur.fetchone():
            continue
        cur.execute(
            "INSERT INTO deploys (work_item_id, deploy_em, observacao) VALUES (%s, %s, %s)",
            (wi_id, datetime.now(timezone.utc), "Auto: entrou em produção"),
        )
        print(f"  Deploy auto-registrado: WI {wi_id} ({item['fields'].get('System.Title', '')[:50]})")


def registrar_correcao_automatica(cur, itens, ids_conhecidos):
    """Grava corrigido_em na primeira vez que o card é visto na coluna "Testado".

    Mesma lógica de registrar_deploys_automaticos: ignora cards novos no
    banco, pra não gravar "agora" como se fosse a data real de correção de
    um card que já estava testado há tempos.
    """
    for item in itens:
        wi_id = item["id"]
        if wi_id not in ids_conhecidos:
            continue
        coluna = (item["fields"].get("System.BoardColumn", "") or "").lower()
        if COLUNA_QA_TESTADO_PATTERN not in coluna:
            continue
        cur.execute(
            "UPDATE work_items SET corrigido_em = %s WHERE id = %s AND corrigido_em IS NULL",
            (datetime.now(timezone.utc), wi_id),
        )


def main():
    print("Buscando IDs no Azure Boards...")
    ids = buscar_ids_work_items()
    print(f"{len(ids)} work items encontrados.")

    if not ids:
        return

    print("Buscando detalhes...")
    itens = buscar_detalhes(ids)

    print("Gravando no Postgres...")
    ids_atuais = [item["id"] for item in itens]
    conn = psycopg2.connect(DB_DSN)
    try:
        with conn:
            with conn.cursor() as cur:
                garantir_tabela(cur)
                cur.execute("SELECT id FROM work_items")
                ids_conhecidos = {row[0] for row in cur.fetchall()}
                for item in itens:
                    salvar(cur, item)
                registrar_deploys_automaticos(cur, itens, ids_conhecidos)
                registrar_correcao_automatica(cur, itens, ids_conhecidos)
                # Remove itens que não fazem mais parte do filtro atual
                if ids_atuais:
                    cur.execute(
                        "DELETE FROM work_items WHERE id != ALL(%s)",
                        (ids_atuais,)
                    )
    finally:
        conn.close()

    print(f"Concluído: {len(itens)} itens sincronizados.")


if __name__ == "__main__":
    main()
