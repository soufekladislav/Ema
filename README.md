# EMA / Fresh HUB

EMA je obchodní a projektová asistentka Fresh Crackers nad IMAP/SMTP poštou, jednotným CRM, projekty, úkoly a Fresh AI Engine. **Výchozí obrazovkou je pracovní nástěnka; Ema je dostupná jediným plovoucím chatem na každé obrazovce.** Ema vlastní obchodní agendu, Karel technické delivery.

## Aktuální doložený stav (1. 12. 2026)

- **Kód `main`:** commit `9db304bf`, [GitHub Actions 188 passed](https://github.com/soufekladislav/Ema/actions/runs/46671012096); PR #104 (rozbalovací úkoly), #105 (dashboard/profil/AI), #107 (skutečný kontext úkolů/inline edit) a #108 (minimum hesla 11 znaků) jsou sloučené.
- **Provozní potvrzení:** Ema běží na [hub.freshcrackers.cz](https://hub.freshcrackers.cz). Poslední dokumentovaný Ops manifest z 1. 12. potvrzuje funkční databázi, ale **neuvádí skutečně nasazený commit**; proto nelze zaměňovat `main` za prokazatelnou verzi Exonu. Uživatel poskytl screenshoty nástěnky/úkolů, ne kompletní produkční akceptaci.
- **Implementováno v kódu:** multi-tenant základ, e-mailový klient, CRM/CSV/Fresh Core, projekty a úkoly, šifrovaný Fresh AI Engine read-only chat, nastavení účtu.
- **Čeká:** #106 bezpečná obchodní rozesílka (souhlasy/suppression, dry-run, worker/limity), #98 historie kontaktů ze schránek, #97 Google People API, #74 Google OAuth, #40–#42 schvalované AI akce a část skutečných poštovních/projektových akceptací.
- **Výchozí audit a priority:** [EMA inventura 1. 12. 2026](docs/EMA_AUDIT_2026-12-01.md); [PRD v1.6](docs/EMA_PROJECT_MAP.md); [Fresh Development Standard](docs/FRESH_DEVELOPMENT_STANDARD.md).
- **GitHub Project #10:** https://github.com/users/soufekladislav/projects/10. Stav boardu nebyl přímo synchronizován ani ověřen; zdrojová Issues a PR jsou evidována v auditu.

## Historická vydání

Starší dokumenty níže popisují stav v jednotlivých dnech a **nesmějí se vydávat za současnou verzi**. Udržovat pro dohledatelnost migrací a oprav.

## Zdrojový kód a instalace

- [Aplikace V0.1](ema/)
- [Funkce a lokální spuštění](README_V0.1.md)
- [Nasazení na cPanel/Passenger](docs/DEPLOY_V0.1.md)
- [PR #62 – původní sloučená V0.1](https://github.com/soufekladislav/Ema/pull/62)
- [PR #77 – sloučený poštovní základ](https://github.com/soufekladislav/Ema/pull/77)
- [PR #81 – sloučený EMA Mail V1.2 + mobil + PWA, provozní přejímka zbývá](https://github.com/soufekladislav/Ema/pull/81)
- **[PR #84 – sloučený EMA Mail V1.3 (šest závěrečných úprav)](https://github.com/soufekladislav/Ema/pull/84)**
- **[PR #85 – Ops V1: Superadmin, chráněný manifest, skutečný release audit](https://github.com/soufekladislav/Ema/pull/85)**
- **[Fresh AI Engine + společný chat – nasazení a testy](docs/EMA_AI_CHAT_V1_DEPLOY.md)**
- **Potvrzená doména:** `hub.freshcrackers.cz`

## Dokumentace a řízení

- **[Aktuální revize Emy – co existuje / co čeká na test / co chybí (19. 11. 2026)](docs/EMA_AUDIT_2026-11-19.md)**
- **[Provozní konzole a chráněný manifest – nasazení a bezpečnost](docs/EMA_OPS_V1_DEPLOY.md)**
- [Historická revize (18. 11. 2026)](docs/EMA_STATUS_2026-11-18.md)
- **[EMA Mail V1.3 – aktuální postup nasazení a závěrečné přejímky](docs/EMA_MAIL_V13_DEPLOY.md)**
- [EMA Mail V1.2 – předchozí historická verze](docs/EMA_MAIL_V12_DEPLOY.md)
- [Master produktové zadání / mapa v1.3](docs/EMA_PROJECT_MAP.md)
- [Původní realizační backlog (historický snímek 16. 11.)](docs/IMPLEMENTATION_BACKLOG.md)
- **[Aktuální audit, klasifikace Issues a realizační plán (1. 12.)](docs/EMA_AUDIT_2026-12-01.md)**
- [Řídicí Issue #1](https://github.com/soufekladislav/Ema/issues/1)
- [GitHub Project #10](https://github.com/users/soufekladislav/projects/10)

## Architektura a mantinely

- Python / Flask / Passenger na cPanel, MariaDB, Fresh AI Engine a Fresh Key dle ověřených rozhraní.
- Jeden login může pracovat ve více firmách. Každá má vlastní CRM, firemní chat, schránky a projekty; projektový host nemá implicitní práva firmy.
- IMAP je zdrojem pošty, SMTP pro odeslání. Synchronizace je metadata-first a nikdy automaticky nestahuje a nearchivuje všechny přílohy.
- AI připravuje návrhy; závazné akce se provádějí podle pravidel oprávnění a schvalování.
- Ema vlastní obchodní projekty; Karel jejich technickou/development realizaci; Eda faktury; Boban akvizici; Linda sítě; Viki produktové katalogy.
- UI vychází ze stylu Bobana: Poppins, levé menu, **pracovní nástěnka a globální plovoucí chat Emy**. Pravé kontextové karty a akční AI workflow jsou další fáze.

## Bezpečnostní upozornění

Nikdy neukládat do GitHubu historické produkční konfigurace, hesla, soubory .env, error logy ani klientskou poštu. Doména D-01 je potvrzena: `hub.freshcrackers.cz`. Před nasazením zajistit zálohu původní PHP Emy na stejné doméně.

**Historická poznámka k boardu (18. 11.):** , ale skutečný stav položek boardu není v této revizi ověřený. Z aktuálního obsahu repozitáře je ověřeno 47 otevřených a 20 uzavřených Issues; 18 budoucích podúkolů bylo archivováno pro tuto etapu, nikoliv označeno za hotové. Průběžně aktualizovat dnešní revizi a synchronizovat board až na základě skutečné provozní přejímky.
