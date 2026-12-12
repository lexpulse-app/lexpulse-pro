"""
Errata — autentificare (Faza 2).

* Conturile sunt gestionate de Supabase Auth: confirmare email, resetare parolă,
  hash-uri de parolă păstrate de Supabase.
* Conturile vechi (bcrypt local în `companii.parola_hash`) se mută automat în
  Supabase Auth la prima autentificare reușită („migrare leneșă”), fără ca
  utilizatorul să observe ceva.
* Sesiunea aplicației este un token opac, aleator (256 biți). În baza de date se
  păstrează doar SHA-256 al lui, iar sesiunea poate fi revocată oricând
  (deconectare, schimbare parolă, „deconectează-mă de peste tot”).

Secrete necesare (Streamlit Secrets / variabile de mediu):
  SUPABASE_URL, SUPABASE_ANON_KEY, SUPABASE_SERVICE_ROLE_KEY, APP_PUBLIC_URL
"""

import hashlib
import secrets as _secrets

import bcrypt

import baza_date
from baza_date import _get_secret, normalizeaza_email, email_valid

SESIUNE_LUNGA_ORE = 30 * 24      # „Ține-mă minte”
SESIUNE_SCURTA_ORE = 12
MAX_INCERCARI_ESUATE = 8
FEREASTRA_MINUTE = 15
LUNGIME_MINIMA_PAROLA = 10

MESAJ_GENERIC_LOGIN = "Email sau parolă incorectă."
MESAJ_GENERIC_RESET = (
    "Dacă există un cont pentru această adresă, vei primi în câteva minute un email "
    "cu linkul de resetare a parolei. Verifică și folderul Spam."
)


# ---------------------------------------------------------------------------
# Clienți Supabase (fără sesiuni păstrate în memorie → siguri între utilizatori)
# ---------------------------------------------------------------------------

def _app_url() -> str:
    return _get_secret("APP_PUBLIC_URL", "https://app.errata.ro").rstrip("/")


def _client(cheie_env: str):
    from supabase import create_client, ClientOptions

    url = _get_secret("SUPABASE_URL")
    cheie = _get_secret(cheie_env)
    if not url or not cheie:
        raise RuntimeError(f"Configurare lipsă: SUPABASE_URL / {cheie_env}.")
    return create_client(
        url,
        cheie,
        options=ClientOptions(auto_refresh_token=False, persist_session=False, flow_type="implicit"),
    )


def _client_public():
    return _client("SUPABASE_ANON_KEY")


def _client_admin():
    return _client("SUPABASE_SERVICE_ROLE_KEY")


def _cod_eroare(e: Exception) -> str:
    cod = getattr(e, "code", None)
    if cod:
        return str(cod)
    msg = str(e).lower()
    if "invalid login credentials" in msg:
        return "invalid_credentials"
    if "email not confirmed" in msg:
        return "email_not_confirmed"
    if "already registered" in msg or "already been registered" in msg:
        return "email_exists"
    if "rate limit" in msg:
        return "over_request_rate_limit"
    return "necunoscut"


# ---------------------------------------------------------------------------
# Validări
# ---------------------------------------------------------------------------

def valideaza_parola(parola: str):
    """Întoarce un mesaj de eroare sau None dacă parola e acceptabilă."""
    p = parola or ""
    if len(p) < LUNGIME_MINIMA_PAROLA:
        return f"Parola trebuie să aibă cel puțin {LUNGIME_MINIMA_PAROLA} caractere."
    if len(p.encode("utf-8")) > 72:
        return "Parola este prea lungă (maximum 72 de octeți)."
    if p.isdigit() or p.isalpha():
        return "Parola trebuie să conțină atât litere, cât și cifre sau simboluri."
    return None


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Sesiuni
# ---------------------------------------------------------------------------

