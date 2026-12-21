# location-history

Private GPS-Langzeithistorie in `eu-central-1`. Home Assistant sendet Änderungen des iPhone-Trackers per HTTPS an `POST /points`. API Gateway leitet den Request an eine Python-Lambda weiter. Diese prüft das Bearer-Token und schreibt einen Punkt in die DynamoDB-Tabelle `location-history`.

Die Tabelle verwendet On-Demand-Abrechnung, hat Löschschutz und keine TTL. Punkte bleiben bis zur expliziten Löschung erhalten. Speicherbedarf und laufende Speicherkosten wachsen mit der Historie. Die einzige DynamoDB-Berechtigung der Lambda-Rolle ist `dynamodb:PutItem` auf dieser Tabelle. Die Stage drosselt auf eine Zielrate von einer Anfrage je zehn Sekunden (0,1 pro Sekunde). Nach einer Ruhephase sind bis zu fünf Anfragen direkt hintereinander möglich. Die Authentifizierung erfolgt in der Lambda, daher können auch abgewiesene Aufrufe Kosten verursachen.

## Lokal prüfen

Im Projektverzeichnis, mit Python ab 3.11 für die Tests und OpenTofu ab 1.8:

```sh
python3 -m unittest discover -s tests -v
tofu -chdir=infra fmt -check
tofu -chdir=infra init -backend=false
tofu -chdir=infra validate
```

Die Tests verwenden synthetische Punkte, ein pro Test erzeugtes Token und eine In-Memory-Nachbildung des bedingten Schreibzugriffs. Für die Tests und die Validierung sind keine AWS-Zugangsdaten erforderlich. OpenTofu benötigt beim ersten Start Zugriff auf die Provider oder einen lokalen Mirror. Die beiliegende Lockdatei enthält lokal ermittelte Prüfsummen für macOS auf Apple Silicon. Auf anderen Plattformen die Prüfsummen aus der Registry ergänzen, etwa mit `tofu -chdir=infra providers lock -platform=darwin_arm64 -platform=linux_amd64`.

## Token vorbereiten

Diesen Befehl einmal in einem privaten lokalen Terminal ausführen. Er gibt zwei getrennt beschriftete Werte aus. Das Token ist ein zufälliger 256-Bit-Wert mit Präfix. Der Prüfwert umfasst das Präfix, ohne Zeilenumbruch oder das Wort Bearer.

```sh
python3 - <<'PY'
import hashlib, secrets
token = "lh_" + secrets.token_hex(32)
print("Für Home Assistant:", "Bearer " + token)
print("Für OpenTofu:", hashlib.sha256(token.encode("ascii")).hexdigest())
PY
```

Den ersten Wert im Passwortmanager bzw. in der privaten Home-Assistant-Datei `secrets.yaml` speichern. Nur den zweiten Wert in `infra/terraform.tfvars` eintragen:

```hcl
token_sha256 = "<64-stelliger Prüfwert>"
```

Damit enthalten Lambda-Konfiguration, Plan und State nur den Prüfwert. AWS-Zugangsdaten über das lokale Profil beziehen. Lokalen State an einem geschützten Ort sichern. Zur Tokenrotation ein neues Paar generieren, den geänderten Prüfwert ausrollen und die HA-Konfiguration mit dem neuen Token laden. Während des Wechsels können Requests mit 401 abgewiesen werden.

## Deployment nach Freigabe

Voraussetzung ist ein AWS-Profil im privaten Zielkonto mit Berechtigungen zur Bereitstellung der Ressourcen aus `infra/main.tf`. Den Profilnamen anpassen. Die Ressourcen verwenden feste Namen. Vor dem Anwenden Konto, Region und geplante Änderungen kontrollieren.

```sh
export AWS_PROFILE=mein-privates-profil
aws sts get-caller-identity
tofu -chdir=infra init
tofu -chdir=infra plan -out=deploy.tfplan
```

Nach Freigabe des geprüften Plans:

```sh
tofu -chdir=infra apply deploy.tfplan
tofu -chdir=infra output -raw points_url
```

Die Ausgabe ist die vollständige HTTPS-Adresse einschließlich `/points`. Das Lambda-ZIP entsteht lokal aus `src/ingest.py`. Die Funktion verwendet das AWS-SDK der Python-Laufzeit. OpenTofu erstellt die CloudWatch-Loggruppe `/aws/lambda/location-history-ingest` mit sieben Tagen Aufbewahrung. Die Lambda-Rolle darf nur dort Streams anlegen und Logs schreiben. Neben den Lambda-Laufzeitmeldungen erscheint bei abgewiesenen Requests der HTTP-Status. Unerwartete Ausnahmen erhalten einen festen Fehlertext. Request-Bodies, Header und DynamoDB-Items werden nicht protokolliert. API-Gateway-Zugriffslogs sind deaktiviert. Zur Betriebsbeobachtung stehen die Dienstmetriken von API Gateway und Lambda zur Verfügung, etwa 4xx- und 5xx-Zähler der API.

