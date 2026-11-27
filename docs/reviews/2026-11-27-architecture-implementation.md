# ODIN Architekturpakete vom 27.11.2026

Der lokale Integrationsbranch `feat/odin-architecture-20261127` basiert auf dem
verifizierten `origin/main` bei `e194121`. Der Umsetzungsplan und das Runbook
liegen im Repo. Messprotokolle, isolierte Testdaten und die ausführbaren
Messskripte liegen unter `/data/odin-architecture-tests-20261127`.
[Umsetzungsplan v3](../plans/2026-11-27-architecture-implementation.md)

## GDELT

Ein eigenes Redis hält den Slice-Cursor, die beiden Projektionsaufträge und
Backfill-Jobs. Ein Commit setzt den Cursor erst nach dauerhafter Publikation
aller drei Parquet-Dateien und atomarer Erfassung der offenen Projektionen.
Replay und Backfill verwenden befristete Zuordnungen. Ein Worker mit einer
abgelaufenen Zuordnung kann den Auftrag eines späteren Workers nicht bestätigen.
Die Inventur liest die gespeicherten Projektionen und weist Fehler getrennt aus.
[Start, Migration, Rückweg und Diagnose](../operations/gdelt-journal.md)

- Der anfängliche Repro zeigte nach dem Ausfall des ersten Stores eine leere
  Qdrant-Warteschlange und bei einer beschädigten zweiten Queue einen
  fälschlich fortgeschrittenen Cursor. Beide Regressionen sind grün. Tests prüfen
  auch den Abgleich außerhalb des Acht-Slice-Fensters, die Quarantäne, die
  gezielte Wiederholung und die Wiederaufnahme unter derselben Backfill-ID.
- Drei echte Prozessabbrüche nach Parquet, nach Journal-Commit und nach einem
  Store-Effekt vor Bestätigung wurden mit echtem Redis und kontrollierten
  Store-Adaptern wieder aufgenommen. Der separate Test mit echtem Neo4j und
  Qdrant bestätigte Wiederholung, eindeutige Event-IDs und vollständige
  Projektionen. Die Embeddings dieses Idempotenztests kamen aus einer Fixture.
- Im vollen Redis blieb der Cursor stehen. Nach Entlastung wurde der bereits
  publizierte Slice vollständig verarbeitet. Ein Container-Neustart erhielt
  Cursor und beide offenen Aufträge über AOF. Der Journal-Restore auf einer
  zweiten Instanz stimmte mit der Sicherung überein und ließ sich wiederholen.
- Scheduler-Collector, `forward`, `backfill`, `resume`, `status`, `reconcile` und
  `doctor` wurden gegen zwei getrennte Redis-Instanzen geprüft. Die isolierte
  Cache-Instanz behielt ausschließlich ihren ursprünglichen Prüfmarker.
- Der Speicherlauf mit 8.640 historischen Slice-Zuständen und einer
  30-Tage-Backfill-Queue mit 2.880 Slices lag bei 8,25 MB `used_memory` und
  6,17 Prozent des konfigurierten 128-MiB-Limits. Der AOF-Rewrite verkürzte die
  Test-AOF von 4,07 MB auf 2,34 MB. Details stehen in `journal-capacity.json`.
- Die Lastprobe verarbeitete acht archivierte Slices mit jeweils 200 Dokumenten,
  zwei Workern pro Store und echtem Neo4j, Qdrant und TEI 1.9.3. 16
  Store-Projektionen waren nach 1,99 s bestätigt. Der isolierte Forward-Lauf
  dauerte 0,43 s allein und 0,68 s mit gleichzeitigem Replay. Der TEI-Median
  lag bei 18,1 ms allein und 26,4 ms unter Replay. Die älteste Vormerkung war
  zum Replay-Start 11 ms alt. Der Batch wurde vollständig abgearbeitet.
  Die Werte beschreiben das Testfenster. Historische Produktionslast und das
  konkrete Zeitfenster bleiben Gegenstand der Betriebsfreigabe.

## Feed-Scheduler

Die bisherigen Sofortläufe starten als registrierte APScheduler-Jobs.
`max_instances` und Coalescing greifen für Start und Intervall. Jeder Feed
hat ein Zeitlimit. Fehler bei Konstruktion, Abruf und Schließen bleiben in den
Logs zuordenbar. Ein Test hielt nach Ablauf des Limits einen blockierenden
Schreibaufruf künstlich offen. Der Feed startete erst nach dessen Ende wieder.
Ein anderer Job lief währenddessen weiter. Die Cron-Ausnahmen wurden geprüft.

