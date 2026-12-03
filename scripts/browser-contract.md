# Reproducir la matriz DEPLOY-01

La matriz ejecuta los clientes TypeScript de ambas versiones en un navegador contra dos backends FastAPI locales. Comprueba las respuestas de `POST /api/v1/props/build-parlay` y `POST /api/v1/chat` mediante solicitudes entre orígenes.

## Ejecutar

Desde la raíz del repositorio, con Python 3.12, Node.js 22 o posterior y el commit `893237e0a214164ce290a49d7b66f965b85a9d9b` disponible en Git:

```shell
uv sync --locked
npm --prefix frontend ci
uv run --no-sync python scripts/check_browser_contract.py
```

Abrí `http://127.0.0.1:4191/` en un perfil privado o nuevo. Esperá **8/8 passed**. Detené el proceso con Ctrl+C. Los puertos 4191–4193 deben estar libres.

| Frontend | Backend | Resultado para ambos endpoints |
|---|---|---|
| Anterior | Anterior | `PASS 200` con métricas numéricas |
| Nuevo | Anterior | `PASS 200` con métricas numéricas |
| Anterior | Nuevo | `PASS 409` con el mensaje que procesa el manejador anterior |
| Nuevo | Nuevo | `PASS 200` con las tres métricas en `null` |

El script toma la versión anterior del commit indicado y la nueva del checkout actual. Extrae el código a un directorio temporal y usa un tablero sintético y un Copilot simulado. Los backends escuchan en loopback, bloquean conexiones externas y arrancan con el ciclo de inicialización desactivado.

La matriz cubre el cliente HTTP, el manejo de errores anterior y el preflight entre orígenes. El ciclo del service worker y el renderizado de los componentes quedan fuera de este script.

## Automatizaci�n Etapa E

Despu�s de instalar dependencias y ejecutar `npm --prefix frontend run build`:

```sh
uv run --no-sync playwright install chromium
uv run --no-sync python scripts/run_browser_contract.py
```

El runner sale con error si la matriz no pasa 8/8. Tambi�n prueba el modal real ante 422, reintentos y ciclo SW/actualizaci�n en un harness sint�tico. Reportes en `reports/`. El servidor manual ahora expone la matriz en `/matrix.html` y el harness en `/`. Instalaci�n PWA en dispositivos sigue pendiente; ver informe de Etapa E.
