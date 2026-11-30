# RCLasertag-iot

Kampen mellem to Raspberry Pi'er med Sense HAT (`hp_game.py`).

## Kør spillet
```
# Pi 1 (vært) - sender live HP til hjemmesiden via API'en
python3 hp_game.py --player 1 --api http://<API-PC-IP>:5187/api

# Pi 2
python3 hp_game.py --player 2 --peer <Pi-1-IP>
```
`--api` er valgfri. Uden den kører spillet som før, bare uden hjemmesiden.

## Sådan hænger det sammen med hjemmesiden
1. Opret kampen på hjemmesiden (`/match`). Den der inviterer kører Pi 1, den inviterede kører Pi 2.
2. Begge trykker READY på joysticket.
3. Pi 1 sender sin tilstand (fase, HP, vinder) til `POST /api/matches/active/state`.
   Kampen på hjemmesiden kobler sig på den runde, der starter nedtælling efter kampen er oprettet.
4. Hjemmesiden henter kampen hvert halve sekund og viser HP live.

API'en skal kunne nås fra Pi 1: kør den på en PC på samme netværk med
`dotnet run --launch-profile http --urls http://0.0.0.0:5187`.
Hvis API'en ikke svarer, fortsætter spillet på bilerne uden afbrydelse.
