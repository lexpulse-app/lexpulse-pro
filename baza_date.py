"""
Errata — stratul de acces la baza de date (Faza 2).

Principii:
  * O singură sursă de conexiuni: pool thread-safe (psycopg2), fără fallback pe SQLite.
    Dacă DATABASE_URL lipsește, aplicația se oprește („fail closed”).
  * Izolare pe cabinet: orice operație pe date ale unui cabinet rulează în
    `tranzactie(companie_id)`, care setează `app.companie_id` doar pentru acea tranzacție.
    Politicile RLS din Postgres (migrarea 001) blochează orice acces în afara cabinetului.
  * Zero DDL la runtime: schema se modifică doar prin fișierele din /migrations.
"""

import os
import re
import json
import time
import threading
import contextlib
from datetime import datetime, timedelta

import psycopg2
import psycopg2.pool
import psycopg2.errors

try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass


# ---------------------------------------------------------------------------
# Configurare
# ---------------------------------------------------------------------------

def _get_secret(key: str, default: str = "") -> str:
    val = os.getenv(key, "").strip()
    if not val:
        try:
            import streamlit as st
            val = str(st.secrets.get(key, "")).strip()
        except Exception:
            val = ""
    return val or default


def _db_url() -> str:
    url = _get_secret("DATABASE_URL")
    if url.startswith("Postgresql://"):
        url = "postgresql://" + url[len("Postgresql://"):]
    if not url:
        raise RuntimeError(
            "DATABASE_URL lipsește. Aplicația nu pornește fără baza de date de producție "
            "(nu mai există fallback pe SQLite)."
        )
    return url


RE_NUMAR_DOSAR = re.compile(r"^\d{1,7}/\d{1,4}/\d{4}(?:/[A-Za-z0-9*]{1,8})*\*?$")
RE_EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,253}\.[A-Za-z]{2,24}$")

PLANURI_VALIDE = {"trial", "starter", "pro", "enterprise", "expirat"}


def normalizeaza_email(email: str) -> str:
    return (email or "").strip().lower()


def email_valid(email: str) -> bool:
    return bool(RE_EMAIL.match(normalizeaza_email(email)))


def normalizeaza_numar_dosar(numar: str) -> str:
    return re.sub(r"\s+", "", str(numar or ""))


def numar_dosar_valid(numar: str) -> bool:
    return bool(RE_NUMAR_DOSAR.match(normalizeaza_numar_dosar(numar)))


def parseaza_data_ro(text):
    """'19.11.2026' / '19/11/2026' / '2026-11-19' → date, altfel None."""
    if not text:
        return None
    s = str(text).strip()
    if s.lower() in ("null", "none", "nan", "-", "fără termen stabilit"):
        return None
    m = re.search(r"\b(\d{1,2})[./-](\d{1,2})[./-](\d{4})\b", s)
    try:
        if m:
            return datetime(int(m.group(3)), int(m.group(2)), int(m.group(1))).date()
        m = re.search(r"\b(\d{4})-(\d{2})-(\d{2})\b", s)
        if m:
            return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))).date()
    except ValueError:
        return None
    return None


# ---------------------------------------------------------------------------
# Pool de conexiuni
# ---------------------------------------------------------------------------

_POOL = None
_POOL_LOCK = threading.Lock()
_ULTIMA_FOLOSIRE = {}          # id(conn) -> timestamp, pentru ping după inactivitate
_PING_DUPA_SECUNDE = 45


def _pool():
    global _POOL
    if _POOL is None:
        with _POOL_LOCK:
            if _POOL is None:
                _POOL = psycopg2.pool.ThreadedConnectionPool(
                    minconn=1,
                    maxconn=int(_get_secret("DB_POOL_MAX", "8")),
                    dsn=_db_url(),
                    connect_timeout=10,
                    application_name="errata",
                    keepalives=1,
                    keepalives_idle=30,
                    keepalives_interval=10,
                    keepalives_count=3,
                )
    return _POOL


