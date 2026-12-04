# PWA física — laboratorio aislado de Fase 0

Estado: **pendiente de ejecución física por el propietario**. Los checks Chromium no sustituyen estas pruebas. Usar el mismo host, puerto y perfil durante cada transición; borrar el almacenamiento solamente entre escenarios independientes.

## Preparación en Windows

Checkout `release/phase-0-final`, Python 3.12 y Node 22. Sin variables productivas. No ejecutar deploy, scheduler ni sincronización real. Los procesos API del laboratorio eliminan credenciales heredadas y bloquean DNS/conexiones salientes; sirven datos sintéticos. Las bases están en `reports/pwa-lab/{old,new}-api`, nunca en el warehouse de trabajo. El proxy HTTPS sólo alcanza APIs loopback.

```powershell
uv sync --locked --python 3.12
uv run --no-sync python scripts/release/pwa_lab.py prepare
```

`prepare` construye dos frontends reales: cliente histórico `893237e0a214164ce290a49d7b66f965b85a9d9b` y checkout actual, con API relativa al mismo origen. La instalación histórica sirve exclusivamente a la matriz de compatibilidad; sus dependencias no se promueven al candidato. El SHA actual se obtiene con `git rev-parse HEAD`. Conservar ambos logs de build.

Se necesita HTTPS confiable para instalar en teléfonos. Usar una CA de laboratorio, por ejemplo [mkcert](https://github.com/FiloSottile/mkcert), sin túneles públicos ni infraestructura productiva. Elegir IP LAN fija de esta PC (ejemplo reemplazable `192.168.1.50`):

```powershell
mkcert -install
mkcert -cert-file reports/pwa-lab/lab.pem -key-file reports/pwa-lab/lab-key.pem localhost 127.0.0.1 192.168.1.50
uv run --no-sync python scripts/release/pwa_lab.py serve --bind 192.168.1.50 --cert reports/pwa-lab/lab.pem --key reports/pwa-lab/lab-key.pem
```

Copiar **solamente el certificado público** `rootCA.pem` de `mkcert -CAROOT` a los teléfonos e instalarlo como CA de laboratorio. Android: Ajustes → Seguridad → certificados de usuario (ruta según fabricante). iOS: instalar perfil y activar confianza total en Ajustes → General → Información → ajustes de confianza de certificados. Nunca transferir `rootCA-key.pem` ni `lab-key.pem`. Al finalizar, retirar la confianza de esa CA de los dispositivos. Si una política del dispositivo impide confiar la CA, registrar bloqueo; no aceptar certificados con error como ensayo PWA válido. Limitar acceso entrante al puerto 8443 a la red privada de laboratorio con las herramientas de firewall habituales del propietario.

Abrir `https://192.168.1.50:8443`. Android Chrome: menú → Instalar aplicación/Añadir a pantalla principal. iOS Safari: Compartir → Añadir a pantalla de inicio; abrir desde el icono. Windows Edge/Chrome: icono Instalar en la barra o menú Aplicaciones. Confirmar ventana standalone y certificado válido. Iniciar sesión con contraseña sintética `synthetic-lab-only`; nunca usar contraseña productiva.

El laboratorio usa los servicios sintéticos del browser contract; no mide calidad del modelo ni replica todos los tableros. Si una pantalla no dispone de fixture suficiente, registrar el caso como bloqueado, sin convertirlo en aprobado. La sesión usa autenticación real del código seleccionado, con secreto exclusivo del laboratorio estable entre versiones. No depende de un servicio de identidad externo.

## Cambiar versiones sin cambiar el origen

En otra PowerShell editar `reports/pwa-lab/state.json`. El servidor lee este archivo en cada solicitud:

```powershell
'{"frontend":"old","backend":"old","save_mode":"normal"}' | Set-Content -Encoding ascii reports/pwa-lab/state.json
'{"frontend":"old","backend":"new","save_mode":"normal"}' | Set-Content -Encoding ascii reports/pwa-lab/state.json
'{"frontend":"new","backend":"new","save_mode":"normal"}' | Set-Content -Encoding ascii reports/pwa-lab/state.json
```

Escenario backend primero: instalar old/old, iniciar sesión, enviar a segundo plano, seleccionar old/new y volver a primer plano. Cliente anterior sin contrato 2 debe recibir HTTP 409 al construir combinadas/chat; no deben aparecer probabilidades inválidas ni guardado exitoso. Después seleccionar new/new y comprobar actualización del frontend. Si el cliente anterior no implementa aviso de actualización, registrar su comportamiento real y la recarga necesaria; no inventar un aviso retroactivo.

Escenario frontend primero: comenzar de nuevo con old/old instalado; seleccionar new/old. Verificar operación compatible y campos nullable, luego new/new. Mantener sesión y origen. Repetir una actualización new/new reconstruyendo el frontend actual después de tocar **sólo un archivo del laboratorio copiado**, o alternar old/new y new/new en el servidor; no modificar el código productivo para cambiar el digest. Para solicitar actualización usar DevTools → Application → Service Workers → Update, o en consola `navigator.serviceWorker.getRegistration().then(r => r.update())`. Con cliente nuevo instalado debe verse «Hay una nueva versión de NBA Stats» / «Actualizar y recargar» al haber un SW nuevo en espera. Conservar evidencia antes y después de pulsar.

## Casos obligatorios en cada dispositivo

| Caso | Resultado esperado / evidencia |
|---|---|
| Instalación | Icono propio, modo standalone, manifest y SW del build seleccionado |
| Sesión y recarga | Sesión válida persiste durante recarga/actualización; logout impide acceso privado y limpia datos privados según contrato |
| Background/foreground | Volver después de 30 s y 5 min; comprobar sesión, aviso y reconexión; registrar suspensiones del SO |
| Offline | Activar modo avión/desconectar red después de cargar; no presentar una escritura fallida como guardada |
| Recuperación | Reconectar y reintentar conscientemente; revisar clave idempotente y ausencia de duplicados |
| HTTP 409 | old frontend/new backend, construir combinada o chat: respuesta de incompatibilidad visible, sin falso éxito |
| HTTP 422 | Activar `save_mode` siguiente, guardar combinada desde cliente nuevo: error de elegibilidad visible, botón recuperable y ningún falso guardado |
| Reintento | Inspeccionar `Idempotency-Key`: intentos del mismo guardado conservan clave según comportamiento implementado; recargar y registrar si cambia |
| Actualización | Aviso, pulsación, controller nuevo y recarga; conservar sesión; ningún bucle de actualización |

```powershell
'{"frontend":"new","backend":"new","save_mode":"422"}' | Set-Content -Encoding ascii reports/pwa-lab/state.json
```

El 422 del proxy es una inyección explícita de fixture, no una prueba del evaluador temporal. La suite automatizada comprueba el rechazo real del backend. Volver a `normal` para ensayos de guardado; cualquier fallo de guardado normal del fixture debe registrarse como bloqueo del caso, nunca como aprobación. DevTools permite comprobar directamente respuestas con `fetch('/api/v1/props/build-parlay',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({target_odds:3.5})})` (409 con backend nuevo sin client_contract) y `?client_contract=2` (contrato actual).

## Entrega de evidencia

Por dispositivo: modelo, SO y versión, navegador/versión, fecha UTC, SHA frontend/backend, origen, ID de escenario, pasos, esperado/observado, PASS/FAIL/BLOQUEADO. Capturas o vídeo de instalación standalone, aviso, sesión antes/después, 409, 422, offline y recuperación. En Windows exportar HAR **sanitizado** y consola; Android puede usar inspección remota Chrome por USB; iOS Safari Web Inspector desde Mac si disponible, o vídeo y logs de la PC como evidencia parcial. No entregar cookies, Authorization ni tokens de sesión. No inferir PASS donde la respuesta HTTP no pudo observarse.

Ctrl+C cierra proxy y ambas APIs. Conservar los resultados sanitizados; no publicar certificados privados, bases ni perfiles de navegador. Retirar aplicaciones y CA de laboratorio al terminar. No se realizó ninguna prueba física en esta sesión.
