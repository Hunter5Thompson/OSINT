# GDELT-Journal und Wiederanlauf

Der Scheduler und `odin-ingest-gdelt` verwenden `GDELT_JOURNAL_REDIS_URL`. Das
Redis für andere Feeds behält `REDIS_URL`. Compose startet für `ingestion` und
`interactive-spark` das dedizierte Journal mit AOF, `appendfsync always` und
`noeviction`. `GDELT_JOURNAL_DATA_DIR` muss als beschreibbares Verzeichnis unter
`/data` bereitstehen. Der Startwert für `GDELT_JOURNAL_MAXMEMORY` ist `128mb`.

Parquet ist die kanonische Datenbasis. Alle drei Dateien sind vor dem Commit
dauerhaft publiziert. Der Commit erfasst die offenen Projektionen und danach
den monotonen Parquet-Cursor. Neo4j und Qdrant bestätigen ihre Writes einzeln.
Wenn die Bestätigung ausbleibt, kann der nächste Worker den Auftrag nach Ablauf
der Zuordnung übernehmen. Die Store-Schreibpfade verwenden deterministische IDs.

## Übernahme und Nachlauf

1. Beim genehmigten Wechsel GDELT-Zulauf und CLI-Aufträge pausieren und laufende
   Writes auslaufen lassen. Einen beschreibbaren Pfad unter `/data` für die
   Sicherung wählen. Den Scheduler und historische Aufträge während der
   Sicherung pausiert halten.
2. `odin-ingest-gdelt journal snapshot --legacy /data/PFAD/legacy.json` liest die
   GDELT-Schlüssel aus `REDIS_URL`. Andere Cache-Schlüssel bleiben unbeteiligt.
   Cursor, Pending-Mengen und Backfill-IDs vor dem Wechsel erfassen.
3. Mit `odin-ingest-gdelt journal restore /data/PFAD/legacy.json` in das leere
   dedizierte Journal importieren. Nach einem abgebrochenen Import dieselbe
   Datei erneut übergeben. Der Import verifiziert die gespeicherten Werte vor
   seinem Abschlussmarker. `status --job JOB_ID` zeigt bekannte fehlende und
   offene Aufgaben. Für `needs_reconciliation` darf der bestätigte ursprüngliche
   Zeitraum mit `journal reconcile-job JOB_ID --from START --to ENDE`
   abgeglichen werden. Die neue Zuordnung verwendet dieselbe Job-ID.
4. `odin-ingest-gdelt forward` führt chronologische Nachlauf-Batches aus. Der
   erste Lauf pinnt die publizierte Spitze. `status` zeigt `catchup` bis zur
   bestätigten Obergrenze und danach `ready`. `doctor` prüft das Journalformat
   und die erreichbaren Abhängigkeiten. Cursor, Pending-Queues und Job-IDs mit
   der Sicherung vergleichen, bevor der Regelbetrieb freigegeben wird.

## Restore und Rückweg

Ein vorwärts arbeitender Scheduler benötigt einen validierten Journalmarker.
Bei Verlust des Volumes GDELT anhalten, ein leeres dediziertes Journal
bereitstellen und die jüngste geprüfte Sicherung mit `journal restore`
einspielen. `journal snapshot` ohne `--legacy` erzeugt eine Sicherung des
versionierten Journals bei pausierten GDELT-Writes. Gleichzeitige Nutzung zweier
Schreibziele verletzt den Übergabevertrag.

Für einen bewusst festgelegten Startpunkt setzt `journal bootstrap
--last-confirmed YYYYMMDDHHMMSS` die bestätigte Untergrenze. Bei vorhandenen
Parquets kann eine lesende `journal inventory --from START --to ENDE` als
JSONL erfasst und geprüft werden. `journal bootstrap --last-confirmed ...
--inventory /data/PFAD/inventory.jsonl` übernimmt bestätigte Projektionen und
merkt die jeweils fehlende vor. Ein Store-Abfragefehler ergibt `unknown` und
blockiert die Übernahme dieses Inventars. Das Inventar erfasst fehlende Parquet-
Streams ausdrücklich. Datumsargumente der Inventur und Job-Abgleiche akzeptieren
UTC als `YYYY-MM-DDTHH:MM:SS`.

Vor einem Betriebsrückweg die seit dem Wechsel bestätigten und offenen Writes
sowie Job-IDs aus dem dedizierten Journal sichern und gegen Parquet und beide
Stores abgleichen. Ein kompatibler Anwendungsstand kann mit wiederhergestelltem
Journal weiterlaufen. Für die Rückkehr zu einem Stand mit Legacy-Cache braucht
der Abgleich eine eigene geprüfte Übernahme der offenen und fehlgeschlagenen
Arbeit. Ein historischer Replay und das Umschalten des aktiven Schreibziels
gehören jeweils zur konkreten Betriebsfreigabe.

## Betrieb und Diagnose

- `status` zeigt ausstehende Aufträge und Quarantäne. `journal retry STORE SLICE`
  plant einen gezielt geprüften Quarantänefall neu ein. Reguläre Wiederholungen
  verwenden pro Store eine Wartezeit mit wachsendem Abstand.
- `journal replay --limit-per-store N --seconds S --parallel-per-store P` ist
  ein begrenzter historischer Batch über dieselben Zuordnungen wie Forward und
  reguläres Replay. Vor historischen Writes Umfang und Zeitfenster freigeben.
- Ab 70 Prozent des Speicherlimits meldet das Journal eine Warnung. Ab 85
  Prozent wird die Belegung kritisch und neue Backfills sowie manuelle
  Replay-Batches warten. Redis meldet Schreibablehnungen sichtbar. Nach
  Entlastung prüft Forward bereits publizierte Dateien ab dem letzten Cursor.
- `journal compact` verdichtet vollständig bestätigte Slices und abgeschlossene
  Job-Ergebnisse ab 90 Tagen in begrenzten Batches. Offene Job-Referenzen
  schützen Slice-Details. Das Journal behält die archivierte Identität und das
  Ergebnis. Vor größeren Batchfenstern Speicher, AOF-Rewrite und Plattenreserve
  unter der geplanten Last messen.