def _conexiune_sanatoasa(conn) -> bool:
    if conn.closed:
        return False
    ultima = _ULTIMA_FOLOSIRE.get(id(conn), 0)
    if time.time() - ultima < _PING_DUPA_SECUNDE:
        return True
    try:
        with conn.cursor() as c:
            c.execute("select 1")
        conn.rollback()
        return True
    except Exception:
        return False


@contextlib.contextmanager
def _conexiune():
    pool = _pool()
    conn = pool.getconn()
    if not _conexiune_sanatoasa(conn):
        pool.putconn(conn, close=True)
        conn = pool.getconn()
    stricata = False
    try:
        yield conn
    except (psycopg2.OperationalError, psycopg2.InterfaceError):
        stricata = True
        raise
    finally:
        _ULTIMA_FOLOSIRE[id(conn)] = time.time()
        if not stricata and not conn.closed:
            try:
                conn.rollback()  # nu lăsăm tranzacții deschise în pool
            except Exception:
                stricata = True
        pool.putconn(conn, close=stricata or bool(conn.closed))


@contextlib.contextmanager
def tranzactie(companie_id=None):
    """
    Deschide o tranzacție. Cu `companie_id`, toate interogările sunt limitate
    (prin RLS) la datele acelui cabinet. Fără `companie_id`, tabelele cabinetelor
    par goale — se pot folosi doar funcțiile SECURITY DEFINER.
    """
    with _conexiune() as conn:
        try:
            with conn.cursor() as cur:
                if companie_id is not None:
                    cur.execute(
                        "select set_config('app.companie_id', %s, true)",
                        (str(int(companie_id)),),
                    )
                yield cur
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def interogare(companie_id, sql, params=()):
    """Rulează un SELECT în contextul cabinetului; întoarce (coloane, rânduri)."""
    with tranzactie(companie_id) as cur:
        cur.execute(sql, params)
        rows = cur.fetchall()
        cols = [d[0] for d in cur.description] if cur.description else []
    return cols, rows


# ---------------------------------------------------------------------------
# Funcții de dinaintea identificării cabinetului (SECURITY DEFINER)
# ---------------------------------------------------------------------------

def sesiune_valida(token_hash: str):
    with tranzactie() as cur:
        cur.execute("select public.errata_sesiune_valida(%s)", (token_hash,))
        row = cur.fetchone()
    return row[0] if row and row[0] else None


def companie_dupa_auth(auth_user_id: str):
    with tranzactie() as cur:
        cur.execute("select public.errata_companie_dupa_auth(%s::uuid)", (str(auth_user_id),))
        row = cur.fetchone()
    return row[0] if row and row[0] else None


def cont_vechi(email: str):
    """Cont creat înainte de Supabase Auth: (companie_id, parola_hash) sau None."""
    with tranzactie() as cur:
        cur.execute("select companie_id, parola_hash from public.errata_cont_vechi(%s)", (email,))
        row = cur.fetchone()
    return (row[0], row[1]) if row else None


def leaga_auth(companie_id: int, auth_user_id: str) -> bool:
    with tranzactie() as cur:
        cur.execute("select public.errata_leaga_auth(%s, %s::uuid)", (int(companie_id), str(auth_user_id)))
        return bool(cur.fetchone()[0])


def creeaza_companie(auth_user_id: str, nume_firma: str) -> int:
    with tranzactie() as cur:
        cur.execute("select public.errata_creeaza_companie(%s::uuid, %s)", (str(auth_user_id), nume_firma.strip()))
        return int(cur.fetchone()[0])


def companii_de_sincronizat():
    with tranzactie() as cur:
        cur.execute("select companie_id, nume_firma from public.errata_companii_de_sincronizat()")
        return cur.fetchall()


def inregistreaza_incercare_login(email: str, succes: bool):
    try:
        with tranzactie() as cur:
            cur.execute(
                "insert into incercari_login (email, succes) values (%s, %s)",
                (normalizeaza_email(email), bool(succes)),
            )
    except Exception as e:
        print(f"[auth] nu am putut salva încercarea de login: {type(e).__name__}")


