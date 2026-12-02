# Phase 3.5.2 – Production Readiness Audit M1 + M2 (NHL měření)

Stav k 26. 11. 2026.

- **Produkce:** image `30c74eb85cb5` = commit `e7e2a85`.
- **Audit:** `dev` = `c56e91d` (M1 `6034048`, M2 `982780a`, M3 `c56e91d`).
- **Nic se nenasadilo**, produkční DB ani kontejnery se neměnily. Produkční `profil4.db` se jen jednou četla (`mode=ro`, `query_only`). Všechny ostatní zkoušky běžely na **kopiích ověřené zálohy** `backups/predB1-20261126-1715/` a na kopiích souborů MoneyPuck.
- **Síť** byla ve všech skriptech zablokovaná a pokusy se počítaly.
- **Skripty** pro zopakování jsou v `scripts/audit_352/`, viz tabulka v příloze.

**Rozdíl kódu produkce → audit:** `git diff --stat e7e2a85 HEAD -- src` mění jen `profil4/cli.py` (+11), `profil4/nhl.py` (+9/−1), `profil4/store.py` (+37) a přidává `profil4/nhl_measure.py` a `profil4/nhl_eval.py`. Mezi `e7e2a85` a `d1d3012` se `src/` nemění.

> **Aktualizace 26. 11. 2026 večer – opravy F1–F3 implementovány na `dev`** (viz kap. „Stav po opravách F1–F3“ na konci).
> - Aktualizované doporučení: **GO k samostatnému schválení deploye, s jednou podmínkou.** Před nasazením se jen čtením ověří přiřazení na prvním **skutečném** požadavku NHL v evidenci B1. Zatím v produkci žádný není, další stažení NHL přijde nejdřív s nočním průchodem.
> - Původní nálezy níže platí pro stav `c56e91d` (před opravami).

---

## Výsledek po oblastech

| # | Oblast | Výsledek |
|---|---|---|
| 1 | Schéma produkce × M1/M2 | **PASS** |
| 2 | Migrace, idempotence, souběh, restart | **PASS** |
| 3 | `TIPSBOT_CODE_REV` = běžící commit | **FAIL** |
| 4 | Cesty skenu a vyhodnocení | **PASS** (s nálezem P1-1 o kvalitě dat) |
| 5 | Chyba měření nezmění ani nezastaví rozhodování | **PASS** |
| 6 | Vazby zápas → snímek → trh → výsledek, opravy | **PASS** |
| 7 | Výkon, růst DB, dopad na provoz | **PASS** (P2) |
| 8 | Zálohy, obnova, rollback | **PASS** |
| 9 | Žádné nové API požadavky | **PASS** |
| 10 | Postup nasazení a kontroly | **připraven** (kap. 10), platí až po opravách |
| — | Měření na skutečných datech dává srovnatelné vzorky | **FAIL** (P1-1) |

**Doporučení: NO-GO.** Nasazení by rozhodování neohrozilo (oblasti 2, 5, 8 a 9 a regrese jsou v pořádku). Měření by ale v produkci nebylo použitelné:
- všechny snímky by vyšly jako nesrovnatelné (P1-1);
- všechny záznamy by měly verzi kódu `unknown` (P1-2).

Po opravě F1–F3 a krátkém opakování kontrol (kap. 11) doporučuji **GO** k samostatnému schválení deploye.

---

## 1. Schéma – PASS

**Příkaz:** `python scripts/audit_352/pra_schema.py data/profil4.db` (produkce jen pro čtení; otisk souboru před i po stejný `fecee88f95f0f179`).

- Produkce: 15 tabulek, `journal_mode = delete`.
- M1/M2 přidá **jen** tabulky `nhl_snapshots`, `nhl_measurements`, `nhl_results`, `nhl_result_corrections` a indexy `nhl_snapshots_fixture`, `nhl_snapshots_scan` (UNIQUE), `nhl_measurements_snapshot`, `nhl_measurements_fixture`.
- Společné tabulky: **žádný rozdíl** (sloupce, typy).
- `LATER_COLUMNS` už v produkci existují, takže se nespustí žádný `ALTER TABLE`.
- Jednorázová oprava `fix_ah_away_sign_v1` už proběhla (je v `kv`) a znovu se nespustí.

## 2. Migrace, idempotence, souběh, restart – PASS

**Příkaz:** `python scripts/audit_352/pra_migrate.py backups/predB1-20261126-1715/profil4.db`

- **Migrace kopie produkce:** 0,51 s. Data i schéma 15 původních tabulek (270 162 řádků) jsou podle SHA-1 všech řádků **shodná**.
- **Idempotence:** dva další starty nic nezmění.
- **Souběh:** 8 **procesů** současně otevře `Store` nad kopií produkce před migrací, 10 kol → **0 selhání**, vždy právě 4 nové tabulky a data beze změny.
- **Zamčená DB** (cizí zápis drží zámek): migrace počká a dokončí se po uvolnění. Ověřeno pro zámek 5 s (5,5 s) i 30 s (30,3 s). Při zámku delším než 60 s (`BUSY_TIMEOUT_S`) by otevření `Store` selhalo. Tak se `Store` chová i dnes, tabulky se pak vytvoří při dalším otevření.
- **Restart kontejnerů:** každý start a každé otevření `Store` spouští `CREATE TABLE IF NOT EXISTS`, které je po první migraci bez účinku (idempotence výše).
- **Známá chyba mimo rozsah:** souběh na **úplně nové** DB (`duplicate column name` v `LATER_COLUMNS`) se produkce netýká, protože sloupce už má. Podle zadání neopraveno.

## 3. `TIPSBOT_CODE_REV` – FAIL (P1-2)

**Příkaz:** `docker exec tipsbot sh -c 'printenv TIPSBOT_CODE_REV || echo "(nenastaveno)"'` → `(nenastaveno)`.

- Image neobsahuje `.git` (`.dockerignore`) a `Dockerfile` ani `docker-compose.yml` proměnnou nenastavují.
- Všechny snímky by proto měly `code_rev = unknown` a M3 by celý vzorek vykazoval jako „verze kódu neznámá“.

## 4. Cesty skenu a vyhodnocení – PASS (nález P1-1)

**Volání** (`grep` v `src/`):