## Home Assistant anschließen

1. In der privaten HA-Datei `secrets.yaml` die beiden Platzhalter ersetzen. Die URL exakt aus dem OpenTofu-Output übernehmen und im Header das Präfix `Bearer ` einmal verwenden.

   ```yaml
   location_history_url: "https://<api-id>.execute-api.eu-central-1.amazonaws.com/points"
   location_history_authorization: "Bearer <Token einschließlich lh_>"
   ```

2. `home-assistant/location_history.yaml` nach `config/packages/location_history.yaml` kopieren. Im Paket `device_tracker.mein_iphone` durch die Entity-ID des GPS-Trackers ersetzen. `iphone-privat` ist eine frei wählbare, dauerhafte Gerätekennung. Sie sollte bei Umbenennung der Entity gleich bleiben.
3. Pakete in `configuration.yaml` aktivieren. Bei vorhandenem `homeassistant`-Abschnitt den Eintrag dort ergänzen.

   ```yaml
   homeassistant:
     packages: !include_dir_named packages
   ```
4. Die HA-Konfiguration prüfen und Home Assistant neu starten. Die Automation reagiert auch auf reine Attributänderungen innerhalb derselben Zone. Sie überspringt Zustände ohne vollständige GPS-Daten. Nach dem nächsten Tracker-Update lässt sich der Punkt mit einem separat leseberechtigten Konto in DynamoDB prüfen.

Das Paket speichert den Zustand und die Attribute aus demselben Ereignis. Als Zeitpunkt gilt `last_updated` dieses Zustands. Das ist der in HA beobachtete Zeitpunkt. Die Warteschlange ist flüchtig. Bei Neustart, voller Warteschlange oder Übertragungsfehlern können Lücken entstehen. Ein Recorder-Import kann sie nur für den noch verfügbaren Recorder-Zeitraum schließen. [Home Assistant RESTful Command](https://www.home-assistant.io/integrations/rest_command/)

## Datenvertrag und Recorder-Import

Jeder POST enthält einen JSON-Punkt mit genau diesen sechs Feldern. Beispiel mit synthetischen Koordinaten:

```json
{"device_id":"simulator","timestamp":"2015-03-01T00:15:00+01:00","latitude":0.0123,"longitude":-0.0456,"accuracy":10,"zone":"not_home"}
```

- `device_id` ist der Partitionsschlüssel. Er beginnt alphanumerisch und erlaubt bis zu 128 ASCII-Zeichen aus Buchstaben, Ziffern, Punkt, Unterstrich und Bindestrich.
- `timestamp` ist der Sortierschlüssel. Eingabe mit Datum, `T`, Sekunden und expliziter Zeitzone (`Z` oder Offset), optional mit bis zu sechs Nachkommastellen. Der Beispielwert wird als `2015-02-28T23:15:00.000000Z` gespeichert. Das feste UTC-Format erhält die zeitliche Sortierung.
- `latitude` und `longitude` sind JSON-Zahlen in Grad innerhalb ±90 bzw. ±180. `accuracy` ist eine nichtnegative Zahl in Metern. `zone` ist ein nichtleerer HA-Zustand mit maximal 256 UTF-8-Bytes, z. B. `home` oder `not_home`. Der JSON-Body ist auf 4 KiB begrenzt.
- Pro Gerät und normalisiertem Zeitpunkt bleibt der erste Punkt erhalten, auch bei konkurrierenden Anfragen oder abweichenden Werten eines späteren Imports. DynamoDB prüft die Bedingung atomar. Neue und bereits vorhandene Punkte liefern beide HTTP 204. [DynamoDB Conditional Put](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/Expressions.ConditionExpressions.html)

Für einen späteren Import eine Recorder-Sicherung lesend auswerten. Je nach HA-Version die Zustandszeile mit den zugehörigen Attributen und der Entity-ID zusammenführen. Dieselbe Gerätekennung wie im Paket verwenden. Den ursprünglichen Aktualisierungszeitpunkt mit Mikrosekunden übernehmen, z. B. aus `last_updated_ts` moderner Recorder-Versionen. Den Zeitstempel auf die nächste Mikrosekunde runden, wenn er als Gleitkomma-Epochensekunden vorliegt. Historische Umbenennungen derselben Gerätekennung zuordnen. Fehlende GPS-Werte überspringen und keine Koordinaten aus dem Zonennamen ableiten.

Jeden Datensatz über denselben HTTPS-Endpunkt senden. Ein Import kann jederzeit mit denselben Quellzeitstempeln wieder aufgenommen werden. Bei 429, 5xx oder Zeitüberschreitung mit wachsender Pause wiederholen. Bei 400 Daten prüfen, bei 401 den Header und bei 415 den Content-Type `application/json`. Der Endpunkt hat keine Altersgrenze für historische Punkte.