def incercari_esuate_recente(email: str, minute: int = 15) -> int:
    with tranzactie() as cur:
        cur.execute(
            """
            select count(*) from incercari_login
             where email = %s and succes = false
               and creat_la > now() - make_interval(mins => %s)
               and creat_la > coalesce(
                     (select max(creat_la) from incercari_login where email = %s and succes = true),
                     '-infinity'::timestamptz)
            """,
            (normalizeaza_email(email), int(minute), normalizeaza_email(email)),
        )
        return int(cur.fetchone()[0])


# ---------------------------------------------------------------------------
# Sesiuni
# ---------------------------------------------------------------------------

def creeaza_sesiune(companie_id: int, token_hash: str, valabila_ore: int, user_agent: str = ""):
    with tranzactie(companie_id) as cur:
        cur.execute(
            """insert into sesiuni (companie_id, token_hash, expira_la, user_agent)
               values (%s, %s, now() + make_interval(hours => %s), %s)""",
            (int(companie_id), token_hash, int(valabila_ore), (user_agent or "")[:300]),
        )


def revoca_sesiune(companie_id: int, token_hash: str):
    with tranzactie(companie_id) as cur:
        cur.execute(
            "update sesiuni set revocat_la = now() where token_hash = %s and revocat_la is null",
            (token_hash,),
        )


def revoca_toate_sesiunile(companie_id: int, exceptie_token_hash: str = None):
    with tranzactie(companie_id) as cur:
        cur.execute(
            """update sesiuni set revocat_la = now()
                where revocat_la is null and (%s::text is null or token_hash <> %s::text)""",
            (exceptie_token_hash, exceptie_token_hash),
        )


# ---------------------------------------------------------------------------
# Audit
# ---------------------------------------------------------------------------

def audit(companie_id, actiune: str, detalii: dict = None):
    try:
        with tranzactie(companie_id) as cur:
            cur.execute(
                "insert into audit_log (companie_id, actiune, detalii) values (%s, %s, %s::jsonb)",
                (companie_id, actiune[:80], json.dumps(detalii or {}, ensure_ascii=False, default=str)),
            )
    except Exception as e:
        print(f"[audit] {actiune}: {type(e).__name__}")


# ---------------------------------------------------------------------------
# Cabinete (companii)
# ---------------------------------------------------------------------------

def obtine_detalii_companie(companie_id):
    with tranzactie(companie_id) as cur:
        cur.execute(
            """
            select id, nume_firma, email_admin,
                   coalesce(telegram_chat_id, ''), coalesce(email_notificari, ''),
                   coalesce(plan, 'trial'), coalesce(limita_dosare, 2),
                   coalesce(status_abonament, 'active'), coalesce(data_expirare, ''),
                   coalesce(stripe_customer_id, ''), coalesce(stripe_subscription_id, ''),
                   auth_user_id
              from companii where id = %s
            """,
            (int(companie_id),),
        )
        row = cur.fetchone()
    if not row:
        return None
    return {
        "id": row[0],
        "nume_firma": row[1],
        "email": row[2],
        "telegram_chat_id": row[3],
        "email_notificari": row[4],
        "plan": row[5],
        "limita_dosare": int(row[6] or 0),
        "status_abonament": row[7],
        "data_expirare": row[8],
        "stripe_customer_id": row[9],
        "stripe_subscription_id": row[10],
        "auth_user_id": str(row[11]) if row[11] else None,
    }


def actualizeaza_telegram_companie(companie_id, chat_id):
    chat = re.sub(r"[^\d-]", "", str(chat_id or ""))[:20]
    with tranzactie(companie_id) as cur:
        cur.execute(
            "update companii set telegram_chat_id = %s, actualizat_la = now() where id = %s",
            (chat, int(companie_id)),
        )
    audit(companie_id, "setari_telegram", {"configurat": bool(chat)})


