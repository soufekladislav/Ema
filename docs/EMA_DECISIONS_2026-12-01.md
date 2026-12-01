# EMA UX a obchodní rozesílání – rozhodnutí 1. 12. 2026

## Zdroj pravdy a skutečný provoz
Manifest `ema-ops-manifest(3).json`, vygenerovaný 1. 12. 2026 11:07 UTC: `database.status=ok`, `migration_required=false`, 4 vlastní firmy, 4 projekty, 8 úkolů, 5 IMAP/SMTP schránek, 2 610 CRM kontaktů, 100 klientských firem a 2 031 indexovaných mailových hlaviček. Poslední IMAP status obsahuje 1 synchronizační chybu. `deployed_code.deployed_commit=null`, `commit_verified_against_github=false`: **z dostupných údajů není bezpečné tvrdit, že ostrý server odpovídá aktuálnímu main**.

## Změna UX oproti historické chat-first verzi 1.3
Uživatelské rozhodnutí 1. 12. 2026 má přednost v otázce hlavní obrazovky:
- **Po přihlášení / = pracovní nástěnka**: nejbližší úkoly, přístupné projekty, odkazy do E-mailů / CRM / Nastavení. Žádné duplicitní velké chatovací okno.
- **Asistentka Ema je jediný globální chat pod plovoucím tlačítkem na každé obrazovce.** Původní vlákna `AssistantThread`/`AssistantTurn` zůstávají. Firemní a projektová ACL se nesmějí změnit.
- **Kontextový průvodce:** UI předá pouze známý route hint (`home`, `mail_hub`, `compose_mail`, `database_hub`, `project_detail`, `task_hub`, `account_hub` atd.). Server jej ověří proti allowlistu. Nesmí z něj odvozovat oprávnění k čtení kontaktů, cizích projektů či obsahu pošty. AI zůstává read-only a nepředstírá provedené akce.
- Mobilní spodní lišta používá „Nástěnka“, chat otvírá stávající tlačítko Emy. PWA navigace, barvy Fresh Crackers a Poppins zůstávají.

## Uživatelský účet
- Zobrazované jméno: upravuje pouze přihlášený uživatel své `User.name`, nikoliv identitu firmy nebo odesílatele SMTP.
- Heslo: ověření původního, nové 11–128 znaků, potvrzení, hash Werkzeug, audit a odhlášení. **Přihlašovací heslo Emy není heslem IMAP/SMTP.** V budoucnu doplnit zneplatnění všech souběžných relací při změně hesla.
- Login: ikona oka pouze lokálně přepíná typ input password/text a respektuje klávesnici a aria štítky; heslo neukládá ani nikam neposílá navíc.

## Obchodní oslovení (bez implementace odesílání v tomto PR)
Viz [P0 #106](https://github.com/soufekladislav/Ema/issues/106):
1. V CRM ověřit právní titul a opt-out pro jednotlivý kontakt. Není dovoleno odvodit souhlas z importu Google/IMAP nebo z existence mailu.
2. Vybrat segment jediné firmy, zkontrolovat duplicity a odesílající schránku, připravit náhled obsahu, schválit a teprve poté umístit do fronty.
3. Potvrdit poskytovatele SMTP a jeho podmínky, SPF/DKIM/DMARC. **150/den je maximální cíl, ne ověřený povolený limit.** Bez potvrzení nastavit queue disabled/dry-run.
4. Krátký `cron` worker přes Passenger, evidence nonce a nejistého výsledku, pause / resume / stop, suppression a automatické zastavení při blokaci; žádné automatické retry nejistého SMTP.
5. Oddělit poštovní marketingovou reputaci od běžné komunikace, v případě nutnosti použít schválenou službu pro opt-in emailing. Nenavrhovat obcházení provider filtrů.

## Ověřovací karta (produkce)
1. Login: oko / přihlášení.
2. Nastavení: jméno, neplatné staré heslo, změna na nové, odhlášení/přihlášení; žádný plaintext v logu.
3. Nástěnka a Chat: home nemá velký chat; plovoucí drawer v mail/projekty/CRM/úkoly/mobil; dostupná historie, read-only kontext projektu i obrazovky.
4. 360–430 px, 768 px, desktop >1024 px; kontrola PWA cache.
5. Záloha Exon, přesně identifikovaný commit, restart Passenger, provozní fingerprint, aktuální provozní manifest; porovnat s main.
6. Pošta: ověřit poslední `mail.sync_error=1` logem a správným mailbox ACL. Bez živého IMAP/SMTP testu nepovažovat za opraveno.

**Aktuální stav kódu (1. 12. 2026):** PR #105 (UI/účet/kontext), #107 (aktuální úkoly pro AI a editační detaily) a #108 (minimum hesla 11 znaků) jsou **merged do main**; [GitHub CI: 188 passed](https://github.com/soufekladislav/Ema/actions/runs/46671012096). **Skutečný deployment SHA ani provozní přejímka na Exonu nejsou doložené.** Bezpečná obchodní SMTP kampaň je stále pouze naplánovaná v #106. [Aktuální audit a backlog](EMA_AUDIT_2026-12-01.md).