def _utilizator(companie_id: int):
    det = baza_date.obtine_detalii_companie(companie_id)
    if not det:
        return None
    return {"id": det["id"], "nume_firma": det["nume_firma"], "email": det["email"]}


def deschide_sesiune(companie_id: int, tine_minte: bool, user_agent: str = ""):
    """Creează o sesiune nouă; întoarce tokenul în clar (se dă doar wrapper-ului)."""
    token = _secrets.token_urlsafe(32)
    ore = SESIUNE_LUNGA_ORE if tine_minte else SESIUNE_SCURTA_ORE
    baza_date.creeaza_sesiune(companie_id, _hash_token(token), ore, user_agent)
    return token


def restaureaza_sesiune(token: str):
    if not token or len(token) > 200:
        return None
    companie_id = baza_date.sesiune_valida(_hash_token(token))
    if not companie_id:
        return None
    return _utilizator(companie_id)


def sesiune_inca_valida(token: str) -> bool:
    if not token:
        return False
    return baza_date.sesiune_valida(_hash_token(token)) is not None


def inchide_sesiune(companie_id: int, token: str):
    if token:
        try:
            baza_date.revoca_sesiune(companie_id, _hash_token(token))
        except Exception as e:
            print(f"[auth] revocare sesiune: {type(e).__name__}")
    baza_date.audit(companie_id, "deconectare")


def deconecteaza_peste_tot(companie_id: int, token_curent: str = None):
    baza_date.revoca_toate_sesiunile(companie_id, _hash_token(token_curent) if token_curent else None)
    baza_date.audit(companie_id, "deconectare_toate_dispozitivele")


# ---------------------------------------------------------------------------
# Autentificare
# ---------------------------------------------------------------------------

def _migreaza_cont_vechi(email: str, parola: str):
    """Dacă emailul are un cont vechi cu bcrypt și parola e corectă, îl mută în Supabase Auth."""
    vechi = baza_date.cont_vechi(email)
    if not vechi:
        return None
    companie_id, parola_hash = vechi
    try:
        corecta = bcrypt.checkpw(parola.encode("utf-8"), parola_hash.encode("utf-8"))
    except Exception:
        corecta = False
    if not corecta:
        return None
    admin = _client_admin()
    raspuns = admin.auth.admin.create_user({"email": email, "password": parola, "email_confirm": True})
    uid = raspuns.user.id
    if not baza_date.leaga_auth(companie_id, uid):
        admin.auth.admin.delete_user(uid)
        return None
    baza_date.audit(companie_id, "cont_migrat_supabase_auth")
    return companie_id


def autentifica(email: str, parola: str):
    """
    Întoarce (utilizator, None) la succes sau (None, mesaj_pentru_utilizator).
    Mesajul de eroare nu dezvăluie dacă emailul există.
    """
    email = normalizeaza_email(email)
    if not email_valid(email) or not parola:
        return None, MESAJ_GENERIC_LOGIN

    if baza_date.incercari_esuate_recente(email, FEREASTRA_MINUTE) >= MAX_INCERCARI_ESUATE:
        return None, (
            "Prea multe încercări nereușite. Așteaptă 15 minute sau resetează parola "
            "din „Am uitat parola”."
        )

    companie_id = None
    try:
        raspuns = _client_public().auth.sign_in_with_password({"email": email, "password": parola})
        companie_id = baza_date.companie_dupa_auth(raspuns.user.id)
        if not companie_id:
            baza_date.inregistreaza_incercare_login(email, False)
            return None, "Contul nu are un cabinet asociat. Scrie-ne la suport@errata.ro."
    except Exception as e:
        cod = _cod_eroare(e)
        if cod == "email_not_confirmed":
            return None, "Confirmă mai întâi adresa de email folosind linkul primit la înregistrare."
        if cod == "over_request_rate_limit":
            return None, "Serviciul de autentificare este temporar suprasolicitat. Încearcă din nou peste un minut."
        if cod == "invalid_credentials":
            try:
                companie_id = _migreaza_cont_vechi(email, parola)
            except Exception as e2:
                print(f"[auth] migrare cont vechi: {type(e2).__name__}: {e2}")
                companie_id = None
        else:
            print(f"[auth] eroare login: {type(e).__name__}: {cod}")
            return None, "Autentificarea nu a putut fi finalizată acum. Încearcă din nou în câteva momente."

    if not companie_id:
        baza_date.inregistreaza_incercare_login(email, False)
        return None, MESAJ_GENERIC_LOGIN

    baza_date.inregistreaza_incercare_login(email, True)
    baza_date.audit(companie_id, "autentificare")
    return _utilizator(companie_id), None