| Kde | Co | Měření |
|---|---|---|
| `auto.run_once` → `profil4.nhl.run_and_store` → `nhl.run` | sken NHL Profilu 4, jediná cesta | `measure_scan` po `analyse` + `history.record` |
| `profil4.closing.tick` (vlákno automatu) → `nhl.settle` | vyhodnocení každých ~15 min | `measure_results` |
| `web` `/profil4/settle` (panel) → `nhl.settle` | ruční vyhodnocení | `measure_results` |

- `nhl.run` neběží uvnitř `store.batch()`. `history.record` má vlastní dávku, která je před měřením uzavřená. `record` měření má vlastní dávku, takže snímek a řádky se zapíšou buď celé, nebo vůbec (test `test_failed_record_leaves_nothing_half_written`).
- Výjimku z `run_and_store` by navíc zachytil automat (`auto.py:139`).

**P1-1 – skutečná data:**
- **Příkaz:** `python scripts/audit_352/pra_perf.py backups/predB1-20261126-1715 data/nhl` – skutečná cache NHL (15 zápasů) a skutečné soubory MoneyPuck.
- **Výsledek:** **0 z 15 snímků srovnatelných**, důvod „kurz … má čas poskytovatele po čase stažení – kurzy nejsou z jednoho okamžiku“.
- **Příčina (ověřeno):**
  - `odds_cache:NHL.t` = 06:00:37 je `now` **začátku průchodu automatu** (`auto.run_once` → `scan_league(now=now)`), ne čas stažení;
  - kurzy NHL se stáhly až po ostatních ligách. Všech **469 z 469** trhů má `last_update` po 06:00:37, nejnovější 06:11:34 (o 656 s později).
- Kontrola v M1 je správná. Jako čas stažení ale dostává začátek průchodu.

**P2-1 – chyba v M1:** v `nhl_measure.build` cyklus sběru časů kanceláří po prvním takovém kurzu skončí (`break`). Časy ostatních kanceláří včetně Pinnacle pak chybí. Ve variantě s Pinnacle to dalo 50× „S3: neznámý čas poskytovatele ostré linie“.

## 5. Izolace chyb – PASS

**Testy** (`tests/test_nhl_measure_m2.py`, izolované DB):
- selhání zápisu (`database is locked`), výpočtu (`ZeroDivisionError`) i ukládání výsledků → varování v logu, rozhodování shodné;
- s měřením i bez něj na třech scénářích: tipy, predikce, EV, robustnost i pořadí jsou shodné;
- globální generátor náhodných čísel se nemění.

**Skutečná data** (`pra_perf.py`): rozhodnutí i kandidáti s měřením a bez něj jsou shodní pro skutečnou cache i pro variantu s Pinnacle.

**Regrese proti produkční verzi `e7e2a85`** (worktree, stejná data):
- `scripts/audit_352/m1_golden.py`: 4 syntetické scénáře včetně vyhodnocení, 179 216 B JSON, **bitově shodné**;
- `scripts/audit_352/pra_realgolden.py`: skutečná cache a MoneyPuck nad kopií produkční `profil4.db`. 108 kandidátů Profilu 4, 422 predikcí, 15 tipů a 50 kandidátů hlavního bota (varianta s Pinnacle) jsou **bitově shodné**.

**Log:** varování měření jdou bez nastavení logování přes výchozí výstup Pythonu na stderr, takže jsou v `docker logs` (ověřeno lokálně). Zobrazí se jen text bez jména loggeru.

**Zbývající riziko (P2-4):** když je DB zamčená, zápis měření čeká až 60 s na každý zápas a zdrží zbytek skenu. Rozhodnutí zápasu je v tu chvíli už uložené. Stejné čekání má dnes i `history.record`.

## 6. Vazby a opravy výsledků – PASS

- **Testy M2:** vazba snímek → řádky → výsledek, žádné duplicity při opakovaném skenu, výsledek jen pro správný zápas (id NHL API + týmy + začátek ± 6 h), konzistence REG/OT/SO, konflikt nic nepřepíše, výslovná oprava s důvodem.
- **Výkaz M3** (`nhl_eval.integrity`) počítá řádky bez snímku, řádky s jiným zápasem, výsledky bez snímku a duplicity (testy M3).
- **P2-5:** opravu výsledku lze provést jen voláním `nhl_measure.correct_result` v kontejneru (Python). Panel ani CLI na to nemají.

## 7. Výkon a růst DB – PASS (P2-2)

Kopie produkční `profil4.db` (199 MB), skutečná data, 20 skenů s měřením proti 20 bez něj:

| Měřítko | Hodnota |
|---|---|
| Růst DB způsobený měřením | **≈ 5,5 KB na snímek** (1 604 KiB / 300 snímků) |
| Odhad za sezónu | 1 312 zápasů × ~8 snímků ≈ **55 MiB** (≈ +27 % dnešní `profil4.db`) |
| Čas skenu 15 zápasů | +0,2 až +1,3 s (medián 5,72 proti 4,45 s; jednotlivé běhy kolísají) |
| `record_results` nad 12 300 snímky | 0,016 s |

- Největší sloupce: `exclusion` (~241 B na řádek trhu), `ref_p4_books` a `mkt_p4_books` (seznamy kanceláří).
- Počet snímků na zápas v provozu (nový snímek jen při novém stažení kurzů) je **NEOVĚŘENÝ**, odhad 8.
- Dřívější hrubý údaj 20 KB na snímek zahrnoval i existující zápisy skenu (kurzy, predikce), proto se nepoužívá.

## 8. Zálohy, obnova, rollback – PASS

- **Zálohy a obnova:** `scripts/b1_preflight.py backup/verify` funguje pro obě DB. Dnes 17:15 `VERIFY OK`, `profil4.db` 15 tabulek / 270 162 řádků, obnova shodná.
- **Rollback na `e7e2a85`** (`scripts/audit_352/pra_rollback.py`, worktree `e7e2a85`):
  - nový kód nejdřív zmigroval kopii a zapsal měření i výsledek;
  - starý kód nad ní nastartoval `Store`, proskenoval 15 zápasů a vyhodnotil 15 zpráv **bez chyby**;
  - tabulky měření zůstaly **beze změny** (počty i max id).
- Nové tabulky po rollbacku zůstanou a starý kód je ignoruje. Obnova `profil4.db` ze zálohy je odstraní.

## 9. API požadavky – PASS

