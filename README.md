<p align="center"><img src="app/logo.png" width="120" alt="Logo"></p>

# Mail-Assistent

Eine KI schreibt **Antwortentwürfe** auf neue E-Mails und legt sie im Ordner **„Entwürfe“** ab.
Sie lesen den Entwurf, korrigieren ihn und senden ihn selbst ab.

- **Nichts wird automatisch verschickt.** Das Programm hat keinen Versand-Zugang.
- E-Mails **bleiben ungelesen**. Beim ersten Start werden alte E-Mails nicht angefasst.
- Newsletter, Werbung, Rechnungen, No-Reply- und eigene E-Mails werden übersprungen.
- „Sie“ als Standard, „Du“ bei Kleinanzeigen oder wenn der Kunde duzt.
- Jedes **IMAP-Postfach** (Strato, Gmail, GMX, web.de, IONOS …), beliebig viele Postfächer.
- Verschiedene **KI-Anbieter**: Anthropic Claude, OpenAI, Google Gemini, Mistral oder lokal mit Ollama.
  Mehrere Modelle eintragbar, das aktive wird per Klick gewählt.
- **Antwort-Zentrale** in der Weboberfläche: Kundenmail und KI-Entwurf nebeneinander, Text bearbeiten, mit einer Anweisung neu entwerfen lassen („kürzer“, „Preis nennen“) und direkt senden. Alles bleibt auf dem Mail-Server: Die gesendete Mail liegt danach in „Gesendet“, das Original ist als beantwortet markiert – sichtbar auch in Thunderbird und auf dem Handy. Gesendet wird nur per Klick.
- **Entwürfe in einem anderen Postfach ablegen**, z. B. Mails bei Strato lesen und die Entwürfe in Gmail ablegen (Postfach → Weitere Optionen → „Entwürfe ablegen in Postfach“). Gmail dafür als Postfach eintragen (imap.gmail.com, App-Passwort) und dort den Haken „aktiv“ weglassen.
- **KI-Anbieter:** Claude (Anthropic), OpenAI, Gemini, Mistral, Groq, OpenRouter, Ollama und jeder andere Dienst mit OpenAI-kompatibler Schnittstelle (Anbieter „andere“ + Basis-URL).
- **Weboberfläche** mit Übersicht, Entwürfen auf dem Server, Protokoll, Wissensdatei, Postfächern, KI-Einstellungen und Probelauf.

## Installation auf Unraid

### Variante A: über „Template Repositories“

1. Unraid → **Docker** → ganz unten bei **„Template Repositories“** diese Adresse eintragen und speichern:
   ```
   https://github.com/andreas1116/mail-assistent
   ```
2. **„Container hinzufügen“** → bei „Vorlage“ **mail-assistent** auswählen.
3. **Web-Passwort** eintragen → **Anwenden**.

### Variante B: über „Apps“ (Community Applications)

Im Reiter **Apps** nach „Mail-Assistent“ suchen → **Installieren** → Web-Passwort eintragen → **Anwenden**.
*(Verfügbar, sobald die Vorlage in Community Applications aufgenommen ist.)*

### Andere Systeme (Docker)

```bash
docker run -d --name mail-assistent --restart unless-stopped -p 8085:8085 -e WEB_BENUTZER=admin -e WEB_PASSWORT=IhrPasswort -e TZ=Europe/Berlin -v /pfad/zu/mail-assistent:/config ghcr.io/andreas1116/mail-assistent:latest
```

## Erste Schritte

Weboberfläche öffnen: **http://SERVER-IP:8085** und mit Web-Benutzer und Web-Passwort anmelden. Nach 5 falschen Versuchen ist die Anmeldung von diesem Gerät 15 Minuten gesperrt (ein Neustart des Containers hebt die Sperre auf). Zugangsdaten vergessen? Sie stehen in den Container-Einstellungen.

1. **KI & Allgemein:** API-Schlüssel eintragen und auf **Testen** klicken. Absendernamen eintragen.
2. **Postfächer:** Postfach hinzufügen (Adresse, IMAP-Server, Passwort) und auf **Verbindung testen** klicken.
   Bei Gmail ist ein *App-Passwort* nötig.
3. **Wissen:** Angaben zum Betrieb, Preise, Versand, Anrede, Signatur und 2–3 Beispielantworten eintragen.
4. **Probelauf:** die letzten E-Mails testweise beantworten lassen. Dabei wird nichts gespeichert.
5. Fertig. Neue E-Mails werden **sofort** bearbeitet (IMAP IDLE: der Mail-Server meldet jede neue Mail, der Entwurf liegt meist nach wenigen Sekunden vor). Zusätzlich wird alle 10 Minuten geprüft, als Sicherheitsnetz, oder per Knopf **„Jetzt prüfen“**. Abschaltbar unter „KI & Allgemein“.

## Einstellungen des Containers

| Einstellung | Standard | Bedeutung |
|---|---|---|
| Port `8085` | 8085 | Weboberfläche (nicht direkt im Router freigeben – für Zugriff von unterwegs VPN oder Reverse-Proxy mit HTTPS verwenden, siehe unten) |
| `/config` | `/mnt/user/appdata/mail-assistent` | Einstellungen, Wissensdatei, Protokoll |
| `WEB_BENUTZER` | admin | Benutzername der Weboberfläche |
| `WEB_PASSWORT` | – | Passwort der Weboberfläche. Ohne Passwort bleibt sie aus |
| `TZ` | `Europe/Berlin` | Zeitzone |
| `PUID` / `PGID` | `99` / `100` | Besitzer der Dateien (Unraid-Standard) |

## Datenschutz

Die eingehenden E-Mails werden zur Bearbeitung an den gewählten KI-Anbieter geschickt.
Für geschäftliche E-Mails einen **kostenpflichtigen** API-Zugang mit Auftragsverarbeitungsvertrag (DPA) nutzen
und die Datenschutzerklärung entsprechend ergänzen. Kostenlose Stufen mancher Anbieter erlauben die Nutzung
der Daten zu Trainingszwecken. Wer keine Daten aus dem Haus geben will, nutzt eine lokale KI mit **Ollama**.

Passwörter und API-Schlüssel liegen im Klartext in `/config/einstellungen.toml`. Den Ordner deshalb nur für
vertrauenswürdige Benutzer freigeben.

## Aktualisieren

Unraid → Docker → bei *mail-assistent* auf **„Update“** klicken. Einstellungen und Wissensdatei bleiben erhalten.

## Zugriff von unterwegs

Die Weboberfläche enthält alle Postfach-Passwörter und KI-Schlüssel. Am sichersten ist ein **VPN** (in Unraid eingebaut: WireGuard, oder Tailscale) – dann ist nichts aus dem Internet erreichbar.

Wer sie per **Reverse-Proxy** (z. B. Nginx Proxy Manager) freigibt:
- nur mit **HTTPS** (Let's Encrypt-Zertifikat, „Force SSL“),
- ein langes Web-Passwort (mindestens 12 Zeichen) verwenden,
- der Proxy muss `X-Forwarded-For` und `X-Forwarded-Proto` setzen (Nginx Proxy Manager macht das von selbst), damit die Sperre nach Fehlversuchen je Gerät greift und das Anmelde-Cookie nur über HTTPS gesendet wird.

## Lizenz

[MIT](LICENSE) – frei nutzbar, veränderbar und weitergebbar, auch kommerziell. Ohne Gewähr.
