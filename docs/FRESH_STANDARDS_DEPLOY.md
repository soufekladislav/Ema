# EMA Fresh standardy – provozní přejímka 1.1.1
Aktualizace je source overlay; nejprve ověř SHA256 a předchozí otisky manifestu proti serveru, zálohuj přepisované soubory. Nemění DB schéma, .env ani poštovní data. Zachovej EMA_DEPLOY_SHA jako operátorské tvrzení, pouze pokud odpovídá ověřenému nasazenému obsahu; částečný overlay není důkaz celého Git checkoutu.
## Provozní export
Z adresáře EMA v aktivním Python 3.11 venv:
```bash
python -m flask --app ema.web:create_app ops-export --environment production
python -m flask --app ema.web:create_app ops-export --environment production --apply
```
První příkaz export pouze zobrazí. Druhý vytvoří atomicky soukromý storage/operational-manifest.json (0600). Naplánuj cPanel cron po 10 min před centrálním kolektorem:
```bash
cd /home2/lauhannq/hub.freshcrackers.cz && /home2/lauhannq/virtualenv/hub.freshcrackers.cz/3.11/bin/python -m flask --app ema.web:create_app ops-export --environment production --apply >/dev/null
```
Přesné cesty ověř. Nepřidávat druhý stejný cron. Engine kolektor čte export z lokálního adresáře Emy; musí běžet s přístupem k souboru. V Engine spusť existující collect-operations.py --config ops-collect.json --apply a ověř Ema v centrální diagnostice. Nový registr Engine je potřeba pro zobrazení Fresh Feedback a verzí standardů.
Export: kontrola DB a sloupců, poslední doložené IMAP/SMTP kontroly všech aktivních schránek (nejvýše 24 h staré), živá autorizovaná kontrola Engine pro již ověřený konektor, skutečný Fresh Key servisní health a čtení Ema inboxu z Karla. Bez AI a odesílání mailů. Chat zůstává neověřený bez skutečného důkazu relace. Konfigurováno není ověřeno; chybějící či zastaralý důkaz nezaměňuj za chybu služby. Verze 1.1.1 identifikuje overlay, nikoli celý produkční checkout.
## Formuláře
Společný Fresh Form se načítá v base i login. Oko pouze pro právě zadávané hodnoty; žádné uložené klíče, hesla ani ciphertext v HTML. Test na loginu, změně hesla, přidání a editaci schránky, superadminu, klíči AI Engine, párovacím kódu, klíči Fresh Core. Ověřit zavření při odeslání a ztrátě viditelnosti. Ostatní CRUD a zachování obsahu při chybě vyžadují postupnou funkční přejímku; tato změna je nezapisuje automaticky.