- `nhl_measure.py` ani `nhl_eval.py` neimportují `requests` ani `socket` (`grep`).
- **Skutečný sken a vyhodnocení s měřením** (`pra_perf.py`, `pra_realgolden.py`): **0 síťových pokusů** (zablokovaný a počítaný `socket.connect` i `getaddrinfo`).
- Vyhodnocení s měřením i bez něj volá stažení výsledků pro stejné dny a stejněkrát (test `test_settle_measurement_adds_no_requests`).
- Celé sady testů M1, M2 a M3 prošly vždy 2× s pojistkami `_no_network` a `_no_paid_api`.

---

## Problémy

| ID | Závažnost | Problém | Dopad |
|---|---|---|---|
| P1-1 | **P1** | `odds_fetched_at` = začátek průchodu automatu, ne čas stažení NHL | všechny skutečné snímky nesrovnatelné, měření bezcenné; rozhodování neohrožuje |
| P1-2 | **P1** | `TIPSBOT_CODE_REV` se nenastavuje | všechny záznamy `unknown`, M3 je vykáže jako neznámou verzi |
| P2-1 | P2 | `break` v M1 ukončí sběr časů kanceláří | chybějící čas ostré linie (S3) |
| P2-2 | P2 | růst ≈ 55 MiB za sezónu | větší zálohy a snímky DB; dlouhé texty v `exclusion` |
| P2-3 | P2 | S5 (MoneyPuck ≤ 3 dny) je na hraně: soubor z 26. 11. končí 24. 11. a zápasy po UTC půlnoci jsou o den dál | časné snímky vyřazeny; dopad na poslední snímek před zápasem NEOVĚŘEN |
| P2-4 | P2 | zamčená DB → čekání až 60 s na zápas | zdržení skenu, rozhodnutí už uložená |
| P2-5 | P2 | oprava výsledku jen přes Python v kontejneru | provozní pohodlí |
| P3 | P3 | souběh migrace na úplně nové DB (existující chyba) | produkce se netýká |

**P0: žádný.**

## Nutné opravy před nasazením (ke schválení – NEIMPLEMENTOVÁNO)

- **F1 (P1-1) – skutečný čas stažení z evidence B1:**
  - `nhl.run` předá `nhl_measure` čas skutečného požadavku na kurzy NHL z `odds_api_calls` (`purpose = refresh_league`, `league = NHL`, první `ts ≥ odds_cache.t` a ≤ t + 3 h, přes `ledger.odds_api_calls(since)`). Jde jen o čtení, rozhodování se nemění;
  - snímek uloží oba časy: `odds_fetched_at` = skutečný požadavek a nový sloupec `odds_cache_t` = začátek průchodu;
  - když evidence chybí (cache z doby před B1, selhaná evidence), snímek se označí „přesný čas stažení neznámý“ jako **nesrovnatelný**. Žádná náhradní hodnota.
  - Testy: skutečný průběh (cache t 06:00:37, kurzy do 06:11:34, evidence 06:11:40) → srovnatelné; bez evidence → nesrovnatelné.
- **F2 (P1-2) – verze kódu v image:**
  - `Dockerfile`: `ARG TIPSBOT_CODE_REV=unknown` + `ENV TIPSBOT_CODE_REV=$TIPSBOT_CODE_REV`;
  - `docker-compose.yml`: `build.args.TIPSBOT_CODE_REV: ${TIPSBOT_CODE_REV:-unknown}` u obou služeb;
  - nasazení: build jen z čistého stromu (`git status --porcelain -- src Dockerfile docker-compose.yml pyproject.toml` prázdné) s `TIPSBOT_CODE_REV=$(git rev-parse --short HEAD)`;
  - kontrola po nasazení: `docker exec tipsbot printenv TIPSBOT_CODE_REV` = HEAD v obou kontejnerech.
- **F3 (P2-1):** zrušit `break`, sbírat časy všech kanceláří a hlášení o kurzu po čase stažení zapsat jednou se seznamem. Test: časy Pinnacle se zapíšou i při jiném chybném kurzu.
- **Doporučené, ne nutné:**
  - **F4 (P2-2):** `exclusion` ukládat jako krátké kódy (`S2`, `S3`, `MIX`…) s číselníkem v kódu. Odhad −40 % objemu;
  - P2-3 sledovat po nasazení v M3 (`vyřazeno`: „data MoneyPuck končí“).

## 10. Postup nasazení (až po F1–F3 a samostatném schválení)

1. **Okno a výchozí stav:** stejné jako B1 (mimo 00/06/12/18 UTC ± 20 min, žádný výkop do 90 min, `auto:running` prázdné). Dále `docker inspect` obou kontejnerů a `git rev-parse HEAD` musí odpovídat schválenému commitu na `dev`.
2. **Rollback image:** `docker tag tipsbot-local:latest tipsbot-local:rollback-e7e2a85` (= `30c74eb85cb5`).
3. **Zálohy:**
   - `docker exec -i tipsbot python - backup /tmp/predM2 < scripts/b1_preflight.py`;
   - `docker cp` do `backups/predM2-…`, pak `docker exec tipsbot rm -rf /tmp/predM2`;
   - `python scripts/b1_preflight.py verify backups/predM2-…` → `VERIFY OK`, jinak **stop**.
4. **Build** z čistého stromu s `TIPSBOT_CODE_REV` (F2). Potom `docker tag tipsbot-local:latest tipsbot-local:<commit>`.
5. **Postupný restart:** `docker compose up -d --no-build tipsbot` (HTTP 200), potom `tipsbot-auto`. Migraci provede první otevření `Store` (≈ 0,5 s).
6. **Kontroly hned po nasazení:**
   - oba kontejnery mají stejné nové image ID, `RestartCount 0`;
   - `printenv TIPSBOT_CODE_REV` = commit;
   - v `profil4.db` (`mode=ro`) jsou 4 nové tabulky a otisky původních tabulek odpovídají záloze (kromě běžných zápisů);
   - v logu nejsou „měření NHL selhalo“ ani „ukládání výsledků selhalo“.
7. **Po prvním NHL skenu:**
   - nové snímky odpovídají počtu analyzovaných zápasů;
   - `code_rev` = commit;
   - `odds_fetched_at` = čas evidence B1;
   - srovnatelnost podle přítomnosti Pinnacle;
   - tipy a predikce Profilu 4 vznikají jako dřív (počty proti předchozím průchodům).
