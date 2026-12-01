# EMA CRM – Issue #98, etapa A: historické vytěžení IMAP adres

## Produktový cíl a hranice etapy
Ze všech **aktivních a připojených** schránek postupně projít **všechny na serveru dostupné relevantní složky** (INBOX, Sent, archiv i vlastní složky), vytěžit kontaktní e-mailové adresy, dostupná zobrazovaná jména a data výskytu. Uložit je do **existujícího** `contacts` CRM pod `Mailbox.organization_id`, propojit s `contact_origins` (zdroj = konkrétní mailbox). Napříč mailboxy **jedné firmy** udržet jednu kanonickou adresu, mezi různými firmami nikdy data neslučovat.

Nepřepisovat ručně upravené kontaktní údaje, nepřiřazovat zákaznickou `Company` na základě odhadu domény. Jména a e-maily získáváme z hlaviček `From/To/Cc/Reply-To`; vlastní účty vyřadíme. Příjemce Bcc, telefonní číslo a podpis bez dalšího čtení obsahu není z hlaviček dostupný. **MIME těla, obrázky, přílohy ani přihlašovací údaje neukládáme do DB.** Chybějící historické zprávy smazané ze serveru nelze rekonstruovat.

## Pravidla třídění
- Nezahrnovat do importu složky `\\Junk`, `\\Trash`, `\\Drafts` a rozpoznatelné názvy Spam/Koš/Koncepty.
- Z jednotlivých hlaviček oddělit `List-Id`, `List-Unsubscribe`, `Precedence: bulk/list/junk` (newsletter), `Auto-Submitted`, `X-Spam-Flag` (automatická/spamová komunikace) a známé odesílací identity `noreply`, `bounce`, `mailer-daemon`.
- Takové adresy **nepřepisovat ani neodstraňovat z existujícího CRM**; uchovat jen malé kandidáty v `mail_harvest_reviews` s důvodem pro pozdější lidskou revizi (#98-B). Heuristika neprokazuje, že kontakt je spam, ani že se smí marketingově oslovit.
- Běžné adresy včetně `info@` a `sales@` nejsou automaticky vyřazené; při opakované komunikaci aktualizovat `first_seen_at` / `last_seen_at`.

## Implementace / reuse
- `ema/mail_harvest.py`: použije již existující zabezpečené IMAP připojení `_connect()`, explicitní IMAP `LIST` a `SELECT readonly` a pouze `BODY.PEEK[HEADER.FIELDS ...]`; nové tělo klienta neimplementuje.
- `MailHarvestCursor`: DB checkpoint podle `mailbox_id+folder_name+UIDVALIDITY+last_uid` nezávislý na běžném inbox indexu; rollback při chybě během dávky. Opakování idempotentní. Při UIDVALIDITY změně se zahájí nové procházení folderu.
- `ContactOrigin`: existující tabulka (jedna provenance na `mailbox+email`), bez duplicit. `MailHarvestReview`: jediný záznam na kandidátní adresu ve schránce (důvod a počet výskytů).
- `flask harvest-mail-contacts`: krátký synchronní worker mimo HTTP request; MySQL/MariaDB advisory lock zabraňuje dvěma současným cron běhům. Žádné SMTP, změny IMAP příznaků ani serverové mazání.
- `/database`: statistika zpracovaných hlaviček a dokončených složek, počet kandidátů, filtrování zdroje **Kontakty z e-mailů**. Sčítá pouze dostupné firmy.

## Nasazení – až po záloze DB a aktualizaci serverového kódu
```bash
# Exon: ve správném adresáři Emy, se správným virtualenv a nastavenými environment variables
python -m flask --app 'ema.web:create_app' upgrade-db
# Pilot jedné vlastní schránky, max. 20 hlaviček v běhu
python -m flask --app 'ema.web:create_app' harvest-mail-contacts --mailbox-id 1 --max-messages 20 --batch-size 20
# Následně všechny aktivní schránky, max. 250 hlaviček za běh:
python -m flask --app 'ema.web:create_app' harvest-mail-contacts --max-messages 250 --batch-size 50
```

**`--mailbox-id 1` je pouze příklad, ne potvrzené produkční ID.** Neposílat přihlašovací údaje v CLI argumentech. Po přejímce lze nastavit Exon Cron třeba jednou za 5–10 minut s odpovídajícím Python interpreterem a pracovní složkou; nejprve ověřit pravidla CPU a IMAP providera a průběh v logu bez soukromých adres. Nespouštět CLI přímo uvnitř HTTP requestu. Před nasazením zálohovat MariaDB, protože `upgrade-db` vytváří dvě nové tabulky; jde o **additivní migraci bez mazání**.

Každý běh hlásí `headers`, `new_contacts`, `review`, `complete`; `more=1` znamená, že zbývá práce. `more=0, errors=0` po průchodu všemi schránkami znamená dokončené zpracování tehdy dostupné historie v rozsahu podporovaných složek, **ne garanci, že na serveru existují všechny historické zprávy**. U online změn během procházení se používaný UID kurzor postupně aktualizuje. Při chybě bezpečně zopakovat příkaz; již uložené dávky zůstanou.

## Přejímka a rollback
1. Otestovat zálohu, migraci, připojení jedné schránky.
2. V CRM ověřit zdroj, firmu vlastníka, jméno, e-mail; import druhé firmy nesmí zobrazit první.
3. Zkontrolovat několik vlastních inbox/sent zpráv a důvod vyřazení newsletteru do review; **nesmazat žádný existující kontakt**.
4. Spustit stejnou dávku opakovaně bez duplicit. Napodobit přerušení IMAP, zkontrolovat restart od kurzoru.
5. Ověřit následné cron běhy, mobilní CRM zobrazení a základní e-mailové čtení.
6. Rollback kódu: vypnout Cron a vrátit nasazenou verzi. **Nemaž nově vytvořené kontakty automaticky**; jejich zdroj umožňuje samostatnou auditovanou revizi. Dvě nové prázdné tabulky lze ponechat.

**Stav:** GitHub feature implementace; žádný přístup k produkčnímu IMAP/Exon z tohoto vývojového prostředí. Skutečné vytěžení 5 schránek a produkční akceptace ještě neprovedeny.

## Další etapy Issue #98
- **B:** přehled jednotlivých kandidátů v CRM s možností ponechat/vyřadit/ručně přiřadit k existující osobě; žádná automatická destruktivní úprava.
- **C:** periodická postupná synchronizace, kvalitativní report per schránka/firma, volitelné kontaktní údaje z vybraných podpisů s lidským potvrzením; připravit běh přes jednotnou obecnou job queue #56.
- Marketingová oprávnění a kampaně jsou samostatně #106; existence IMAP korespondence není marketingový souhlas.