def inregistreaza(nume_firma: str, email: str, parola: str):
    """Întoarce (ok, mesaj). Contul devine activ după confirmarea emailului."""
    nume_firma = (nume_firma or "").strip()
    email = normalizeaza_email(email)
    if not (2 <= len(nume_firma) <= 200):
        return False, "Introdu denumirea cabinetului (2–200 de caractere)."
    if not email_valid(email):
        return False, "Adresa de email nu este validă."
    eroare_parola = valideaza_parola(parola)
    if eroare_parola:
        return False, eroare_parola

    mesaj_ok = (
        "Ți-am trimis un email de confirmare. Deschide linkul din email pentru a activa contul. "
        "Dacă ai deja cont, folosește „Conectare” sau „Am uitat parola”."
    )

    # Emailul aparține unui cont vechi, încă nemigrat: nu creăm un duplicat
    if baza_date.cont_vechi(email):
        return True, mesaj_ok

    try:
        raspuns = _client_public().auth.sign_up({
            "email": email,
            "password": parola,
            "options": {"email_redirect_to": _app_url(), "data": {"nume_firma": nume_firma}},
        })
    except Exception as e:
        cod = _cod_eroare(e)
        if cod in ("email_exists", "user_already_exists"):
            return True, mesaj_ok
        if cod == "weak_password":
            return False, "Parola este prea slabă. Alege o parolă mai lungă și mai greu de ghicit."
        if cod in ("over_email_send_rate_limit", "over_request_rate_limit"):
            return False, "Prea multe înregistrări într-un timp scurt. Încearcă din nou peste câteva minute."
        print(f"[auth] eroare înregistrare: {type(e).__name__}: {cod}")
        return False, "Contul nu a putut fi creat acum. Încearcă din nou în câteva momente."

    user = raspuns.user
    # Supabase întoarce un utilizator fără identități când emailul există deja (anti-enumerare)
    if user is None or not getattr(user, "identities", None):
        return True, mesaj_ok

    if baza_date.companie_dupa_auth(user.id):
        return True, mesaj_ok
    try:
        baza_date.creeaza_companie(user.id, nume_firma)
    except Exception as e:
        print(f"[auth] creare cabinet: {type(e).__name__}: {e}")
        try:
            _client_admin().auth.admin.delete_user(user.id)
        except Exception:
            pass
        return False, "Contul nu a putut fi creat. Dacă problema persistă, scrie-ne la suport@errata.ro."
    return True, mesaj_ok


def confirma_email(token_hash: str):
    """Link din emailul de confirmare → (utilizator, None) și conectare directă."""
    if not token_hash:
        return None, "Link de confirmare invalid."
    raspuns = None
    for tip in ("email", "signup"):
        try:
            raspuns = _client_public().auth.verify_otp({"token_hash": token_hash, "type": tip})
            break
        except Exception:
            continue
    if not raspuns or not raspuns.user:
        return None, "Linkul de confirmare a expirat sau a fost deja folosit. Încearcă să te conectezi."
    companie_id = baza_date.companie_dupa_auth(raspuns.user.id)
    if not companie_id:
        return None, "Contul nu are un cabinet asociat. Scrie-ne la suport@errata.ro."
    baza_date.audit(companie_id, "email_confirmat")
    return _utilizator(companie_id), None