8. **Po prvním vyhodnocení:**
   - `nhl_results` pro dohrané měřené zápasy;
   - `nhl_result_corrections` prázdné;
   - `nhl-measure-report` proběhne s nulovou integritou chyb.
9. **Rollback:** `docker tag tipsbot-local:rollback-e7e2a85 tipsbot-local:latest` a postupné `up -d --no-build`. Tabulky měření zůstanou (ověřeno v oblasti 8), obnova DB jen při poškození.

## 11. Opakování kontrol po opravách

- testy F1–F3;
- `pra_perf.py` musí na skutečné cache s evidencí B1 dát srovnatelné snímky ve variantě s Pinnacle;
- `pra_realgolden.py` bitově shodný s `e7e2a85`;
- celá sada 2×;
- teprve potom žádost o schválení nasazení.

---

## Příloha – skripty (`scripts/audit_352/`, jen kopie DB, síť zablokovaná)

| Skript | Oblast |
|---|---|
| `pra_schema.py` | 1 – schéma produkce (jen čtení) proti M1/M2 |
| `pra_migrate.py` | 2 – migrace, idempotence, souběh procesů, zámek |
| `pra_perf.py` | 4, 5, 7, 9 – skutečný sken s měřením a bez něj, růst, síť |
| `pra_rollback.py` | 8 – starý kód nad zmigrovanou DB (spouští se s `PYTHONPATH` na worktree `e7e2a85`) |
| `pra_realgolden.py` | 5 – regrese na skutečných datech (spouští se nad `e7e2a85` i nad HEAD) |
| `m1_golden.py` | 5 – regrese na syntetických scénářích (potřebuje `tests/test_nhl_measure*.py`) |

---

## Stav po opravách F1–F3 (26. 11. 2026 večer, jen `dev`, nenasazeno)

### F1 – skutečný čas stažení z evidence B1
- `profil4/nhl.run` zavolá jednou za sken `nhl_measure.fetch_evidence_safe(ledger, cached)`. Evidenci `odds_api_calls` v `tipsbot.db` jen čte a nikdy nevyhodí výjimku.
- **Přiřazení se považuje za prokázané jen při přesně jednom kandidátovi**:
  - `purpose = refresh_league`, `league = NHL`, `endpoint = /sports/icehockey_nhl/odds`, HTTP 200, `ok`;
  - `ts` v intervalu ⟨čas cache, čas cache + 3 h⟩;
  - `remaining` = kredity uložené s cache (tatáž odpověď).
- **Ostatní případy:**
  - žádný kandidát / jen neúspěšné / víc stejných / cache bez kreditů a víc kandidátů → `odds_fetched_at = NULL`, důvod v `odds_fetch_evidence`, snímek **nesrovnatelný** (`S0: čas stažení kurzů neprokázán (…)`);
  - neúspěšný pokus a pak úspěch → úspěch;
  - dva úspěšné s různými kredity → ten, který odpovídá cache.
- **Odhadovaný čas se nevytváří nikde.**
- **Nové sloupce `nhl_snapshots`:**
  - `odds_pass_started_at` = čas cache (začátek průchodu);
  - `odds_fetched_at` = začátek prokázaného požadavku (B1, celé sekundy);
  - `odds_call_id`, `odds_fetch_evidence` (JSON s kandidáty, neúspěšnými a důvodem);
  - `book_time_anomalies`.
- **Tolerance:** čas poskytovatele smí být nejvýš **60 s** po `odds_fetched_at`, protože B1 ukládá začátek požadavku a data odpovídají odpovědi. Nad tuto mez je to anomálie kanceláře.

### F2 – `TIPSBOT_CODE_REV`
- `Dockerfile`:
  - `ARG TIPSBOT_CODE_REV`;
  - kontrola, že jde o commit (jinak `exit 1`);
  - `ENV TIPSBOT_CODE_REV`;
  - `LABEL org.opencontainers.image.revision`.
- `docker-compose.yml`: obě služby mají `build.args.TIPSBOT_CODE_REV: ${TIPSBOT_CODE_REV:-}`. Bez proměnné selže jen build. `up`, `ps`, `logs` a rollback ji nepotřebují (`docker compose config` bez proměnné: OK).
- `scripts/build_release.py`:
  - odmítne nečistý strom v `src`, `pyproject.toml`, `README.md`, `Dockerfile`, `docker-compose.yml`, `.dockerignore` (změny, staged i nesledované soubory, ignorované `__pycache__` nevadí);
  - předá `git rev-parse HEAD` (40 znaků);
  - po buildu ověří, že se strom ani HEAD nezměnily a že label i proměnná v image odpovídají commitu;
  - nic nerestartuje.
- **Ověřeno na testovacím image `tipsbot-f2test`** (potom smazán; `tipsbot-local` a kontejnery beze změny):
  - build bez commitu → `exit 1` s hláškou;
  - build s `08a68ce79a41…` → label i `TIPSBOT_CODE_REV` = commit;
  - dva kontejnery ze stejného image (`--network none`) vidí stejný commit;
  - `verify_image` s jiným commitem hlásí oba rozdíly;
  - `docker compose config` dává oběma službám stejný argument.
  - Test `test_measurement_stores_the_image_commit`: snímek uloží přesně hodnotu z prostředí.
- **NEOVĚŘENO** (až při nasazení): proměnná v obou **skutečně spuštěných** kontejnerech. Je to krok kontroly po nasazení.

### F3 – časy všech kanceláří
- Žádný předčasný konec: časy se sbírají u všech kanceláří.
- Chybějící čas poskytovatele (`source_time` je `NULL`; dříve se tiše dosazoval čas skenu) i čas víc než 60 s po stažení se zapíšou **k té kanceláři** do `book_time_anomalies`.
- Vyřadí jen řádky, jejichž reference tu kancelář používá:
  - ostrá linie → `S3: ostrá kancelář …`;
  - trh B → `S3: kancelář trhu B …`.
  - Když trh B tvoří Pinnacle, ostatní kanceláře ho neovlivní.

### Testy
- Nové testy (izolované DB, síť blokovaná):
  - `tests/test_nhl_measure_f13.py` (18): přiřazení, chybějící, jen neúspěšné, opakování po chybě, duplicitní, nejednoznačné, okno, nečitelná evidence, reálný průběh času s evidencí i bez ní, rozhodnutí nezávislá na evidenci, různé časy kanceláří, kancelář bez času, tolerance;
  - `tests/test_build_release.py` (10).