def actualizeaza_email_companie(companie_id: int, email_notificari: str):
    em = normalizeaza_email(email_notificari)
    if em and not email_valid(em):
        raise ValueError("Adresa de email nu este validă.")
    with tranzactie(companie_id) as cur:
        cur.execute(
            "update companii set email_notificari = %s, actualizat_la = now() where id = %s",
            (em, int(companie_id)),
        )
    audit(companie_id, "setari_email", {"configurat": bool(em)})


def activeaza_plan_companie(companie_id, plan, limita_dosare, stripe_customer_id="", data_expirare="", stripe_subscription_id=""):
    if plan not in PLANURI_VALIDE:
        raise ValueError(f"Plan necunoscut: {plan}")
    with tranzactie(companie_id) as cur:
        cur.execute(
            """
            update companii
               set plan = %s, limita_dosare = %s, status_abonament = 'active',
                   stripe_customer_id = %s, stripe_subscription_id = %s,
                   data_expirare = %s, actualizat_la = now()
             where id = %s
            """,
            (plan, int(limita_dosare), stripe_customer_id, stripe_subscription_id, data_expirare, int(companie_id)),
        )
    audit(companie_id, "plan_activat", {"plan": plan, "limita": int(limita_dosare)})


def marcheaza_checkout_procesat(companie_id: int, session_id: str) -> bool:
    """True doar prima dată când o sesiune Stripe Checkout e folosită de acest cabinet."""
    try:
        with tranzactie(companie_id) as cur:
            cur.execute(
                """insert into stripe_checkout_procesate (session_id, companie_id)
                   values (%s, %s) on conflict (session_id) do nothing returning session_id""",
                (str(session_id), int(companie_id)),
            )
            return cur.fetchone() is not None
    except psycopg2.Error:
        # Conflict pe o sesiune a altui cabinet (invizibilă prin RLS) ajunge tot aici
        return False


def dezactiveaza_abonament_expirat(companie_id: int):
    with tranzactie(companie_id) as cur:
        cur.execute(
            """update companii set plan = 'expirat', limita_dosare = 0,
                      status_abonament = 'expired', actualizat_la = now()
                where id = %s""",
            (int(companie_id),),
        )
    audit(companie_id, "abonament_expirat")


def obtine_subscription_id_companie(companie_id: int) -> str:
    det = obtine_detalii_companie(companie_id) or {}
    return (det.get("stripe_subscription_id") or "").strip()


def verifica_limita_dosare(companie_id):
    det = obtine_detalii_companie(companie_id)
    if not det or det.get("plan") == "expirat" or int(det.get("limita_dosare", 0)) <= 0:
        return False, 0, int((det or {}).get("limita_dosare", 0))
    with tranzactie(companie_id) as cur:
        cur.execute("select count(*) from dosare where activ = 1 and companie_id = %s", (int(companie_id),))
        nr_curent = int(cur.fetchone()[0])
    limita = det["limita_dosare"]
    return nr_curent < limita, nr_curent, limita


# ---------------------------------------------------------------------------
# Dosare
# ---------------------------------------------------------------------------

def adauga_dosar(companie_id, numar_dosar, nume_client="", contact_client=""):
    numar = normalizeaza_numar_dosar(numar_dosar)
    if not numar_dosar_valid(numar):
        return False, "Număr de dosar invalid. Format așteptat: număr/instanță/an (ex: 3654/2/2024)."
    client = (nume_client or "").strip()[:200]
    contact = re.sub(r"[^\d+ ]", "", str(contact_client or ""))[:20].strip()
    try:
        with tranzactie(companie_id) as cur:
            cur.execute(
                """
                insert into dosare (companie_id, numar_dosar, nume_client, contact_client, activ)
                values (%s, %s, %s, %s, 1)
                on conflict (companie_id, numar_dosar) do update
                   set activ = 1, arhivat_la = null,
                       nume_client = coalesce(nullif(excluded.nume_client, ''), dosare.nume_client),
                       contact_client = coalesce(nullif(excluded.contact_client, ''), dosare.contact_client)
                 where dosare.activ = 0
                returning id
                """,
                (int(companie_id), numar, client, contact),
            )
            row = cur.fetchone()
    except psycopg2.Error as e:
        print(f"[dosare] eroare adăugare: {type(e).__name__}")
        return False, "Dosarul nu a putut fi salvat. Încearcă din nou."
    if not row:
        return False, "Dosarul există deja în monitorizarea cabinetului."
    audit(companie_id, "dosar_adaugat", {"numar_dosar": numar})
    return True, "Dosarul a fost introdus cu succes!"


