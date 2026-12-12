"""
Errata — sincronizarea automată Portal Just.

Moduri de rulare:
  * GitHub Actions / cron extern:   python scheduler.py --o-data
      (rulează o singură trecere și se oprește; codul de ieșire e 1 dacă au fost erori de infrastructură)
  * Proces permanent (server propriu): python scheduler.py
      (rulează la 13:15 și 17:15 ora României și la fiecare 60 de minute)

Sunt sincronizate doar cabinetele cu abonament activ (vezi funcția SQL
errata_companii_de_sincronizat): conturile expirate nu mai consumă tokeni Claude
și nu mai primesc notificări.
"""

import os
import sys
import time

import baza_date
import app


def executa_rutina_sincronizare() -> bool:
    """Întoarce True dacă trecerea s-a terminat fără erori de infrastructură."""
    timp_curent = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"\n[CRON] [{timp_curent}] Pornire verificare Portal Just...")

    try:
        companii = baza_date.companii_de_sincronizat()
    except Exception as ex:
        print(f"[EROARE CRON] Nu pot citi lista cabinetelor: {type(ex).__name__}: {ex}")
        return False

    total_alerte = 0
    total_erori = 0
    fara_esec = True
    for comp_id, nume_firma in companii:
        try:
            gasite, erori = app.sincronizeaza_toate_dosarele(comp_id)
            total_alerte += gasite
            total_erori += len(erori)
            print(f"[CRON] Cabinet #{comp_id}: {gasite} actualizări, {len(erori)} avertismente.")
        except Exception as ex:
            fara_esec = False
            print(f"[EROARE CRON] Cabinet #{comp_id}: {type(ex).__name__}: {ex}")

    print(f"[CRON] Gata. Cabinete: {len(companii)} | alerte noi: {total_alerte} | avertismente pe dosare: {total_erori}\n")
    return fara_esec


def _ruleaza_permanent():
    import schedule

    os.environ.setdefault("TZ", "Europe/Bucharest")
    if hasattr(time, "tzset"):
        time.tzset()

    schedule.every().day.at("13:15", "Europe/Bucharest").do(executa_rutina_sincronizare)
    schedule.every().day.at("17:15", "Europe/Bucharest").do(executa_rutina_sincronizare)
    schedule.every(60).minutes.do(executa_rutina_sincronizare)

    print("=" * 60)
    print("Errata — sincronizare Portal Just pornită (13:15, 17:15 ora României și la fiecare 60 min).")
    print("Minutele neschimbate NU consumă tokeni Claude.")
    print("=" * 60)

    executa_rutina_sincronizare()
    while True:
        schedule.run_pending()
        time.sleep(10)


if __name__ == "__main__":
    o_singura_data = "--o-data" in sys.argv or os.getenv("GITHUB_ACTIONS") == "true"
    if o_singura_data:
        sys.exit(0 if executa_rutina_sincronizare() else 1)
    _ruleaza_permanent()
