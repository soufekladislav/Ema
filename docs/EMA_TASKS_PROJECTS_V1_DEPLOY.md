# EMA Tasks & Project Workspace V1 — implementace a nasazení (29. 11. 2026)

## Obchodní cíl
Jedna Ema pro úkoly i projekty: upravit název, popis a termín existujícího úkolu; vidět úkoly a jejich stav v přehledu projektů i v detailu projektu; vytvořit nový úkol přímo v projektovém detailu. Projekty Emy jsou obchodní a organizační kontext. Technické delivery/issues řídí Karel.

## Předběžný audit tří bran
1. **Reuse:** existující `Task`/ `Project`, vazba `project_id`, `/tasks`, `/project/<id>`, `project_access`, `schema_upgrade`, `templates/overview.html`, `templates/base.html`. Nevzniká druhý plánovač ani nová projektová databáze. Původní `/project/<id>` už existoval, ale renderoval historickou `app.html` místo hlavního hubu.
2. **UX:** `Projekty` → `Otevřít projekt` → popis, stav, úkoly, obchodní příležitosti, projektový chat. `Úkoly` → `Upravit` → popis/název/termín/projekt → `Uložit změny`. Na mobilu se editace přirozeně rozbalí pod řádkem. Projektový přehled uvádí počet otevřených úkolů a celkový počet. Viditelné jen akce podle oprávnění.
3. **Stabilita:** jedna aditivní migrace `tasks.description` bez přepisu stávajících task IDs, datumů, stavů a vazeb. Editace chrání původní i cílový projekt/firma ACL; projektový editor nesmí odpojit úkol do firemního prostoru, kam není členem. Komponenty mobilního menu, chatu, pošty a CRM zůstávají beze změny.

## Technická změna
- `ema/models.py`: nové volitelné textové `Task.description` (max. 5 000 znaků na API).
- `ema/schema_upgrade.py`: při staré databázi přidá `tasks.description TEXT NULL`; historické úkoly mají prázdný popis. Opakování bezpečné, bez DROP/REBUILD.
- `ema/web.py`: `POST /tasks/<id>/edit`; aktualizace pouze vlastní firmou nebo editorem daného projektu. Vytvoření v projektu může udělat projektový editor bez práva k celofiremnímu CRM. `POST /project/<id>/edit` mění jen jméno/popisek/typ (projektový editor). Status a přizvání členů zůstávají vyhrazeny adminovi firmy. Jeden detail projektu v hlavním shellu.
- `templates/overview.html` + `static/ema-project-tasks-v1.css`: přehled projektů, editační formuláře a projektový detail. Zachován Poppins, pevná navigace a existující Boban-style chat.
- `tests/test_task_project_detail.py`: HTTP editace/přehled, viewer/editor ACL, cross-tenant negativní scénáře, opakovaná migrace bez ztráty úkolů.

## Před produkčním nasazením
1. Po zeleném GitHub Actions a schváleném merge udělat zálohu **produkční MariaDB Emy** a současných souborů aplikace.
2. Nasadit revizi main do správného aplikačního adresáře a aktivního Exon virtualenv.
3. Ve stejném adresáři a venv, **před prvním HTTP provozem nové verze**, spustit:
   ```bash
   python -m flask --app 'ema.web:create_app' upgrade-db
   ```
   Očekává se `tasks.description` mezi vypsanými změnami, pokud sloupec právě vznikl; opakovaný běh jej nesmí přidávat.
4. Restart Passenger. Zkontrolovat přihlášení, `/tasks`, `/projects`, konkrétní `/project/<id>`, CRM, e-maily a chat; případně zaznamenat provozní fingerprint přes existující Ops konzoli.

## Přejímací scénář na Exonu
1. U starého úkolu otevřít `Upravit`, doplnit popis, datum, uložit; znovu načíst a ověřit perzistenci.
2. Přidat úkol do existujícího projektu: otevřené úkoly v `/projects` se změní, v `/project/<id>` je vidět název, popis, datum a stav. Dokončit/znovu otevřít a přepočítat.
3. Upravit popis a typ projektu a zkontrolovat přehled. Přidat úkol přímo v detailu a otevřít projektový chat.
4. Projektový viewer může vidět svůj projekt a úkol, **nesmí vidět editaci**. Projektový editor může změnit jen povolený projektový úkol, ne odpojit jej na celofiremní úkol a ne přiřadit k cizímu projektu.
5. Ověřit tablet 768 px a mobil 360–430 px včetně PWA menu, rozbalených editorů a chatu.

## Rollback
Při chybě aplikace vrátit Python/HTML/CSS na předchozí nasazený build. Aditivní sloupec `tasks.description` ponechat; nevykonávat `DROP COLUMN` ani obnovu databáze bez konkrétního důvodu. Pokud byla nová data editována, před obnovou DB uchovat jejich zálohu.

**Stav:** GitHub implementace; produkční nasazení a provozní akceptace vyžadují zvláštní ověření na Exonu.

## UX V2 – kompaktní rozbalovací úkoly a termínové upozornění (30. 11. 2026)

**Uživatelský scénář:** na /tasks i /project/<id> je jeden řádek na úkol (název, firma/projekt, termín). Kliknutí/tap, Enter nebo mezerník otevře rozbalovací detail v místě, kde se zobrazí popis a povolené akce Upravit/Dokončit. Native HTML details s name=ema-task-rows dovoluje jeden otevřený detail najednou; žádné nové API či JavaScript.

**Termíny:** datum splatnosti se porovnává s kalendářním dnem Europe/Prague. Nedokončené úkoly po termínu jsou růžové a mají výslovný text „Po termínu“; splatné dnes zelené a označené „Dnes“. Hotové záznamy jsou ztlumené a nedostávají varování. Počty „Dnes“ a „Po termínu“ se zobrazují nad seznamem; původní řazení podle blížícího se termínu zůstává.

**Technická změna:** společná šablona templates/_task_compact_row.html, úprava templates/overview.html, rozšíření static/ema-project-tasks-v1.css a verzovaný odkaz v templates/base.html kvůli PWA cache. Jediná serverová změna ema/web.py je časová zóna pro dnešní datum a počet úkolů s urgentním termínem. Přístupová práva, CSRF, DB schéma i endpointy editace a dokončení zůstávají.

**Migrace:** V2 novou migraci nemá. POZOR: starší PR #103 vyžadoval tasks.description. Pokud se na Exonu stále objevuje HTTP 500 kvůli chybějícímu sloupci, po záloze MariaDB je stále nezbytné spustit stávající upgrade-db podle postupu nahoře. Vizuální úprava tuto migraci nenahrazuje.

**Testovací karta:** Desktop >1024 px: otevřít /tasks; ověřit kompaktní řádky, dnešní úkol (zelený/tučný), po termínu (růžový), hotový úkol (ztlumený). Rozbalit první úkol: ukáže se popis a akce; rozbalit druhý: první se zavře. Totéž v /project/<id>. Mobil 360–430 px a tablet 768 px: řádky a formuláře nepřetékají, klik/tap funguje, spodní PWA lišta zůstává přístupná. Projektový viewer vidí detail, ale nemá editační/dokončovací tlačítka. Po uložení změny úkolu obnovit stránku a ověřit perzistenci v DB.

**Rollback:** vrátit pouze kód šablon, CSS a datumové prezentace na předchozí nasazený release. Neměnit databázi ani mazat existující úkoly.

**Stav:** GitHub feature implementace; CI, merge do main, Exon deploy a produkční akceptaci vyhodnotit odděleně.