def obtine_dosare_active(companie_id):
    """Rânduri: (id, numar_dosar, nume_client, contact_client, ultima_minuta, companie_id)."""
    if companie_id is None:
        raise ValueError("companie_id este obligatoriu (izolare pe cabinet).")
    with tranzactie(companie_id) as cur:
        cur.execute(
            """select id, numar_dosar, nume_client, contact_client, ultima_minuta, companie_id
                 from dosare where activ = 1 and companie_id = %s order by id""",
            (int(companie_id),),
        )
        return cur.fetchall()


def actualizeaza_dosar(numar_dosar, companie_id, institutie, obiect, stadiu, data_sedinta, minuta):
    with tranzactie(companie_id) as cur:
        cur.execute(
            """
            update dosare
               set institutie = %s, obiect = %s, stadiu = %s,
                   ultima_data_sedinta = %s, ultima_minuta = %s,
                   ultima_verificare = now(), ultima_eroare = null, eroare_la = null
             where numar_dosar = %s and companie_id = %s
            """,
            (institutie, obiect, stadiu, data_sedinta, minuta, numar_dosar, int(companie_id)),
        )


def marcheaza_eroare_dosar(companie_id, numar_dosar, mesaj: str):
    with tranzactie(companie_id) as cur:
        cur.execute(
            """update dosare set ultima_verificare = now(), ultima_eroare = %s, eroare_la = now()
                where numar_dosar = %s and companie_id = %s""",
            ((mesaj or "")[:500], numar_dosar, int(companie_id)),
        )


def salveaza_alerta(companie_id, numar_dosar, tip_solutie, noul_termen, sarcini, mesaj):
    termen_txt = None if noul_termen is None or str(noul_termen).strip().lower() in ("", "null", "none") else str(noul_termen).strip()
    with tranzactie(companie_id) as cur:
        cur.execute(
            """
            insert into alerte (companie_id, numar_dosar, tip_solutie, noul_termen, noul_termen_data, sarcini_avocat, mesaj_client)
            values (%s, %s, %s, %s, %s, %s, %s)
            """,
            (int(companie_id), numar_dosar, tip_solutie, termen_txt, parseaza_data_ro(termen_txt), sarcini, mesaj),
        )


def sterge_alerte_dosar(companie_id: int, numar_dosar: str):
    with tranzactie(companie_id) as cur:
        cur.execute("delete from alerte where companie_id = %s and numar_dosar = %s", (int(companie_id), numar_dosar))


def arhiveaza_dosar(companie_id, numar_dosar):
    """Scoate dosarul din monitorizare fără să piardă istoricul alertelor."""
    with tranzactie(companie_id) as cur:
        cur.execute(
            """update dosare set activ = 0, arhivat_la = now()
                where companie_id = %s and numar_dosar = %s and activ = 1""",
            (int(companie_id), numar_dosar),
        )
        ok = cur.rowcount > 0
    if ok:
        audit(companie_id, "dosar_arhivat", {"numar_dosar": numar_dosar})
    return ok


# Compatibilitate cu apelurile vechi: „ștergerea” devine arhivare (datele rămân)
sterge_dosar = arhiveaza_dosar


def lista_dosare_selector(companie_id):
    with tranzactie(companie_id) as cur:
        cur.execute(
            "select numar_dosar, nume_client from dosare where companie_id = %s and activ = 1 order by numar_dosar",
            (int(companie_id),),
        )
        return cur.fetchall()
