Unter "Ressourcen" > "Statistiken" findest du Auswertungen zur Chat-Nutzung.

## Wissenslucken

Zeigt alle Fragen, auf die es keine Antwort gab ("Keine Treffer").

- **Team** — In welchem Team wurde die Frage gestellt
- **Dateigruppe** — Welche Dateigruppe war ausgewahlt
- **Frage** — Der genaue Fragetext
- **Datum** — Wann wurde die Frage gestellt
- **Verfugbare Dokumente** — Welche Dateien waren zum Zeitpunkt der Frage indexiert

**Zeitraum filtern:** Du kannst zwischen den letzten 7 Tagen, 30 Tagen oder allen Eintragen wahlen.

**CSV-Export (Admin):** Uber den Button "CSV herunterladen" kannst du alle sichtbaren Eintrage als CSV-Datei exportieren und in Excel offnen.

**Typischer Ablauf:**
1. Wissenslucken-Tabelle prufen
2. Fehlende Informationen im genannten Dokument erganzen
3. Dokument neu hochladen
4. Nachsten Tag prufen ob die Lucke verschwunden ist

## Chat-Statistik

Fragen gestellt, Trefferquote und Anzahl gefuhrter Chats.

## Dokument-Nutzung

Meistzitierte und ungenutzte Dokumente — zeigt welche Dateien wie oft als Quelle herangezogen wurden.

## Bewertungen

Ubersicht uber positive und negative Bewertungen (Daumen hoch/runter) mit den zuletzt negativ bewerteten Antworten.

## Nutzer-Aktivitat (Admin/Keyuser)

Tabelle mit Fragen, Bewertungen und letzter Aktivitat pro Nutzer.

## Zurucksetzen (Admin)

Blendet alte Wissenslucken aus, um nur neue Fragen ohne Antwort zu sehen. Zurucksetzen ist pro Team, Dateigruppe oder fur Eintrage ohne Zuordnung moglich.

## Mail-Versand (Admin)

Der Admin kann Wissenslucken-Reports per E-Mail versenden. Dafur mussen SMTP-Zugangsdaten in der `.env` hinterlegt werden:

```
KH_SMTP_HOST=mail.your-server.de
KH_SMTP_PORT=587
KH_SMTP_USER=apps@beispiel.de
KH_SMTP_PASSWORD=passwort
KH_SMTP_SENDER=apps@beispiel.de
```

Die `docker-compose.yml` muss diese Werte an den Container weitergeben (bereits enthalten):

```yaml
KH_SMTP_HOST: ${KH_SMTP_HOST:-}
KH_SMTP_PORT: ${KH_SMTP_PORT:-587}
KH_SMTP_USER: ${KH_SMTP_USER:-}
KH_SMTP_PASSWORD: ${KH_SMTP_PASSWORD:-}
KH_SMTP_SENDER: ${KH_SMTP_SENDER:-}
```

**E-Mail-Adressen der Empfanger:** Der Admin tragt in der Benutzerverwaltung (Ressourcen > Benutzer) fur jeden Benutzer eine E-Mail-Adresse ein. Im Mail-Versand kann dann nach Team und Dateigruppe gefiltert werden — der Report geht an alle Benutzer im ausgewahlten Bereich, die eine E-Mail-Adresse hinterlegt haben.

**Verfugbare Aktionen:**
- **Test-Mail senden** — Pruft ob der Versand funktioniert
- **Jetzt senden** — Sendet den aktuellen Report sofort
- **Intervall** — Aus / Taglich / Wochentlich / Monatlich (fur automatischen Versand)
