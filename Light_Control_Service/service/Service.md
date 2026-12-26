# Light control API

REST API on the Script Host for the light of Sporthalle Hardau (eibPort 192.168.1.220).

| Request | Effect |
| --- | --- |
| `GET http://192.168.10.210:8083/light/status` | reads the states, switches nothing |
| `POST http://192.168.10.210:8083/light/training` | light Training |
| `POST http://192.168.10.210:8083/light/tv` | light TV |
| `POST http://192.168.10.210:8083/light/wettkampf` | light Wettkampf |
| `POST http://192.168.10.210:8083/light/aus` | light off |

POST needs the header `Content-Type: application/json` and an empty body or `{}`.
With the body `{"dry_run": true}` nothing is sent to the light control.

Answers: 200 confirmed, 502 light control not reachable or refused, 504 sent but not confirmed within 3 s.
There is no password: everything that reaches port 8083 can switch the light.

## Install

    sudo systemctl enable --now /opt/scoreboard/Light_Control_Service/service/light_api.service

## Check log

    journalctl -u light_api.service -f --since today