## Intelligence

Ein leerer erfolgreicher Abruf plus ausgefallenes Zusatztool meldet `partial`
mit passender Abdeckung. Status, Abdeckung und verwendete Herkunft werden am
Ende der Synthese zusammen bestimmt. Ein Backend-Test führt die Antwort durch
SSE, Dossier-Nachricht und erneutes Lesen. Vorhandene Nachrichten können die
neuen Analysefelder leer lassen. Die bestehende Abbruchstrecke bleibt in den
Tests geprüft.

Eine Lauf-ID verbindet die Phasenmessungen der Intelligence-Anfrage mit dem
Backend und der Dossier-Persistenz. Ein lokaler Pilot unterscheidet erfolgreiche,
partielle und durch Frist abgebrochene Ergebnisse. Für die folgende Reihe
lief Qwen3.5-9B AWQ in einem eigenen Testcontainer auf der RTX 5090.
Modellkennung und JSON-Schema wurden am Endpunkt geprüft. Der Vergleich nutzte
dieselben eingefrorenen Antworten, dieselbe fachliche Uhr und dieselbe
Modellkonfiguration. Pro Fall und Stand liegen fünf warme Messungen vor.
Die geprüften Antwortstatus, Quellen und Beleg-IDs stimmen überein.

| Fall | Basis Median und Spannweite | Kandidat Median und Spannweite |
|---|---:|---:|
| Aktuell | 4,675 s · 4,605–5,083 s | 4,675 s · 4,634–4,706 s |
| Historisch | 6,011 s · 5,983–6,050 s | 6,038 s · 5,968–6,110 s |

Der Aufwärmversuch vor der Reihe enthält einen 40-s-Timeout. Dieser Verlauf
steht separat in `latency-baseline.json` und `model-server.log`. Die Reihe
qualifiziert die Messbarkeit und den Ergebnisvertrag für den isolierten
lokalen Pfad. Die früheren 82-s-Läufe verwendeten andere Eingaben und
Modellpfade. Ein belastbares Beschleunigungsziel bleibt offen.

Ein getrennter Echtquellenlauf führte einen öffentlich abgerufenen USGS-
Originaldatensatz als Eingabebeleg über `/query`. Der Lauf dauerte 7,61 s
und meldete `partial` mit einem verwendeten Beleg. Angaben stehen in
`latency-live-source.json`. Dieser Lauf verwendete den HTTP-Datensatz direkt
als Quelle. [USGS Water Data APIs](https://api.waterdata.usgs.gov/)

## Viewer und Chronik

- Der aktive Viewer übernimmt den gewünschten Shader bei Token-Wechsel und
  manuellem Reload. Beim Parken räumt er den Shader auf. Der reale Cesium-
  Browserlauf im React-Entwicklungsbuild prüfte StrictMode, erneute Nutzung
  mit `none`, FLIR, Shader-Stages, Listener und Render-Loops. Der vorhandene
  WebGL-Recovery-Test bestand auch mit dem gebauten Release im Software-Renderer.
- Die Chronik-Matrix prüfte beide HTTP-Endpunkte gegen dieselben Ereignisse
  in acht Fällen, darunter Antimeridian, exakte und partielle Abdeckung,
  veraltete und abgelehnte Revisionen sowie der Fehler der exakten Abfrage.
  Die Matrix war grün. Eine Zusammenführung der Abfragelogik geht in den Backlog.

## Teststand und Betrieb

Im integrierten Code liefen Ingestion mit 1.870 Tests, Backend mit 1.230,
Intelligence mit 999 und Frontend mit 969 Tests. Backend-Ruff und `mypy` sowie Frontend-Lint und beide
TypeScript-Prüfungen waren grün. Die Docker-Konfiguration beider Ingestion-
Profile wurde gerendert. Die separaten Runtime-Prüfungen verwenden eigene
Redis-, Neo4j-, Qdrant- und Modellcontainer sowie Testdaten unter `/data`.

Der Branch ist für eine Code-Review vorbereitet. Produktiver Rollout,
historisches Replay im produktiven Bestand und ein Spark-Modellwechsel haben
weiterhin ihre im Plan definierten Betriebsfreigaben.
