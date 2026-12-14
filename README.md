# venuspkg

Windows-Programm zum Installieren, Aktualisieren und Zurückrollen von Paketen
auf Venus-OS-Geräten (Cerbo GX, Raspberry Pi mit Venus OS, …) über das Netz.

* holt die verfügbaren Versionen (Git-Tags `v…`) von GitHub, lädt sie **auf
  dem PC** herunter und spielt sie per SSH ein. Der GX braucht kein Internet.
* spielt alternativ einen lokalen Ordner ein (Entwicklung, ohne Push)
* legt vor jedem Update eine Sicherung an (`/data/venuspkg-backups/<paket>/`)
  und rollt auf Knopfdruck zurück
* Dienst neu starten, Log anzeigen, Config bearbeiten, deinstallieren
* findet Venus-Geräte im lokalen Netz

Pakete haben das Format von
[SetupHelper/PackageManager](https://github.com/kwindrem/SetupHelper):
`version`, `setup`, `services/<dienst>/run`. venuspkg ruft nach dem
Einspielen `/data/<paket>/setup install` auf. Ob das Gerät SetupHelper hat,
entscheidet das `setup` des Pakets; die Pakete `dbus-n2k-dimmer` und
`dbus-n2k-tempSense` installieren mit und ohne SetupHelper.

## Voraussetzungen

* Python 3.8 oder neuer (mit Tkinter, ist beim Installer von python.org dabei)
* OpenSSH-Client (bei Windows 10/11 dabei)
* Login per SSH-Schlüssel oder Passwort. Nimmt das Gerät den Schlüssel
  nicht an, fragt die GUI nach dem Passwort. Es bleibt nur im Speicher,
  außer man setzt den Haken „Remember“: dann liegt es in der Windows-
  Anmeldeinformationsverwaltung (`venuspkg:root@<ip>`, dort auch löschbar,
  oder in venuspkg unter „Settings...“). Auf dem GX muss dafür ein
  root-Passwort gesetzt und „SSH on LAN“ an sein.
* **„Install SSH key...“** legt bei Bedarf einen Schlüssel an
  (ed25519, ohne Passphrase, Pfad aus „Settings...“) und trägt ihn per
  Passwort-Login in `/data/home/root/.ssh/authorized_keys` ein. Danach geht
  es ohne Passwort, auch nach Venus-Updates.

## Start

Doppelklick auf `venuspkg.pyw`, oder:

```powershell
pythonw venuspkg_gui.py
```

Einstellungen (Geräte, Schlüssel, Pakete) speichert das Programm in
`venuspkg.json` neben den Skripten. Ein Paket kommt über „Add package...“
dazu: Name (= Ordner unter `/data`), GitHub-Repository `user/repo`,
optional ein lokaler Ordner.

## Kommandozeile

```powershell
python venuspkg.py --host 192.168.1.20 status
python venuspkg.py versions dbus-n2k-dimmer
python venuspkg.py deploy dbus-n2k-dimmer            # neuester Tag
python venuspkg.py deploy dbus-n2k-dimmer v1.13
python venuspkg.py deploy dbus-n2k-dimmer --folder ..\dbus-n2k-dimmer
python venuspkg.py rollback dbus-n2k-dimmer
python venuspkg.py restart dbus-n2k-dimmer
python venuspkg.py log dbus-n2k-dimmer --lines 50
python venuspkg.py scan
python venuspkg.py --ask-password install-key        # Schlüssel aufs Gerät
python venuspkg.py --ask-password status             # einmalig mit Passwort
python venuspkg.py pack ..\dbus-n2k-dimmer           # tar.gz für USB-Stick
```

## Tests

```powershell
python test_venuspkg.py
```

Offline, ohne Gerät. Unter Windows legt der Test kurz einen Dummy-Eintrag
`venuspkg:test@venuspkg-selftest` in der Anmeldeinformationsverwaltung an und
löscht ihn wieder.

## Ein Paket veröffentlichen

1. `version` hochzählen (`v1.14`), committen.
2. Tag setzen und `latest` nachziehen (für PackageManager):

```powershell
git tag v1.14
git tag -f latest
git push origin main v1.14
git push -f origin latest
```

venuspkg zeigt die neue Version danach in der Spalte „GitHub“ und markiert
Geräte mit älterer Version orange.

## Was auf dem Gerät passiert

1. Archiv per SSH nach `/tmp`
2. Dienste, die noch als Symlink in das alte Paketverzeichnis zeigen
   (frühere `install.sh`), werden angehalten
3. `/data/<paket>` wandert nach `/data/venuspkg-backups/<paket>/<version>-<zeit>`
   (die letzten fünf bleiben); eine `config` darin wird vorher nach
   `/data/setupOptions/<paket>/config` übernommen, falls es dort noch keine gibt
4. neue Version nach `/data/<paket>`, dann `setup install`