- Upravené testy M1/M2 odpovídají novému chování: anomálie u kanceláře místo celého snímku, čas stažení z evidence.
- **Celá sada 2× po sobě: 906 z 906 a 906 z 906** (izolované DB, `_no_network`, `_no_paid_api`). Produkční `profil4.db` měřicí tabulky nemá, testy ji tedy neotevřely.

### Regrese proti `e7e2a85` (worktree, stejná data)
- syntetické scénáře včetně vyhodnocení (`m1_golden.py`): **bitově shodné**, 179 216 B;
- skutečná cache, MoneyPuck a kopie produkční `profil4.db` (`pra_realgolden.py`): **bitově shodné**, 500 848 B (kandidáti, tipy, predikce Profilu 4, kandidáti a směs hlavního bota).

### Přiřazení časů na skutečných datech (`scripts/audit_352/pra_evidence.py`)
Skutečná cache z 06:00:37 a **simulovaný** záznam B1 06:11:40 (skutečný požadavek NHL v evidenci zatím není):

| Varianta | `odds_fetched_at` | srovnatelné snímky | řádky srovnatelné ostrá / P4 |
|---|---|---|---|
| skutečná cache, evidence ano | 06:11:40 (průchod 06:00:37) | 12 / 15 | 0 / 74 z 108 (ostrá linie chybí: bez Pinnacle) |
| skutečná cache, evidence ne | NULL | 0 / 15 (S0) | 0 / 0 |
| s Pinnacle, evidence ano | 06:11:40 | 12 / 15 | 44 / 76 z 108 |

- Anomálie kanceláří: žádné.
- Zbylé 3 snímky vyřadilo S5 (MoneyPuck končí 24. 11., zápasy 28. 11.).

### Zámek DB (`scripts/audit_352/pra_lock.py`, kopie DB, timeout beze změny)

| Scénář | bez měření | s měřením |
|---|---|---|
| bez zámku, 15 zápasů | 7,0 s | 7,1 s |
| zámek 2 s každé 3 s, 15 zápasů | 16,8 s | 23,6 s (+6,8 s: 15 zápisů navíc, každý může čekat) |
| zámek 70 s (> 60 s), 3 zápasy | 66,7 s, `database is locked` | 66,7 s, `database is locked` (stejně) |

- Měření při trvalém zámku nic nemění: sken selže už na existujících zápisech.
- Při častém krátkém zámku sken prodlouží úměrně počtu zápasů.
- Timeout ani chování se neměnily.

### Aktualizované problémy
- P1-1 a P1-2: **opraveno** (F1, F2).
- P2-1: **opraveno** (F3).
- Trvá:
  - P2-2 (růst ≈ 55 MiB za sezónu, F4 neschváleno);
  - P2-3 (S5 MoneyPuck);
  - P2-4 (zámek, změřeno výše);
  - P2-5 (oprava výsledku jen v Pythonu);
  - P3.
- **Nové P2-6:** F1 závisí na evidenci B1. Selhání evidence (zalogované varování B1) způsobí, že snímky toho stažení budou nesrovnatelné. Je to záměrné (žádný odhad).

### GO / NO-GO
**GO k samostatnému schválení deploye**, za podmínek:
1. **před deployem** jen čtením ověřit na produkční `tipsbot.db` první skutečný řádek `refresh_league` NHL (endpoint, `remaining` = `odds_cache:NHL.credits`, `ts` ≥ čas cache). Stačí `fetch_evidence` nad kopií DB;
2. build **jen** přes `python scripts/build_release.py` z čistého stromu na schváleném commitu;
3. **po deployi** ověřit `printenv TIPSBOT_CODE_REV` v obou kontejnerech = commit = label image a `code_rev` prvních snímků;
4. postup kap. 10 (zálohy obou DB, rollback image, postupný restart).

### Podmínka 1 – skutečná evidence B1 (ověřeno 27. 11. 2026, jen čtení)
- Produkční `tipsbot.db` (snímek přes SQLite backup z `mode=ro` do scratchpadu), kód `4c03089`, síť zablokovaná.
- První skutečný řádek NHL: `odds_api_calls.id = 16`, `ts 2026-11-27 06:08:22`, `refresh_league`, `/sports/icehockey_nhl/odds`, HTTP 200, `remaining 215`, `cost 3` (= `cost_expected`).
- `odds_cache:NHL`: `t 06:00:48` (začátek průchodu), `credits 215`, 15 zápasů. Časy poskytovatele 06:06:35–06:08:13 (všechny ≤ čas požadavku).
- `fetch_evidence` → kandidáti `[16]`, neúspěšné 0, `fetched_at 06:08:22`, „prokázáno“. Kontroly: kredity +1 → „žádný požadavek nemá zbývající kredity“; cache o 4 h později → „žádný požadavek“.
- `nhl.run` nad kopiemi DB: 15 snímků, 15 srovnatelných, `odds_call_id 16`, žádné anomálie kanceláří, řádky ostrá/P4 srovnatelné 78/100 ze 104. `code_rev` = `unknown` (lokálně bez proměnné; v image ji nastaví F2).
- Mimo NHL: řádek 15 (UECL `refresh_league`) má `cost 0` při `cost_expected 2` (kredity se nezměnily) – evidence to zaznamenala správně, vliv na F1 žádný.
- **Podmínka 1 splněna.** Podmínky 2–4 platí pro samostatně schválený deploy.

## Záznam nasazení 28. 11. 2026

Nasazeno automatizovaným během podle kapitoly 10. Schválení uživatele z 27. 11. 2026 večer platilo jen pro commit `bc859de`, tento postup a toto okno.

### Okno a výchozí stav
- Start 07:01 UTC, dokončení kontrol 07:22 UTC (povolené okno 06:20–11:40 UTC).
- `tipsbot.db`: `state['auto:running']` = `''` (prázdná), `auto:last_refresh 2026-11-28T06:00:25`.
- `docker logs --since 10m tipsbot-auto` bez výstupu – žádný rozběhnutý průchod.
- `data/profil4.db` (`mode=ro`): 0 tipů `decision='APPROVED BET'` s výkopem v intervalu <07:02, 08:32> UTC; nejbližší 14:00 UTC.
- `data/tipsbot.db` (`mode=ro`): 0 tipů s výkopem v intervalu; všech 9 tipů `cancelled`/`expired`, žádný otevřený.
- Kontejnery před nasazením: `tipsbot` i `tipsbot-auto` na `sha256:30c74eb85cb5…`, `RestartCount 0`, `running`.
- `git branch --show-current` = `dev`; `HEAD` = `bc859de519281d50ed7e05430334158bf38b1bb2` (diff proti `bc859de` prázdný).
- `scripts/build_release.py --dry-run` → `0`, čistý strom v cestách buildu.