def trimite_resetare_parola(email: str) -> str:
    """Trimite emailul de resetare. Răspunsul e același indiferent dacă există contul."""
    email = normalizeaza_email(email)
    if not email_valid(email):
        return "Introdu o adresă de email validă."
    try:
        # Cont vechi, nemigrat: îl creăm în Supabase Auth cu o parolă aleatoare,
        # apoi utilizatorul își setează parola prin linkul de resetare.
        vechi = baza_date.cont_vechi(email)
        if vechi:
            admin = _client_admin()
            r = admin.auth.admin.create_user({
                "email": email,
                "password": _secrets.token_urlsafe(32),
                "email_confirm": True,
            })
            if not baza_date.leaga_auth(vechi[0], r.user.id):
                admin.auth.admin.delete_user(r.user.id)
            else:
                baza_date.audit(vechi[0], "cont_migrat_supabase_auth", {"prin": "resetare"})
        _client_public().auth.reset_password_for_email(email, {"redirect_to": _app_url()})
    except Exception as e:
        cod = _cod_eroare(e)
        print(f"[auth] resetare parolă: {type(e).__name__}: {cod}")
        if cod in ("over_email_send_rate_limit", "over_request_rate_limit"):
            return "Ai cerut deja un email de resetare. Așteaptă câteva minute înainte să încerci din nou."
    return MESAJ_GENERIC_RESET


def seteaza_parola_noua(token_hash: str, parola_noua: str):
    """Link din emailul de resetare + parola nouă → (utilizator, None)."""
    eroare_parola = valideaza_parola(parola_noua)
    if eroare_parola:
        return None, eroare_parola
    try:
        raspuns = _client_public().auth.verify_otp({"token_hash": token_hash, "type": "recovery"})
        uid = raspuns.user.id
    except Exception:
        return None, "Linkul de resetare a expirat sau a fost deja folosit. Cere un link nou."
    try:
        _client_admin().auth.admin.update_user_by_id(uid, {"password": parola_noua})
    except Exception as e:
        print(f"[auth] setare parolă: {type(e).__name__}: {_cod_eroare(e)}")
        return None, "Parola nu a putut fi schimbată. Cere un link nou de resetare."
    companie_id = baza_date.companie_dupa_auth(uid)
    if not companie_id:
        return None, "Contul nu are un cabinet asociat. Scrie-ne la suport@errata.ro."
    baza_date.revoca_toate_sesiunile(companie_id)
    baza_date.audit(companie_id, "parola_resetata")
    return _utilizator(companie_id), None


def schimba_parola(companie_id: int, email: str, parola_curenta: str, parola_noua: str, token_curent: str = None):
    """Schimbare parolă din Setări. Întoarce (ok, mesaj)."""
    eroare_parola = valideaza_parola(parola_noua)
    if eroare_parola:
        return False, eroare_parola
    utilizator, eroare = autentifica(email, parola_curenta)
    if not utilizator or utilizator["id"] != companie_id:
        return False, "Parola curentă nu este corectă."
    det = baza_date.obtine_detalii_companie(companie_id) or {}
    uid = det.get("auth_user_id")
    if not uid:
        return False, "Contul nu este încă migrat. Deconectează-te și conectează-te din nou."
    try:
        _client_admin().auth.admin.update_user_by_id(uid, {"password": parola_noua})
    except Exception as e:
        print(f"[auth] schimbare parolă: {type(e).__name__}: {_cod_eroare(e)}")
        return False, "Parola nu a putut fi schimbată acum. Încearcă din nou."
    baza_date.revoca_toate_sesiunile(companie_id, _hash_token(token_curent) if token_curent else None)
    baza_date.audit(companie_id, "parola_schimbata")
    return True, "Parola a fost schimbată. Celelalte dispozitive au fost deconectate."
