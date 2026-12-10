# Vital-Signs API

Servicio Django/DRF que expone endpoints para enviar comandos a las cabinas Bitmec a través de Socket.IO y obtener mediciones de signos vitales (altura, peso, presión, oxígeno, temperatura, etc.).

# Documentación del API

[Documentación vital-sings API](https://documenter.getpostman.com/view/25429540/2sB3dQwAK1)

`POST /patient-exit/` permite comprobar que la API está en línea: devuelve
HTTP `200` con `{"result": true}`, sin enviar mensajes al socket ni requerir
`channel` o un cuerpo en la petición.

## Formato de las respuestas

Las respuestas con datos de `/height/`, `/weight/`, `/temperature/`, `/oxygen/`,
`/esfigmo/`, `/get-devices/` y `/send-data/` devuelven el contenido dentro de
`message`, en lugar de `data`. Por ejemplo, una medición de altura:

```json
{"result": true, "channel": "34", "message": {"vs": "height", "valor": 170}}
```

Los datos parciales de `/get-devices/` también se devuelven en `message`;
si no hay datos al vencer la espera, su valor es `null`.

## Esperas y errores

Todos los endpoints de cabina limitan la conexión Socket.IO a 5 segundos y
devuelven JSON con estado `503` si el servidor de sockets no está disponible.
Los comandos conservan sus mensajes y respuestas de éxito.

| Endpoints | Espera del dato después de conectar | Sin respuesta |
| --- | --- | --- |
| `/height/`, `/weight/`, `/temperature/`, `/oxygen/` | 20 segundos | JSON `504` |
| `/get-devices/` | 10 segundos | JSON `408`, con datos parciales si existen |
| `/esfigmo/` | 240 segundos en segundo plano | Estado `timeout` al consultar el resultado |

`/esfigmo/` conserva el flujo `step: start` (HTTP `202`) y `step: result`.
`/take-call/` usa 3 segundos para conectar con el servicio de llamadas y 7 para
la lectura HTTP antes de enviar el comando Socket.IO.

Gunicorn atiende hasta cuatro solicitudes por worker mediante threads para que
una medición en espera permita atender otros comandos. El broker mantiene un
listener independiente por solicitud y elimina únicamente el de la solicitud
que termina. `/send-data/` envía la telemetría sin la espera simulada de 10 segundos.
