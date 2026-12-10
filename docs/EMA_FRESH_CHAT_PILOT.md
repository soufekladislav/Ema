# P0.4/5 pilot – not production accepted
Run existing upgrade-db after DB backup. Register Ema in Fresh Chat using its
exact HTTPS origin and a unique host secret, and verify an existing local user
mapping. Enable EMA_FRESH_CHAT_ENABLED=1 only for explicit pilot IDs in
EMA_FRESH_CHAT_USER_IDS. Default legacy drawer stays unchanged. New drawer uses
the central bundle and reads real authorized projects/tasks. Logout/password
change revoke host grants; context changes create a fresh grant. Legacy history
is exportable and preserved, not silently migrated. Disable flag for rollback.

Separate EMA_FRESH_WORK_SECRET allows AI Engine server-only account verification
and typed Ema work requests. Ema performs its own ACL checks and transaction;
request IDs prevent duplicate writes. No direct SQL access from other workers.
The Engine-side registry, verified mapping, natural-language tool orchestration
and actual user confirmation are still prerequisites: do not configure the
work secret for production before these are implemented and accepted.

## Párování (Fresh Chat 0.6.11)
V Superadminu Fresh Chatu otevři Připojené aplikace, vytvoř kód ema, název Ema, skutečný origin Emy. V Ema .env ponech vlastní náhodný EMA_FRESH_CHAT_SECRET (40–128 URL-safe znaků), EMA_FRESH_CHAT_HOST_ORIGIN, EMA_FRESH_CHAT_ENABLED=1 a pilotní EMA_FRESH_CHAT_USER_IDS. Po záloze a upgrade-db spusť v aktivním venv Emy `python -m flask --app 'ema.web:create_app' fresh_integration pair` a vlož jednorázový kód do skrytého promptu. Klíč se nevypisuje. V Superadminu Chatu pak propoj lokální Ema ID s ověřeným Chat ID. Žádné ruční SQL ani úprava FRESH_CHAT_HOSTS_JSON pro nové párování. Ověř 200 na /embed?app=ema a restartuj Emu. Při aktivním pilotu se starý JS nenačítá; historie je archivována. Pracovní API a staré poštovní funkce beze změny. Tato změna ještě nezajišťuje Fresh Key automatické mapování ani dialogové zápisy.

## Datová vazba Fresh Key
Nastavení účtu v Emě → Fresh Key → Propojit účet přes Fresh Key. Přihlas se do svého centrálního účtu Engine. Existující lokální relace Emy + jednorázový Engine SSO kód prokazují vlastnictví obou účtů. Použije se stávající ověřený Engine konektor Emy; žádné slučování podle e-mailu. Tím vznikne vazba v Engine (samostatná od pilotní vazby Chat účtu v Superadminu). Datové work API stále musí být povolené a nakonfigurované zvlášť.

## 9.12.2026 – cílový hostovaný režim
Po nasazení Engine 0.8.16+ a Chat 0.6.16+: ve Fresh Chatu vytvořit jeden nový párovací kód ema. V Emě Superadmin → Fresh AI Engine → ověřit existující provozní konektor → Fresh Chat · připojení aplikace, vložit kód. Alternativně CLI fresh_integration pair; oba používají stejný uložený a ověřený konektor (bez druhého klíče pro zákazníky). EMA_FRESH_CHAT_ENABLED=1, platný origin, host secret; EMA_FRESH_CHAT_USER_IDS je nepovinná interní allowlist, prázdná povolí všechny aktivní lokální účty – komerční licenční brána je pozdější práce. Context odpovídá hash aktuálního ověřeného konektoru; změna klíče vyžaduje re-pair. Žádné manuální mapování uživatelů ani osobní kredit. Lokální chatové endpointy, JS a modelové volání odstraněny; staré tabulky/obsah zachovány jako soukromý export /chat/legacy-history. Týmové zprávy v projektech a firmách nejsou AI chat a zůstávají. Při aktualizaci overlay odstranit staré soubory ema/assistant_service.py, static/ema-chat-drawer-v1.js a static/ema-chat-drawer-v1.css po záloze; nejsou už importovány ani použity. Pracovní API a data beze změny. Fresh Key SSO je volitelné pro meziaplikační propojení, nikoli podmínka práce v Emě.

## Fresh Key – centrální načtení projektů (10.12.2026)
Existující ověřený účet Emy může v Engine/Fresh Key načíst metadata dostupných projektů pomocí operace projects.inventory ve stávajícím autentizovaném work API. Lokální ACL, role a aktivní účet jsou ověřeny v Emě. Bez mailu, úkolů či popisu projektu. Vyžaduje již nastavený EMA_FRESH_WORK_SECRET / FRESH_KEY_EMA_SERVICE_SECRET; žádné nové schválení každého projektu. Samotné vazby spravuje Fresh Key.

## Centrální připojení Fresh Key
První propojení existujícího účtu se spouští v AI Engine → Fresh Key → Ema → Připojit. Ema využije stávající lokální relaci; pokud není přihlášena, stačí běžné přihlášení. Bez dalšího potvrzení nebo nastavování v Emě. Server předá jednorázový kód, lokální ID a e-mail ověřenému Engine konektoru. Engine kontroluje shodu ověřené centrální identity; žádné automatické propojení pouze podle e-mailu. Odpojení a obnovení probíhá v centrálním Fresh Key.
Pro prvotní centrální připojení se zároveň používá existující servisní klíč EMA_FRESH_WORK_SECRET, který Engine porovnává s FRESH_KEY_EMA_SERVICE_SECRET. Běžný API konektor sám nestačí k tvrzení identity Emy.
