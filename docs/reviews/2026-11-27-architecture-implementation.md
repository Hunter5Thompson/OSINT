# ODIN Architekturpakete vom 27.11.2026

Der lokale Integrationsbranch `feat/odin-architecture-20261127` basiert auf dem
verifizierten `origin/main` bei `e194121`. Der Umsetzungsplan und das Runbook
liegen im Repo. Die GDELT-Abnahmen und die Release-Browserkonfiguration sind
versioniert. Die ursprünglichen Messprotokolle und Intelligence-Messskripte
liegen unter `/data/odin-architecture-tests-20261127`.
[Umsetzungsplan v3](../plans/2026-11-27-architecture-implementation.md)
[Abnahmen ausführen](../operations/gdelt-journal.md#abnahmen-ausführen)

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
  Wächst der Rückstand während des Nachlaufs, verlängert der Collector das
  Catch-up-Ziel und übergibt erst an den Regelbetrieb, wenn höchstens die
  Hälfte des Forward-Fensters belegt ist. Der Regressionstest prüft die
  chronologische Verarbeitung bei wandernder Spitze und den Journaleintrag
  für einen dauerhaft fehlenden Slice. Eine Simulation über Rückstände von 16
  bis 200 Slices mit einem bis vier neuen Slices pro Tick (bis zur Grenze des
  1800-s-Job-Timeouts) verlangt, dass jeder Slice der Umstellungslücke
  verarbeitet wird und der Nachlauf endet. Mutationen der Übergabeschwelle
  (≤ 8, < 8, ≤ 2) fallen darin rot. Im Regelbetrieb vom Acht-Slice-Deckel
  abgeschnittene Slices stehen mit Grund `forward_window` im Journal.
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
  Bei der Wiederholung als Repo-Test bestätigten die Writer alle 16
  Projektionen in 4,45 s. Neo4j und Qdrant enthielten jeweils die erwarteten
  2.200 Dokumente aus Warm-up, Messläufen und Replay. Die Werte beschreiben
  synthetische Last im Testfenster. Historische Produktionslast und das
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
Modellkonfiguration. Der aktuelle Fall hatte einen eingefrorenen Pegelstand
aus einem Satz. Korpus, Notebooks und Graph waren leer. Die geprüften
Antwortstatus, Quellen und Beleg-IDs stimmen für die folgenden Messungen überein.

| Fall | Basis Median und Spannweite | Kandidat Median und Spannweite |
|---|---:|---:|
| Aktuell | 4,675 s · 4,605–5,083 s | 4,675 s · 4,634–4,706 s |
| Historisch | 6,011 s · 5,983–6,050 s | 6,038 s · 5,968–6,110 s |

Die Tabelle verwendet je fünf warme Läufe aus der wiederholten Basisreihe
und aus dem Kandidaten. Die erste Basisreihe enthielt beim aktuellen Fall
einen HTTP-502 nach 40,0 s und einen warmen Lauf mit 32,9 s. Sie ist vollständig in
`latency-baseline.json` dokumentiert. Für die Tabelle wurde die zweite
Basisreihe verwendet. In diesem isolierten Vergleich zeigen die warmen Messungen einen
ähnlichen Median mit und ohne zusätzliche Phasenmessung. Für die früheren
82-s-Läufe und das Beschleunigungsziel fehlt eine vergleichbare Messreihe.

Der separate Lauf über `/query` verwendete einen direkt eingespeisten
USGS-Abflusswert aus einem öffentlichen Originaldatensatz. Er dauerte
7,61 s und meldete `partial` mit einem verwendeten Beleg. Tavily war
deaktiviert. Der ReAct-Agent lief als Modellaufruf ohne Tools, und die
Korpus-, Notebook- und Graphpfade waren durch leere Adapter ersetzt.
Der in Paket 3b geforderte Lauf über die echten Quellenpfade steht aus.
Die Messdaten stehen in `latency-live-source.json`.

## Viewer und Chronik

- Der aktive Viewer übernimmt den gewünschten Shader bei Token-Wechsel und
  manuellem Reload. Beim Parken räumt er den Shader auf. Der reale Cesium-
  Browserlauf im React-Entwicklungsbuild prüfte StrictMode, erneute Nutzung
  mit `none`, FLIR, Shader-Stages, Listener und Render-Loops. Der vorhandene
  WebGL-Recovery-Test bestand auch mit dem gebauten Release im Software-Renderer.
  Der CI-Job für den gebauten Frontend-Stand führt ihn mit
  `playwright.recovery.config.ts` aus.
- Die Chronik-Matrix prüfte beide HTTP-Endpunkte gegen dieselben Ereignisse
  in acht Fällen, darunter Antimeridian, exakte und partielle Abdeckung,
  veraltete und abgelehnte Revisionen sowie der Fehler der exakten Abfrage.
  Die Matrix war grün und belegt den gemeinsamen HTTP-Vertrag. Die Bbox- und
  Antimeridian-Treffer stammen aus einem Python-Testadapter. Die
  Antimeridian-Auswertung im Neo4j-Cypher braucht eine eigene Datenbankprüfung.

## Teststand und Betrieb

Nach den Review-Fixes bestanden Ingestion mit 1.924 Tests, Backend mit
1.230, Intelligence mit 999 und Frontend mit 969 Tests. Die reguläre
Ingestion-Suite wählte 24 Live-Tests ab. Das vollständige CI-Ruff-Kommando
einschließlich Testcode, Backend-`mypy`, Frontend-Lint, Browser-TypeScript
und Frontend-Build waren grün. Die acht separat aufrufbaren GDELT-Live-Tests
bestanden mit eigenen Store-Containern. Die Lastprobe lief gegen einen eigens
gestarteten TEI-1.9.3-Endpunkt mit Qwen3-Embedding-0.6B.

Der Branch ist für eine Code-Review vorbereitet. Produktiver Rollout,
historisches Replay im produktiven Bestand und ein Spark-Modellwechsel haben
weiterhin ihre im Plan definierten Betriebsfreigaben.
