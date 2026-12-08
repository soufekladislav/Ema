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
