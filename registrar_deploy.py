"""
Registra a data de deploy de um work item no banco.

Uso:
    python registrar_deploy.py --id 4045
    python registrar_deploy.py --id 4045 --data 2026-08-05
    python registrar_deploy.py --id 4045 --data "2026-08-05 14:30" --obs "Release v2.3.1"
    python registrar_deploy.py --listar
"""

import argparse
import os
import sys
from datetime import datetime, timezone

import psycopg2
from dotenv import load_dotenv

load_dotenv()

DB_DSN = os.environ.get(
    "DB_DSN",
    "postgresql://grafana:grafana_password_troque_isso@localhost:5432/qa_metrics",
)


def listar(conn):
    with conn.cursor() as cur:
        cur.execute("""
            SELECT d.id, d.work_item_id, wi.titulo, d.deploy_em, d.observacao
            FROM deploys d
            JOIN work_items wi ON wi.id = d.work_item_id
            ORDER BY d.deploy_em DESC
            LIMIT 50
        """)
        rows = cur.fetchall()
    if not rows:
        print("Nenhum deploy registrado ainda.")
        return
    print(f"{'ID':>4}  {'WI':>5}  {'Deploy em':<20}  {'Obs':<30}  Título")
    print("-" * 90)
    for row in rows:
        d_id, wi_id, titulo, deploy_em, obs = row
        print(f"{d_id:>4}  {wi_id:>5}  {str(deploy_em)[:19]:<20}  {(obs or ''):<30}  {titulo[:50]}")


def registrar(conn, work_item_id: int, deploy_em: datetime, obs: str | None):
    with conn.cursor() as cur:
        cur.execute("SELECT titulo FROM work_items WHERE id = %s", (work_item_id,))
        row = cur.fetchone()
        if not row:
            print(f"Erro: work item {work_item_id} não encontrado no banco.")
            sys.exit(1)
        titulo = row[0]

        cur.execute(
            """
            INSERT INTO deploys (work_item_id, deploy_em, observacao)
            VALUES (%s, %s, %s)
            RETURNING id
            """,
            (work_item_id, deploy_em, obs),
        )
        deploy_id = cur.fetchone()[0]
    conn.commit()
    print(f"Deploy registrado (id={deploy_id}) para WI {work_item_id}: {titulo[:60]}")
    print(f"  Data de deploy: {deploy_em.strftime('%Y-%m-%d %H:%M')}")
    if obs:
        print(f"  Observação: {obs}")


def parse_data(valor: str) -> datetime:
    formatos = ["%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"]
    for fmt in formatos:
        try:
            return datetime.strptime(valor, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    print(f"Erro: data inválida '{valor}'. Use o formato YYYY-MM-DD ou 'YYYY-MM-DD HH:MM'.")
    sys.exit(1)


def main():
    parser = argparse.ArgumentParser(description="Registra data de deploy de um work item.")
    parser.add_argument("--id", type=int, help="ID do work item no Azure Boards")
    parser.add_argument("--data", type=str, help="Data do deploy (padrão: agora). Ex: 2026-08-05 ou '2026-08-05 14:30'")
    parser.add_argument("--obs", type=str, help="Observação opcional (ex: 'Release v2.3.1')")
    parser.add_argument("--listar", action="store_true", help="Lista os últimos 50 deploys registrados")
    args = parser.parse_args()

    if not args.listar and not args.id:
        parser.print_help()
        sys.exit(1)

    conn = psycopg2.connect(DB_DSN)
    try:
        if args.listar:
            listar(conn)
        else:
            deploy_em = parse_data(args.data) if args.data else datetime.now(timezone.utc)
            registrar(conn, args.id, deploy_em, args.obs)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