### Zálohy a rollback
- Záloha: `backups/predM2-20261128-0704` (`tipsbot.db` 35 889 152 B, `profil4.db` 288 792 576 B).
- `scripts/b1_preflight.py verify` → `integrity kopie=ok, po obnove=ok`, `obnova shodna=True` pro obě DB, **`VERIFY OK`**.
- Rollback tag: `tipsbot-local:rollback-e7e2a85` = `30c74eb85cb5` (ověřeno). Rollback **nebyl potřeba**.
- Výchozí počty řádků ze zálohy: `profil4.tips 750`, `predictions 80533`, `forecasts 342`, `odds_quotes 259627`; `tipsbot.odds_api_calls 40`.

### Build a restart
- Build z odpojeného `bc859de519281d50ed7e05430334158bf38b1bb2` přes `scripts/build_release.py` → `OK: tipsbot-local:latest = commit bc859de5…` (label i `TIPSBOT_CODE_REV`). Pak návrat na `dev`.
- Nový image: `155f7b6b9c6e` = `sha256:155f7b6b9c6e62dce8964a27e4a6f21554c3c3f23171eb6cb0c810c887497ec1`, také otagován `tipsbot-local:bc859de`.
- Postupný restart: `tipsbot` 07:08 UTC → HTTP 200 z `http://127.0.0.1:8000/` do 2 s; pak `tipsbot-auto` 07:09 UTC. Automat rozjel průchod v 07:09:16, první řádek logu v 07:21 UTC (do té doby datová fáze), průchod dokončen 07:21:30 UTC.

### Kontroly po nasazení (krok 7, jen čtení)
- `.Image` obou kontejnerů = `sha256:155f7b6b9c6e…`, `RestartCount 0`, `running`.
- `printenv TIPSBOT_CODE_REV` = `bc859de519281d50ed7e05430334158bf38b1bb2` v `tipsbot` **i** `tipsbot-auto`.
- Label `org.opencontainers.image.revision` nového image = `bc859de519281d50ed7e05430334158bf38b1bb2`.
- Migrace: `data/profil4.db` obsahuje `nhl_snapshots`, `nhl_measurements`, `nhl_results`, `nhl_result_corrections` (bez čekání, hned po otevření Store).
- Počty řádků původních tabulek beze změny proti záloze: `tips 750`, `predictions 80533`, `forecasts 342`, `odds_quotes 259627`.
- `tipsbot.db`: `odds_api_calls` existuje, 40 řádků, **žádný nový řádek** (poslední `id 40`, `ts 06:10:59`, `refresh_league` NHL – z ranního rozvrhu). Průchod v 07:09–07:21 jel z cache („kurzy z cache (68 min staré, kredity se nespotřebovaly)“).
- `docker logs --since 10m` obou kontejnerů: žádné „měření NHL selhalo“, „ukládání výsledků selhalo“, „Traceback“ ani „database is locked“.
- Panel Kombi: `GET /?tab=sledovani&profile=kombi` → HTTP 200, obsahuje „Vyhodnocení kombi“ a **„kontrola dat OK“** (202 tiketů: výsledek a zisk tiketu odpovídá oběma sázkám, kurz = součin kurzů, stejná sázka má všude stejný výsledek). Žádné neshody.
  - Všechny tikety po 1 j.: 157 tiketů z 65 nezávislých zápasů, ROI **+33,3 %** (95 % interval −1 až +67 %).
  - Doporučený tiket: 39 tiketů, 41 zápasů, ROI **+59,0 %** (95 % interval +18 až +100 %).
  - Sázky jednotlivě: 70 sázek, vyšlo 71 % (kurzy čekaly 66 %), ROI jako single **+7,7 %** (95 % interval −8 až +24 %); čeká 23, vráceno 2.
  - Ověření kurzů: plně ověřených tiketů 0, s neověřenou (cílovou) nohou 202; ROI hypotetické +33,3 % (158), ROI ověřené ceny – (0).

### První NHL sken – ověřeno hned (nad plán kroku 7)
Automat stihl první průchod ještě v okně, takže snímky už existují:
- `nhl_snapshots` 13 řádků, `nhl_measurements` 98 řádků; `nhl_results` a `nhl_result_corrections` 0 (žádný zápas zatím nedohrál).
- **F2:** `code_rev` = `bc859de519281d50ed7e05430334158bf38b1bb2` u všech 13 snímků (žádný `unknown`). `measure_version m2-2`, `model_version 0.1.0`, `config_hash ceea277f5e`.
- **F1:** `odds_fetched_at` = `2026-11-28T06:10:59+00:00` u všech snímků = `ts` řádku evidence B1 `odds_api_calls.id 40`; `odds_call_id 40`, `odds_pass_started_at 2026-11-28T06:00:25+00:00`, `odds_fetch_evidence` → `candidates [40]`, `failed 0`, `cache_credits 183`. `odds_cost_source cache`.
- **F3:** `ref_sharp_books ["pinnacle"]` se značkou 06:10:15, `ref_p4_books` 13+ kanceláří se `ref_p4_stamp_max 06:10:43`, `book_time_anomalies {}` u všech snímků.
- Vylučovací pravidla fungují: snímky se `data MoneyPuck končí 2026-11-25 (víc než 3 dny před zápasem)` mají `comparable 0` – to je známé P2-3 (S5), ne chyba nasazení.
- Průchod automatu: `NHL: zapasu 13, s ferovou linii 13, s modelem 13`, `Profil 4 – NHL: 13 zápasů, schválených sázek 8` – shodné s ranním průchodem v 06:00 pod `e7e2a85`.

