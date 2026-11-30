"""SCC Serra Ads — servidor mínimo (Flask).

Serve o portal do anunciante (arquivo único) e guarda as pré-propostas
enviadas em Postgres, para a fila do executivo valer entre aparelhos.

Endpoints:
  GET  /                    portal
  GET  /saude               healthcheck JSON
  GET  /api/prepropostas    fila (mais recentes primeiro)
  POST /api/prepropostas    grava uma pré-proposta enviada
  GET  /api/preproposta/<id> uma pré-proposta
"""

import json
import os
import re
import unicodedata

from flask import Flask, Response, jsonify, request

app = Flask(__name__)

HTML_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "scc-serra-ads.html")
DATABASE_URL = os.environ.get("DATABASE_URL", "")
# schema dedicado: este app divide o Postgres com outros serviços do projeto
SCHEMA = os.environ.get("PGSCHEMA", "ads")


# ---------------------------------------------------------------- banco
def conectar():
    import psycopg2

    url = DATABASE_URL
    if not url:
        raise RuntimeError("DATABASE_URL ausente")
    con = psycopg2.connect(url, connect_timeout=8)
    with con.cursor() as cur:
        cur.execute("SET search_path TO %s, public" % SCHEMA)
        con.commit()
    return con


def garantir_schema():
    """Cria tabela e roda as migrações que faltam, sem travar o boot."""
    if not DATABASE_URL:
        return False
    try:
        with conectar() as con, con.cursor() as cur:
            cur.execute("CREATE SCHEMA IF NOT EXISTS %s" % SCHEMA)
            con.commit()
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS preproposta (
                    id              TEXT PRIMARY KEY,
                    criado_em       TIMESTAMPTZ NOT NULL DEFAULT now(),
                    status          TEXT NOT NULL DEFAULT 'nova',
                    nome_negocio    TEXT NOT NULL,
                    cidade          TEXT,
                    segmento        TEXT,
                    objetivo        TEXT,
                    abrangencia     TEXT,
                    verba_mensal    NUMERIC(12,2) NOT NULL DEFAULT 0,
                    prazo_meses     INTEGER NOT NULL DEFAULT 1,
                    contato_nome    TEXT,
                    contato_whatsapp TEXT,
                    contato_email   TEXT,
                    alcance         BIGINT,
                    impressoes      BIGINT,
                    frequencia      NUMERIC(8,2),
                    cpm             NUMERIC(10,2),
                    payload         JSONB NOT NULL
                )
                """
            )
            cur.execute("CREATE INDEX IF NOT EXISTS ix_preproposta_criado ON preproposta (criado_em DESC)")
            cur.execute("CREATE INDEX IF NOT EXISTS ix_preproposta_status ON preproposta (status)")
            con.commit()
        return True
    except Exception as exc:  # noqa: BLE001
        app.logger.warning("banco indisponivel no boot: %s", exc)
        return False


DB_OK = garantir_schema()


def db_pronto():
    return bool(DATABASE_URL) and DB_OK


# ---------------------------------------------------------------- helpers
def _slug(v):
    v = unicodedata.normalize("NFKD", str(v or "")).encode("ascii", "ignore").decode()
    return re.sub(r"[^A-Za-z0-9_-]+", "-", v).strip("-")[:60] or "lead"


def _linha_para_dict(row):
    return {
        "id": row[0],
        "criado_em": row[1].isoformat() if row[1] else None,
        "status": row[2],
        "nome_negocio": row[3],
        "cidade": row[4],
        "segmento": row[5],
        "objetivo": row[6],
        "abrangencia": row[7],
        "verba_mensal": float(row[8] or 0),
        "prazo_meses": row[9],
        "contato": {"nome": row[10], "whatsapp": row[11], "email": row[12]},
        "kpis": {
            "alcance": row[13],
            "impressoes": row[14],
            "frequencia": float(row[15]) if row[15] is not None else None,
            "cpm": float(row[16]) if row[16] is not None else None,
        },
        "payload": row[17],
    }


COLS = (
    "id,criado_em,status,nome_negocio,cidade,segmento,objetivo,abrangencia,"
    "verba_mensal,prazo_meses,contato_nome,contato_whatsapp,contato_email,"
    "alcance,impressoes,frequencia,cpm,payload"
)


# ---------------------------------------------------------------- rotas
@app.after_request
def cabecalhos(resp):
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    return resp


@app.route("/")
def home():
    try:
        with open(HTML_PATH, encoding="utf-8") as f:
            html = f.read()
    except OSError:
        return "portal indisponivel", 500
    resp = Response(html, mimetype="text/html; charset=utf-8")
    resp.headers["Cache-Control"] = "no-cache, max-age=0"
    return resp


@app.route("/saude")
def saude():
    return jsonify({"ok": True, "servico": "scc-serra-ads", "banco": db_pronto(), "schema": SCHEMA})


@app.route("/api/prepropostas", methods=["GET"])
def listar():
    if not db_pronto():
        return jsonify({"ok": False, "erro": "banco indisponivel", "itens": []}), 200
    try:
        with conectar() as con, con.cursor() as cur:
            cur.execute(f"SELECT {COLS} FROM preproposta ORDER BY criado_em DESC LIMIT 200")
            itens = [_linha_para_dict(r) for r in cur.fetchall()]
        return jsonify({"ok": True, "itens": itens})
    except Exception as exc:  # noqa: BLE001
        app.logger.exception("erro ao listar")
        return jsonify({"ok": False, "erro": str(exc), "itens": []}), 500


@app.route("/api/prepropostas", methods=["POST"])
def criar():
    corpo = request.get_json(silent=True) or {}
    if not corpo.get("id_preproposta"):
        return jsonify({"ok": False, "erro": "id_preproposta obrigatorio"}), 400
    if not db_pronto():
        return jsonify({"ok": False, "erro": "banco indisponivel"}), 503

    an = corpo.get("anunciante") or {}
    bf = corpo.get("briefing") or {}
    pp = corpo.get("preproposta") or {}
    kp = pp.get("kpis") or {}
    ct = an.get("contato") or {}

    try:
        with conectar() as con, con.cursor() as cur:
            cur.execute(
                """
                INSERT INTO preproposta
                  (id,nome_negocio,cidade,segmento,objetivo,abrangencia,verba_mensal,prazo_meses,
                   contato_nome,contato_whatsapp,contato_email,alcance,impressoes,frequencia,cpm,payload,status)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (id) DO UPDATE SET
                   status = preproposta.status
                RETURNING id
                """,
                (
                    corpo["id_preproposta"],
                    (an.get("nome_negocio") or "")[:200],
                    (an.get("cidade") or "")[:120],
                    an.get("segmento"),
                    bf.get("objetivo"),
                    bf.get("abrangencia"),
                    bf.get("verba_mensal") or pp.get("investimento_mensal") or 0,
                    bf.get("prazo_meses") or 1,
                    (ct.get("nome") or "")[:160],
                    (ct.get("whatsapp") or "")[:40],
                    (ct.get("email") or "")[:160],
                    kp.get("alcance"),
                    kp.get("impressoes"),
                    kp.get("frequencia"),
                    kp.get("cpm"),
                    json.dumps(corpo, ensure_ascii=False),
                    corpo.get("status") or "nova",
                ),
            )
            novo = cur.fetchone()
            con.commit()
        return jsonify({"ok": True, "id": corpo["id_preproposta"], "duplicada": novo is None}), 201
    except Exception as exc:  # noqa: BLE001
        app.logger.exception("erro ao gravar")
        return jsonify({"ok": False, "erro": str(exc)}), 500


@app.route("/api/preproposta/<pid>", methods=["GET"])
def obter(pid):
    if not db_pronto():
        return jsonify({"ok": False, "erro": "banco indisponivel"}), 503
    try:
        with conectar() as con, con.cursor() as cur:
            cur.execute(f"SELECT {COLS} FROM preproposta WHERE id = %s", (pid,))
            row = cur.fetchone()
        if not row:
            return jsonify({"ok": False, "erro": "nao encontrada"}), 404
        return jsonify({"ok": True, "item": _linha_para_dict(row)})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "erro": str(exc)}), 500


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8080")))
