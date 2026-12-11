# RCLasertag-iot

Lasertag-spil til to RC-biler med hver sin Raspberry Pi. Spillet ligger i `hp_game.py`, som skal køre på begge Pi'er.

## Det skal du bruge

- To Raspberry Pi'er med Raspberry Pi OS og SSH slået til, på samme netværk som din computer
- [PuTTY](https://www.putty.org/) på Windows (installationspakken indeholder også `pscp`, som sender filer)
- IP-adressen på hver Pi (kør `hostname -I` på Pi'en, eller find den i routeren)

Erstat `<bruger>` og `<pi-ip>` med dine egne værdier i kommandoerne herunder. Udfør trin 1-3 på **begge** Pi'er.

## 1. Tilgå Pi'en med PuTTY

1. Åbn PuTTY.
2. Skriv Pi'ens IP-adresse i **Host Name**. Port er `22`, og **Connection type** er `SSH`.
3. Klik **Open**, og acceptér nøglen, første gang du forbinder.
4. Log ind med Pi'ens brugernavn og adgangskode. Adgangskoden vises ikke, mens du skriver.

### Kun første gang: installér det nødvendige

Kør i PuTTY:

```bash
sudo raspi-config nonint do_spi 0
sudo apt update
sudo apt install -y python3-venv python3-dev python3-gpiozero python3-lgpio python3-spidev
python3 -m venv --system-site-packages ~/lasertag-venv
~/lasertag-venv/bin/pip install luma.led_matrix
sudo reboot
```

Den første linje slår SPI til, som LED-displayet bruger. Forbind igen med PuTTY, når Pi'en er genstartet.

## 2. Send .py-filen

Åbn PowerShell **på din computer** (ikke i PuTTY) i projektmappen, og kør:

```powershell
pscp hp_game.py <bruger>@<pi-ip>:
```

Husk kolonet til sidst. Filen lægges i din hjemmemappe på Pi'en. Gentag trinnet, hver gang filen er ændret.

## 3. Kør filen

Kør i PuTTY på **Spiller 1** (værten):

```bash
~/lasertag-venv/bin/python ~/hp_game.py --player 1
```

Kør i PuTTY på **Spiller 2**, med IP-adressen på Spiller 1's Pi:

```bash
~/lasertag-venv/bin/python ~/hp_game.py --player 2 --peer <spiller1-ip>
```

1. Displayet viser `K`, mens sensoren kalibreres i 5 sekunder. Hold rødt lys væk fra den imens.
2. Displayet viser spillerens nummer, når Pi'en er klar.
3. Tryk på knappen på begge biler. Spillet starter efter 3 sekunders nedtælling.

Stop programmet med `Ctrl+C`. Det stopper også, hvis PuTTY-vinduet lukkes.

Spiller 1 sender automatisk kampens resultater til API'en. Tilføj `--api ""` for at spille uden.

## Fejlfinding

| Problem | Løsning |
| --- | --- |
| PuTTY kan ikke forbinde | Tjek IP-adressen, at Pi'en er på samme netværk, og at SSH er slået til |
| `pscp` bliver ikke genkendt | Brug den fulde sti: `& "C:\Program Files\PuTTY\pscp.exe" hp_game.py <bruger>@<pi-ip>:` |
| `No module named 'luma'` | Kør installationen i trin 1, og start med `~/lasertag-venv/bin/python` |
| Fejl om `/dev/spidev0.0` | SPI er ikke slået til. Kør første linje af installationen, og genstart |
| `Connection unavailable; retrying` på Spiller 2 | Tjek, at Spiller 1 kører, og at `--peer` er Spiller 1's IP-adresse. Port 5005 skal være åben |
| Træffere registreres forkert | Se sensorens målinger med `~/lasertag-venv/bin/python ~/hp_game.py --sensor-test` |