### Neověřeno (ověří se podle kroků 7–8 kapitoly 10 později)
- Vznik **nových** tipů a predikcí pod novým kódem: tento průchod jel z cache, `novych tipu 0` ve všech ligách, počty řádků `tips`/`predictions` beze změny. Ověří se až při průchodu, který stáhne nové kurzy a vydá tip.
- **První vyhodnocení výsledků** (`nhl_results`, `nhl_result_corrections` zatím 0) – až po prvním dohraném zápase.
- Chyby 429 z Google News jsou známé a s nasazením nesouvisí.

## Záznam nasazení 28. 11. 2026 odpoledne – testovací tikety (adf3623)

- **Schválení:** uživatel nasazení výslovně schválil mimo bezpečné okno: „Nasaď všechny změny … hned teď“. Reálně vsazené tikety v evidenci nebyly.
- **Čas a stav:** restart proběhl 15:18 UTC. Automat v tu chvíli neběžel (`auto:running` prázdné).
- **Změna:** sloupec `tickets.test`. Testovací tiket se vyhodnotí, ale nejde do bankrollu, expozice, souhrnu, statistiky vsazených kombi tiketů ani do exportu. Strategie, model, prahy ani tipy se nemění.
- **Záloha:** `backups/predTest-20261128-1513`, výsledek `VERIFY OK`.
- **Image:** rollback tag `tipsbot-local:rollback-bc859de` (155f7b6b9c6e) nebyl potřeba. Nový image je 9af5edb0ba0c (`tipsbot-local:adf3623`).
- **Migrace na kopii produkční tipsbot.db:**
  - data všech tabulek jsou shodná, přibyl jen sloupec `test` (výchozí 0);
  - `integrity_check` ok;
  - souběžný start 10× bez selhání.
  - Kontrola `b1_preflight migrate` hlásí CHYBA jen proto, že je psaná pro migraci B1 (očekává novou tabulku, ne změněnou).
- **Po nasazení:**
  - oba kontejnery `TIPSBOT_CODE_REV` = label = adf3623, RestartCount 0;
  - sloupec `test` v produkci je;
  - bankroll 1000 beze změny;
  - počty v profil4.db nesnížené (tips 758, predictions 80533, forecasts 342, odds_quotes 267962);
  - logy bez chyb;
  - panel Kombi: „kontrola dat OK“.
- **Zapsány 4 testovací kombi tikety (Tipsport, 28. 11.):**
  - #1 Académico de Viseu – Alverca 12 + Leeds – Coventry góly hostů pod 1,5 (1,69 / 25 Kč);
  - #2 Man United – Brentford 1X + Leeds – Coventry pod 4,5 (1,66 / 9 Kč);
  - #3 Köln – Elversberg rohy nad 8,5 + Hamburg – Bayern rohy pod 12,5 (1,74 / 20 Kč);
  - #4 Málaga – Athletic Club X2 + Arouca – Rio Ave pod 3,5 (1,65 / 20 Kč).
  - Po zápisu: bankroll, otevřené sázky v souhrnu i expozice beze změny.
  - Názvy všech týmů se párují s daty výsledků, data obsahují rohy.
- **NEOVĚŘENO:** automatické vyhodnocení těchto tiketů po stažení výsledků.

## Záznam nasazení 29. 11. 2026 v noci – párování názvů oběma směry (0f0e139) a první ostré tikety

- Příčina: noha „Paris SG - Lorient“ tiketu #6 zůstala otevřená, protože API-Football píše „Paris Saint Germain“. Alias v `names.py` fungoval jen směrem API → football-data. Oprava: `match_team` porovnává i kanonický název známých týmů. Přidán test, 911 passed.
- Nasazení: image s rollback tagem `tipsbot-local:rollback-adf3623`, `build_release.py`, oba kontejnery mají revizi 0f0e139 a RestartCount 0.
- Tiket #5: noha Le Havre - Strasbourg byla zapsaná omylem jako 1X, na tiketu Tipsportu je X2 (neprohra hostů). Opraveno, výsledek 1:3 → výhra, tiket won +13,69. Záloha `backups/tipsbot-pre-fix5-20261129.db`.
- Na přání uživatele převedeny testovací tikety #1–#8 (vsazené 28. 11. na Tipsportu, výběr ručně z tipů bota) na ostré tikety (test = 0), první ostré sázky. Vyhodnocené tikety připsány do bankrollu s časem vyhodnocení: bankroll 1000 → 1049,74. Bot byl už v ostrém režimu (test_mode = 0). Záloha `backups/tipsbot-pre-live-20261129.db`.

## Kontrola vyhodnocení 29. 11. 2026 07:36 UTC (jen čtení)

- **Kontejnery:** `tipsbot` i `tipsbot-auto` běží, RestartCount 0, start 29. 11. 05:18 UTC, label revision = `TIPSBOT_CODE_REV` = 9051e4413056b675efc2314e660de1465e0c6ee5 (UI kroky 1–4).
- **Tikety #1–#8:** všech 8 vyhodnoceno (6 won, 2 lost), `test = 0`, všech 17 nohou má výsledek. Součet profit_loss = +54,484; bankroll_log = 1000 + 54,484 = **1054,484**, každý tiket právě jeden řádek `settlement` s amount = profit_loss. Bez nesouladu.
- **Logy `tipsbot-auto` (od startu 05:18 UTC, starší jsou po přenasazení ztracené):** žádný Traceback / error / „selhal“. Vyhodnoceno 10 řádků (NHL OU 6.5: Dallas–Utah +0,84, Colorado–San Jose +1,19 ×2, LA–Anaheim +1,23 ×2, Seattle–Edmonton −1,00 ×2; 2 kombi tikety lost; sledovaný výběr Seattle–Edmonton moneyline lost). Fotbal: průchody 05:28 a 06:10 nic nového nevyhodnotily („čeká 0 tiketů a 110/114 sledovaných výběrů“) – výsledky zápasů 29. 11. zatím nejsou ve stažených datech, všechny tikety už jsou vyhodnocené.
- **Google News 429:** 15× za dané logy, omezení trvá (novinky jsou jen doplněk).
- **tipsbot.db:** `tips` obsahuje jen staré záznamy (8 cancelled, 1 expired), sledované výběry jsou v `p5_candidates`: od 28. 11. 07:00 UTC vyhodnoceno **65** (30 won / 35 lost), nevyhodnoceno 101. Tikety: 8 vyhodnocených, 0 otevřených.
- **profil4.db:** `settlement_audit` od 28. 11. 07:00 UTC 135 řádků, všechny **SHODA** (0 INTEGRITY MISMATCH); celkem 536 řádků, vše SHODA. Poslední běh `settlement_audit_runs` 28. 11. 16:30 UTC: 57 079 kontrol, 57 077 shod, 0 neshod, 2 neověřitelné (fotbal). `nhl_results` 13 řádků, poslední fetched_at 29. 11. 06:20 UTC (zdroj NHL API / nhl_settle). `tips` od 28. 11. 07:00 UTC vyhodnoceno 135 (65 won, 62 lost, 4 push, 3 half_won, 1 half_lost), nevyhodnoceno 113, poslední settled_at 29. 11. 07:21 UTC.
- **Panel kombi (`?tab=sledovani&profile=kombi`):** „Vyhodnocení kombi“ i **„kontrola dat OK“** (244 tiketů: výsledek a zisk odpovídá nohám, kurz = součin, stejná sázka má všude stejný výsledek), 0 neshod. ROI: všechny tikety **+38,5 %** (204 tiketů), doporučený tiket **+52,6 %** (48), sázky jednotlivě **+9,6 %** (95 sázek, čeká 19, vráceno 2); 28. 11. ráno bylo +33,3 / +59,0 / +7,7 %. Skutečně vsazené AKU tikety: 8, vyhodnoceno 8, ROI +38,4 %.
- **Konzistence kombi vs. sledování:** 97 unikátních vyhodnocených kombi nohou, uvnitř kombi žádný rozpor; s `p5_candidates` šla porovnat jen 1 noha (kombi používá vlastní cílové trhy) – ta souhlasí. Širší srovnání **NEOVĚŘENO**; nepřímo ho pokrývá interní kontrola dat panelu.
- **NEOVĚŘENO:** logy před 29. 11. 05:18 UTC (přenasazení), audit profilu 4 pro dnešní vyhodnocení (poslední běh je z 28. 11. 16:30 UTC), ověřené kurzy kombi (plně ověřených tiketů 0).
- **Závěr:** vše v pořádku, bez chyb, nic neopravováno ani neměněno.

### Dodatečné ověření 2. 12. 2026 12:46 UTC (jen čtení)

Doběhly kontroly, které 28. 11. zůstaly neověřené (kroky 7–8 kapitoly 10). Mezitím proběhla další dvě nasazení, takže produkce už na `bc859de` neběží:

- Kontejnery běží na image `b2fd0578d164`, `TIPSBOT_CODE_REV` = `d43e01cebc278692639c4cf15d962389f282e839` v obou, `RestartCount 0`, `running` od 30. 11. 00:54 UTC. Panel HTTP 200.
- `nhl_snapshots.code_rev` dokumentuje celou řadu: `bc859de` 13 snímků (28. 11. 07:20), `9051e44` 10 snímků (29. 11. 06:10–18:28), `d43e01c` 18 snímků (30. 11. 02:41 – 2. 12. 06:05). **Žádný snímek nemá `unknown`** – F2 drží i po dalších nasazeních.

**Nové tipy a predikce vznikají jako dřív – OVĚŘENO.** Proti záloze z 28. 11.:

| tabulka | 28. 11. | 2. 12. | rozdíl |
|---|---|---|---|
| `tips` | 750 | 932 | +182 |
| `predictions` | 80 533 | 89 991 | +9 458 |
| `forecasts` | 342 | 424 | +82 |
| `odds_quotes` | 259 627 | 337 700 | +78 073 |

Nové tipy podle dne a verdiktu: 28. 11. 8× WATCH; 29. 11. 22 `APPROVED BET`, 23 WATCH-best, 28 WATCH, 2 NO BET; 30. 11. 9 `APPROVED BET`; 1. 12. 12 `APPROVED BET`; 2. 12. 13 `APPROVED BET`. Nejnovější tip 2. 12. 12:10:50 (NHL `OU_6.5 over`, `p4-1.0.0`).

**První vyhodnocení výsledků – OVĚŘENO.** `nhl_results` 30 řádků, `nhl_result_corrections` 0 (žádná oprava nebyla potřeba).
- První záznam 29. 11. 01:17:47 pro `fixture_id 2026020415` (Vegas Golden Knights – Montréal Canadiens 6:2 REG) – to je **snímek č. 1 z průchodu pod `bc859de`**, takže řetěz snímek → měření → výsledek je doložený end-to-end.
- Zdroj u všech 30 řádků `NHL API (nhl_settle)`. Typy konce: REG 23, OT 5, SO 2; `reg_h`/`reg_a` se u OT/SO liší od `final_h`/`final_a` (např. `2026020444` final 4:3, regulace 3:3, `SO`).
- Vazba snímek → výsledek: `bc859de` 13/13, `9051e44` 10/10, `d43e01c` 15/18 (3 dnešní zápasy ještě nedohrály).

**Ostatní kontroly**
- `tipsbot.db` `odds_api_calls`: 129 řádků (28. 11. bylo 40), jen běžný rozvrh – `refresh_league`, `nhl_clv`, `foreign_clv`, `foreign_events`, `scores`. Nejnovější 2. 12. 06:03:54, NHL `refresh_league`, HTTP 200, `remaining 476`.
- `docker logs --since 24h` obou kontejnerů: **0 výskytů** „selhalo“, „Traceback“ i „database is locked“.
- Panel Kombi (`?tab=sledovani&profile=kombi`): HTTP 200, „Vyhodnocení kombi“, **„kontrola dat OK“** (320 tiketů). Všechny tikety po 1 j.: 299 tiketů z 122 nezávislých zápasů, ROI +24,1 % (−3 až +51 %); doporučený tiket 71 tiketů / 72 zápasů, ROI +40,2 % (+5 až +76 %); sázky jednotlivě 132 sázek, vyšlo 69 % (kurzy čekaly 66 %), ROI jako single +4,0 % (−8 až +16 %), čeká 12, vráceno 3. Skutečně vsazené AKU tikety: 12, vyhodnoceno 12, ROI +46,3 %.
- Trvá P2-5 (oprava výsledku jen v Pythonu) – `nhl_result_corrections` je prázdná, takže cesta oprav zatím nebyla v produkci použita.

**Kapitola 10 je tím uzavřená:** všechny kontroly kroků 7–8 proběhly, rollback nebyl nikdy potřeba. Záloha `backups/predM2-20261128-0704` a tag `tipsbot-local:rollback-e7e2a85` zůstávají k dispozici.
